#!/usr/bin/env python3
"""
Slacker — Claude Agent Slack Bridge
Single-process asyncio orchestrator with one Socket Mode WebSocket.
"""
# Load .env early so module-level os.getenv() calls in imported modules
# get clean values (systemd EnvironmentFile doesn't strip inline comments).
import os
from dotenv import load_dotenv
load_dotenv(override=True)
os.environ.pop("CLAUDECODE", None)

import asyncio
import logging
import re
import shutil
import signal
import sys
from datetime import datetime, timezone
from slack_bolt.adapter.socket_mode.aiohttp import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp
import aiohttp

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
    handlers=[logging.StreamHandler(sys.stdout)],
)
logging.getLogger("claude_agent_sdk").setLevel(logging.WARNING)
logging.getLogger("slack_bolt").setLevel(logging.WARNING)
logging.getLogger("slack_sdk").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# ── Channel mention regex ─────────────────────────────────────────────────────
CHANNEL_RE = re.compile(r"<#(\w+)\|([^>]+)>")


async def _resolve_channel(token: str, client) -> tuple[str, str] | None:
    """Return (channel_id, channel_name) from a Slack mention or plain name.

    Accepts:
      - Slack mention format:  <#C123|name>
      - Plain name with hash:  #bobfix
      - Plain name:            bobfix
    Falls back to conversations.list lookup for plain names.
    """
    m = CHANNEL_RE.search(token)
    if m:
        return m.group(1), m.group(2)

    name = token.lstrip("#").lower()
    cursor = None
    while True:
        kwargs: dict = {"exclude_archived": True, "types": "public_channel,private_channel", "limit": 200}
        if cursor:
            kwargs["cursor"] = cursor
        resp = await client.conversations_list(**kwargs)
        for ch in resp.get("channels", []):
            if ch["name"].lower() == name:
                return ch["id"], ch["name"]
        cursor = resp.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    return None

# ── Global worker registry ────────────────────────────────────────────────────
workers: dict[str, Worker] = {}

# ── Confirmation state for destructive ops ────────────────────────────────────
_pending_confirmations: dict[str, asyncio.Future] = {}


def _log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    logger.info(f"[{ts}] [orchestrator] {msg}")


# ── Slack file downloader ─────────────────────────────────────────────────────

_FILE_DOWNLOAD_DIR = os.getenv("SLACK_FILE_DIR", "/tmp/slacker-files")


async def _download_slack_files(files: list[dict], channel_id: str) -> list[dict]:
    """Download Slack-attached files to disk; return list of {name, path, mimetype, size}.

    Uses the bot token from SLACK_BOT_TOKEN for authenticated access.
    Files land in _FILE_DOWNLOAD_DIR/{channel_id}/{file_id}_{name}.
    Already-downloaded files (same path) are reused to avoid redundant fetches.
    """
    token = os.environ.get("SLACK_BOT_TOKEN", "")
    dest_dir = os.path.join(_FILE_DOWNLOAD_DIR, channel_id)
    os.makedirs(dest_dir, exist_ok=True)

    results: list[dict] = []
    headers = {"Authorization": f"Bearer {token}"}

    async with aiohttp.ClientSession(headers=headers) as session:
        for f in files:
            url = f.get("url_private_download") or f.get("url_private")
            if not url:
                continue
            file_id = f.get("id", "unknown")
            name = re.sub(r"[^\w.\-]", "_", f.get("name", "file"))
            path = os.path.join(dest_dir, f"{file_id}_{name}")
            mimetype = f.get("mimetype", "application/octet-stream")
            size = f.get("size", 0)

            if not os.path.exists(path):
                try:
                    async with session.get(url) as resp:
                        if resp.status == 200:
                            data = await resp.read()
                            with open(path, "wb") as fh:
                                fh.write(data)
                            _log(f"FILE DOWNLOADED: {name} → {path} ({len(data)} bytes)")
                        else:
                            _log(f"FILE DOWNLOAD FAILED: {name} status={resp.status}")
                            continue
                except Exception as e:
                    _log(f"FILE DOWNLOAD ERROR: {name}: {e}")
                    continue

            results.append({"name": name, "path": path, "mimetype": mimetype, "size": size})

    return results


