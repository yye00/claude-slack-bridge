#!/usr/bin/env python3
"""
Slacker — Claude Agent Slack Bridge
Single-process asyncio orchestrator with one Socket Mode WebSocket.
"""
import asyncio
import logging
import os
import re
import shutil
import sys
from datetime import datetime, timezone

from dotenv import load_dotenv
from slack_bolt.adapter.socket_mode.aiohttp import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

try:
    from claude_agent_sdk import ClaudeAgentOptions, query
except ImportError:
    print("ERROR: claude-agent-sdk not installed. Run: uv sync")
    sys.exit(1)

if not shutil.which("claude"):
    print("WARNING: 'claude' not found on PATH. The bundled CLI will be used.")

from lib.state import get_agents, remove_agent, set_agent
from lib.transcript import fetch_transcript, summarize_for_onboarding
from lib.memory import read_memory, clear_memory, append_memory
from worker import Worker

# ── Logging setup ─────────────────────────────────────────────────────────────

os.makedirs("logs", exist_ok=True)
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("logs/orchestrator.log", mode="a"),
    ],
)
logging.getLogger("claude_agent_sdk").setLevel(logging.WARNING)
logging.getLogger("slack_bolt").setLevel(logging.WARNING)
logging.getLogger("slack_sdk").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# ── Channel mention regex ─────────────────────────────────────────────────────
CHANNEL_RE = re.compile(r"<#(\w+)\|([^>]+)>")

# ── Global worker registry ────────────────────────────────────────────────────
workers: dict[str, Worker] = {}

# ── Confirmation state for destructive ops ────────────────────────────────────
_pending_confirmations: dict[str, asyncio.Future] = {}


def _log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    logger.info(f"[{ts}] [orchestrator] {msg}")


# ── Supervised task wrapper ───────────────────────────────────────────────────

async def supervised_task(coro, label: str = "", restart_delay: int = 3):
    """Auto-restart coroutine on unexpected exception. CancelledError exits cleanly."""
    while True:
        try:
            await coro
            break
        except asyncio.CancelledError:
            break
        except Exception as e:
            _log(f"Task '{label}' crashed: {e!r}. Restarting in {restart_delay}s.")
            await asyncio.sleep(restart_delay)


# ── Ops command handlers ──────────────────────────────────────────────────────

async def _cmd_spawn(parts: list[str], event, client) -> str:
    """spawn #channel /abs/path [profile]"""
    if len(parts) < 3:
        return "Usage: `spawn #channel /abs/path [profile]`"

    channel_match = CHANNEL_RE.search(parts[1])
    if not channel_match:
        return f"Could not parse channel from: `{parts[1]}`"

    channel_id, channel_name = channel_match.group(1), channel_match.group(2)
    cwd = parts[2]
    profile = parts[3] if len(parts) > 3 else "dev"

    if not os.path.isabs(cwd):
        return f"Path must be absolute: `{cwd}`"
    if not os.path.isdir(cwd):
        return f"Directory does not exist: `{cwd}`"

    if channel_id in workers:
        return f"Worker already running for <#{channel_id}|{channel_name}>."

    config = {
        "channel_id": channel_id,
        "channel_name": channel_name,
        "cwd": cwd,
        "profile": profile,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "invited_from": event.get("user"),
    }
    await set_agent(channel_id, config)
    worker = Worker(slack_client=client, **config)
    workers[channel_id] = worker

    # Onboard: fetch transcript and write to MEMORY.md
    try:
        days = int(os.getenv("TRANSCRIPT_LOOKBACK_DAYS", "7"))
        msgs = await fetch_transcript(client, channel_id, days=days)
        if msgs:
            summary_prompt = summarize_for_onboarding(msgs)
            await append_memory(cwd, f"Onboarding summary from channel history ({len(msgs)} messages):\n{summary_prompt[:2000]}")
    except Exception as e:
        _log(f"Onboarding transcript fetch failed for {channel_name}: {e}")

    # Warn if bot not in channel
    try:
        members_resp = await client.conversations_members(channel=channel_id)
        auth_resp = await client.auth_test()
        bot_id = auth_resp.get("bot_id", "")
        if bot_id not in members_resp.get("members", []):
            return (
                f"✅ Worker spawned for <#{channel_id}|{channel_name}> "
                f"(cwd: `{cwd}`, profile: `{profile}`).\n"
                f"⚠️ Bot is not in <#{channel_id}|{channel_name}>. "
                f"Invite it with `/invite @bot-name` in that channel."
            )
    except Exception:
        pass

    _log(f"Spawned worker for #{channel_name} cwd={cwd} profile={profile}")
    return f"✅ Worker spawned for <#{channel_id}|{channel_name}> (cwd: `{cwd}`, profile: `{profile}`)."


