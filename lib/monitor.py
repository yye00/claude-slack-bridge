import asyncio
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable

from claude_agent_sdk import ClaudeAgentOptions, query

MONITOR_SYSTEM_PROMPT = (
    "You are a monitoring agent. Assess the provided output and decide if it is "
    "significant enough to report to the user. If yes, write a brief human-readable "
    "summary. If no, respond with exactly: SKIP"
)

QUIET_PERIOD_SECS = 60


@dataclass
class Monitor:
    monitor_id: str
    channel_id: str
    monitor_type: str        # "logfile" | "process"
    target: str              # file path or PID string
    poll_interval: int       # seconds
    post_fn: Callable        # async fn(channel_id, text) -> None
    task: asyncio.Task | None = field(default=None, init=False, repr=False)
    _last_offset: int = field(default=0, init=False, repr=False)
    _last_post_ts: float = field(default=0.0, init=False, repr=False)
    _first_poll: bool = field(default=True, init=False, repr=False)


def _make_monitor_id() -> str:
    return str(uuid.uuid4())[:8]


async def _assess_with_claude(content: str, cwd: str) -> str:
    """Single-turn Claude assessment of monitor output."""
    full_text = ""
    options = ClaudeAgentOptions(
        cwd=cwd,
        allowed_tools=[],
        permission_mode="default",
        system_prompt=MONITOR_SYSTEM_PROMPT,
        max_turns=1,
    )
    async for message in query(
        prompt=f"New output:\n\n{content[:4000]}",
        options=options,
    ):
        if hasattr(message, "content"):
            for block in message.content or []:
                if hasattr(block, "type") and block.type == "text":
                    full_text += block.text
    return full_text.strip()


async def _run_logfile_monitor(monitor: Monitor, cwd: str) -> None:
    """Poll a log file for new lines and assess significance."""
    while True:
        try:
            await asyncio.sleep(monitor.poll_interval)

            if not os.path.exists(monitor.target):
                continue

            size = os.path.getsize(monitor.target)
            if size <= monitor._last_offset:
                monitor._last_offset = size  # handle truncation
                continue

            with open(monitor.target, "rb") as f:
                f.seek(monitor._last_offset)
                new_bytes = f.read(size - monitor._last_offset)
            monitor._last_offset = size

            new_content = new_bytes.decode("utf-8", errors="replace")
            if not new_content.strip():
                continue

            now = time.time()
            has_error = any(
                kw in new_content for kw in ("ERROR", "CRITICAL")
            )
            force_post = monitor._first_poll or has_error
            monitor._first_poll = False

            if force_post or (now - monitor._last_post_ts >= QUIET_PERIOD_SECS):
                assessment = await _assess_with_claude(new_content, cwd)
                if assessment.upper() != "SKIP" or force_post:
                    text = assessment if assessment.upper() != "SKIP" else f"*Monitor update* ({monitor.target}):\n```\n{new_content[:500]}\n```"
                    await monitor.post_fn(monitor.channel_id, text)
                    monitor._last_post_ts = now

        except asyncio.CancelledError:
            return
        except Exception as e:
            await monitor.post_fn(
                monitor.channel_id,
                f"⚠️ Monitor error ({monitor.target}): {e}",
            )
            await asyncio.sleep(monitor.poll_interval)


async def _run_process_monitor(monitor: Monitor, cwd: str) -> None:
    """Poll a PID and report on exit or anomalies."""
    while True:
        try:
            await asyncio.sleep(monitor.poll_interval)

            pid = int(monitor.target)
            alive = os.path.exists(f"/proc/{pid}")
            now = time.time()

            if monitor._first_poll:
                monitor._first_poll = False
                if alive:
                    await monitor.post_fn(
                        monitor.channel_id,
                        f"🔍 Now monitoring process PID {pid}.",
                    )
                    monitor._last_post_ts = now
                else:
                    await monitor.post_fn(
                        monitor.channel_id,
                        f"⚠️ Process PID {pid} is not running.",
                    )
                continue

            if not alive:
                await monitor.post_fn(
                    monitor.channel_id,
                    f"🛑 Process PID {pid} has exited.",
                )
                return  # Stop monitoring — process is gone

        except asyncio.CancelledError:
            return
        except Exception as e:
            await monitor.post_fn(
                monitor.channel_id,
                f"⚠️ Process monitor error (PID {monitor.target}): {e}",
            )
            await asyncio.sleep(monitor.poll_interval)


def start_monitor(
    channel_id: str,
    monitor_type: str,
    target: str,
    poll_interval: int,
    post_fn: Callable,
    cwd: str,
    initial_offset: int = 0,
) -> Monitor:
    """Create and start a monitor asyncio.Task. Returns the Monitor."""
    monitor = Monitor(
        monitor_id=_make_monitor_id(),
        channel_id=channel_id,
        monitor_type=monitor_type,
        target=target,
        poll_interval=poll_interval,
        post_fn=post_fn,
    )
    monitor._last_offset = initial_offset
    if monitor_type == "logfile":
        coro = _run_logfile_monitor(monitor, cwd)
    elif monitor_type == "process":
        coro = _run_process_monitor(monitor, cwd)
    else:
        raise ValueError(f"Unknown monitor_type: {monitor_type}")
    monitor.task = asyncio.create_task(coro)
    return monitor
