import asyncio
import logging
import os
import re
import time
from datetime import datetime, timezone

from slack_sdk.web.async_client import AsyncWebClient

from claude_agent_sdk import ClaudeAgentOptions, query
from claude_agent_sdk._internal import client as _sdk_client
from claude_agent_sdk._internal import message_parser as _sdk_parser
from claude_agent_sdk.types import (
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolUseBlock,
)

# Patch SDK to handle rate_limit_event gracefully (SDK 0.1.39 raises on unknown types)
_orig_parse = _sdk_parser.parse_message


def _patched_parse(data):
    if isinstance(data, dict) and data.get("type") == "rate_limit_event":
        return SystemMessage(subtype="rate_limit_event", data=data)
    return _orig_parse(data)


_sdk_parser.parse_message = _patched_parse
_sdk_client.parse_message = _patched_parse

from lib.memory import append_memory, clear_memory, read_memory, truncate_to_token_limit
from lib.monitor import Monitor, start_monitor as _create_monitor
from lib.permissions import resolve_profile
from lib.state import set_agent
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

# How long (seconds) to wait for a Claude query before timing out and
# updating the placeholder with a helpful error.  Raise via env var for
# known slow channels.  Default: 20 days (effectively no limit for long tasks).
_QUERY_TIMEOUT_SECS = int(os.getenv("QUERY_TIMEOUT_SECS", "1728000"))

# How often (seconds) to update the "⏳ Thinking…" placeholder so the user
# knows the query is still alive.
_HEARTBEAT_INTERVAL_SECS = int(os.getenv("HEARTBEAT_INTERVAL_SECS", "60"))

# Progressive milestone schedule for the first hour (minutes from query start).
# A NEW message (not just a silent placeholder edit) is posted at each mark,
# giving the user a real Slack notification and a chance to kill the query.
# After this schedule is exhausted, milestones fire every _MILESTONE_NOTIFY_MINS
# minutes.  Set MILESTONE_NOTIFY_MINS=0 to disable all milestone messages.
_FIXED_MILESTONE_MINS: list[int] = [1, 5, 10, 20, 30, 45, 60]
_MILESTONE_NOTIFY_MINS = int(os.getenv("MILESTONE_NOTIFY_MINS", "30"))

# Warn in milestone messages when no tool call has arrived for this many minutes.
# Helps distinguish "Claude is writing a long plan" from "Claude is stuck".
_STALL_WARN_MINS = int(os.getenv("STALL_WARN_MINS", "5"))

# Number of recent tool calls to show in milestone messages.
_MILESTONE_HISTORY_SIZE = 5

