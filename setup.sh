#!/usr/bin/env bash
set -e

echo "=== Claude Slack Bridge Setup ==="

# 1. Check uv
if ! command -v uv &>/dev/null; then
    echo "ERROR: uv is not installed."
    echo "Install it with: curl -LsSf https://astral.sh/uv/install.sh | sh"
    exit 1
fi
echo "✅ uv found: $(uv --version)"

# 2. Install dependencies
echo "Installing dependencies with uv sync..."
uv sync
echo "✅ Dependencies installed."

# 3. Create logs directory
mkdir -p logs
echo "✅ logs/ directory ready."

# 4. Create state.json if not exists
if [ ! -f state.json ]; then
    echo '{"agents": {}}' > state.json
    echo "✅ state.json created."
else
    echo "✅ state.json already exists."
fi

# 5. Copy .env.example to .env if not exists
if [ ! -f .env ]; then
    cp .env.example .env
    echo "✅ .env created from .env.example."
    echo "⚠️  Fill in SLACK_BOT_TOKEN, SLACK_APP_TOKEN, and OPS_CHANNEL_ID in .env before running."
else
    echo "✅ .env already exists."
fi

# 6. Check claude login session
echo "Checking Claude session..."
CLAUDE_BIN=$(command -v claude 2>/dev/null)
if [ -n "$CLAUDE_BIN" ] && "$CLAUDE_BIN" --version &>/dev/null; then
    echo "✅ Claude CLI available: $("$CLAUDE_BIN" --version 2>&1 | head -1)"
else
    echo "⚠️  Could not find 'claude' on PATH."
    echo "    Install Claude Code: https://claude.ai/claude-code"
    echo "    Then run: claude login"
fi

echo ""
echo "=== Next Steps ==="
echo "1. Fill in .env with your Slack tokens and OPS_CHANNEL_ID"
echo "2. Invite @bot to your channels in Slack"
echo "3. Start manually: uv run python orchestrator.py"
echo "4. In #claude-ops, type: !help"
echo "5. Spawn your first worker: !spawn #my-channel /path/to/dir dev"
echo ""
echo "To install as a systemd user service:"
echo "  mkdir -p ~/.config/systemd/user"
echo "  cp claude-slack-bridge.service ~/.config/systemd/user/"
echo "  systemctl --user enable --now claude-slack-bridge"
echo "  loginctl enable-linger \$USER"