def _build_file_annotation(downloaded: list[dict]) -> str:
    """Build a text block to append to the user's prompt describing attached files."""
    if not downloaded:
        return ""
    lines = [f"\n\n[The user attached {len(downloaded)} file(s) — they have been saved locally:]"]
    for f in downloaded:
        size_kb = f["size"] // 1024 if f["size"] else 0
        lines.append(f'  • {f["name"]} ({f["mimetype"]}, {size_kb} KB) → `{f["path"]}`')
    lines.append("You can read, analyse, or operate on these files using their local paths above.")
    return "\n".join(lines)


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

    resolved = await _resolve_channel(parts[1], client)
    if not resolved:
        return f"Could not find channel: `{parts[1]}`"

    channel_id, channel_name = resolved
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
    resolved = await _resolve_channel(parts[1], client)
    if not resolved:
        return f"Could not find channel: `{parts[1]}`"
    channel_id, channel_name = resolved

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
    async def _status_block(channel_id: str, agent: dict) -> str:
        channel_name = agent.get("channel_name", channel_id)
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

    from lib.state import get_agent, get_agents

    # No channel argument — show status for all configured agents
    if len(parts) < 2:
        agents = await get_agents()
        if not agents:
            return "No workers configured."
        blocks = [await _status_block(cid, cfg) for cid, cfg in agents.items()]
        return "\n\n".join(blocks)

    resolved = await _resolve_channel(parts[1], client)
    if not resolved:
        return f"Could not find channel: `{parts[1]}`"
    channel_id, channel_name = resolved

    agent = await get_agent(channel_id)
    if not agent:
        return f"No worker configured for <#{channel_id}|{channel_name}>."

    return await _status_block(channel_id, agent)


async def _cmd_invite(parts: list[str], event, client) -> str:
    """invite #channel to #target"""
    if len(parts) < 4 or parts[2].lower() != "to":
        return "Usage: `invite #channel to #target`"
    src = await _resolve_channel(parts[1], client)
    dst = await _resolve_channel(parts[3], client)
    if not src or not dst:
        return "Could not find one or both channels."

    src_id, src_name = src
    dst_id, dst_name = dst

    from lib.state import get_agent
    src_cfg = await get_agent(src_id)
    if not src_cfg:
        return f"No worker configured for <#{src_id}|{src_name}>."

    if dst_id in workers:
        return f"Worker already running in <#{dst_id}|{dst_name}>."

    # Copy the config but drop session state — thread sessions are keyed by
    # Slack thread timestamps that belong to the source channel; carrying them
    # over would let the destination worker try to "resume" sessions that were
    # started in a different channel (wrong context, confusing for the user).
    new_cfg = {
        **src_cfg,
        "channel_id": dst_id,
        "channel_name": dst_name,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "invited_from": src_id,
        "thread_sessions": {},
        "thread_session_labels": {},
    }
    await set_agent(dst_id, new_cfg)
    workers[dst_id] = Worker(slack_client=client, **new_cfg)
    _log(f"Invited worker from #{src_name} to #{dst_name}")
    return f"✅ Worker invited from <#{src_id}|{src_name}> to <#{dst_id}|{dst_name}>."


async def _cmd_move(parts: list[str], event, client) -> str:
    """move #channel to #target"""
    result = await _cmd_invite(parts, event, client)
    if result.startswith("✅"):
        kill_result = await _cmd_kill(["kill", parts[1]], event, client)
        return result + f"\n{kill_result}"
    return result


