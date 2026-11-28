# Discord → Antigravity Bridge

Control your running local Antigravity IDE agent (including terminal commands, workspace edits, and live Chrome browser automation) from Discord on your phone. Every request creates a real Antigravity conversation tagged `discord` so you can inspect full transcripts, tool calls, and optional browser recordings in your Antigravity sidebar later.

## Features

- **Single-user authorization:** Locked to your `ALLOWED_USER_ID`; all other Discord users are ignored.
- **Inherits your Antigravity setup:** Automatically uses all skills, rules, and plugins you already have configured in Antigravity.
- **No extra credits or API keys:** Connects directly to your running local Antigravity session instead of a separate paid API.
- **Streaming replies & status reactions:** Streams Antigravity planner updates back to Discord in 1900-char chunks with `⏳`, `✅`, and `❌` reactions.
- **Swipe-reply context & rolling follow-ups:** Swipe-reply to any bot message to target that specific exchange and its URLs directly (no `@mention` needed), or rely on the configurable rolling context window.
- **Two-way file & image attachments:** Send files/images from Discord to your PC (`discord_uploads/`) and receive generated files/screenshots back on Discord (`[ATTACH: ...]` or local Markdown image links).
- **Natural-language scheduler:** Schedule one-shot or recurring tasks in local time (`/schedule` or `!schedule`), persisted atomically in `schedules.json`.
- **Per-message & persistent model switching:** Switch defaults with `!model` or override per prompt (`pro: ...`, `flash: ...`, `lite: ...`, `model=<id>: ...`).
- **Self-improving `/learn` mode:** Toggle between **Normal** mode (zero extra overhead) and **Learn** mode, which audits `/browser` subagent `transcript.jsonl` runs for token/turn waste and maintains compact general rules + per-site `references/<site>.md` playbooks—while skipping simple non-browser tasks so `/learn` stays cheap.
- **Auto-archive & cleanup:** Automatically archives finished `discord`-tagged sessions and prunes old `recording.mp4` and upload files.

## Prerequisites

- **Python 3.11+**
- **Antigravity IDE** running locally
- A **Discord bot token** (with **Message Content Intent** enabled)
- *(Optional, for `/browser` tasks)* **Google Chrome 144+** with remote debugging enabled at `chrome://inspect/#remote-debugging`

## 1. Discord Developer Portal Setup

1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) and click **New Application**.
2. Open **Bot** → click **Reset Token** and copy your bot token.
3. Under **Bot → Privileged Gateway Intents**, enable **Message Content Intent** and save.
4. Open **OAuth2 → URL Generator**:
   - **Scopes:** `bot`
   - **Bot Permissions:** `View Channels`, `Send Messages`, `Read Message History`, `Add Reactions`, `Attach Files`
   - Open the generated URL to invite the bot to a private server (or DM it directly once it shares a server with you).
5. In Discord **Settings → Advanced**, enable **Developer Mode**, right-click your own username, and click **Copy User ID**.

## 2. Local Setup & Configuration

```bash
git clone <your-repo-url>
cd discord-agy-bridge
pip install -r requirements.txt
```

Create a `.env` file in the repository root:

```dotenv
DISCORD_BOT_TOKEN=your_bot_token_here
ALLOWED_USER_ID=your_numeric_discord_user_id

# Optional
# ALLOWED_CHANNEL_ID=
# DEFAULT_MODEL=flash
# LEARN_MODE=false
# CONTEXT_TURNS=3
# FOLLOWUP_WINDOW_SECONDS=180
# MAX_WAIT_SECONDS=300
# INCLUDE_RECORDING_LINKS=false
# AUTO_ARCHIVE=true
# RECORDING_RETENTION_DAYS=7
```

### Environment Variables

| Variable | Default | Description |
|---|---|---|
| `DISCORD_BOT_TOKEN` | *(required)* | Bot token from the Discord Developer Portal. |
| `ALLOWED_USER_ID` | *(required)* | Your numeric Discord User ID; all other users are ignored. |
| `ALLOWED_CHANNEL_ID` | *(unset)* | Optional server channel ID where the bot listens without needing `@mention` (DMs always work). |
| `DEFAULT_MODEL` | `flash` | Default model tier (`flash_lite`, `flash`, `pro`) or exact Antigravity model ID. |
| `LEARN_MODE` | `false` | Start in Learn mode (`true`) or Normal mode (`false`); toggle anytime in Discord with `/learn`. |
| `CONTEXT_TURNS` | `3` | Number of recent Discord exchanges kept for rolling follow-up context (`0` disables). |
| `FOLLOWUP_WINDOW_SECONDS` | `180` | Max age in seconds for rolling context on non-reply messages (`0` = swipe-reply only, `-1` = unlimited). |
| `MAX_WAIT_SECONDS` | `300` | Timeout in seconds per Antigravity task (minimum `30`). |
| `INCLUDE_RECORDING_LINKS` | `false` | When `true`, includes browser `recording.mp4` updates/uploads in Discord replies. |
| `AUTO_ARCHIVE` | `true` | Automatically archives finished `discord`-tagged conversations in Antigravity. |
| `RECORDING_RETENTION_DAYS` | `7` | Deletes `recording.mp4` files older than N days (`0` = delete right after each task, `-1` = keep all). |

