import asyncio
import logging
import os
import re
import time
from datetime import datetime, timezone

from slack_sdk.web.async_client import AsyncWebClient

from claude_agent_sdk import ClaudeAgentOptions, query
from lib.memory import append_memory, clear_memory, read_memory, truncate_to_token_limit
from lib.monitor import Monitor, start_monitor
from lib.permissions import resolve_profile
from lib.transcript import fetch_transcript, summarize_for_onboarding

logger = logging.getLogger(__name__)

BASE_SYSTEM_PROMPT = """You are a Claude Code agent operating on a local Linux machine on behalf of the user.
You have been assigned to a specific project directory. Stay focused on that directory unless explicitly told otherwise.

After completing any significant task where decisions were made or important information was learned,
append a brief timestamped summary to .claude-memory/MEMORY.md in your working directory.
Keep entries concise — 3-5 bullet points maximum. Do not repeat information already in memory.

When monitoring processes or logs and asked to assess significance: respond with exactly 'SKIP'
if there is nothing meaningful to report. Otherwise write a brief human-readable summary."""

MEMORY_MAX_TOKENS = int(os.getenv("MEMORY_MAX_TOKENS", "3000"))

# Regex patterns for in-channel commands
_WATCH_RE = re.compile(
    r"^watch\s+(\S+)(?:\s+every\s+(\d+)s?)?", re.IGNORECASE
)
_MONITOR_PROC_RE = re.compile(r"^monitor\s+process\s+(\d+)", re.IGNORECASE)
_STOP_WATCHING_RE = re.compile(r"^stop\s+watching", re.IGNORECASE)
_SHOW_MONITORS_RE = re.compile(r"^show\s+monitors", re.IGNORECASE)
_SEARCH_RE = re.compile(
    r"(?:search(?:\s+this\s+channel|\s+#\S+)?\s+for\s+(.+)|"
    r"(?:look\s+through|find\s+in\s+history)\s+(.+))",
    re.IGNORECASE,
)
_HISTORY_RE = re.compile(r"^read\s+the\s+last\s+(\d+)\s+days?", re.IGNORECASE)