async def _restart_worker(channel_id: str, channel_name: str, client) -> bool:
    """Restart a worker in-place: cancel any active query, stop monitors, recreate Worker
    from stored config (clears all thread sessions).  Returns False if no config found."""
    from lib.state import get_agent
    agent = await get_agent(channel_id)
    if not agent:
        return False

    old_worker = workers.pop(channel_id, None)
    if old_worker:
        task = old_worker._active_query_task
        if task and not task.done():
            task.cancel()
        await old_worker.stop_all_monitors()

    workers[channel_id] = Worker(slack_client=client, **agent)
    _log(f"Restarted worker for #{channel_name}")
    return True


async def _cmd_restart(parts: list[str], event, client) -> str:
    """restart #channel — restart worker in-place, clearing all sessions."""
    if len(parts) < 2:
        return "Usage: `restart #channel`"
    resolved = await _resolve_channel(parts[1], client)
    if not resolved:
        return f"Could not find channel: `{parts[1]}`"
    channel_id, channel_name = resolved

    ok = await _restart_worker(channel_id, channel_name, client)
    if not ok:
        return f"No worker configured for <#{channel_id}|{channel_name}>."
    return f"🔄 Worker for <#{channel_id}|{channel_name}> restarted. All sessions cleared."


async def _cmd_memory_view(parts: list[str], client, say) -> str:
    if len(parts) < 3:
        return "Usage: `memory view #channel`"
    resolved = await _resolve_channel(parts[2], client)
    if not resolved:
        return f"Could not find channel: `{parts[2]}`"
    channel_id, _ = resolved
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
    resolved = await _resolve_channel(parts[2], client)
    if not resolved:
        return f"Could not find channel: `{parts[2]}`"
    channel_id, _ = resolved
    from lib.state import get_agent
    agent = await get_agent(channel_id)
    if not agent:
        return "No worker configured for that channel."

    await say("⚠️ This will clear all memory for that worker. Reply `yes` or `confirm` within 30 seconds to proceed.")

    key = f"memory_clear:{channel_id}:{event['ts']}"
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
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
        return f"🗑️ Memory cleared for <#{channel_id}>."
    return "Aborted."


async def _cmd_monitors(parts: list[str], client) -> str:
    if len(parts) < 2:
        return "Usage: `monitors #channel`"
    resolved = await _resolve_channel(parts[1], client)
    if not resolved:
        return f"Could not find channel: `{parts[1]}`"
    channel_id, _ = resolved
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
    resolved = await _resolve_channel(parts[2], client)
    if not resolved:
        return f"Could not find channel: `{parts[2]}`"
    channel_id, _ = resolved
    monitor_id = parts[3]
    worker = workers.get(channel_id)
    if not worker:
        return f"No live worker for <#{channel_id}>."
    ok = await worker.stop_monitor(monitor_id)
    return f"🛑 Monitor `{monitor_id}` stopped." if ok else f"Monitor `{monitor_id}` not found."


async def _cmd_search(parts: list[str], client) -> str:
    if len(parts) < 3:
        return "Usage: `search #channel <query>`"
    resolved = await _resolve_channel(parts[1], client)
    if not resolved:
        return f"Could not find channel: `{parts[1]}`"
    channel_id, _ = resolved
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
    resolved = await _resolve_channel(parts[1], client)
    if not resolved:
        return f"Could not find channel: `{parts[1]}`"
    channel_id, _ = resolved
    days = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else int(os.getenv("TRANSCRIPT_LOOKBACK_DAYS", "7"))
    msgs = await fetch_transcript(client, channel_id, days=days)
    summary = summarize_for_onboarding(msgs)
    return f"Last {days} days ({len(msgs)} messages):\n\n{summary[:3000]}"