## 3. Run From Inside Antigravity

`bot.py` connects to the running Antigravity IDE's local `ConversationService` HTTP API via `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN`, so launch it from inside Antigravity:

1. Open the `discord-agy-bridge` folder in Antigravity.
2. Ask Antigravity:
   > `Start python -u bot.py as a background daemon`
3. Verify in Discord by sending `!status` in a DM to your bot.

> **Tip:** Whenever you restart Antigravity, restart `bot.py` from inside Antigravity so it inherits the updated `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN`.

## 4. Usage, Attachments & Commands

Send any prompt in a DM, `@mention` the bot in a server, post in `ALLOWED_CHANNEL_ID`, or **swipe-reply** to any bot message to continue that specific exchange and reuse its URLs/files—for example:
- `check my calendar for anything due today`
- `summarize the latest changes in this repo`
- `open localhost:3000 in the browser and send me a screenshot`

### Model Overrides
- Persistent switch: `!model <flash_lite|flash|pro|model_id>`
- One-off prompt prefix: `pro: <prompt>`, `flash: <prompt>`, `lite: <prompt>`, `flash_lite: <prompt>`, or `model=<id>: <prompt>`

### Two-Way Attachments
- **Discord → PC:** Attach images, PDFs, or files (up to 25 MB each) to any prompt or `/schedule` command. They are saved to `discord_uploads/` and auto-cleaned after 7 days.
- **PC → Discord:** Ask Antigravity to generate or send a file/screenshot; `[ATTACH: /path/to/file]` directives and local Markdown image links (up to 10 MB per file, 10 files per message) are uploaded directly to Discord. *(Make sure the bot has **Attach Files** permission in server channels.)*

### Commands

| Command | Description |
|---|---|
| `!status` | Check Antigravity connection, active model, queue state, and settings. |
| `!model <tier_or_id>` | Switch the default model (`flash_lite`, `flash`, `pro`, or exact model ID). |
| `/learn` | Toggle **Learn** mode (audits browser subagent tasks to update skills for token/speed gains; skips simple non-browser tasks) vs **Normal** mode; `!learn` and `/learn <on\|off\|status>` also work. |
| `/schedule <task + time>` | Schedule a one-shot or recurring task (also `!schedule`), e.g. `/schedule in 30m check inbox`, `/schedule play this video at 8am`, `/schedule every weekday at 9am check calendar`. |
| `/schedule list` \| `/schedules` | List active scheduled tasks. |
| `/schedule cancel <id\|all>` | Cancel one scheduled task by ID or `all`. |
| `!recent` | Show the 5 most recent `discord`-tagged Antigravity sessions. |
| `!cleanup [all]` | Archive idle Discord sessions and delete old recordings/uploads (`all` deletes all recordings and uploads). |
| `!clear` | Clear rolling follow-up context. |
| `!help` | Show command summary in Discord. |

## 5. Away-From-PC & Browser Automation Tips

- Enable **Keep computer awake** in Antigravity **Settings** and keep Chrome open with `chrome://inspect/#remote-debugging` enabled if you run `/browser` tasks remotely.
- **Browser JavaScript Execution Policy:** In Antigravity **Settings → Browser**, avoid **`Request Review`** for unattended phone tasks—if the browser subagent calls `evaluate_script`, a desktop approval prompt will block the task until `MAX_WAIT_SECONDS` times out. Use **`Disabled`** (safest for a personal logged-in Chrome profile; relies on accessibility snapshots, clicks, and typing) or **`Always Proceed`** (if you specifically need custom JS execution).

## 6. Security & Privacy

- Only messages from `ALLOWED_USER_ID` are processed; all other users are ignored.
- Outbound attachment parsing explicitly blocks `.env` and `.env.*` files from being uploaded to Discord.
- `.gitignore` excludes `.env`, `schedules.json`, `schedules.json.tmp`, `discord_uploads/`, and `.agents`—double-check `git status` before pushing so local credentials or state are never committed.

## 7. Project Structure & Tests

| File | Purpose |
|---|---|
| `bot.py` | Discord client, command routing, context tracking, and attachment handling. |
| `agy_client.py` | Async client for Antigravity's local `ConversationService` API and transcript polling. |
| `scheduler.py` | Natural-language schedule parser and atomic `schedules.json` store. |
| `test_bridge.py` | Self-contained `assert`-based checks for `scheduler.py` and `bot.py`. |

Run the verification suite locally with:

```bash
python test_bridge.py
```
