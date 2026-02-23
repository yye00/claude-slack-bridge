import asyncio
import json
import os

STATE_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "state.json")
_lock = asyncio.Lock()


async def _read() -> dict:
    if not os.path.exists(STATE_FILE):
        return {"agents": {}}
    with open(STATE_FILE) as f:
        return json.load(f)


async def _write(data: dict) -> None:
    with open(STATE_FILE, "w") as f:
        json.dump(data, f, indent=2)


async def get_agents() -> dict:
    async with _lock:
        data = await _read()
        return data.get("agents", {})


async def get_agent(channel_id: str) -> dict | None:
    async with _lock:
        data = await _read()
        return data.get("agents", {}).get(channel_id)


async def set_agent(channel_id: str, config: dict) -> None:
    async with _lock:
        data = await _read()
        data.setdefault("agents", {})[channel_id] = config
        await _write(data)


async def remove_agent(channel_id: str) -> None:
    async with _lock:
        data = await _read()
        if channel_id in data.get("agents", {}):
            data["agents"].pop(channel_id)
            await _write(data)