async def _cmd_kill(parts: list[str], event, client) -> str:
    """kill #channel"""
    if len(parts) < 2:
        return "Usage: `kill #channel`"
    channel_match = CHANNEL_RE.search(parts[1])
    if not channel_match:
        return f"Could not parse channel from: `{parts[1]}`"
    channel_id, channel_name = channel_match.group(1), channel_match.group(2)

    worker = workers.pop(channel_id, None)
    if worker:
        await worker.stop_all_monitors()
    await remove_agent(channel_id)
    _log(f"Killed worker for #{channel_name}")
    return f"🛑 Worker for <#{channel_id}|{channel_name}> killed."


async def _cmd_list(client) -> str:
    agents = await get_agents()
    if not agents:
        return "No workers configured."
    lines = []
    for cid, cfg in agents.items():
        status = "🟢 live" if cid in workers else "🔴 stopped"
        lines.append(
            f"• <#{cid}|{cfg['channel_name']}> — {status} — `{cfg['cwd']}` — profile: `{cfg['profile']}`"
        )
    return "*Workers:*\n" + "\n".join(lines)


async def _cmd_status(parts: list[str], client) -> str:
    if len(parts) < 2:
        return "Usage: `status #channel`"
    channel_match = CHANNEL_RE.search(parts[1])
    if not channel_match:
        return f"Could not parse channel from: `{parts[1]}`"
    channel_id, channel_name = channel_match.group(1), channel_match.group(2)

    from lib.state import get_agent
    agent = await get_agent(channel_id)
    if not agent:
        return f"No worker configured for <#{channel_id}|{channel_name}>."

    worker = workers.get(channel_id)
    status = "🟢 live" if worker else "🔴 stopped"
    lines = [
        f"*<#{channel_id}|{channel_name}>* — {status}",
        f"• cwd: `{agent['cwd']}`",
        f"• profile: `{agent['profile']}`",
        f"• created: {agent.get('created_at', 'unknown')}",
        f"• active sessions: {len(worker.thread_sessions) if worker else 0}",
    ]
    if worker:
        mons = await worker.list_monitors()
        if mons:
            lines.append(f"• monitors ({len(mons)}):")
            for m in mons:
                lines.append(f"  - `{m['monitor_id']}` {m['monitor_type']} `{m['target']}` every {m['poll_interval']}s")
        else:
            lines.append("• monitors: none")
    return "\n".join(lines)


