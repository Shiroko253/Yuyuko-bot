"""Verify Cog aiohttp sessions close cleanly across restart/shutdown lifecycle."""

from __future__ import annotations

import asyncio
import gc
import io
import logging
import os
import sys
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("BOT_TOKEN", "dummy-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")


class _WarningCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record.getMessage())


async def _exercise_lifecycle() -> None:
    import aiohttp
    from aiohttp import web
    import discord
    from utils.aiohttp_cleanup import (
        _cancel_cog_tasks,
        _sweep_remaining_sessions,
        close_bot_http_sessions,
        install_bot_close_hook,
    )

    async def handle(_request):
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    sockets = site._server.sockets  # type: ignore[attr-defined]
    port = sockets[0].getsockname()[1]
    url = f"http://127.0.0.1:{port}/"

    intents = discord.Intents.none()
    bot = discord.Bot(intents=intents)
    install_bot_close_hook(bot)

    # Load the same Cog set the bot uses, without connecting to Discord.
    original_run = discord.Bot.run
    discord.Bot.run = lambda self, token, *a, **k: None
    try:
        import main  # noqa: F401  # loads extensions onto main.bot
    finally:
        discord.Bot.run = original_run

    live_bot = main.bot
    install_bot_close_hook(live_bot)

    air = live_bot.get_cog("AirQualityMonitor")
    weather = live_bot.get_cog("WeatherMonitor")
    drift = live_bot.get_cog("SakuraDrift")
    assert air and weather and drift, "必要的 HTTP Cog 未載入"

    air_session = await air.get_session()
    weather_session = await weather.get_session()
    if drift.session is None or drift.session.closed:
        drift.session = aiohttp.ClientSession()
    drift_session = drift.session

    # Startup/hourly loops must be cancelled before sessions are closed,
    # otherwise they can recreate a ClientSession during shutdown.
    assert air.check_air.is_running()
    assert weather.weather_task.is_running()
    _cancel_cog_tasks(live_bot)
    await asyncio.sleep(0)
    assert not air.check_air.is_running()
    assert not weather.weather_task.is_running()

    # Open real connectors so an unclean shutdown would emit Unclosed connector.
    for session in (air_session, weather_session, drift_session):
        async with session.get(url) as resp:
            assert resp.status == 200
            await resp.read()

    # Temporary sessions used by restart/shutdown/feedback must also close cleanly.
    async with aiohttp.ClientSession() as temp:
        async with temp.get(url) as resp:
            await resp.read()
    await asyncio.sleep(0)

    # Simulate /restart: set the flag, then close without execv in the command.
    restart_cog = live_bot.get_cog("RestartCog")
    assert restart_cog is not None
    live_bot._should_restart = False

    class _DummyResponse:
        def is_done(self):
            return True

    class _DummyUser:
        def __init__(self, user_id):
            self.id = user_id
            self.name = "tester"
            self.display_avatar = type("A", (), {"url": "https://example.com/a.png"})()

    class _DummyCtx:
        def __init__(self, bot, user_id):
            self.bot = bot
            self.user = _DummyUser(user_id)
            self.response = _DummyResponse()

        async def respond(self, *args, **kwargs):
            return None

        async def followup_send(self, *args, **kwargs):
            return None

    import commands.restart as restart_mod
    original_author = restart_mod.AUTHOR_ID
    restart_mod.AUTHOR_ID = 1
    try:
        ctx = _DummyCtx(live_bot, 1)
        # Avoid a real Discord close during the flag check; restore afterwards.
        original_close = live_bot.close

        async def _fake_close(*args, **kwargs):
            return None

        live_bot.close = _fake_close
        live_bot.data_manager.save_all_async = _fake_close
        live_bot._connection.user = _DummyUser(999)
        await restart_cog.restart(ctx)
        assert live_bot._should_restart is True
        live_bot.close = original_close
    finally:
        restart_mod.AUTHOR_ID = original_author

    # A stray session not attached to a Cog must still be swept.
    stray = aiohttp.ClientSession()
    async with stray.get(url) as resp:
        await resp.read()
    swept = await _sweep_remaining_sessions()
    assert stray.closed
    assert swept >= 1

    # Recreate Cog sessions if the restart flag test did not close them.
    if air.session is None or air.session.closed:
        air_session = await air.get_session()
        async with air_session.get(url) as resp:
            await resp.read()
    if weather.session is None or weather.session.closed:
        weather_session = await weather.get_session()
        async with weather_session.get(url) as resp:
            await resp.read()
    if drift.session is None or drift.session.closed:
        drift.session = aiohttp.ClientSession()
        drift_session = drift.session
        async with drift_session.get(url) as resp:
            await resp.read()

    # Simulate /restart and /shutdown close path.
    await live_bot.close()
    await close_bot_http_sessions(live_bot)
    await _sweep_remaining_sessions()

    assert air_session.closed
    assert weather_session.closed
    assert drift_session.closed

    await runner.cleanup()
    await asyncio.sleep(0.25)


def main() -> None:
    capture = _WarningCapture()
    aiohttp_logger = logging.getLogger("aiohttp")
    asyncio_logger = logging.getLogger("asyncio")
    aiohttp_logger.addHandler(capture)
    asyncio_logger.addHandler(capture)
    aiohttp_logger.setLevel(logging.WARNING)
    asyncio_logger.setLevel(logging.WARNING)

    stderr = io.StringIO()
    old_stderr = sys.stderr
    sys.stderr = stderr
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            asyncio.run(_exercise_lifecycle())
            gc.collect()
    finally:
        sys.stderr = old_stderr
        aiohttp_logger.removeHandler(capture)
        asyncio_logger.removeHandler(capture)

    combined = "\n".join(capture.records) + "\n" + stderr.getvalue()
    combined += "\n".join(str(item.message) for item in caught)
    leaks = [
        line for line in combined.splitlines()
        if "Unclosed client session" in line or "Unclosed connector" in line
    ]
    if leaks:
        raise SystemExit("偵測到未關閉的 aiohttp 資源:\n" + "\n".join(leaks))
    print("AIOHTTP_CLEANUP_OK")


if __name__ == "__main__":
    main()
