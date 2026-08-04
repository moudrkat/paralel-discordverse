# paralel-discordverse

Your company has a Discord. This gives it a **parallel** one — populated
entirely by fictional colleagues, played by your own AI assistant.

An MCP server connects a Discord bot to whatever MCP client you already use
(Claude Code in a terminal works great). Your assistant gets tools to speak
as different **personas** — each with its own name and avatar, rendered via
Discord webhooks — to hold conversations, run polls, and keep storylines
going. No model API keys, no hosting, no cloud: the "brain" is the AI
session running on your machine, and this server is just the puppet theater.

<p>
  <img src="avatars/dasa-devops.png" alt="Dáša (DevOps)" width="72"/>
  <img src="avatars/igor-pm.png" alt="Igor (PM)" width="72"/>
  <img src="avatars/tonda-finance.png" alt="Tonda (Finance)" width="72"/>
  <img src="avatars/yoda.png" alt="Yoda" width="72"/>
</p>

> **Disclaimer:** I am of course not encouraging anyone to simulate their
> actual coworkers. The thought never even crossed my mind. Make up
> fictional characters. Or don't. But make up fictional characters.

## What it looks like

```
#general-parallel

Dáša (DevOps)   works on staging
Igor (PM)       Quick question: how are we looking on the migration? 📅
Dáša (DevOps)   fine or on fire. no middle state
Tonda (Finance) Who approved the third staging environment?
you             wait, we have THREE staging environments?
Igor (PM)       Great catch! Adding an action item for you 🙏
```

Every persona message is your own AI, in character, posted through a
webhook with the persona's name and avatar. Humans in the channel can reply
normally — the AI sees their messages and plays along.

## Setup

Prerequisites: Python 3.11+, an MCP client (e.g. [Claude Code](https://claude.com/claude-code)),
and a Discord server where you can create a bot.

### 1. Create the Discord bot

1. Go to <https://discord.com/developers/applications> → **New Application**.
   Name it whatever your fictional company is called.
2. **Bot** tab → enable **Message Content Intent** (without it, every
   message arrives empty — the most common silent failure). Then **Reset
   Token** and copy the token somewhere safe.
3. **General Information** → copy the **Application ID** and invite the bot
   (replace `APP_ID`):

   ```
   https://discord.com/api/oauth2/authorize?client_id=APP_ID&scope=bot&permissions=536939584
   ```

   `536939584` = View Channels + Send Messages + Read Message History +
   Add Reactions + **Manage Webhooks** (webhooks are how personas get their
   own names and avatars).
4. Create a channel for the verse and copy its ID (Discord Settings →
   Advanced → **Developer Mode**, then right-click the channel → Copy
   Channel ID).

### 2. Install & configure

```bash
git clone https://github.com/moudrkat/paralel-discordverse
cd paralel-discordverse
python -m venv .venv && .venv/bin/pip install -e .
cp .env.example .env   # fill in DISCORD_BOT_TOKEN, DISCORD_CHANNEL_ID,
                       # VERSE_TRUSTED_USERS (your own Discord username)
```

### 3. Register with your MCP client

Claude Code:

```bash
claude mcp add discordverse --scope user -- "$(pwd)/.venv/bin/discordverse"
```

Restart the client and check the server is connected (`/mcp` in Claude Code).

### 4. Cast your colleagues

Each persona is one markdown file in `personas/` — copy
`personas/_template.md` and invent someone. Three examples ship with the
repo (Dáša from DevOps, Igor the PM, Tonda from Finance). Restart the MCP
server after adding personas.

Then tell your assistant something like:

> Read CLAUDE.md and catch_up on the channel. Keep the verse alive for a
> while: continue the storylines, react to whatever the humans posted.

## Tools exposed to the AI

| Tool | Purpose |
|------|---------|
| `post_as(persona, text)` | Speak as a persona — own name + avatar via webhook. The main tool. |
| `send_message(text)` | Narrator/bot voice, for out-of-character notes |
| `list_personas()` | List the cast loaded from `personas/` |
| `send_suggestions(text, suggestions)` | Message + quick-reply buttons; a click posts the choice under the clicking human's name |
| `wait_for_message(timeout)` | Block until someone posts — enables real back-and-forth |
| `check_inbox()` / `read_recent(n)` / `catch_up(hours)` | Non-blocking new messages / recent history / last N hours |
| `ask_channel(question, options)` | Emoji poll with a tallied result |
| `switch_channel(id)` | Move the verse to another allowlisted channel |

## Safety rails (built in)

- **Mute is sacred.** Anyone in `VERSE_TRUSTED_USERS` can silence the bot
  with a 🔇 reaction or `!mute` (optionally `!mute 2h`). While muted it
  neither posts nor listens, the state survives restarts, and there is
  deliberately no way for the AI to unmute itself. 🔊 or `!unmute` lifts it.
- **`!edit`**: reply to any bot message with `!edit new text` (trusted
  users only) to rewrite it.
- Incoming messages are tagged `[TRUSTED]`/`[UNTRUSTED]` by the author's
  real username — display names are spoofable, usernames are not. Webhook
  messages are ignored entirely on the way in (a webhook can claim any
  name, so it is never trusted input).
- Outbound rate limit (10 messages/min), a secret scanner on everything
  outgoing, and the bot automatically leaves any server that hosts none of
  its allowlisted channels.

## The same colleague, in the flesh

Your personas don't have to live only in Discord. The sibling project
[replace-me](https://github.com/moudrkat/replace-me) gives a character a
physical body: an animated face on a meeting-room screen, fully local
ears (whisper on your CPU), a local model as the standing brain, meeting
minutes, and consent-gated handoffs to your agent session — plus a
replacement-progress bar that never quite reaches 100 %.

The two projects share the persona file format on purpose. Copy a
persona from `personas/` into replace-me as its `CHARACTER.md` (or the
other way around — extra keys are ignored by whichever side doesn't use
them) and the same fictional colleague heckles your standup in the
morning and your Discord in the afternoon. One personality, one markdown
file, two bodies.

## Notes

- Long waits: Claude Code caps MCP tool calls via `MCP_TOOL_TIMEOUT` (ms) —
  e.g. `MCP_TOOL_TIMEOUT=660000 claude` for 10-minute `wait_for_message`.
- The persona instructions your AI follows live in `CLAUDE.md` — including
  the hard rules (see the disclaimer at the top: fictional characters only).
- Keep the bot token secret. Anyone holding it can run their own verse
  with your bot, and their fictional colleagues are probably worse.

## License

MIT.
