"""Close aiohttp sessions cleanly before bot shutdown or process restart."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Iterable, Optional

import aiohttp

logger = logging.getLogger("SakuraBot.AiohttpCleanup")

# aiohttp needs a short yield so SSL/TCP transports actually finish closing.
CONNECTOR_SHUTDOWN_WAIT = 0.25


async def close_client_session(session: Optional[aiohttp.ClientSession]) -> None:
    """Close one ClientSession and wait for its connector to settle."""
    if session is None or session.closed:
        return
    try:
        await session.close()
    except Exception as e:
        logger.warning("關閉 aiohttp ClientSession 失敗: %s", e)
    await asyncio.sleep(0)


def schedule_close_session(session: Optional[aiohttp.ClientSession], loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
    """Best-effort close from a synchronous cog_unload hook."""
    if session is None or session.closed:
        return
    try:
        running_loop = loop or asyncio.get_running_loop()
    except RuntimeError:
        running_loop = loop
    if running_loop is None or running_loop.is_closed():
        return
    running_loop.create_task(close_client_session(session))


def _iter_cog_sessions(bot: Any) -> Iterable[aiohttp.ClientSession]:
    cogs = getattr(bot, "cogs", {}) or {}
    seen: set[int] = set()
    for cog in cogs.values():
        session = getattr(cog, "session", None)
        if isinstance(session, aiohttp.ClientSession) and id(session) not in seen:
            seen.add(id(session))
            yield session
        extra_sessions = getattr(cog, "sessions", None)
        if extra_sessions:
            for extra in extra_sessions:
                if isinstance(extra, aiohttp.ClientSession) and id(extra) not in seen:
                    seen.add(id(extra))
                    yield extra


async def close_bot_http_sessions(bot: Any, *, wait: float = CONNECTOR_SHUTDOWN_WAIT) -> int:
    """Close every Cog-held aiohttp session and wait for connectors to drop."""
    closed = 0
    for cog in (getattr(bot, "cogs", {}) or {}).values():
        closer = getattr(cog, "close_http_session", None)
        if callable(closer):
            try:
                result = closer()
                if asyncio.iscoroutine(result):
                    await result
                    closed += 1
                    continue
            except Exception as e:
                logger.warning("Cog %s close_http_session 失敗: %s", type(cog).__name__, e)

    for session in list(_iter_cog_sessions(bot)):
        if not session.closed:
            await close_client_session(session)
            closed += 1

    if wait > 0:
        await asyncio.sleep(wait)
    logger.info("已關閉 %s 個 Cog aiohttp session", closed)
    return closed


def install_bot_close_hook(bot: Any) -> None:
    """Ensure bot.close() always drains Cog sessions before Pycord tears down HTTP."""
    if getattr(bot, "_aiohttp_close_hook_installed", False):
        return

    original_close = bot.close

    async def close_with_session_cleanup(*args, **kwargs):
        await close_bot_http_sessions(bot)
        result = original_close(*args, **kwargs)
        if asyncio.iscoroutine(result):
            await result
        await asyncio.sleep(CONNECTOR_SHUTDOWN_WAIT)

    bot.close = close_with_session_cleanup
    bot._aiohttp_close_hook_installed = True