HELP_TEXT = """*Claude Agent Slack Bridge — Command Reference*

All commands use a `!` prefix (not `/` — Slack intercepts those as native slash commands).

*Worker lifecycle (in #claude-ops):*
• `!spawn #channel /abs/path [profile]` — create worker (profiles: read-only, dev, ops, sandbox)
• `!kill #channel` — terminate worker and remove from state
• `!restart #channel` — restart worker in-place (keeps config, clears sessions)
• `!list` — show all workers
• `!status [#channel]` — detail view (all channels if no argument)
• `!invite #channel to #target` — copy worker config to target
• `!move #channel to #target` — move worker to target

*Memory:*
• `!memory view #channel` — print MEMORY.md
• `!memory clear #channel` — clear memory (asks confirmation)

*Monitors (from ops):*
• `!monitors #channel` — list active monitors
• `!stop monitor #channel <id>` — cancel a monitor

*Transcript:*
• `!search #channel <query>` — search channel history
• `!history #channel [N days]` — summarize recent history

*In worker channels:*
• `!restart` — restart this agent (cancels query, clears all sessions, keeps config)
• `!new session` — start a fresh Claude session for this thread only
• `!kill` — cancel the current running query
• `!watch /path/to/file [every 30s]` — start log monitor
• `!monitor <pid>` — start process monitor
• `!stop` — stop all monitors
• `!monitors` — list active monitors
• `!search <query>` — search channel history
• `!history [N days]` — summarize recent history"""


# ── Ops command dispatcher ────────────────────────────────────────────────────

async def handle_ops_command(event, client, say):
    text = re.sub(r"^<@\w+>\s*", "", event.get("text", "").strip()).strip()
    parts = text.split()
    if not parts:
        return

    # Check for pending confirmation (no / prefix required)
    for key, fut in list(_pending_confirmations.items()):
        if not fut.done() and text.lower() in ("yes", "confirm"):
            fut.set_result(True)
            return
        elif not fut.done() and text.lower() in ("no", "cancel", "abort"):
            fut.set_result(False)
            return

    # Only respond to messages that start with !  — silently ignore everything
    # else (chatter, shared links, reactions-as-text, etc.) so natural language
    # that happens to contain a command word ("kill", "stop", …) is never
    # accidentally intercepted.  We use ! instead of / because Slack intercepts
    # /commands as native slash commands before they reach the bot.
    if not parts[0].startswith("!"):
        return

    cmd = parts[0][1:].lower()  # strip leading !

    if cmd == "spawn":
        reply = await _cmd_spawn(parts, event, client)
    elif cmd == "kill":
        reply = await _cmd_kill(parts, event, client)
    elif cmd == "restart":
        reply = await _cmd_restart(parts, event, client)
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
    elif cmd == "new":
        reply = "ℹ️ `!new` resets an agent session — run it inside the agent's channel, not here. To create a brand-new agent use `!spawn #channel /path/to/dir`."
    else:
        reply = f"Unknown command: `!{cmd}`. Type `!help` for the command reference."

    await say(reply)


# ── Startup ───────────────────────────────────────────────────────────────────

