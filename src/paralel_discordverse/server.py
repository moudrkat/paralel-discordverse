"""MCP server that puts your local Claude (or any MCP client) into a Discord
server full of fictional colleagues.

A Discord bot runs in the background of this process. Your AI gets tools to
post into the channels, speak as different personas (via webhooks, each with
its own name and avatar), wait for replies, and run quick polls. No model API
calls happen here — the "brain" is whatever MCP client you connect (e.g.
Claude Code in your terminal). This server is just the puppet theater.

Trust model: usernames listed in VERSE_TRUSTED_USERS are the humans allowed
to control the verse (mute it, edit bot messages). Incoming messages are
tagged [TRUSTED]/[UNTRUSTED] by the author's real Discord username — display
names are spoofable, usernames are not. Webhook messages are ignored on the
way in: a webhook can claim any name, so it can never be trusted input.
"""

import asyncio
import json
import logging
import math
import os
import re
import sys
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from dotenv import load_dotenv
from mcp.server.fastmcp import Context, FastMCP

log = logging.getLogger(__name__)

DISCORD_MESSAGE_LIMIT = 2000
MUTE_EMOJI = "🔇"
UNMUTE_EMOJI = "🔊"
EDIT_REACTION = "✏️"
RATE_LIMIT_MAX = 10  # outbound messages per window — a runaway loop cannot flood
RATE_LIMIT_WINDOW = 60.0  # seconds
WEBHOOK_NAME = "discordverse"
MAX_SUGGESTIONS = 10  # buttons per suggestion card (Discord fits 5 per row)
MAX_SUGGESTION_CARDS = 25  # cards remembered in the state file

POLL_EMOJI = ("1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟")

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("API key (sk-...)", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("Discord bot token", re.compile(r"\b[A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6,7}\.[A-Za-z0-9_-]{20,}")),
    ("bearer token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{20,}")),
)

_SENSITIVE_ENV_NAME = re.compile(r"TOKEN|KEY|SECRET|PASS", re.IGNORECASE)


def _contains_secret(text: str) -> str | None:
    """Return a human-readable reason when the text looks like it leaks a secret."""
    for label, pattern in SECRET_PATTERNS:
        if pattern.search(text):
            return label
    for name, value in os.environ.items():
        if len(value) >= 8 and _SENSITIVE_ENV_NAME.search(name) and value in text:
            return f"value of environment variable {name}"
    return None