async def _cmd_invite(parts: list[str], event, client) -> str:
    """invite #channel to #target"""
    if len(parts) < 4 or parts[2].lower() != "to":
        return "Usage: `invite #channel to #target`"
    src_match = CHANNEL_RE.search(parts[1])
    dst_match = CHANNEL_RE.search(parts[3])
    if not src_match or not dst_match:
        return "Could not parse channels."

    src_id, src_name = src_match.group(1), src_match.group(2)
    dst_id, dst_name = dst_match.group(1), dst_match.group(2)

    from lib.state import get_agent
    src_cfg = await get_agent(src_id)
    if not src_cfg:
        return f"No worker configured for <#{src_id}|{src_name}>."

    if dst_id in workers:
        return f"Worker already running in <#{dst_id}|{dst_name}>."

    new_cfg = {**src_cfg, "channel_id": dst_id, "channel_name": dst_name,
               "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "invited_from": src_id}
    await set_agent(dst_id, new_cfg)
    workers[dst_id] = Worker(slack_client=client, **new_cfg)
    _log(f"Invited worker from #{src_name} to #{dst_name}")
    return f"✅ Worker invited from <#{src_id}|{src_name}> to <#{dst_id}|{dst_name}>."


async def _cmd_move(parts: list[str], event, client) -> str:
    """move #channel to #target"""
    result = await _cmd_invite(parts, event, client)
    if result.startswith("✅"):
        src_match = CHANNEL_RE.search(parts[1])
        if src_match:
            kill_result = await _cmd_kill(["kill", parts[1]], event, client)
            return result + f"\n{kill_result}"
    return result


async def _cmd_memory_view(parts: list[str], client, say) -> str:
    if len(parts) < 3:
        return "Usage: `memory view #channel`"
    channel_match = CHANNEL_RE.search(parts[2])
    if not channel_match:
        return f"Could not parse channel from: `{parts[2]}`"
    channel_id = channel_match.group(1)
    from lib.state import get_agent
    agent = await get_agent(channel_id)
    if not agent:
        return "No worker configured for that channel."
    content = await read_memory(agent["cwd"])
    if not content:
        return "Memory is empty."
    if len(content) > 3000:
        content = "...(truncated)\n" + content[-3000:]
    return f"*Memory for <#{channel_id}>:*\n```\n{content}\n```"


async def _cmd_memory_clear(parts: list[str], event, client, say) -> str:
    if len(parts) < 3:
        return "Usage: `memory clear #channel`"
    channel_match = CHANNEL_RE.search(parts[2])
    if not channel_match:
        return f"Could not parse channel from: `{parts[2]}`"
    channel_id = channel_match.group(1)
    from lib.state import get_agent
    agent = await get_agent(channel_id)
    if not agent:
        return "No worker configured for that channel."

    await say("⚠️ This will clear all memory for that worker. Reply `yes` or `confirm` within 30 seconds to proceed.")

    key = f"memory_clear:{channel_id}:{event['ts']}"
    fut: asyncio.Future = asyncio.get_event_loop().create_future()
    _pending_confirmations[key] = fut

    try:
        confirmed = await asyncio.wait_for(fut, timeout=30)
    except asyncio.TimeoutError:
        _pending_confirmations.pop(key, None)
        return "⏱️ Confirmation timed out. Memory not cleared."
    finally:
        _pending_confirmations.pop(key, None)

    if confirmed:
        await clear_memory(agent["cwd"])
        worker = workers.get(channel_id)
        if worker:
            await worker.clear_memory_file()
        return f"🗑️ Memory cleared for <#{channel_id}>."
    return "Aborted."


async def _cmd_monitors(parts: list[str], client) -> str:
    if len(parts) < 2:
        return "Usage: `monitors #channel`"
    channel_match = CHANNEL_RE.search(parts[1])
    if not channel_match:
        return f"Could not parse channel from: `{parts[1]}`"
    channel_id = channel_match.group(1)
    worker = workers.get(channel_id)
    if not worker:
        return f"No live worker for <#{channel_id}>."
    mons = await worker.list_monitors()
    if not mons:
        return "No active monitors."
    lines = [f"• `{m['monitor_id']}` — {m['monitor_type']} `{m['target']}` every {m['poll_interval']}s" for m in mons]
    return "*Active monitors:*\n" + "\n".join(lines)


async def _cmd_stop_monitor(parts: list[str], client) -> str:
    if len(parts) < 4:
        return "Usage: `stop monitor #channel <monitor_id>`"
    channel_match = CHANNEL_RE.search(parts[2])
    if not channel_match:
        return f"Could not parse channel from: `{parts[2]}`"
    channel_id = channel_match.group(1)
    monitor_id = parts[3]
    worker = workers.get(channel_id)
    if not worker:
        return f"No live worker for <#{channel_id}>."
    ok = await worker.stop_monitor(monitor_id)
    return f"🛑 Monitor `{monitor_id}` stopped." if ok else f"Monitor `{monitor_id}` not found."


async def _cmd_search(parts: list[str], client) -> str:
    if len(parts) < 3:
        return "Usage: `search #channel <query>`"
    channel_match = CHANNEL_RE.search(parts[1])
    if not channel_match:
        return f"Could not parse channel from: `{parts[1]}`"
    channel_id = channel_match.group(1)
    keyword = " ".join(parts[2:])
    days = int(os.getenv("TRANSCRIPT_LOOKBACK_DAYS", "7"))
    msgs = await fetch_transcript(client, channel_id, days=days, keyword=keyword)
    if not msgs:
        return f"No messages found matching `{keyword}`."
    summary = summarize_for_onboarding(msgs)
    return f"Found {len(msgs)} messages matching `{keyword}`:\n\n{summary[:3000]}"


async def _cmd_history(parts: list[str], client) -> str:
    if len(parts) < 2:
        return "Usage: `history #channel [N days]`"
    channel_match = CHANNEL_RE.search(parts[1])
    if not channel_match:
        return f"Could not parse channel from: `{parts[1]}`"
    channel_id = channel_match.group(1)
    days = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else int(os.getenv("TRANSCRIPT_LOOKBACK_DAYS", "7"))
    msgs = await fetch_transcript(client, channel_id, days=days)
    summary = summarize_for_onboarding(msgs)
    return f"Last {days} days ({len(msgs)} messages):\n\n{summary[:3000]}"


HELP_TEXT = """*Claude Agent Slack Bridge — Command Reference*

*Worker lifecycle (in #claude-ops):*
• `spawn #channel /abs/path [profile]` — create worker (profiles: read-only, dev, ops, sandbox)
• `kill #channel` — terminate worker
• `list` — show all workers
• `status #channel` — detail view
• `invite #channel to #target` — copy worker config to target
• `move #channel to #target` — move worker to target

*Memory:*
• `memory view #channel` — print MEMORY.md
• `memory clear #channel` — clear memory (asks confirmation)

*Monitors (from ops):*
• `monitors #channel` — list active monitors
• `stop monitor #channel <id>` — cancel a monitor

*Transcript:*
• `search #channel <query>` — search channel history
• `history #channel [N days]` — summarize recent history

*In worker channels:*
• `watch /path/to/file [every 30s]` — start log monitor
• `monitor process <pid>` — start process monitor
• `stop watching` — stop all monitors
• `show monitors` — list monitors
• `search this channel for <query>` — search history
• `read the last N days` — summarize history"""


# ── Ops command dispatcher ────────────────────────────────────────────────────

async def handle_ops_command(event, client, say):
    text = event.get("text", "").strip()
    parts = text.split()
    if not parts:
        return

    cmd = parts[0].lower()

    # Check for pending confirmation
    for key, fut in list(_pending_confirmations.items()):
        if not fut.done() and text.lower() in ("yes", "confirm"):
            fut.set_result(True)
            return
        elif not fut.done() and text.lower() in ("no", "cancel", "abort"):
            fut.set_result(False)
            return

    if cmd == "spawn":
        reply = await _cmd_spawn(parts, event, client)
    elif cmd == "kill":
        reply = await _cmd_kill(parts, event, client)
    elif cmd == "list":
        reply = await _cmd_list(client)
    elif cmd == "status":
        reply = await _cmd_status(parts, client)
    elif cmd == "invite":
        reply = await _cmd_invite(parts, event, client)
    elif cmd == "move":
        reply = await _cmd_move(parts, event, client)
    elif cmd == "memory" and len(parts) >= 2:
        sub = parts[1].lower()
        if sub == "view":
            reply = await _cmd_memory_view(parts, client, say)
        elif sub == "clear":
            reply = await _cmd_memory_clear(parts, event, client, say)
        elif sub == "edit":
            channel_match = CHANNEL_RE.search(parts[2]) if len(parts) > 2 else None
            if channel_match:
                from lib.state import get_agent
                agent = await get_agent(channel_match.group(1))
                cwd = agent["cwd"] if agent else "unknown"
                reply = f"Memory file: `{cwd}/.claude-memory/MEMORY.md`"
            else:
                reply = "Usage: `memory edit #channel`"
        else:
            reply = "Unknown memory subcommand. Try: view, clear, edit"
    elif cmd == "monitors":
        reply = await _cmd_monitors(parts, client)
    elif cmd == "stop" and len(parts) >= 2 and parts[1].lower() == "monitor":
        reply = await _cmd_stop_monitor(parts, client)
    elif cmd == "search":
        reply = await _cmd_search(parts, client)
    elif cmd == "history":
        reply = await _cmd_history(parts, client)
    elif cmd == "help":
        reply = HELP_TEXT
    else:
        reply = f"Unknown command: `{cmd}`. Type `help` for the command reference."

    await say(reply)


# ── Startup ───────────────────────────────────────────────────────────────────

async def main():
    load_dotenv()

    required = ["SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "OPS_CHANNEL_ID"]
    missing = [v for v in required if not os.getenv(v)]
    if missing:
        print(f"ERROR: Missing environment variables: {', '.join(missing)}")
        print("Copy .env.example to .env and fill in the values.")
        sys.exit(1)

    OPS_CHANNEL_ID = os.environ["OPS_CHANNEL_ID"]

    app = AsyncApp(token=os.environ["SLACK_BOT_TOKEN"])

    @app.event("message")
    async def route_message(event, client, say):
        channel_id = event.get("channel", "")

        # Ignore bot messages and subtypes (edits, deletes, etc.)
        if event.get("bot_id") or event.get("subtype"):
            return

        # Ops channel
        if channel_id == OPS_CHANNEL_ID:
            asyncio.create_task(handle_ops_command(event, client, say))
            return

        # Worker channel
        if channel_id in workers:
            text = event.get("text", "").strip()
            # Strip @mention prefix if present
            text = re.sub(r"^<@\w+>\s*", "", text).strip()
            thread_ts = event.get("thread_ts") or event["ts"]
            user = event.get("user", "unknown")
            asyncio.create_task(
                workers[channel_id].handle_message(text, thread_ts, user)
            )

    @app.event("app_mention")
    async def handle_mention(event, client, say):
        # Delegate to route_message (which strips the mention prefix)
        await route_message(event, client, say)

    # Restore workers from state
    agents = await get_agents()
    for channel_id, config in agents.items():
        workers[channel_id] = Worker(slack_client=app.client, **config)
        _log(f"Restored worker for #{config['channel_name']}")

    _log(f"Restored {len(agents)} agent(s) from state")

    handler = AsyncSocketModeHandler(app, os.environ["SLACK_APP_TOKEN"])
    _log("Starting Socket Mode handler...")
    await handler.start_async()


if __name__ == "__main__":
    asyncio.run(main())
