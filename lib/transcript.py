import asyncio
from datetime import datetime, timedelta, timezone

from slack_sdk.errors import SlackApiError


async def fetch_transcript(
    client,
    channel_id: str,
    days: int = 7,
    keyword: str | None = None,
) -> list[dict]:
    """Fetch up to `days` days of channel history with cursor pagination and backoff."""
    oldest = str(
        (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
    )
    messages = []
    cursor = None
    backoff = 1

    while True:
        try:
            kwargs = dict(channel=channel_id, oldest=oldest, limit=200)
            if cursor:
                kwargs["cursor"] = cursor
            resp = await client.conversations_history(**kwargs)
            messages.extend(resp.get("messages", []))
            meta = resp.get("response_metadata", {})
            cursor = meta.get("next_cursor")
            if not cursor:
                break
            backoff = 1  # reset on success
        except SlackApiError as e:
            if e.response.get("error") == "ratelimited":
                retry_after = int(e.response.headers.get("Retry-After", backoff))
                await asyncio.sleep(retry_after)
                backoff = min(backoff * 2, 60)
            else:
                raise

    # Oldest first
    messages.reverse()

    if keyword:
        kw = keyword.lower()
        messages = [m for m in messages if kw in m.get("text", "").lower()]

    return [
        {
            "text": m.get("text", ""),
            "ts": m.get("ts", ""),
            "user": m.get("user", m.get("bot_id", "unknown")),
            "thread_ts": m.get("thread_ts"),
        }
        for m in messages
    ]


def summarize_for_onboarding(messages: list[dict]) -> str:
    """Format messages into a transcript string, truncated to ~8000 tokens."""
    MAX_CHARS = 8000 * 4
    lines = []
    for m in messages:
        ts_human = datetime.fromtimestamp(
            float(m["ts"]), tz=timezone.utc
        ).strftime("%Y-%m-%d %H:%M UTC")
        lines.append(f"[{ts_human}] {m['user']}: {m['text']}")

    transcript = "\n".join(lines)
    if len(transcript) > MAX_CHARS:
        # Truncate oldest first
        transcript = transcript[-MAX_CHARS:]

    header = (
        "Summarize the key topics, decisions, and ongoing work in this channel "
        "based on the following conversation history:\n\n"
    )
    return header + transcript
