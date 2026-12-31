"""Close aiohttp sessions cleanly before bot shutdown or process restart."""

from __future__ import annotations

import asyncio
import gc
import logging
import traceback
from typing import Any, Iterable, Optional, Set

import aiohttp

logger = logging.getLogger("SakuraBot.AiohttpCleanup")

# aiohttp needs a short yield so SSL/TCP transports actually finish closing.
CONNECTOR_SHUTDOWN_WAIT = 0.25
_SESSION_TRACKING_INSTALLED = False


def _install_session_origin_tracker() -> None:
    """Tag each ClientSession with its creation site for leak diagnostics."""
    global _SESSION_TRACKING_INSTALLED
    if _SESSION_TRACKING_INSTALLED:
        return

    original_init = aiohttp.ClientSession.__init__

    def tracked_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        try:
            stack = traceback.extract_stack()[:-1]
            origin = "unknown"
            for frame in reversed(stack):
                if "aiohttp_cleanup.py" not in frame.filename and "site-packages/aiohttp" not in frame.filename:
                    origin = f"{frame.filename}:{frame.lineno} ({frame.name})"
                    break
            setattr(self, "_sakura_origin", origin)
        except Exception:
            pass

    aiohttp.ClientSession.__init__ = tracked_init
    _SESSION_TRACKING_INSTALLED = True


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


def _cancel_cog_tasks(bot: Any) -> None:
    """Stop Cog background loops so they cannot recreate sessions during shutdown."""
    for cog in (getattr(bot, "cogs", {}) or {}).values():
        for name, attr in vars(type(cog)).items():
            if callable(getattr(attr, "is_running", None)) and callable(getattr(attr, "cancel", None)):
                loop_obj = getattr(cog, name, None)
                if loop_obj is not None and loop_obj.is_running():
                    loop_obj.cancel()


async def _sweep_remaining_sessions(exclude: Optional[Set[int]] = None) -> int:
    """Close any ClientSession still alive (optionally excluding Pycord's own HTTP session)."""
    excluded_ids = exclude or set()
    closed = 0
    for obj in list(gc.get_objects()):
        if isinstance(obj, aiohttp.ClientSession) and not obj.closed and id(obj) not in excluded_ids:
            origin = getattr(obj, "_sakura_origin", "unknown")
            logger.info("強制關閉殘留 aiohttp ClientSession（來源: %s）", origin)
            await close_client_session(obj)
            closed += 1
    return closed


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
    _cancel_cog_tasks(bot)
    closed = 0
    for cog in (getattr(bot, "cogs", {}) or {}).values():
        closer = getattr(cog, "close_http_session", None)
        if callable(closer):
            try:
                session_before = getattr(cog, "session", None)
                was_open = isinstance(session_before, aiohttp.ClientSession) and not session_before.closed
                result = closer()
                if asyncio.iscoroutine(result):
                    await result
                    # 只計算原本存在且尚未關閉的 session
                    if was_open:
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
    _install_session_origin_tracker()
    if getattr(bot, "_aiohttp_close_hook_installed", False):
        return

    original_close = bot.close

    async def close_with_session_cleanup(*args, **kwargs):
        bot._is_shutting_down = True
        # 關機前退還進行中的單人與 PVP 21 點實際賭注，然後保存
        dm = getattr(bot, "data_manager", None)
        if dm is not None:
            try:
                from utils.blackjack_recovery import refund_ongoing_solo_games, refund_active_pvp_games
                await refund_ongoing_solo_games(dm)
                await refund_active_pvp_games(dm)
            except Exception as e:
                logger.warning("關機退還 21 點賭注失敗: %s", e)
        await close_bot_http_sessions(bot, wait=0)

        # 在 original_close() 觸發 bot.run() 取消任務之前，先掃掉所有非 Pycord HTTP 的殘留 session
        http_client = getattr(bot, "http", None)
        pycord_session = getattr(http_client, "_HTTPClient__session", None) if http_client else None
        exclude_ids = {id(pycord_session)} if pycord_session is not None else set()
        await _sweep_remaining_sessions(exclude=exclude_ids)
        await asyncio.sleep(CONNECTOR_SHUTDOWN_WAIT)

        try:
            result = original_close(*args, **kwargs)
            if asyncio.iscoroutine(result):
                await result
        finally:
            try:
                await _sweep_remaining_sessions()
                await asyncio.sleep(CONNECTOR_SHUTDOWN_WAIT)
            except asyncio.CancelledError:
                pass

    bot.close = close_with_session_cleanup
    bot._aiohttp_close_hook_installed = True