# Regex patterns for in-channel commands (all require a leading ! to avoid
# accidental triggering when the user's message merely contains a keyword,
# and to avoid Slack intercepting /commands as native slash commands).
_WATCH_RE = re.compile(
    r"^!watch\s+(\S+)(?:\s+every\s+(\d+)s?)?", re.IGNORECASE
)
_MONITOR_PROC_RE = re.compile(r"^!monitor\s+(?:process\s+)?(\d+)", re.IGNORECASE)
_STOP_WATCHING_RE = re.compile(r"^!stop(?:\s+watching)?$", re.IGNORECASE)
_SHOW_MONITORS_RE = re.compile(r"^!monitors$", re.IGNORECASE)
_SEARCH_RE = re.compile(r"^!search\s+(.+)", re.IGNORECASE)
_HISTORY_RE = re.compile(r"^!history(?:\s+(\d+)\s+days?)?$", re.IGNORECASE)
_NEW_SESSION_RE = re.compile(r"^!new(?:[\s-]session)?(?:\s+(\w[\w-]*))?$", re.IGNORECASE)
_KILL_RE = re.compile(r"^!(kill|cancel|interrupt)$", re.IGNORECASE)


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

        self.thread_sessions: dict[str, str] = kwargs.get("thread_sessions", {})
        # Human-readable label optionally set via `!new session <name>`.
        # Keyed by the same thread_ts used in thread_sessions.
        self.thread_session_labels: dict[str, str] = kwargs.get("thread_session_labels", {})
        self.monitors: dict[str, Monitor] = {}

        # Reference to the currently-running query task; set in handle_message()
        # so that an in-channel "kill" command can cancel it mid-flight.
        self._active_query_task: asyncio.Task | None = None

        # ts of the "⏳ Thinking..." placeholder currently being updated.
        # Stored here so _shutdown() can update it on service restart.
        self._active_placeholder_ts: str | None = None
        self._active_reply_thread_ts: str | None = None

        # Set to True by orchestrator._shutdown() before cleanup so that
        # any in-flight SIGTERM retry in handle_message() exits immediately
        # instead of spawning a new subprocess and fighting with _shutdown()
        # for ownership of the placeholder message.
        self._shutting_down: bool = False

        # The most-recently-started user message.  Persisted to state.json so
        # that if the service is restarted mid-query the orchestrator can
        # automatically replay it instead of asking the user to resend.
        self._last_message: dict | None = kwargs.get("last_message", None)

        # Restore monitors saved from previous run
        for m in kwargs.get("monitors", []):
            try:
                mon = _create_monitor(
                    channel_id=self.channel_id,
                    monitor_type=m["monitor_type"],
                    target=m["target"],
                    poll_interval=m["poll_interval"],
                    post_fn=self._monitor_post,
                    cwd=self.cwd,
                    initial_offset=m.get("last_offset", 0),
                )
                self.monitors[mon.monitor_id] = mon
                self._log(f"MONITOR RESTORED: {m['monitor_type']} {m['target']} every {m['poll_interval']}s")
            except Exception as e:
                self._log(f"MONITOR RESTORE FAILED ({m.get('monitor_type')} {m.get('target')}): {e}")

        self._log_file = os.path.join(
            os.path.dirname(__file__), "logs", f"{channel_id}.log"
        )
        os.makedirs(os.path.dirname(self._log_file), exist_ok=True)

    # ── State persistence ─────────────────────────────────────────────────────

    async def _save_state(self) -> None:
        """Persist thread_sessions and monitor configs to state.json."""
        config = {
            "channel_id": self.channel_id,
            "channel_name": self.channel_name,
            "cwd": self.cwd,
            "profile": self.profile,
            "thread_sessions": self.thread_sessions,
            "thread_session_labels": self.thread_session_labels,
            "monitors": [
                {
                    "monitor_type": m.monitor_type,
                    "target": m.target,
                    "poll_interval": m.poll_interval,
                    "last_offset": m._last_offset,
                }
                for m in self.monitors.values()
            ],
            "last_message": self._last_message,
        }
        await set_agent(self.channel_id, config)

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

    async def _safe_update(self, ts: str, text: str, thread_ts: str | None = None) -> None:
        """Update a placeholder message; if that fails, post a new message instead."""
        try:
            await self._update(ts, text)
        except Exception as e:
            self._log(f"_safe_update failed ({e}), posting new message")
            try:
                await self._post(text, thread_ts)
            except Exception as e2:
                self._log(f"_safe_update fallback _post also failed: {e2}")

    async def _heartbeat_loop(
        self, placeholder_ts: str, progress: dict, thread_ts: str | None
    ) -> None:
        """Tick every _HEARTBEAT_INTERVAL_SECS to show the query is still alive.

        ``progress`` is a shared mutable dict updated by _run_query() as tool
        calls arrive.  Keys:
          last_tool       str|None  — name of the most-recent tool called
          last_detail     str       — short excerpt of its input
          tool_count      int       — total tool calls so far
          recent_thinking str       — last ~1000 chars of Claude's text output
          tool_history    list[dict]— last _MILESTONE_HISTORY_SIZE tool calls,
                                      each {"tool", "detail", "at"} where "at"
                                      is a monotonic timestamp
          last_tool_at    float     — monotonic time of last tool call

        Silent placeholder edits run every heartbeat interval.

        NEW milestone messages (real Slack notifications) fire on a progressive
        schedule: 5, 10, 20, 30, 45, 60 min from query start, then every
        _MILESTONE_NOTIFY_MINS min thereafter.  Set MILESTONE_NOTIFY_MINS=0 to
        disable all milestone messages.
        """
        query_start = time.monotonic()

        # Build milestone schedule: fixed marks for the first hour, then periodic.
        milestone_idx = 0
        next_milestone_at: float | None = None
        if _MILESTONE_NOTIFY_MINS > 0 and _FIXED_MILESTONE_MINS:
            next_milestone_at = query_start + _FIXED_MILESTONE_MINS[0] * 60

        while True:
            await asyncio.sleep(_HEARTBEAT_INTERVAL_SECS)
            now = time.monotonic()
            elapsed = now - query_start
            e_mins = int(elapsed // 60)
            e_secs = int(elapsed % 60)
            elapsed_str = f"{e_mins}m{e_secs:02d}s" if e_mins else f"{e_secs}s"

            tool_count = progress.get("tool_count", 0)
            last_tool = progress.get("last_tool")
            detail = progress.get("last_detail") or ""

            # Stall detection: two cases —
            #   (a) API hasn't sent a single token yet after _STALL_WARN_MINS min
            #   (b) Claude started responding but no tool call for _STALL_WARN_MINS min
            first_token_at = progress.get("first_token_at")
            last_tool_at = progress.get("last_tool_at", query_start)
            secs_since_tool = now - last_tool_at
            api_waiting = first_token_at is None and (now - query_start) >= _STALL_WARN_MINS * 60
            stalled = api_waiting or (tool_count > 0 and secs_since_tool >= _STALL_WARN_MINS * 60)

            # ── 1. Silent placeholder edit ────────────────────────────────────
            label = progress.get("label", "")
            label_str = f" [{label}]" if label else ""
            if api_waiting:
                status = f"⏳ Waiting for API…{label_str} {elapsed_str}"
            elif stalled:
                status = f"⏳ Working…{label_str} {elapsed_str} ⚠️"
            else:
                status = f"⏳ Working…{label_str} {elapsed_str}"
            # Append a compact tool-count badge — useful context, no noise.
            if tool_count:
                status += f" ({tool_count}🔧)"
            parts: list[str] = [status]
            try:
                await asyncio.wait_for(
                    self._update(placeholder_ts, " | ".join(parts)), timeout=5.0
                )
            except asyncio.TimeoutError:
                self._log("Heartbeat placeholder update timed out (5s); skipping tick")
            except Exception as e:
                self._log(f"Heartbeat placeholder update failed: {e}")

            # ── 2. Milestone: post a NEW message so the user gets notified ────
            if next_milestone_at is not None and now >= next_milestone_at:
                label = progress.get("label", "")
                label_str = f" [{label}]" if label else ""
                tc_badge = f" · {tool_count}🔧" if tool_count else ""
                header = f"⏰ *Still running{label_str} — {e_mins}m{e_secs:02d}s{tc_badge}*"
                if api_waiting:
                    wait_mins = int(elapsed // 60)
                    header += f"\n⚠️ No API response after {wait_mins}m — may be stuck"
                elif stalled:
                    stall_mins = int(secs_since_tool // 60)
                    header += f"\n⚠️ No activity for {stall_mins}m — may be stuck"
                lines: list[str] = [header, "`!kill` to stop · `!new session` to restart"]

                try:
                    await self._post("\n".join(lines), thread_ts)
                except Exception as e:
                    self._log(f"MILESTONE post failed: {e}")

                # Advance to next milestone
                milestone_idx += 1
                if milestone_idx < len(_FIXED_MILESTONE_MINS):
                    next_milestone_at = query_start + _FIXED_MILESTONE_MINS[milestone_idx] * 60
                elif _MILESTONE_NOTIFY_MINS > 0:
                    next_milestone_at = now + _MILESTONE_NOTIFY_MINS * 60
                else:
                    next_milestone_at = None  # schedule exhausted & periodic disabled

    # Slack rejects chat.update with msg_too_long when text exceeds ~40k chars,
    # but in practice mrkdwn rendering caps out much sooner. We chunk at 3800
    # chars to stay well within all limits.
    _SLACK_MAX_TEXT = 3800

    async def _send_response(
        self, placeholder_ts: str, text: str, thread_ts: str | None
    ) -> None:
        """Update placeholder with response text, posting overflow as thread replies."""
        limit = self._SLACK_MAX_TEXT
        if len(text) <= limit:
            try:
                await self._update(placeholder_ts, text)
            except Exception as e:
                # Last-ditch: if update still fails, post a new message instead
                self._log(f"_update failed ({e}), falling back to _post")
                await self._post(text, thread_ts)
            return

        # Split into pages and update/post each one
        pages = [text[i : i + limit] for i in range(0, len(text), limit)]
        n = len(pages)
        for idx, chunk in enumerate(pages):
            label = f"_(part {idx + 1}/{n})_\n\n" if n > 1 else ""
            body = label + chunk
            try:
                if idx == 0:
                    await self._update(placeholder_ts, body)
                else:
                    await self._post(body, thread_ts)
            except Exception as e:
                self._log(f"_send_response chunk {idx + 1}/{n} failed: {e}")
                if idx == 0:
                    # First chunk update failed — placeholder is still "⏳ Thinking…".
                    # Fall back to posting a brand-new message so it resolves.
                    try:
                        await self._post(body, thread_ts)
                    except Exception as e2:
                        self._log(f"_send_response chunk 1/{n} fallback _post also failed: {e2}")

    # ── Monitor post callback ─────────────────────────────────────────────────

    async def _monitor_post(self, channel_id: str, text: str) -> None:
        await self._post(f"🔭 *Monitor:* {text}")

    # ── In-channel command detection ──────────────────────────────────────────

    async def _try_handle_command(self, text: str, thread_ts: str | None) -> bool:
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

        m = _SEARCH_RE.match(text)
        if m:
            keyword = m.group(1).strip()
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
            days = int(m.group(1)) if m.group(1) else int(os.getenv("TRANSCRIPT_LOOKBACK_DAYS", "7"))
            await self._post(f"📜 Fetching last {days} days of history...", thread_ts)
            msgs = await fetch_transcript(self.slack_client, self.channel_id, days=days)
            summary_prompt = summarize_for_onboarding(msgs)
            await self.handle_message(summary_prompt, thread_ts, "system")
            return True

        m = _NEW_SESSION_RE.match(text)
        if m:
            label = (m.group(1) or "").strip()
            # Drop any existing session for this thread
            dropped = self.thread_sessions.pop(thread_ts or "", None)
            # Store or clear the label
            if label:
                self.thread_session_labels[thread_ts or ""] = label
            else:
                self.thread_session_labels.pop(thread_ts or "", None)
            asyncio.create_task(self._save_state())
            label_str = f" *({label})*" if label else ""
            msg = (
                f"🔄 Started a new Claude session{label_str}."
                if dropped
                else f"🔄 Starting fresh session{label_str}."
            )
            await self._post(msg, thread_ts)
            return True

        if _KILL_RE.match(text.strip()):
            task = self._active_query_task
            if task and not task.done():
                task.cancel()
                await self._post("🛑 Stopping current query…", thread_ts)
            else:
                await self._post("ℹ️ No query is currently running.", thread_ts)
            return True

        return False

    # ── Main message handler ──────────────────────────────────────────────────

    async def handle_message(self, text: str, thread_ts: str, user: str, reply_thread_ts: str | None = None) -> None:
        # 1. Check for in-channel commands first
        if user != "system" and await self._try_handle_command(text, reply_thread_ts):
            return

        # Persist the current message immediately so that if the service is
        # restarted before we finish, the orchestrator can auto-replay it.
        self._last_message = {
            "text": text,
            "thread_ts": thread_ts,
            "user": user,
            "reply_thread_ts": reply_thread_ts,
        }
        await self._save_state()

        # 2. Post placeholder (guard: if this fails we have no ts to update)
        try:
            placeholder = await self._post("⏳ Thinking...", reply_thread_ts)
            placeholder_ts = placeholder["ts"]
        except Exception as e:
            self._log(f"ERROR posting placeholder: {e}")
            return

        # Track placeholder so shutdown can clean it up if service restarts mid-query
        self._active_placeholder_ts = placeholder_ts
        self._active_reply_thread_ts = reply_thread_ts

        self._log(f"QUERY (thread={thread_ts}): {text[:120]}")

        profile = resolve_profile(self.profile)
        session_id = self.thread_sessions.get(thread_ts)
        session_label = self.thread_session_labels.get(thread_ts, "")

        # 3. Inject memory on new sessions
        system_prefix = ""
        if not session_id:
            memory_raw = await read_memory(self.cwd)
            if memory_raw:
                memory_trimmed = truncate_to_token_limit(
                    memory_raw, MEMORY_MAX_TOKENS
                )
                system_prefix = f"<agent_memory>\n{memory_trimmed}\n</agent_memory>\n\n"

        def _on_stderr(line: str) -> None:
            self._log(f"CLAUDE_STDERR: {line.rstrip()}")

        options = ClaudeAgentOptions(
            cwd=self.cwd,
            allowed_tools=profile["allowed_tools"],
            permission_mode=profile["permission_mode"],
            system_prompt=system_prefix + BASE_SYSTEM_PROMPT,
            stderr=_on_stderr,
            **({"resume": session_id} if session_id else {}),
        )

        # 4. Stream from Claude (retry without --resume if stale session)
        full_text = ""
        tools_used: list[str] = []
        # Shared mutable dict updated by _run_query(); read by _heartbeat_loop()
        # to show live activity rather than just a clock.
        progress: dict = {
            "label": session_label,
            "last_tool": None,
            "last_detail": "",
            "tool_count": 0,
            # Rolling window of Claude's text output (chain-of-thought between
            # tool calls); shown in milestone notifications so the user can
            # judge whether real progress is happening.
            "recent_thinking": "",
            # Chronological list of the last _MILESTONE_HISTORY_SIZE tool calls,
            # each {"tool": str, "detail": str, "at": float (monotonic)}.
            "tool_history": [],
            # Monotonic timestamp of the most-recent tool call; used by the
            # heartbeat to detect stalls (no activity for _STALL_WARN_MINS min).
            "last_tool_at": time.monotonic(),
            # Monotonic timestamp of the FIRST streaming token (text or tool) that
            # arrives from the API.  None until that moment so the heartbeat can
            # distinguish "still waiting for API to start responding" from
            # "Claude responded but has called no tools yet".
            "first_token_at": None,
        }

        async def _run_query(opts: ClaudeAgentOptions) -> None:
            nonlocal full_text, tools_used
            async for message in query(prompt=text, options=opts):
                if isinstance(message, SystemMessage) and message.subtype == "init":
                    new_session_id = message.data.get("session_id")
                    if new_session_id:
                        self.thread_sessions[thread_ts] = new_session_id
                        asyncio.create_task(self._save_state())

                if isinstance(message, ResultMessage):
                    if message.result:
                        full_text = message.result
                elif isinstance(message, AssistantMessage):
                    for block in message.content or []:
                        if isinstance(block, ToolUseBlock):
                            if block.name not in tools_used:
                                tools_used.append(block.name)
                            # Compute detail string first so we can store it in history.
                            inp = block.input or {}
                            if block.name == "Task":
                                raw = inp.get("description") or ""
                                detail = raw[:60] + ("…" if len(raw) > 60 else "")
                            elif block.name == "Bash":
                                raw = inp.get("command") or ""
                                detail = raw[:55] + ("…" if len(raw) > 55 else "")
                            elif block.name in ("Read", "Write", "Edit", "NotebookEdit"):
                                fp = inp.get("file_path") or inp.get("path") or ""
                                detail = ("…" + fp[-47:]) if len(fp) > 47 else fp
                            elif block.name in ("Glob", "Grep"):
                                raw = inp.get("pattern") or ""
                                detail = raw[:55] + ("…" if len(raw) > 55 else "")
                            else:
                                detail = ""
                            # Update live progress so heartbeat can show activity.
                            _now = time.monotonic()
                            if progress["first_token_at"] is None:
                                progress["first_token_at"] = _now
                            progress["tool_count"] += 1
                            progress["last_tool"] = block.name
                            progress["last_detail"] = detail
                            progress["last_tool_at"] = _now
                            # Append to rolling history (newest last; capped at limit).
                            progress["tool_history"].append(
                                {"tool": block.name, "detail": detail, "at": _now}
                            )
                            if len(progress["tool_history"]) > _MILESTONE_HISTORY_SIZE:
                                progress["tool_history"].pop(0)
                        elif isinstance(block, TextBlock):
                            # Capture chain-of-thought text Claude emits between tool
                            # calls; milestone notifications show this so the user can
                            # judge whether real progress is happening.
                            txt = block.text or ""
                            if txt.strip():
                                if progress["first_token_at"] is None:
                                    progress["first_token_at"] = time.monotonic()
                                combined = (progress["recent_thinking"] + " " + txt).strip()
                                progress["recent_thinking"] = (
                                    combined[-1000:] if len(combined) > 1000 else combined
                                )

        # ── Helper: run a query task and wait with full cancellation support ──

        async def _run_and_wait(opts: ClaudeAgentOptions) -> str | None:
            """Run _run_query as a cancellable Task; returns an error string or
            None on success.  Stores the task in self._active_query_task so the
            in-channel ``kill`` command can cancel it at any time.

            Returns:
              None            – success, full_text is populated
              "timeout"       – timed out
              "cancelled"     – user killed it (partial result may be in full_text)
              "error:<msg>"   – unexpected exception
            """
            task = asyncio.create_task(_run_query(opts))
            self._active_query_task = task
            done, _ = await asyncio.wait({task}, timeout=_QUERY_TIMEOUT_SECS)

            if not done:
                # Timed out — cancel the stalled task and clean up
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
                return "timeout"

            if task.cancelled():
                return "cancelled"

            exc = task.exception()
            if exc is not None:
                return f"error:{exc}"

            return None  # success

        # Heartbeat: keep updating the placeholder so the user (and Slack)
        # know the query is still alive.  Cancelled in the finally block.
        heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(placeholder_ts, progress, reply_thread_ts)
        )

        try:
            result = await _run_and_wait(options)

            if result == "timeout":
                self._log(f"TIMEOUT: query exceeded {_QUERY_TIMEOUT_SECS}s")
                await self._safe_update(
                    placeholder_ts,
                    f"⏱️ Query timed out after {_QUERY_TIMEOUT_SECS // 60}m. "
                    "The Claude subprocess may still be running in the background. "
                    "Try asking again, or `/new session` to start fresh.",
                    reply_thread_ts,
                )
                return

            if result == "cancelled":
                self._log("QUERY CANCELLED by user")
                partial = full_text.strip()
                if partial:
                    await self._safe_update(
                        placeholder_ts,
                        f"🛑 *Stopped by user.*\n\n{partial[: self._SLACK_MAX_TEXT]}",
                        reply_thread_ts,
                    )
                else:
                    await self._safe_update(
                        placeholder_ts,
                        "🛑 Query stopped by user (no output captured yet).",
                        reply_thread_ts,
                    )
                return

            if result is not None:
                # Some exception — check for stale session first
                exc_str = result[len("error:"):]
                if session_id and "exit code: 1" in exc_str:
                    # Stale session — drop it and retry as a fresh session.
                    # IMPORTANT: system_prefix was built at the top of handle_message
                    # based on `not session_id` — i.e. it is "" here because the
                    # original call had a session.  For the fresh session we need to
                    # load memory afresh so the new Claude process has full context.
                    self._log(f"STALE SESSION {session_id[:8]}, retrying fresh")
                    self.thread_sessions.pop(thread_ts, None)
                    fresh_memory_raw = await read_memory(self.cwd)
                    fresh_prefix = ""
                    if fresh_memory_raw:
                        fresh_memory_trimmed = truncate_to_token_limit(
                            fresh_memory_raw, MEMORY_MAX_TOKENS
                        )
                        fresh_prefix = f"<agent_memory>\n{fresh_memory_trimmed}\n</agent_memory>\n\n"
                    fresh_opts = ClaudeAgentOptions(
                        cwd=self.cwd,
                        allowed_tools=profile["allowed_tools"],
                        permission_mode=profile["permission_mode"],
                        system_prompt=fresh_prefix + BASE_SYSTEM_PROMPT,
                        stderr=_on_stderr,
                    )
                    result2 = await _run_and_wait(fresh_opts)

                    if result2 == "timeout":
                        self._log(f"TIMEOUT: fresh-session query exceeded {_QUERY_TIMEOUT_SECS}s")
                        await self._safe_update(
                            placeholder_ts,
                            f"⏱️ Query timed out after {_QUERY_TIMEOUT_SECS // 60}m. "
                            "Try again or `/new session`.",
                            reply_thread_ts,
                        )
                        return

                    if result2 == "cancelled":
                        self._log("FRESH QUERY CANCELLED by user")
                        partial = full_text.strip()
                        msg = (
                            f"🛑 *Stopped by user.*\n\n{partial[: self._SLACK_MAX_TEXT]}"
                            if partial
                            else "🛑 Query stopped by user (no output captured yet)."
                        )
                        await self._safe_update(placeholder_ts, msg, reply_thread_ts)
                        return

                    if result2 is not None:
                        exc_str2 = result2[len("error:"):]
                        await self._safe_update(
                            placeholder_ts, f"❌ Error: {exc_str2}", reply_thread_ts
                        )
                        self._log(f"ERROR: {exc_str2}")
                        return
                    # else: fresh query succeeded — fall through to response build

                elif "-15" in exc_str or "sigterm" in exc_str.lower():
                    # Claude subprocess was SIGTERM'd (OOM kill, system signal, etc.)
                    if self._shutting_down:
                        # The WHOLE SERVICE is restarting — _shutdown() will update
                        # the placeholder with "⚠️ Agent restarted".  Don't attempt
                        # a retry here; any new subprocess would be killed immediately
                        # and we'd race with _shutdown() for the placeholder.
                        self._log("SIGTERM during service shutdown, skipping retry")
                        return

                    # Standalone subprocess kill (OOM, admin signal, etc.) —
                    # the service is still alive, so retry with the same session.
                    self._log(f"SIGTERM (-15) detected, retrying automatically: {exc_str[:120]}")
                    await self._safe_update(
                        placeholder_ts,
                        "⚡ Process was interrupted (SIGTERM). Retrying…",
                        reply_thread_ts,
                    )
                    # Reset accumulators so the retry starts clean.
                    full_text = ""
                    tools_used.clear()
                    progress.update({
                        "last_tool": None,
                        "last_detail": "",
                        "tool_count": 0,
                        "recent_thinking": "",
                        "tool_history": [],
                        "last_tool_at": time.monotonic(),
                        "first_token_at": None,
                    })
                    result2 = await _run_and_wait(options)  # same opts, same session

                    if result2 == "timeout":
                        self._log(f"TIMEOUT: SIGTERM-retry query exceeded {_QUERY_TIMEOUT_SECS}s")
                        await self._safe_update(
                            placeholder_ts,
                            f"⏱️ Query timed out after {_QUERY_TIMEOUT_SECS // 60}m. "
                            "Try again or `/new session`.",
                            reply_thread_ts,
                        )
                        return

                    if result2 == "cancelled":
                        self._log("SIGTERM-RETRY CANCELLED by user")
                        partial = full_text.strip()
                        msg = (
                            f"🛑 *Stopped by user.*\n\n{partial[: self._SLACK_MAX_TEXT]}"
                            if partial
                            else "🛑 Query stopped by user (no output captured yet)."
                        )
                        await self._safe_update(placeholder_ts, msg, reply_thread_ts)
                        return

                    if result2 is not None:
                        exc_str2 = result2[len("error:"):]
                        await self._safe_update(
                            placeholder_ts, f"❌ Error after retry: {exc_str2}", reply_thread_ts
                        )
                        self._log(f"ERROR after SIGTERM retry: {exc_str2}")
                        return
                    # else: retry succeeded — fall through to response build

                else:
                    await self._safe_update(
                        placeholder_ts, f"❌ Error: {exc_str}", reply_thread_ts
                    )
                    self._log(f"ERROR: {exc_str}")
                    return

        finally:
            # Always cancel the heartbeat, whether we return early or continue.
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
            self._active_query_task = None
            self._active_placeholder_ts = None
            self._active_reply_thread_ts = None
            # On normal completion clear the saved message so it isn't
            # replayed on the next startup.  During a shutdown _shutting_down
            # is True and we intentionally leave _last_message set so the
            # orchestrator can replay it after the service comes back up.
            if not self._shutting_down:
                self._last_message = None
                await self._save_state()

        # 5. Build response
        if not full_text.strip():
            full_text = "_(no response)_"

        response = full_text
        if tools_used:
            response += f"\n\n_Tools used: {', '.join(tools_used)}_"

        # Use _send_response so long replies are chunked and the placeholder
        # is always resolved (no more "⏳ Thinking..." stuck forever).
        await self._send_response(placeholder_ts, response, reply_thread_ts)
        session_display = self.thread_sessions.get(thread_ts, "new")[:8]
        self._log(
            f"DONE: {len(full_text)} chars, tools={tools_used}, session={session_display}"
        )

    # ── Monitor management ────────────────────────────────────────────────────

    async def start_monitor(
        self, target: str, monitor_type: str, poll_interval: int
    ) -> str:
        monitor = _create_monitor(
            channel_id=self.channel_id,
            monitor_type=monitor_type,
            target=target,
            poll_interval=poll_interval,
            post_fn=self._monitor_post,
            cwd=self.cwd,
        )
        self.monitors[monitor.monitor_id] = monitor
        self._log(f"MONITOR START: {monitor_type} {target} every {poll_interval}s (id={monitor.monitor_id})")
        asyncio.create_task(self._save_state())
        return monitor.monitor_id

    async def stop_monitor(self, monitor_id: str) -> bool:
        monitor = self.monitors.pop(monitor_id, None)
        if monitor and monitor.task:
            monitor.task.cancel()
            self._log(f"MONITOR STOP: {monitor_id}")
            asyncio.create_task(self._save_state())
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