class Worker:
    def __init__(
        self,
        channel_id: str,
        channel_name: str,
        cwd: str,
        profile: str,
        slack_client: AsyncWebClient,
        **kwargs,
    ):
        self.channel_id = channel_id
        self.channel_name = channel_name
        self.cwd = cwd
        self.profile = profile
        self.slack_client = slack_client

        self.thread_sessions: dict[str, str] = {}   # thread_ts -> session_id
        self.monitors: dict[str, Monitor] = {}       # monitor_id -> Monitor

        self._log_file = os.path.join(
            os.path.dirname(__file__), "logs", f"{channel_id}.log"
        )
        os.makedirs(os.path.dirname(self._log_file), exist_ok=True)

    # ── Logging ──────────────────────────────────────────────────────────────

    def _log(self, msg: str) -> None:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        line = f"[{ts}] [{self.channel_name}] {msg}\n"
        logger.info(line.strip())
        with open(self._log_file, "a") as f:
            f.write(line)

    # ── Slack helpers ─────────────────────────────────────────────────────────

    async def _post(self, text: str, thread_ts: str | None = None) -> dict:
        kwargs: dict = {"channel": self.channel_id, "text": text}
        if thread_ts:
            kwargs["thread_ts"] = thread_ts
        return await self.slack_client.chat_postMessage(**kwargs)

    async def _update(self, ts: str, text: str) -> None:
        await self.slack_client.chat_update(
            channel=self.channel_id, ts=ts, text=text
        )

    # ── Monitor post callback ─────────────────────────────────────────────────

    async def _monitor_post(self, channel_id: str, text: str) -> None:
        await self._post(f"🔭 *Monitor:* {text}")

    # ── In-channel command detection ──────────────────────────────────────────

    async def _try_handle_command(self, text: str, thread_ts: str) -> bool:
        """Returns True if the text was a recognized command (so skip Claude)."""

        m = _WATCH_RE.match(text)
        if m:
            path, interval_s = m.group(1), m.group(2)
            interval = int(interval_s) if interval_s else int(
                os.getenv("MONITOR_POLL_INTERVAL_SECS", "30")
            )
            monitor_id = await self.start_monitor(path, "logfile", interval)
            await self._post(
                f"👁️ Watching `{path}` every {interval}s (ID: `{monitor_id}`)",
                thread_ts,
            )
            return True

        m = _MONITOR_PROC_RE.match(text)
        if m:
            pid = m.group(1)
            interval = int(os.getenv("MONITOR_POLL_INTERVAL_SECS", "30"))
            monitor_id = await self.start_monitor(pid, "process", interval)
            await self._post(
                f"👁️ Monitoring process PID {pid} (ID: `{monitor_id}`)",
                thread_ts,
            )
            return True

        if _STOP_WATCHING_RE.match(text):
            await self.stop_all_monitors()
            await self._post("🛑 All monitors stopped.", thread_ts)
            return True

        if _SHOW_MONITORS_RE.match(text):
            mons = await self.list_monitors()
            if not mons:
                await self._post("No active monitors.", thread_ts)
            else:
                lines = "\n".join(
                    f"• `{m['monitor_id']}` — {m['monitor_type']} `{m['target']}` every {m['poll_interval']}s"
                    for m in mons
                )
                await self._post(f"*Active monitors:*\n{lines}", thread_ts)
            return True

        m = _SEARCH_RE.search(text)
        if m:
            keyword = (m.group(1) or m.group(2) or "").strip()
            days = int(os.getenv("TRANSCRIPT_LOOKBACK_DAYS", "7"))
            await self._post("🔍 Searching channel history...", thread_ts)
            msgs = await fetch_transcript(
                self.slack_client, self.channel_id, days=days, keyword=keyword or None
            )
            summary_prompt = summarize_for_onboarding(msgs)
            await self._post(
                f"Found {len(msgs)} messages matching `{keyword}`.\n\n"
                f"Passing to Claude for summary...",
                thread_ts,
            )
            await self.handle_message(summary_prompt, thread_ts, "system")
            return True

        m = _HISTORY_RE.match(text)
        if m:
            days = int(m.group(1))
            await self._post(f"📜 Fetching last {days} days of history...", thread_ts)
            msgs = await fetch_transcript(self.slack_client, self.channel_id, days=days)
            summary_prompt = summarize_for_onboarding(msgs)
            await self.handle_message(summary_prompt, thread_ts, "system")
            return True

        return False

    # ── Main message handler ──────────────────────────────────────────────────

    async def handle_message(self, text: str, thread_ts: str, user: str) -> None:
        # 1. Check for in-channel commands first
        if user != "system" and await self._try_handle_command(text, thread_ts):
            return

        # 2. Post placeholder
        placeholder = await self._post("⏳ Thinking...", thread_ts)
        placeholder_ts = placeholder["ts"]

        self._log(f"QUERY (thread={thread_ts}): {text[:120]}")

        profile = resolve_profile(self.profile)
        session_id = self.thread_sessions.get(thread_ts)

        # 3. Inject memory on new sessions
        system_prefix = ""
        if not session_id:
            memory_raw = await read_memory(self.cwd)
            if memory_raw:
                memory_trimmed = truncate_to_token_limit(
                    memory_raw, MEMORY_MAX_TOKENS
                )
                system_prefix = f"<agent_memory>\n{memory_trimmed}\n</agent_memory>\n\n"

        options = ClaudeAgentOptions(
            cwd=self.cwd,
            allowed_tools=profile["allowed_tools"],
            permission_mode=profile["permission_mode"],
            system_prompt=system_prefix + BASE_SYSTEM_PROMPT,
            **({"resume": session_id} if session_id else {}),
        )

        # 4. Stream from Claude
        full_text = ""
        tools_used: list[str] = []

        try:
            async for message in query(prompt=text, options=options):
                # Capture session_id from init message
                if hasattr(message, "subtype") and message.subtype == "init":
                    new_session_id = None
                    if hasattr(message, "session_id"):
                        new_session_id = message.session_id
                    elif hasattr(message, "data") and isinstance(message.data, dict):
                        new_session_id = message.data.get("session_id")
                    if new_session_id:
                        self.thread_sessions[thread_ts] = new_session_id

                if hasattr(message, "content"):
                    for block in message.content or []:
                        if hasattr(block, "type"):
                            if block.type == "text":
                                full_text += block.text
                            elif block.type == "tool_use":
                                if block.name not in tools_used:
                                    tools_used.append(block.name)

        except Exception as e:
            error_msg = f"❌ Error: {e}"
            await self._update(placeholder_ts, error_msg)
            self._log(f"ERROR: {e}")
            return

        # 5. Build response
        if not full_text.strip():
            full_text = "_(no response)_"

        response = full_text
        if tools_used:
            response += f"\n\n_Tools used: {', '.join(tools_used)}_"

        await self._update(placeholder_ts, response)
        session_display = self.thread_sessions.get(thread_ts, "new")[:8]
        self._log(
            f"DONE: {len(full_text)} chars, tools={tools_used}, session={session_display}"
        )

    # ── Monitor management ────────────────────────────────────────────────────

    async def start_monitor(
        self, target: str, monitor_type: str, poll_interval: int
    ) -> str:
        monitor = start_monitor(
            channel_id=self.channel_id,
            monitor_type=monitor_type,
            target=target,
            poll_interval=poll_interval,
            post_fn=self._monitor_post,
            cwd=self.cwd,
        )
        self.monitors[monitor.monitor_id] = monitor
        self._log(f"MONITOR START: {monitor_type} {target} every {poll_interval}s (id={monitor.monitor_id})")
        return monitor.monitor_id

    async def stop_monitor(self, monitor_id: str) -> bool:
        monitor = self.monitors.pop(monitor_id, None)
        if monitor and monitor.task:
            monitor.task.cancel()
            self._log(f"MONITOR STOP: {monitor_id}")
            return True
        return False

    async def stop_all_monitors(self) -> None:
        for mid in list(self.monitors.keys()):
            await self.stop_monitor(mid)

    async def list_monitors(self) -> list[dict]:
        return [
            {
                "monitor_id": m.monitor_id,
                "monitor_type": m.monitor_type,
                "target": m.target,
                "poll_interval": m.poll_interval,
            }
            for m in self.monitors.values()
        ]

    # ── Memory helpers (used by orchestrator ops commands) ────────────────────

    async def get_memory(self) -> str:
        return await read_memory(self.cwd)

    async def clear_memory_file(self) -> None:
        await clear_memory(self.cwd)

    async def search_transcript(
        self, days: int, keyword: str | None = None
    ) -> str:
        msgs = await fetch_transcript(
            self.slack_client, self.channel_id, days=days, keyword=keyword
        )
        return summarize_for_onboarding(msgs)