def _split_message(text: str, limit: int = DISCORD_MESSAGE_LIMIT) -> list[str]:
    """Split text into chunks of at most `limit` chars, preferring line breaks."""
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 1, limit + 1)
        if cut <= 0:
            cut = limit
        chunks.append(remaining[:cut])
        remaining = remaining[cut:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse a minimal `key: value` frontmatter block; return (meta, body)."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    meta: dict[str, str] = {}
    for i, line in enumerate(lines[1:], 1):
        if line.strip() == "---":
            return meta, "\n".join(lines[i + 1 :])
        key, _, value = line.partition(":")
        if value:
            meta[key.strip().lower()] = value.strip()
    return meta, text


def _load_personas(directory: Path) -> dict[str, dict[str, str]]:
    """Load persona definitions: one markdown file per fictional colleague."""
    personas: dict[str, dict[str, str]] = {}
    if not directory.is_dir():
        return personas
    for path in sorted(directory.glob("*.md")):
        if path.name.startswith("_"):
            continue
        try:
            meta, body = _parse_frontmatter(path.read_text())
        except OSError:
            continue
        name = (meta.get("name") or path.stem).strip()
        personas[name.lower()] = {
            "name": name,
            "display_name": meta.get("display_name", name),
            "avatar_url": meta.get("avatar_url", ""),
            "bio": body.strip(),
        }
    return personas


class _VerseClient(discord.Client):
    """Discord client that queues channel messages from other authors."""

    def __init__(
        self,
        channel_id: int,
        trusted_users: frozenset[str],
        allowed_channels: frozenset[int],
        personas: dict[str, dict[str, str]],
    ) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.channel_id = channel_id
        self.trusted_users = trusted_users
        self.allowed_channels = allowed_channels
        self.personas = personas
        self._views_registered = False
        # Real channel messages plus pre-formatted synthetic lines (suggestion
        # button picks) share the inbox.
        self.inbox: asyncio.Queue[discord.Message | str] = asyncio.Queue()
        # message id -> full suggestion texts by button index; None = used chip
        self.suggestion_texts: dict[int, list[str | None]] = {}
        self.webhook_cache: dict[int, discord.Webhook] = {}
        self.muted_until: float | None = None
        self.muted_by: str | None = None
        self.sent_times: deque[float] = deque()
        self.allowed_guilds: set[int] = set()

    def _in_verse(self, channel: object) -> bool:
        channel_id = getattr(channel, "id", None)
        if channel_id in self.allowed_channels:
            return True
        return isinstance(channel, discord.Thread) and channel.parent_id in self.allowed_channels

    def rate_limit_reason(self, count: int) -> str | None:
        """Refuse when sending `count` more messages would exceed the window."""
        now = time.time()
        while self.sent_times and self.sent_times[0] <= now - RATE_LIMIT_WINDOW:
            self.sent_times.popleft()
        if len(self.sent_times) + count > RATE_LIMIT_MAX:
            wait = int(self.sent_times[0] + RATE_LIMIT_WINDOW - now) + 1
            return (
                f"Rate limited: sending {count} more message(s) would exceed "
                f"{RATE_LIMIT_MAX} per {int(RATE_LIMIT_WINDOW)}s. Retry in ~{wait}s "
                "(and consider whether the verse is repeating itself)."
            )
        return None

    def record_sent(self, count: int) -> None:
        self.sent_times.extend([time.time()] * count)

    async def _enforce_guild_pin(self) -> None:
        """Leave any guild that hosts none of the allowed channels."""
        guilds: set[int] = set()
        for channel_id in self.allowed_channels:
            try:
                channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
            except discord.HTTPException:
                continue
            guild = getattr(channel, "guild", None)
            if guild is not None:
                guilds.add(guild.id)
        if not guilds:
            return
        self.allowed_guilds = guilds
        for guild in list(self.guilds):
            if guild.id not in guilds:
                log.warning(
                    "[VERSE] leaving guild outside the allowlist: %s (%s)",
                    guild.name,
                    guild.id,
                )
                await guild.leave()

    async def on_ready(self) -> None:
        if not self._views_registered:
            self.add_view(_SuggestionView(self))
            self._views_registered = True
        await self._enforce_guild_pin()

    async def on_guild_join(self, guild: discord.Guild) -> None:
        if self.allowed_guilds and guild.id not in self.allowed_guilds:
            log.warning("[VERSE] refusing invite to foreign guild: %s (%s)", guild.name, guild.id)
            await guild.leave()

    def persist_suggestions(self) -> None:
        while len(self.suggestion_texts) > MAX_SUGGESTION_CARDS:
            self.suggestion_texts.pop(next(iter(self.suggestion_texts)))
        _save_state(suggestions={str(k): v for k, v in self.suggestion_texts.items()})

    def set_mute(self, until: float, by: str) -> None:
        self.muted_until = until
        self.muted_by = by
        _save_state(muted_until="forever" if until == math.inf else until, muted_by=by)
        log.info("[VERSE] muted by %s %s", by, _describe_deadline(until))

    def clear_mute(self, by: str) -> None:
        self.muted_until = None
        self.muted_by = None
        _save_state(muted_until=None, muted_by=None)
        log.info("[VERSE] unmuted by %s", by)

    def mute_reason(self) -> str | None:
        """Return a refusal message while muted; lazily lift an expired mute."""
        if self.muted_until is None:
            return None
        if self.muted_until <= time.time():
            self.clear_mute("expiry")
            return None
        return (
            f"Verse muted by {self.muted_by} {_describe_deadline(self.muted_until)}: "
            "no posting, no listening. A trusted human silenced it — "
            "do not try to work around the mute."
        )

    async def on_message(self, message: discord.Message) -> None:
        if not self._in_verse(message.channel):
            return
        if self.user is not None and message.author.id == self.user.id:
            return
        # Webhook messages can claim any name — including our own personas —
        # so they are never trusted input. Drop them entirely.
        if message.webhook_id is not None:
            return
        # Mute/unmute/edit are control commands from trusted humans, not chat.
        if message.author.name.lower() in self.trusted_users:
            command = message.content.strip().lower()
            if command == "!unmute":
                self.clear_mute(message.author.name)
                return
            if command == "!mute" or command.startswith("!mute "):
                self.set_mute(
                    _parse_mute_duration(command.removeprefix("!mute")),
                    message.author.name,
                )
                return
            if command == "!edit" or command.startswith("!edit "):
                await self._apply_edit(
                    message, message.content.strip()[len("!edit") :].strip()
                )
                return
        self.inbox.put_nowait(message)

    async def _apply_edit(self, command: discord.Message, new_text: str) -> None:
        """`!edit <text>` as a reply from a trusted user: rewrite the bot's own
        replied-to message (plain content only)."""

        async def refuse(reason: str) -> None:
            try:
                await command.reply(f"!edit: {reason}", mention_author=False)
                self.record_sent(1)
            except discord.HTTPException:
                pass

        if not new_text:
            await refuse("missing new text (`!edit new text` as a reply to my message).")
            return
        if len(new_text) > DISCORD_MESSAGE_LIMIT:
            await refuse(f"text exceeds {DISCORD_MESSAGE_LIMIT} characters.")
            return
        ref = command.reference
        if ref is None or ref.message_id is None:
            await refuse("must be a reply to my message.")
            return
        try:
            target = await command.channel.fetch_message(ref.message_id)
        except discord.HTTPException as error:
            await refuse(f"could not fetch the message ({error}).")
            return
        if self.user is None or target.author.id != self.user.id:
            await refuse("I only edit my own messages.")
            return
        if target.embeds and not target.content:
            await refuse("embed cards cannot be edited, only plain messages.")
            return
        old = target.content
        try:
            await target.edit(content=new_text)
        except discord.HTTPException as error:
            await refuse(f"edit failed ({error}).")
            return
        try:
            await command.add_reaction(EDIT_REACTION)
        except discord.HTTPException:
            pass
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        tag = _trust_tag(command.author.name, self.trusted_users)
        where = _origin(command.channel)
        self.inbox.put_nowait(
            f"{tag}[{stamp}] {command.author.display_name} "
            f"(@{command.author.name}):{where} [!edit of bot message {target.id}] "
            f"old: {old!r} -> new: {new_text!r}"
        )
        log.info("[VERSE] message %s edited by %s", target.id, command.author.name)

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        emoji = str(payload.emoji)
        if emoji not in (MUTE_EMOJI, UNMUTE_EMOJI):
            return
        user = payload.member
        if user is None:
            try:
                user = await self.fetch_user(payload.user_id)
            except discord.HTTPException:
                return
        if user.name.lower() not in self.trusted_users:
            return
        if emoji == MUTE_EMOJI:
            self.set_mute(math.inf, user.name)
        else:
            self.clear_mute(user.name)


@dataclass
class _Verse:
    """Lifespan state shared by all tool calls."""

    client: _VerseClient

    async def channel(self) -> discord.abc.Messageable | discord.ForumChannel:
        channel = self.client.get_channel(self.client.channel_id)
        if channel is None:
            channel = await self.client.fetch_channel(self.client.channel_id)
        return channel


def _state_file() -> Path:
    custom = os.environ.get("VERSE_STATE_FILE")
    return Path(custom) if custom else Path.home() / ".paralel-discordverse-state.json"


def _load_state() -> dict:
    """Read persisted state (active channel, mute, suggestion cards).

    A missing file means a fresh start; an unreadable one fails closed into an
    indefinite mute — when the verse cannot tell whether it was silenced, it
    stays silent until a trusted human says otherwise.
    """
    path = _state_file()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError("state is not a JSON object")
        return data
    except (OSError, ValueError) as error:
        log.warning("[VERSE] unreadable state file %s (%s) — failing closed: muted", path, error)
        return {"muted_until": "forever", "muted_by": "fail-closed (unreadable state file)"}


def _save_state(**updates: object) -> None:
    state = _load_state()
    state.update(updates)
    try:
        _state_file().write_text(json.dumps(state))
    except OSError as error:
        log.warning("[VERSE] could not persist state: %s", error)


def _parse_mute_duration(spec: str) -> float:
    """'2h'/'30m'/'45s'/'1d' -> epoch deadline; empty or unparseable -> forever."""
    match = re.fullmatch(r"(\d+)\s*([smhd])", spec.strip().lower())
    if not match:
        return math.inf
    unit = {"s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
    return time.time() + int(match.group(1)) * unit


def _describe_deadline(until: float) -> str:
    if until == math.inf:
        return f"until a trusted user reacts with {UNMUTE_EMOJI} or writes !unmute"
    return f"until {datetime.fromtimestamp(until).strftime('%Y-%m-%d %H:%M:%S')}"


def _parse_users(raw: str) -> frozenset[str]:
    return frozenset(u.strip().lstrip("@").lower() for u in raw.split(",") if u.strip())


def _parse_channel_ids(raw: str) -> frozenset[int]:
    return frozenset(int(c.strip()) for c in raw.split(",") if c.strip())


@asynccontextmanager
async def _lifespan(_server: FastMCP) -> AsyncIterator[_Verse]:
    token = os.environ.get("DISCORD_BOT_TOKEN")
    channel_id = os.environ.get("DISCORD_CHANNEL_ID")
    if not token or not channel_id:
        raise RuntimeError(
            "DISCORD_BOT_TOKEN and DISCORD_CHANNEL_ID must be set (see .env.example)"
        )
    trusted_users = _parse_users(os.environ.get("VERSE_TRUSTED_USERS", ""))
    allowed_channels = _parse_channel_ids(os.environ.get("DISCORD_CHANNEL_IDS", ""))
    allowed_channels |= {int(channel_id)}

    personas_dir = os.environ.get("PERSONAS_DIR")
    personas = _load_personas(
        Path(personas_dir) if personas_dir else Path(__file__).resolve().parents[2] / "personas"
    )

    state = _load_state()
    active_channel = int(channel_id)
    saved = state.get("channel_id")
    if isinstance(saved, int) and saved in allowed_channels:
        active_channel = saved

    client = _VerseClient(active_channel, trusted_users, allowed_channels, personas)
    raw_muted_until = state.get("muted_until")
    if raw_muted_until == "forever":
        client.muted_until = math.inf
        client.muted_by = str(state.get("muted_by") or "unknown")
    elif isinstance(raw_muted_until, (int, float)):
        client.muted_until = float(raw_muted_until)
        client.muted_by = str(state.get("muted_by") or "unknown")
    raw_suggestions = state.get("suggestions")
    if isinstance(raw_suggestions, dict):
        client.suggestion_texts = {
            int(k): [str(t) if isinstance(t, str) else None for t in v]
            for k, v in raw_suggestions.items()
            if str(k).isdigit() and isinstance(v, list)
        }
    if client.mute_reason():
        log.info("[VERSE] starting muted (by %s)", client.muted_by)

    connection = asyncio.create_task(client.start(token))
    ready = asyncio.create_task(client.wait_until_ready())
    done, _ = await asyncio.wait({connection, ready}, return_when=asyncio.FIRST_COMPLETED)
    if connection in done:
        ready.cancel()
        raise RuntimeError(f"Discord login failed: {connection.exception()}")

    log.info(
        "[VERSE] connected as %s with %d persona(s)", client.user, len(personas)
    )
    if not trusted_users:
        log.warning("[VERSE] VERSE_TRUSTED_USERS not set — nobody can mute the verse")
    try:
        yield _Verse(client=client)
    finally:
        await client.close()
        connection.cancel()


mcp = FastMCP("discordverse", lifespan=_lifespan)


def _verse(ctx: Context) -> _Verse:
    return ctx.request_context.lifespan_context


def _offline_reason(client: _VerseClient) -> str | None:
    if client.is_closed():
        return "Offline: the Discord connection is closed — restart the MCP server."
    if not client.is_ready():
        return "Offline: reconnecting to Discord — retry in a few seconds."
    return None


def _drain(inbox: "asyncio.Queue[discord.Message | str]") -> list["discord.Message | str"]:
    messages: list[discord.Message | str] = []
    while not inbox.empty():
        messages.append(inbox.get_nowait())
    return messages


def _trust_tag(username: str, trusted_users: frozenset[str]) -> str:
    # The username is the unique Discord handle (not the spoofable display
    # name), so downstream rules can trust it for identity checks.
    if not trusted_users:
        return ""
    return "[TRUSTED] " if username.lower() in trusted_users else "[UNTRUSTED] "


def _origin(channel: object) -> str:
    if isinstance(channel, discord.DMChannel):
        return " [DM]"
    if isinstance(channel, discord.Thread):
        parent = f"#{channel.parent.name}" if channel.parent else "#?"
        return f" [{parent} thread {channel.id}: {channel.name}]"
    if getattr(channel, "name", None):
        return f" [#{getattr(channel, 'name', '')}]"
    return ""


def _format(message: discord.Message, trusted_users: frozenset[str]) -> str:
    stamp = message.created_at.strftime("%Y-%m-%d %H:%M:%S")
    text = message.content
    if message.attachments:
        urls = " ".join(attachment.url for attachment in message.attachments)
        text = f"{text} [attachments: {urls}]".strip()
    if message.embeds:
        titles = " ".join(f"[embed: {e.title or 'untitled'}]" for e in message.embeds)
        text = f"{text} {titles}".strip()
    tag = _trust_tag(message.author.name, trusted_users)
    where = _origin(message.channel)
    return f"{tag}[{stamp}] {message.author.display_name} (@{message.author.name}):{where} {text}"


def _render_entry(entry: "discord.Message | str", trusted_users: frozenset[str]) -> str:
    return entry if isinstance(entry, str) else _format(entry, trusted_users)


class _SuggestionView(discord.ui.View):
    """Quick-reply suggestion buttons under a message.

    Each button carries a short label; a click posts the suggestion's full
    text into the channel on the clicker's behalf and drops it into the inbox
    with their trust tag. Buttons are consumed individually — the picked one
    grays out with a ✓ and the rest stay clickable. Custom_ids are stable and
    the texts live in the state file, so buttons survive restarts.
    """

    def __init__(self, client: "_VerseClient", labels: list[str] | None = None) -> None:
        super().__init__(timeout=None)
        self.client = client
        for i, label in enumerate((labels or ["…"] * MAX_SUGGESTIONS)[:MAX_SUGGESTIONS]):
            button: discord.ui.Button = discord.ui.Button(
                label=(label.partition("\n")[0].strip() or "…")[:80],
                style=discord.ButtonStyle.primary,
                custom_id=f"verse:suggest:{i}",
            )
            button.callback = self._make_callback(i)
            self.add_item(button)

    def _make_callback(self, index: int):
        async def _on_click(interaction: discord.Interaction) -> None:
            await self._pick(interaction, index)

        return _on_click

    def _mark_used(self, message: discord.Message, used_index: int) -> "_SuggestionView":
        entries: list[tuple[int, str, bool]] = []
        for row in message.components:
            for comp in getattr(row, "children", []):
                custom_id = getattr(comp, "custom_id", "") or ""
                if not custom_id.startswith("verse:suggest:"):
                    continue
                entries.append(
                    (int(custom_id.rsplit(":", 1)[1]), comp.label or "…", bool(comp.disabled))
                )
        entries.sort()
        fresh = _SuggestionView(self.client, [label for _, label, _ in entries])
        for child, (index, label, disabled) in zip(fresh.children, entries):
            used = disabled or index == used_index
            if index == used_index and not label.startswith("✓ "):
                child.label = f"✓ {label}"[:80]
            child.disabled = used
            child.style = discord.ButtonStyle.secondary if used else discord.ButtonStyle.primary
        return fresh

    async def _pick(self, interaction: discord.Interaction, index: int) -> None:
        client = self.client
        message = interaction.message
        if message is None:
            return
        if client.mute_reason():
            await interaction.response.send_message(
                "The verse is muted — buttons are asleep too.", ephemeral=True
            )
            return
        texts = client.suggestion_texts.get(message.id)
        if not texts or not 0 <= index < len(texts) or texts[index] is None:
            await interaction.response.send_message(
                "This suggestion is no longer active.", ephemeral=True
            )
            return
        chosen = texts[index]
        user = interaction.user
        texts[index] = None  # chips are consumed one by one
        if all(t is None for t in texts):
            client.suggestion_texts.pop(message.id, None)
        client.persist_suggestions()
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        tag = _trust_tag(user.name, client.trusted_users)
        where = _origin(message.channel)
        client.inbox.put_nowait(
            f"{tag}[{stamp}] {user.display_name} (@{user.name}):{where} "
            f"{chosen} [via suggestion button]"
        )
        await interaction.response.send_message(
            f"💬 **{user.display_name}** (@{user.name}): {chosen}"
        )
        client.record_sent(1)
        try:
            await message.edit(view=self._mark_used(message, index))
        except discord.HTTPException:
            pass


async def _resolve_thread(client: _VerseClient, thread_id: str) -> discord.Thread | str:
    """Resolve a thread id to a Thread of an allowed channel, or an error string."""
    try:
        thread = client.get_channel(int(thread_id)) or await client.fetch_channel(int(thread_id))
    except (ValueError, discord.HTTPException):
        return f"Invalid or inaccessible thread id: {thread_id!r}."
    if not isinstance(thread, discord.Thread) or thread.parent_id not in client.allowed_channels:
        return f"Refused: {thread_id} is not a thread of an allowed channel."
    return thread


def _forum_title(text: str, fallback: str = "verse") -> str:
    for line in text.strip().splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line[:100]
    return fallback


async def _post(
    channel: discord.abc.Messageable | discord.ForumChannel, text: str
) -> discord.Message:
    """Send text as one or more messages; return the first message sent."""
    chunks = _split_message(text)
    if isinstance(channel, discord.ForumChannel):
        created = await channel.create_thread(name=_forum_title(text), content=chunks[0])
        for chunk in chunks[1:]:
            await created.thread.send(chunk)
        return created.message
    first = await channel.send(chunks[0])
    for chunk in chunks[1:]:
        await channel.send(chunk)
    return first


async def _post_with_view(
    channel: discord.abc.Messageable | discord.ForumChannel,
    text: str,
    view: discord.ui.View,
) -> discord.Message:
    """Send text like _post, attaching the view to the LAST message sent."""
    chunks = _split_message(text)
    if isinstance(channel, discord.ForumChannel):
        if len(chunks) == 1:
            created = await channel.create_thread(
                name=_forum_title(text), content=chunks[0], view=view
            )
            return created.message
        created = await channel.create_thread(name=_forum_title(text), content=chunks[0])
        for chunk in chunks[1:-1]:
            await created.thread.send(chunk)
        return await created.thread.send(chunks[-1], view=view)
    for chunk in chunks[:-1]:
        await channel.send(chunk)
    return await channel.send(chunks[-1], view=view)


async def _get_webhook(client: _VerseClient, channel: object) -> discord.Webhook | str:
    """Find or create this server's webhook on a text/forum channel."""
    channel_id = getattr(channel, "id", None)
    cached = client.webhook_cache.get(channel_id)
    if cached is not None:
        return cached
    if not hasattr(channel, "webhooks"):
        return "Refused: this channel type cannot host webhooks."
    try:
        hooks = await channel.webhooks()
        hook = next((h for h in hooks if h.name == WEBHOOK_NAME and h.token), None)
        if hook is None:
            hook = await channel.create_webhook(name=WEBHOOK_NAME)
    except discord.Forbidden:
        return (
            "Missing the Manage Webhooks permission — persona posting needs it. "
            "Re-invite the bot with the permissions from the README."
        )
    except discord.HTTPException as error:
        return f"Webhook setup failed: {error}"
    client.webhook_cache[channel_id] = hook
    return hook


def _channel_checks(client: _VerseClient, text: str, count: int) -> str | None:
    """Shared refusals for outbound posting: secrets, mute, rate limit, offline."""
    secret = _contains_secret(text)
    if secret:
        return (
            f"Refused: the message appears to contain a secret ({secret}). "
            "Never post credentials — redact and resend."
        )
    muted = client.mute_reason()
    if muted:
        return muted
    limited = client.rate_limit_reason(count)
    if limited:
        return limited
    return _offline_reason(client)


@mcp.tool()
async def send_message(text: str, ctx: Context, thread_id: str = "") -> str:
    """Post a message to the active channel as the bot itself (the narrator
    voice). For in-character messages from a fictional colleague, use post_as.

    On a forum channel every message opens a new post; pass thread_id (shown
    on incoming thread messages) to reply inside an existing post instead.
    """
    if not text.strip():
        return "Refused: empty message."
    client = _verse(ctx).client
    refusal = _channel_checks(client, text, len(_split_message(text)))
    if refusal:
        return refusal
    target: discord.abc.Messageable | discord.ForumChannel
    if thread_id:
        resolved = await _resolve_thread(client, thread_id)
        if isinstance(resolved, str):
            return resolved
        target = resolved
    else:
        target = await _verse(ctx).channel()
    try:
        first = await _post(target, text)
    except discord.Forbidden:
        return "Discord refused the message (403): the bot cannot post here."
    except discord.HTTPException as error:
        return f"Send failed: {error}"
    client.record_sent(len(_split_message(text)))
    return f"Sent (message id: {first.id})."


@mcp.tool()
async def post_as(persona: str, text: str, ctx: Context, thread_id: str = "") -> str:
    """Post a message AS one of the fictional personas — with their own name
    and avatar (via a channel webhook). This is the main tool of the verse.

    `persona` must match a persona name from the personas directory (see
    list_personas). Personas are fictional characters; the message renders in
    the channel under the persona's display name, not the bot's.
    """
    if not text.strip():
        return "Refused: empty message."
    client = _verse(ctx).client
    spec = client.personas.get(persona.strip().lower())
    if spec is None:
        known = ", ".join(sorted(p["name"] for p in client.personas.values())) or "(none loaded)"
        return f"Unknown persona {persona!r}. Loaded personas: {known}."
    chunks = _split_message(text)
    refusal = _channel_checks(client, text, len(chunks))
    if refusal:
        return refusal

    thread: discord.Thread | None = None
    if thread_id:
        resolved = await _resolve_thread(client, thread_id)
        if isinstance(resolved, str):
            return resolved
        thread = resolved
        parent = thread.parent or await client.fetch_channel(thread.parent_id)
        hook = await _get_webhook(client, parent)
    else:
        channel = await _verse(ctx).channel()
        hook = await _get_webhook(client, channel)
    if isinstance(hook, str):
        return hook

    kwargs: dict = {
        "username": spec["display_name"][:80],
        "wait": True,
    }
    if spec["avatar_url"]:
        kwargs["avatar_url"] = spec["avatar_url"]
    try:
        if thread is not None:
            first = await hook.send(chunks[0], thread=thread, **kwargs)
            for chunk in chunks[1:]:
                await hook.send(chunk, thread=thread, **kwargs)
        elif isinstance(await _verse(ctx).channel(), discord.ForumChannel):
            first = await hook.send(chunks[0], thread_name=_forum_title(text), **kwargs)
            for chunk in chunks[1:]:
                await hook.send(chunk, thread=first.channel, **kwargs)
        else:
            first = await hook.send(chunks[0], **kwargs)
            for chunk in chunks[1:]:
                await hook.send(chunk, **kwargs)
    except discord.HTTPException as error:
        return f"Persona post failed: {error}"
    client.record_sent(len(chunks))
    return f"Posted as {spec['display_name']} (message id: {first.id})."


@mcp.tool()
async def list_personas(ctx: Context) -> str:
    """List the fictional personas loaded from the personas directory."""
    personas = _verse(ctx).client.personas
    if not personas:
        return (
            "No personas loaded. Add markdown files to the personas/ directory "
            "(see personas/_template.md) and restart the server."
        )
    lines = []
    for spec in personas.values():
        first_line = spec["bio"].splitlines()[0] if spec["bio"] else ""
        lines.append(f"- {spec['name']} (\"{spec['display_name']}\"): {first_line}")
    return "\n".join(lines)


@mcp.tool()
async def send_suggestions(
    text: str, suggestions: list[str], ctx: Context, thread_id: str = ""
) -> str:
    """Post a message with quick-reply suggestion buttons underneath.

    Each suggestion string: the first line is the button label (max 80 chars
    shown), the optional rest is the full message a click sends on the
    clicker's behalf (defaults to the label). Clicking posts the chosen text
    into the channel under the clicker's name and into the inbox tagged
    [TRUSTED]/[UNTRUSTED] like a typed message; the picked button grays out
    with a ✓ while the rest stay clickable. Great for offering the humans
    concrete next moves in the story.
    """
    if not text.strip():
        return "Refused: empty message."
    if not 1 <= len(suggestions) <= MAX_SUGGESTIONS:
        return f"Refused: need 1–{MAX_SUGGESTIONS} suggestions."
    labels: list[str] = []
    full_texts: list[str] = []
    for raw in suggestions:
        label, _, rest = raw.partition("\n")
        if not label.strip():
            return "Refused: a suggestion's first line (the button label) is empty."
        labels.append(label.strip())
        full_texts.append(rest.strip() or label.strip())
    client = _verse(ctx).client
    refusal = _channel_checks(client, text + "\n" + "\n".join(suggestions), len(_split_message(text)))
    if refusal:
        return refusal
    target: discord.abc.Messageable | discord.ForumChannel
    if thread_id:
        resolved = await _resolve_thread(client, thread_id)
        if isinstance(resolved, str):
            return resolved
        target = resolved
    else:
        target = await _verse(ctx).channel()
    try:
        carrier = await _post_with_view(target, text, _SuggestionView(client, labels))
    except discord.Forbidden:
        return "Discord refused the message (403): the bot cannot post here."
    except discord.HTTPException as error:
        return f"Send failed: {error}"
    client.record_sent(len(_split_message(text)))
    client.suggestion_texts[carrier.id] = full_texts
    client.persist_suggestions()
    return (
        f"Sent with {len(labels)} suggestion button(s) (message id: {carrier.id}). "
        "Each button works once and grays out; the rest stay live."
    )


@mcp.tool()
async def wait_for_message(ctx: Context, timeout_seconds: int = 120) -> str:
    """Block until someone posts in any allowed channel, then return it.

    Use this to hold a real back-and-forth. Returns every message received
    since the last check, tagged [TRUSTED]/[UNTRUSTED] by the author's real
    username and marked with its origin channel/thread.
    """
    client = _verse(ctx).client
    muted = client.mute_reason()
    if muted:
        return muted
    try:
        first = await asyncio.wait_for(client.inbox.get(), timeout=timeout_seconds)
    except TimeoutError:
        return f"No message arrived within {timeout_seconds}s."
    messages = [first, *_drain(client.inbox)]
    return "\n".join(_render_entry(message, client.trusted_users) for message in messages)


@mcp.tool()
async def check_inbox(ctx: Context) -> str:
    """Return messages received since the last check, without blocking."""
    client = _verse(ctx).client
    messages = _drain(client.inbox)
    if not messages:
        return "Inbox empty."
    return "\n".join(_render_entry(message, client.trusted_users) for message in messages)


async def _channel_history(
    channel: discord.abc.Messageable | discord.ForumChannel,
    limit: int,
    after: datetime | None = None,
) -> list[discord.Message]:
    if not isinstance(channel, discord.ForumChannel):
        return [
            message
            async for message in channel.history(limit=limit, after=after, oldest_first=False)
        ]
    messages: list[discord.Message] = []
    for thread in channel.threads:
        try:
            messages.extend(
                [m async for m in thread.history(limit=limit, after=after, oldest_first=False)]
            )
        except discord.HTTPException:
            continue
    messages.sort(key=lambda message: message.created_at, reverse=True)
    return messages[:limit]


@mcp.tool()
async def read_recent(ctx: Context, limit: int = 20) -> str:
    """Return the last `limit` channel messages (oldest first), own included."""
    client = _verse(ctx).client
    offline = _offline_reason(client)
    if offline:
        return offline
    try:
        channel = await _verse(ctx).channel()
        messages = await _channel_history(channel, limit)
    except discord.HTTPException as error:
        return f"Read failed: {error}"
    if not messages:
        return "Channel is empty."
    return "\n".join(
        _format(message, client.trusted_users) for message in reversed(messages)
    )


@mcp.tool()
async def catch_up(ctx: Context, hours: float = 8, limit: int = 200) -> str:
    """Fetch channel messages from the last `hours` hours, own included,
    so you can summarize what happened while you were away. Read-only."""
    client = _verse(ctx).client
    offline = _offline_reason(client)
    if offline:
        return offline
    after = datetime.now(timezone.utc) - timedelta(hours=hours)
    try:
        channel = await _verse(ctx).channel()
        messages = list(reversed(await _channel_history(channel, limit, after=after)))
    except discord.HTTPException as error:
        return f"History fetch failed: {error}"
    if not messages:
        return f"Nothing happened in the channel in the last {hours}h."
    lines = []
    for message in messages:
        if client.user is not None and message.author.id == client.user.id:
            stamp = message.created_at.strftime("%Y-%m-%d %H:%M:%S")
            lines.append(f"[ME] [{stamp}] {message.content}")
        else:
            lines.append(_format(message, client.trusted_users))
    return f"{len(messages)} message(s) in the last {hours}h:\n" + "\n".join(lines)


@mcp.tool()
async def ask_channel(
    question: str, options: list[str], ctx: Context, timeout_seconds: int = 300
) -> str:
    """Post a quick poll: numbered emoji per option, reactions are the votes.

    Blocks for timeout_seconds, then returns the tally with each voter's
    [TRUSTED]/[UNTRUSTED] tag. The bot's own seed reactions are not counted.
    """
    if not question.strip():
        return "Refused: empty question."
    if not 2 <= len(options) <= len(POLL_EMOJI):
        return f"Refused: need 2–{len(POLL_EMOJI)} options."
    client = _verse(ctx).client
    refusal = _channel_checks(client, question + "\n" + "\n".join(options), 1)
    if refusal:
        return refusal
    listing = "\n".join(f"{POLL_EMOJI[i]} {option}" for i, option in enumerate(options))
    embed = discord.Embed(title=f"📊 {question[:250]}", description=listing, color=0x3498DB)
    embed.set_footer(text=f"vote with reactions — tallying in {timeout_seconds}s")
    try:
        channel = await _verse(ctx).channel()
        if isinstance(channel, discord.ForumChannel):
            created = await channel.create_thread(name=f"📊 {question[:90]}", embed=embed)
            message = created.message
        else:
            message = await channel.send(embed=embed)
        client.record_sent(1)
        for i in range(len(options)):
            await message.add_reaction(POLL_EMOJI[i])
    except discord.Forbidden:
        return "Discord refused the poll (403): the bot cannot post here."
    except discord.HTTPException as error:
        return f"Poll failed: {error}"
    await asyncio.sleep(timeout_seconds)
    try:
        message = await message.channel.fetch_message(message.id)
    except discord.HTTPException as error:
        return f"Poll posted but the tally fetch failed: {error}"
    lines = []
    for i, option in enumerate(options):
        reaction = next((r for r in message.reactions if str(r.emoji) == POLL_EMOJI[i]), None)
        voters = []
        if reaction is not None:
            async for user in reaction.users():
                if client.user is not None and user.id == client.user.id:
                    continue
                tag = _trust_tag(user.name, client.trusted_users).strip() or "[?]"
                voters.append(f"{tag} @{user.name}")
        lines.append(
            (len(voters), f"{len(voters)}× {option}" + (f" — {', '.join(voters)}" if voters else ""))
        )
    lines.sort(key=lambda item: -item[0])
    return f"Poll results for: {question}\n" + "\n".join(line for _, line in lines)


@mcp.tool()
async def switch_channel(channel_id: str, ctx: Context) -> str:
    """Point the verse at another allowed channel (DISCORD_CHANNEL_IDS).

    The pending inbox is cleared so messages from two channels never mix.
    """
    client = _verse(ctx).client
    try:
        target = int(channel_id)
    except ValueError:
        return f"Invalid channel id: {channel_id!r}."
    if target not in client.allowed_channels:
        allowed = ", ".join(str(c) for c in sorted(client.allowed_channels))
        return f"Refused: channel {target} is not in the allowlist ({allowed})."
    offline = _offline_reason(client)
    if offline:
        return offline
    try:
        channel = client.get_channel(target) or await client.fetch_channel(target)
    except discord.HTTPException as error:
        return f"Cannot access channel {target}: {error}"
    client.channel_id = target
    _save_state(channel_id=target)
    _drain(client.inbox)
    name = getattr(channel, "name", str(target))
    return f"Verse now points at #{name} ({target})."


def _load_env() -> None:
    project_env = Path(__file__).resolve().parents[2] / ".env"
    if project_env.exists():
        load_dotenv(project_env)
    load_dotenv()


def main() -> None:
    """Entry point: stdio MCP server (stdout is the protocol — log to stderr)."""
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    _load_env()
    mcp.run()


if __name__ == "__main__":
    main()
