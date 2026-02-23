# Slacker

Slacker — a Slack bot that connects Slack channels to Claude Code agents running on your local machine.

## Setup

```bash
./setup.sh
```

Then fill in the required values in `.env`:

- `SLACK_BOT_TOKEN` — starts with `xoxb-`
- `SLACK_APP_TOKEN` — starts with `xapp-`
- `OPS_CHANNEL_ID` — the channel ID of your `#claude-ops` admin channel

## Slack App Configuration

For full instructions on creating and configuring the Slack app (scopes, Socket Mode, event subscriptions, etc.), see the project spec:

`docs/plans/2026-02-22-slacker.md` — Section 15

## Running

```bash
uv run python orchestrator.py
```

## Basic Usage

Once the bot is running and invited to your channels, open `#claude-ops` in Slack and type:

```
help
```

This lists all available commands. To spawn your first worker agent:

```
spawn #my-channel /path/to/working/dir dev
```

## Systemd Service

To run Slacker as a persistent background service:

```bash
sudo cp claude-slack-bridge.service /etc/systemd/system/
sudo systemctl enable --now claude-slack-bridge
```

Logs are written to `logs/orchestrator.log`.