async def main():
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
            # Use channel_id as session key so all messages in the channel share
            # the same Claude session. User can use !new session to reset.
            session_key = channel_id
            # Reply in main channel (thread_ts=None) unless user is already in a thread
            reply_thread_ts = event.get("thread_ts")
            user = event.get("user", "unknown")

            # Intercept `!restart` / `!restart agent` before it reaches the worker.
            # We handle it here because only the orchestrator owns the workers dict.
            if re.match(r"^!restart(\s+agent)?$", text, re.IGNORECASE):
                channel_name = workers[channel_id].channel_name

                async def _do_restart(cid=channel_id, cname=channel_name, rts=reply_thread_ts):
                    ok = await _restart_worker(cid, cname, client)
                    msg = (
                        "🔄 *Agent restarted.* All sessions cleared — ready for a fresh start!"
                        if ok else
                        "❌ Restart failed: no config found for this channel."
                    )
                    kwargs: dict = {"channel": cid, "text": msg}
                    if rts:
                        kwargs["thread_ts"] = rts
                    await client.chat_postMessage(**kwargs)

                asyncio.create_task(_do_restart())
                return

            # Download any attached files and append path info to the prompt
            slack_files = event.get("files", [])
            if slack_files:
                try:
                    downloaded = await _download_slack_files(slack_files, channel_id)
                    annotation = _build_file_annotation(downloaded)
                    if annotation:
                        text = (text + annotation) if text else annotation.strip()
                except Exception as e:
                    _log(f"File download error in route_message: {e}")

            asyncio.create_task(
                workers[channel_id].handle_message(text, session_key, user, reply_thread_ts=reply_thread_ts)
            )

    @app.event("app_mention")
    async def handle_mention(event, client, say):
        pass  # handled by route_message via the message event

    # Restore workers from state
    agents = await get_agents()
    for channel_id, config in agents.items():
        workers[channel_id] = Worker(slack_client=app.client, **config)
        _log(f"Restored worker for #{config['channel_name']}")

    _log(f"Restored {len(agents)} agent(s) from state")

    # Auto-replay disabled to prevent restart loops.
    # Previously, if a message caused the service to restart (either via the
    # !restart command or by asking Claude to restart the service), it would
    # be replayed on startup, causing an infinite restart loop.
    # Users must manually resend interrupted messages after a service restart.
    for channel_id, w in list(workers.items()):
        if w._last_message:
            lm = w._last_message
            _log(
                f"Skipping auto-replay for #{w.channel_name}: {lm['text'][:80]} "
                "(auto-replay disabled to prevent restart loops)"
            )
            # Clear the saved message so it doesn't accumulate
            w._last_message = None
            asyncio.create_task(w._save_state())

    handler = AsyncSocketModeHandler(app, os.environ["SLACK_APP_TOKEN"])

    shutdown_event = asyncio.Event()

    async def _shutdown(sig_name: str) -> None:
        _log(f"Received {sig_name}, saving state and shutting down...")

        # Tell all workers we're shutting down FIRST so that any in-flight
        # SIGTERM retry logic in handle_message() sees the flag and exits
        # cleanly rather than spawning a new subprocess and fighting with us
        # for ownership of the placeholder message.
        for w in workers.values():
            w._shutting_down = True

        # Cancel all active query tasks NOW — before we update the placeholders.
        # Without this there's a narrow but real race: a query that completes
        # between our placeholder-update and the event loop's own task cleanup
        # would call _send_response() and overwrite "⚠️ Agent restarted" with
        # the real result, permanently obscuring the restart notice.
        query_tasks_to_await = []
        for w in workers.values():
            task = w._active_query_task
            if task and not task.done():
                task.cancel()
                query_tasks_to_await.append(task)
        if query_tasks_to_await:
            await asyncio.gather(*query_tasks_to_await, return_exceptions=True)

        # Yield once so any currently-awaiting handle_message() coroutines
        # get a chance to notice _shutting_down / CancelledError before we
        # update the placeholders.
        await asyncio.sleep(0)

        # Clean up any in-flight "⏳ Thinking..." placeholders so they don't
        # get permanently stuck when the service restarts mid-query.
        cleanup_tasks = []
        for w in workers.values():
            pts = w._active_placeholder_ts
            rts = w._active_reply_thread_ts
            if pts:
                cleanup_tasks.append(
                    w._safe_update(
                        pts,
                        "⚠️ *Agent restarted* — replaying your message automatically…",
                        rts,
                    )
                )
        if cleanup_tasks:
            await asyncio.gather(*cleanup_tasks, return_exceptions=True)

        saves = [w._save_state() for w in workers.values()]
        if saves:
            await asyncio.gather(*saves, return_exceptions=True)
        shutdown_event.set()

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(
            sig, lambda s=sig: asyncio.create_task(_shutdown(s.name))
        )

    _log("Starting Socket Mode handler...")
    handler_task = asyncio.create_task(handler.start_async())
    await shutdown_event.wait()

    handler_task.cancel()
    try:
        await handler_task
    except asyncio.CancelledError:
        pass
    _log("Shutdown complete.")


if __name__ == "__main__":
    asyncio.run(main())
