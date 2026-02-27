# Claude Slack Bridge

Claude Slack Bridge — a Slack bot that connects Slack channels to Claude Code agents running on your local machine.

---

## Table of Contents

1. [Create a Slack Workspace](#1-create-a-slack-workspace)
2. [Create the Slack App](#2-create-the-slack-app)
3. [Enable Socket Mode — get your App Token](#3-enable-socket-mode--get-your-app-token)
4. [Set Bot Permissions (OAuth Scopes)](#4-set-bot-permissions-oauth-scopes)
5. [Subscribe to Events](#5-subscribe-to-events)
6. [Install the App to Your Workspace](#6-install-the-app-to-your-workspace)
7. [Create Your Channels](#7-create-your-channels)
8. [Invite the Bot to Your Channels](#8-invite-the-bot-to-your-channels)
9. [Find Your Channel IDs](#9-find-your-channel-ids)
10. [Fill In `.env`](#10-fill-in-env)
11. [Run Claude Slack Bridge](#11-run-claude-slack-bridge)
12. [Basic Usage](#12-basic-usage)
13. [Systemd Service (optional)](#13-systemd-service-optional)
14. [Ops Command Reference](#14-ops-command-reference)
15. [In-Channel Command Reference](#15-in-channel-command-reference)
16. [Permission Profiles](#16-permission-profiles)
17. [Progress Tracking](#17-progress-tracking)
18. [File Attachments](#18-file-attachments)
19. [Configuration Reference](#19-configuration-reference)
20. [Troubleshooting](#troubleshooting)

---

## 1. Create a Slack Workspace

If you already have a Slack workspace where you can install bots, skip to step 2.

Otherwise, create a free personal workspace:

1. Go to **https://slack.com/get-started**
2. Click **Create a new workspace**
3. Follow the prompts — use any name, e.g. `my-agents`
4. You do not need to invite anyone. A single-person workspace works perfectly.

---

## 2. Create the Slack App

1. Go to **https://api.slack.com/apps** — sign in if prompted.

2. Click the green **Create New App** button (top right corner).

3. A dialog pops up. Choose **From scratch** (not "From an app manifest").

   > There is also a "From an app manifest" option which lets you paste a config file. If you prefer that approach, use the manifest at the end of this section instead of steps 3-8.

4. Fill in:
   - **App Name:** `Claude Slack Bridge` (or anything you like — this is the bot's display name in Slack)
   - **Pick a workspace:** choose your workspace from the dropdown

5. Click **Create App**. You'll land on the app's **Basic Information** page.

> Keep this browser tab open — you will return to it several times.

### Alternative: paste an App Manifest

Instead of clicking through steps 3–8, you can paste this JSON manifest which configures everything at once:

1. On the **Create New App** dialog, choose **From an app manifest**
2. Select your workspace
3. On the next screen, switch the tab to **JSON** and paste this:

```json
{
  "display_information": {
    "name": "Claude Slack Bridge",
    "description": "Claude Code agent bridge"
  },
  "features": {
    "bot_user": {
      "display_name": "Claude Slack Bridge",
      "always_online": true
    }
  },
  "oauth_config": {
    "scopes": {
      "bot": [
        "channels:history",
        "channels:read",
        "chat:write",
        "files:read",
        "groups:history",
        "groups:read",
        "im:history",
        "im:read",
        "im:write",
        "mpim:history",
        "users:read"
      ]
    }
  },
  "settings": {
    "event_subscriptions": {
      "bot_events": [
        "message.channels",
        "message.groups",
        "message.im",
        "app_mention"
      ]
    },
    "interactivity": {
      "is_enabled": false
    },
    "org_deploy_enabled": false,
    "socket_mode_enabled": true,
    "token_rotation_enabled": false
  }
}
```

4. Click **Next**, then **Create**. Skip to [step 3](#3-enable-socket-mode--get-your-app-token) to generate the App Token.

---

## 3. Enable Socket Mode — get your App Token

Socket Mode lets the bot connect to Slack over a WebSocket without needing a public server or open port. This is what makes it work from a home machine.

1. In the left sidebar of your app's settings page, click **Socket Mode**.

2. Toggle **Enable Socket Mode** to **ON**.

3. A dialog appears asking you to name and create an App-Level Token:
   - **Token Name:** `claude-slack-bridge-socket` (any name is fine)
   - **Scopes:** click **Add Scope** and add `connections:write`

4. Click **Generate**.

5. A token appears starting with **`xapp-`**. Copy it now.

   ```
   xapp-1-A0123456789-1234567890123-abc123...
   ```

   This is your **`SLACK_APP_TOKEN`**. Save it somewhere — you'll need it for `.env`.

> If you close this dialog without copying the token, go to **Basic Information → App-Level Tokens** to find it again.

---

## 4. Set Bot Permissions (OAuth Scopes)

This tells Slack what the bot is allowed to do.

> Skip this step if you used the App Manifest above — scopes are already set.

1. In the left sidebar, click **OAuth & Permissions**.

2. Scroll down to **Scopes → Bot Token Scopes**.

3. Click **Add an OAuth Scope** and add each of the following. You can type the scope name in the search box:

   | Scope | What it allows |
   |---|---|
   | `channels:history` | Read messages in public channels |
   | `channels:read` | See channel names and IDs |
   | `chat:write` | Post messages |
   | `files:read` | Download file attachments shared in channels |
   | `groups:history` | Read messages in private channels |
   | `groups:read` | See private channel info |
   | `im:history` | Read direct messages |
   | `im:read` | See DM info |
   | `im:write` | Send direct messages |
   | `mpim:history` | Read group DMs |
   | `users:read` | Look up user info |

---

## 5. Subscribe to Events

This tells Slack which things the bot should be notified about.

> Skip this step if you used the App Manifest above — events are already configured.

1. In the left sidebar, click **Event Subscriptions**.

2. Toggle **Enable Events** to **ON**.

3. Scroll down to **Subscribe to bot events**.

4. Click **Add Bot User Event** and add these four events:

   | Event | When it fires |
   |---|---|
   | `message.channels` | A message is posted in a public channel |
   | `message.groups` | A message is posted in a private channel |
   | `message.im` | A direct message is sent to the bot |
   | `app_mention` | Someone @mentions the bot |

5. Click **Save Changes** at the bottom.

---

## 6. Install the App to Your Workspace

1. In the left sidebar, click **OAuth & Permissions**.

2. At the top of the page, click **Install to Workspace**.

3. A permissions screen appears showing what the bot can do. Click **Allow**.

4. You'll be redirected back to **OAuth & Permissions**. You'll now see a **Bot User OAuth Token** starting with **`xoxb-`**:

   ```
   xoxb-1234567890123-1234567890123-abc123...
   ```

   This is your **`SLACK_BOT_TOKEN`**. Copy it and save it.

> Every time you add a new scope, you need to reinstall the app. Slack will show a yellow banner reminding you.

---

## 7. Create Your Channels

Create the channels the bot will live in. At minimum you need:

- `#claude-ops` — the admin channel where you type commands to manage agents
- One or more project channels, e.g. `#my-project`, `#coding`, etc.

**To create a channel:**

1. In Slack, click the **+** next to "Channels" in the left sidebar
2. Choose **Create a channel**
3. Name it (lowercase, hyphens OK, no spaces) — e.g. `claude-ops`
4. Set visibility to **Public** (easier to start; private channels need extra handling)
5. Click **Create**
6. Skip inviting people — just click **Done** or **Skip for now**

Repeat for each project channel you want to use.

---

## 8. Invite the Bot to Your Channels

The bot must be explicitly invited to each channel. It does not join automatically.

For **each channel** (including `#claude-ops`):

1. Open the channel in Slack
2. Type `/invite @Claude Slack Bridge` and press Enter
   > Replace `Claude Slack Bridge` with whatever name you gave your bot in step 2.
3. You should see: *"Claude Slack Bridge was added to #channel-name"*

You need to do this for `#claude-ops` and every project channel before spawning a worker into it. If you forget, the bot will warn you after the `spawn` command.

---

## 9. Find Your Channel IDs

The `.env` file needs the **channel ID** of `#claude-ops`, not its name. Channel IDs look like `C0123456789` — a letter C followed by letters and numbers.

**Method 1 — from the URL:**
1. Open `#claude-ops` in your browser (Slack web app)
2. Look at the URL — it will look like:
   ```
   https://app.slack.com/client/T0123456789/C0123456789
   ```
3. The last segment after the final `/` is the channel ID: `C0123456789`

**Method 2 — from channel details:**
1. Open the channel in Slack (desktop or browser)
2. Click the channel name at the very top to open its details panel
3. Scroll to the bottom of the panel — the channel ID is shown there
4. Click it to copy

**Method 3 — right-click (desktop app):**
1. Right-click the channel name in the left sidebar
2. Click **Copy link**
3. Paste it anywhere — the URL contains the channel ID as the last path segment

---

## 10. Fill In `.env`

You now have all three required values. Open `.env` (created by `setup.sh`):

```bash
nano .env
# or: code .env / vim .env
```

Fill in:

```bash
# From step 3 — starts with xapp-
SLACK_APP_TOKEN=xapp-1-A0123456789-...

# From step 6 — starts with xoxb-
SLACK_BOT_TOKEN=xoxb-1234567890123-...

# From step 9 — channel ID of #claude-ops, starts with C
OPS_CHANNEL_ID=C0123456789
```

Leave everything else at the defaults for now.

> **Important:** `.env` is listed in `.gitignore` and will never be committed. Keep your tokens out of version control.

---

## 11. Run Claude Slack Bridge

**First, run setup** (if you haven't already):

```bash
cd /path/to/claude-slack-bridge
./setup.sh
```

**Then authenticate Claude** (one-time):

```bash
claude login
```

Follow the prompts — this links the bridge to your Claude Max account. You only need to do this once.

**Start the bot:**

```bash
uv run python orchestrator.py
```

You should see:

```
Bolt app is running!
[2026-02-23T10:00:00Z] [orchestrator] Restored 0 agent(s) from state
[2026-02-23T10:00:00Z] [orchestrator] Starting Socket Mode handler...
```

**Verify it works** — go to `#claude-ops` in Slack and type:

```
help
```

The bot should respond with the full command reference within a few seconds. If nothing happens after 10 seconds, check the terminal for error messages.

---

## 12. Basic Usage

All commands are typed as plain messages in `#claude-ops`. No slash commands needed.

### Spawn your first agent

```
spawn #my-project /home/captain/projects/myapp dev
```

- `#my-project` — the Slack channel to assign the agent to
- `/home/captain/projects/myapp` — the local directory the agent works in
- `dev` — the permission profile (`dev`, `ops`, `read-only`, or `sandbox`) — see [Permission Profiles](#16-permission-profiles)

When spawned, the agent automatically reads the last 7 days of channel history to understand the project context.

### Talk to the agent

Go to `#my-project` and just type normally:

```
what files are in this directory?
```

The bot posts a `⏳ Thinking...` placeholder immediately, then streams the response when done. Each Slack **thread** is a separate Claude session — reply in a thread to continue that conversation.

### Named sessions

Start a thread with a name to help you track long-running tasks:

```
!new session bobfix
```

The label appears in progress updates and milestone notifications so you can tell sessions apart at a glance.

### Useful ops commands

```
list                              — show all agents and their status
status #my-project                — detailed view of one agent
restart #my-project               — restart agent in-place (keeps config, clears sessions)
memory view #my-project           — see what the agent has memorised
kill #my-project                  — shut down the agent
```

### Clone or move an agent

```
invite #staging to #production    — clone an agent's config into another channel
move #staging to #production      — clone then kill the source
```

### Monitor a log file

In `#my-project`, type:

```
!watch /path/to/app.log every 30s
```

Claude polls the file every 30 seconds and only notifies you if something significant happens.

---

## 13. Systemd Service (optional)

To keep Claude Slack Bridge running permanently (survives reboots, auto-restarts on crash):

**First, edit `claude-slack-bridge.service`** and update the hardcoded paths to match your installation directory, then install it as a user service:

```bash
mkdir -p ~/.config/systemd/user
cp claude-slack-bridge.service ~/.config/systemd/user/
systemctl --user enable --now claude-slack-bridge
```

> **Note:** This is a user-level service (`WantedBy=default.target`). Do not use `sudo` or copy it to `/etc/systemd/system/`.

To enable lingering so the service starts at boot even when you're not logged in:

```bash
loginctl enable-linger $USER
```

Check status:

```bash
systemctl --user status claude-slack-bridge
```

View logs:

```bash
tail -f logs/orchestrator.log
```

Stop/restart:

```bash
systemctl --user restart claude-slack-bridge
systemctl --user stop claude-slack-bridge
```

---

## 14. Ops Command Reference

All commands are typed in `#claude-ops`. Channel references accept Slack mentions (`<#C123|name>`), `#name`, or plain `name`.

### Agent lifecycle

| Command | Description |
|---|---|
| `spawn #channel /path [profile]` | Create an agent. Profile defaults to `dev`. |
| `kill #channel` | Terminate the agent. |
| `restart #channel` | Restart in-place — preserves config, clears active sessions. |
| `list` | Show all active agents with status. |
| `status [#channel]` | Detailed status: sessions, monitors, current query. |

### Agent cloning

| Command | Description |
|---|---|
| `invite #src to #dst` | Clone an agent's config (cwd + profile) into another channel. |
| `move #src to #dst` | Clone then kill the source agent. |

### Memory

| Command | Description |
|---|---|
| `memory view #channel` | Print the agent's `MEMORY.md`. |
| `memory clear #channel` | Clear memory — asks for confirmation. Reply `yes` or `confirm` within 30 s. |

### History & search

| Command | Description |
|---|---|
| `search #channel <query>` | Search channel history for a keyword. |
| `history #channel [days]` | Summarise recent channel history (default: 7 days). |

### Monitors

| Command | Description |
|---|---|
| `monitors #channel` | List active log/process monitors for an agent. |
| `stop monitor #channel <id>` | Stop a specific monitor by ID. |

### Other

| Command | Description |
|---|---|
| `help` | Print the full command reference. |

---

## 15. In-Channel Command Reference

These commands are typed directly in a project channel (not `#claude-ops`). They start with `!`.

### Sessions

| Command | Description |
|---|---|
| `!new` | Start a fresh Claude session in the current thread. |
| `!new session <label>` | Start a fresh session with a human-readable label (e.g. `!new session hotfix`). |

### Query control

| Command | Description |
|---|---|
| `!kill` | Cancel the current in-flight query. |
| `!cancel` | Alias for `!kill`. |
| `!interrupt` | Alias for `!kill`. |

### Monitoring

| Command | Description |
|---|---|
| `!watch /path/to/file [every Ns]` | Start a log file monitor. Poll interval defaults to 30 s. |
| `!monitor <PID>` | Start a process monitor — notifies when the process exits. |
| `!monitors` | List active monitors. |
| `!stop` | Stop all active monitors. |
| `!stop watching` | Alias for `!stop`. |

### History & search

| Command | Description |
|---|---|
| `!search <query>` | Search this channel's history for a keyword. |
| `!history [N days]` | Summarise recent history. Default: 7 days. |

---

## 16. Permission Profiles

Each agent runs under a permission profile that controls which tools Claude can use.

| Profile | Tools available | Typical use |
|---|---|---|
| `read-only` | Read, LS, Grep, Glob | Code review, auditing |
| `dev` *(default)* | Read, Write, Edit, Bash, LS, Grep, Glob | General development |
| `ops` | Everything in `dev` + WebFetch | Tasks that need web access |
| `sandbox` | Read, Write, Edit, Bash | Isolated work, no web/search |

Specify the profile when spawning:

```
spawn #my-project /home/captain/projects/myapp read-only
```

---

## 17. Progress Tracking

For queries that take more than a few seconds, Claude Slack Bridge keeps you informed automatically.

### Heartbeat

The `⏳ Thinking...` placeholder is silently edited every 60 seconds to show elapsed time and the most recent tool call, so you know the agent is still working.

### Milestone notifications

At key intervals the bot posts a **new** message (so you get a notification) with:

- Elapsed time and session label (if set)
- Last 5 tool calls with their age
- Tool-call rate
- A snippet of Claude's current reasoning (~800 chars)

Default milestone schedule: **1 → 5 → 10 → 20 → 30 → 45 → 60 minutes**, then every 30 minutes.

### Stall warnings

If the agent hasn't made a tool call in **5 minutes**, the heartbeat message changes to warn you. This catches cases where Claude is stuck in a long reasoning loop or waiting on something unexpected.

### Service-restart recovery

If the service restarts while a query is in flight, the orphaned `⏳ Thinking...` placeholder is updated to `⚠️ Agent restarted — please resend` so you know to retry.

---

## 18. File Attachments

You can share files with Claude directly from Slack. Upload any file (code, logs, screenshots, documents) to a project channel and the agent will receive the file path alongside your message.

Files are downloaded to `/tmp/claude-slack-bridge-files/{channel_id}/` and cached — the same file is not re-downloaded if it's already present. The agent sees the file's local path, name, size, and MIME type.

> The `files:read` OAuth scope (step 4) is required for file downloads to work.

---

## 19. Configuration Reference

All settings go in `.env`. Required values are marked; the rest are optional with their defaults shown.

| Variable | Default | Description |
|---|---|---|
| `SLACK_BOT_TOKEN` | *(required)* | Bot OAuth token (`xoxb-…`) |
| `SLACK_APP_TOKEN` | *(required)* | Socket Mode app token (`xapp-…`) |
| `OPS_CHANNEL_ID` | *(required)* | Channel ID of `#claude-ops` |
| `MEMORY_MAX_TOKENS` | `3000` | Max tokens injected from `MEMORY.md` per session |
| `TRANSCRIPT_LOOKBACK_DAYS` | `7` | Days of history used for onboarding and `!history` |
| `MONITOR_POLL_INTERVAL_SECS` | `30` | Default poll interval for log/process monitors |
| `MONITOR_MAX_TURNS` | `1` | Max agent turns for monitor significance assessments |
| `LOG_LEVEL` | `INFO` | Logging verbosity: `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `QUERY_TIMEOUT_SECS` | `14400` | Seconds before a query is forcibly cancelled (4 hours) |
| `HEARTBEAT_INTERVAL_SECS` | `60` | How often the `⏳ Thinking…` placeholder is updated |
| `MILESTONE_NOTIFY_MINS` | `30` | Interval for milestone notifications after the first hour |
| `STALL_WARN_MINS` | `5` | Minutes with no tool-call activity before a stall warning |

---

## Troubleshooting

**Bot doesn't respond at all**
- Confirm Socket Mode is enabled (step 3)
- Confirm the bot is invited to `#claude-ops` (step 8) — type `/invite @Claude Slack Bridge`
- Check the terminal running `orchestrator.py` for errors
- Confirm both tokens in `.env` are correct — a common mistake is swapping `xapp-` and `xoxb-`

**"Could not parse channel" error**
- The `spawn` command needs the Slack channel mention format: type `#channel-name` and Slack will auto-link it as `<#C123|channel-name>`
- If you type raw text, the parser won't find a channel ID

**"not_in_channel" error after spawn**
- The bot hasn't been invited to the target channel yet
- Go to that channel and type `/invite @Claude Slack Bridge`, then retry

**"Claude CLI not found" or auth error**
- Run `claude login` to re-authenticate your Claude Max session

**Bot was working, now silent after machine restart**
- If using systemd: `systemctl --user status claude-slack-bridge`
- If not: start it again with `uv run python orchestrator.py`

**File attachments not downloading**
- Confirm the `files:read` OAuth scope is added (step 4) and the app has been reinstalled (step 6) after adding it

**`⏳ Thinking...` stuck after service restart**
- The placeholder is automatically updated to `⚠️ Agent restarted — please resend` on clean shutdown
- If the machine lost power or the process was killed hard, the placeholder may remain — just resend your message
