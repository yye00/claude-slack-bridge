import os
from datetime import datetime, timezone

import aiofiles


def _memory_path(cwd: str) -> str:
    return os.path.join(cwd, ".claude-memory", "MEMORY.md")


async def read_memory(cwd: str) -> str:
    path = _memory_path(cwd)
    if not os.path.exists(path):
        return ""
    async with aiofiles.open(path, "r") as f:
        return await f.read()


async def append_memory(cwd: str, content: str) -> None:
    path = _memory_path(cwd)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry = f"\n## Session {ts}\n{content.strip()}\n"
    async with aiofiles.open(path, "a") as f:
        await f.write(entry)


async def clear_memory(cwd: str) -> None:
    path = _memory_path(cwd)
    if os.path.exists(path):
        async with aiofiles.open(path, "w") as f:
            await f.write("")


async def truncate_to_token_limit(content: str, max_tokens: int) -> str:
    """Keep the most recent content within max_tokens (heuristic: 1 token ≈ 4 chars)."""
    max_chars = max_tokens * 4
    if len(content) <= max_chars:
        return content
    # Keep the most recent portion
    return content[-max_chars:]
