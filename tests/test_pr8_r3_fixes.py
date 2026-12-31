"""Regression tests for the third reviewer pass on PR #8."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.environ.setdefault("BOT_TOKEN", "dummy-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

import discord
discord.Bot.run = lambda self, token, *a, **k: None
import main
import commands.blackjack as bj
import commands.blackjack_pvp as pvp
import commands.server_bank as sb
from utils.blackjack_recovery import (
    refund_persisted_pvp_games,
    _read_pvp_state,
    _write_pvp_state,
)

DM = main.SakuraDataManager


class CrashBetweenSteps(BaseException):
    pass


def fresh_dm(tmp=None):
    dm = DM.__new__(DM)
    if tmp is None:
        tmp = tempfile.mkdtemp()
    for n in ["economy_dir", "config_dir", "data_dir", "game_state_dir", "bot_state_dir", "player_data_dir"]:
        setattr(dm, n, tmp)
    dm.db_path = os.path.join(tmp, "x.db")
    dm._balance_lock = asyncio.Lock()
    dm._save_lock = asyncio.Lock()
    dm._io_lock = threading.Lock()
    dm.is_backing_up = False
    dm.balance = {}
    dm.pvp_active_games = {}
    dm.last_save_results = {}
    dm.server_vault = {}
    dm.personal_bank = {}
    dm.credit = {}
    dm.blackjack_data = {}
    dm.invalid_bet_count = {}
    dm.bot_status = {}
    dm.dm_messages = {}
    dm.fishingbackpack = {}
    dm.user_config = {}
    dm.guild_config = {}
    dm.notify_cache = {"air": {}, "weather": {}}
    return dm, tmp


def clear_prot(tmp):
    for p in list(DM._protected_json_files):
        if p.startswith(os.path.abspath(tmp)):
            DM._protected_json_files.discard(p)
            DM._protected_corrupt_copies.pop(p, None)


def inter(uid=111, gid=999):
    i = MagicMock()
    i.respond = None
    i.user = MagicMock(id=uid, name=f"u{uid}", display_name=f"u{uid}", mention=f"<@{uid}>")
    i.guild = MagicMock(id=gid, name="g", owner_id=1)
    i.response = MagicMock()
    i.response.defer = AsyncMock()
    i.response.send_message = AsyncMock()
    i.response.edit_message = AsyncMock()
    i.response.is_done = MagicMock(return_value=False)
    i.followup = MagicMock()
    i.followup.send = AsyncMock()
    i.edit_original_response = AsyncMock()
    i.original_response = AsyncMock(return_value=MagicMock())
    return i


def ctx(uid=111, gid=999):
    c = MagicMock()
    c.author = MagicMock(id=uid, name=f"u{uid}", display_name=f"u{uid}", mention=f"<@{uid}>")
    c.author.display_avatar = MagicMock(url="https://e/a.png")
    c.user = c.author
    c.guild = MagicMock(id=gid, name="g", owner_id=1)
    c.respond = AsyncMock()
    c.defer = AsyncMock()
    c.followup = MagicMock()
    c.followup.send = AsyncMock()
    c.interaction = MagicMock()
    c.interaction.original_response = AsyncMock(return_value=MagicMock())
    return c


def member(uid):
    m = MagicMock(id=uid, name=f"u{uid}", display_name=f"u{uid}", mention=f"<@{uid}>", bot=False)
    m.display_avatar = MagicMock(url="https://e/a.png")
    return m


def text_of(mock_obj):
    out = []
    for call in mock_obj.call_args_list:
        for a in call.args:
            out.append(str(a))
        for v in call.kwargs.values():
            if isinstance(v, discord.Embed):
                out.append(f"{v.title} {v.description}")
            else:
                out.append(str(v))
    return "\n".join(out)


def reload_disk(tmp):
    pvp.pvp_manager.active_games.clear()
    pvp.pvp_manager.player_in_game.clear()
    pvp.pvp_manager.pending_challenges.clear()
    dm2, _ = fresh_dm(tmp)
    raw = DM._load_json(os.path.join(tmp, "balance.json"))
    emb = raw.pop("_pvp_active_games", None)
    dm2.balance = raw
    dm2.pvp_active_games = emb if isinstance(emb, dict) else {}
    return dm2


async def test_c1_c2_c3_c4_pvp_conservation():
    # C1: crash before start save
    dm, tmp = fresh_dm()
    dm.balance = {"999": {"111": 1000.0, "222": 1000.0}}
    await dm.save_all_async()
    bot = MagicMock(data_manager=dm)
    cog = pvp.BlackjackPVP(bot)
    pvp.pvp_manager.active_games.clear(); pvp.pvp_manager.player_in_game.clear(); pvp.pvp_manager.pending_challenges.clear()
    key = pvp.pvp_manager.create_challenge("999", "111", "222", 100.0)
    cv = pvp.ChallengeView(cog, key, member(111), member(222), 100.0)
    async def crash_save(): raise CrashBetweenSteps()
    dm.save_all_async = crash_save
    try:
        await cv.start_pvp_game(inter(222))
    except CrashBetweenSteps:
        pass
    dm2 = reload_disk(tmp)
    assert await refund_persisted_pvp_games(dm2) == 0
    assert dm2.balance["999"] == {"111": 1000.0, "222": 1000.0}
    clear_prot(tmp)

    # C2: crash between settle save and Discord edit
    dm, tmp = fresh_dm()
    dm.balance = {"999": {"111": 1000.0, "222": 1000.0}}
    await dm.save_all_async()
    bot = MagicMock(data_manager=dm)
    cog = pvp.BlackjackPVP(bot)
    key = pvp.pvp_manager.create_challenge("999", "111", "222", 100.0)
    cv = pvp.ChallengeView(cog, key, member(111), member(222), 100.0)
    assert await cv.start_pvp_game(inter(222)) is True
    game = pvp.pvp_manager.active_games["999:111:222"]
    gv = pvp.PVPGameView(cog, game, "999", member(111), member(222), game.game_key)
    i = inter(111)
    async def crash_edit(*a, **k): raise CrashBetweenSteps()
    i.edit_original_response = crash_edit
    try:
        await gv.end_game(i, "111", "player1_win")
    except CrashBetweenSteps:
        pass
    dm2 = reload_disk(tmp)
    assert await refund_persisted_pvp_games(dm2) == 0
    assert dm2.balance["999"] == {"111": 1100.0, "222": 900.0}
    clear_prot(tmp)

    # C3: settle save fails then later save succeeds
    dm, tmp = fresh_dm()
    dm.balance = {"999": {"111": 1000.0, "222": 1000.0}}
    await dm.save_all_async()
    bot = MagicMock(data_manager=dm)
    cog = pvp.BlackjackPVP(bot)
    key = pvp.pvp_manager.create_challenge("999", "111", "222", 100.0)
    cv = pvp.ChallengeView(cog, key, member(111), member(222), 100.0)
    assert await cv.start_pvp_game(inter(222)) is True
    game = pvp.pvp_manager.active_games["999:111:222"]
    gv = pvp.PVPGameView(cog, game, "999", member(111), member(222), game.game_key)
    orig_save = dm.save_all_async
    dm.save_all_async = AsyncMock(return_value=False)
    await gv.end_game(inter(111), "111", "player1_win")
    dm.save_all_async = orig_save
    await dm.save_all_async()
    dm2 = reload_disk(tmp)
    assert await refund_persisted_pvp_games(dm2) == 0
    assert dm2.balance["999"] == {"111": 1100.0, "222": 900.0}
    clear_prot(tmp)

    # C4: startup refund when notify_cache.json is protected
    dm, tmp = fresh_dm()
    dm.balance = {"999": {"111": 1000.0, "222": 1000.0}}
    await dm.save_all_async()
    bot = MagicMock(data_manager=dm)
    cog = pvp.BlackjackPVP(bot)
    key = pvp.pvp_manager.create_challenge("999", "111", "222", 100.0)
    cv = pvp.ChallengeView(cog, key, member(111), member(222), 100.0)
    assert await cv.start_pvp_game(inter(222)) is True
    nc_path = os.path.join(tmp, "notify_cache.json")
    open(nc_path, "w").write("{bad")
    dm2 = reload_disk(tmp)
    dm2.notify_cache = DM._load_json(nc_path, {"air": {}, "weather": {}})
    assert await refund_persisted_pvp_games(dm2) == 0
    assert json.load(open(os.path.join(tmp, "balance.json")))["999"] == {"111": 900.0, "222": 900.0}
    json.dump({"air": {}, "weather": {}}, open(nc_path, "w"))
    clear_prot(tmp)
    dm3 = reload_disk(tmp)
    assert await refund_persisted_pvp_games(dm3) == 1
    assert dm3.balance["999"] == {"111": 1000.0, "222": 1000.0}
    clear_prot(tmp)


async def test_m1_overdue_check_skips_when_corrupt():
    dm, tmp = fresh_dm()
    p = os.path.join(tmp, "balance.json")
    open(p, "w").write("{bad")
    dm.balance = DM._load_json(p)
    bot = MagicMock(data_manager=dm)
    bot.get_guild = MagicMock(return_value=MagicMock(id=999))
    cog = sb.ServerBank.__new__(sb.ServerBank)
    cog.bot = bot
    cog.data_manager = dm
    cog.tz = ZoneInfo("Asia/Taipei")
    old_due = (datetime.now(cog.tz) - timedelta(days=40)).isoformat()
    dm.personal_bank = {"999": {"111": {"balance": 500.0, "loan": {"amount": 100.0, "interest_rate": 0.1, "repaid": False, "due_date": old_due, "last_penalty_cycle": 0}}}}
    await cog.check_overdue_loans.coro(cog)
    # Loan untouched because economy data is corrupted
    assert dm.personal_bank["999"]["111"]["loan"] is not None
    assert dm.personal_bank["999"]["111"]["balance"] == 500.0
    clear_prot(tmp)


async def test_m2_solo_retry_refund_on_blackjack_command():
    dm, tmp = fresh_dm()
    dm.balance = {"999": {"111": 500.0}}
    dm.blackjack_data = {"999": {"111": {"game_status": "ongoing", "actual_bet": 40.0, "game_id": "orphan-id"}}}
    bot = MagicMock(data_manager=dm)
    cog = bj.Blackjack(bot)
    c = ctx(111, 999)
    await cog.blackjack.callback(cog, c, 10.0)
    assert dm.balance["999"]["111"] == 540.0
    assert dm.blackjack_data["999"]["111"]["game_status"] == "ended"
    assert "40.00" in text_of(c.followup.send)


async def test_m3_corrupt_pvp_file_and_start_save_fail():
    # Unreadable legacy pvp_active_games.json -> .corrupt copy, protected, not overwritten
    dm, tmp = fresh_dm()
    p = os.path.join(tmp, "pvp_active_games.json")
    open(p, "w").write("{bad_pvp")
    _read_pvp_state(dm)
    assert DM.economy_data_corrupted()
    assert ".corrupt." in DM.protected_files_report()
    assert _write_pvp_state(dm, {"x": 1}) is False
    assert open(p).read() == "{bad_pvp"
    clear_prot(tmp)

    # Start save fails -> game cancelled, refunded, and MINOR 4 when refund save also fails
    dm, tmp = fresh_dm()
    dm.balance = {"999": {"111": 1000.0, "222": 1000.0}}
    bot = MagicMock(data_manager=dm)
    cog = pvp.BlackjackPVP(bot)
    pvp.pvp_manager.active_games.clear(); pvp.pvp_manager.player_in_game.clear(); pvp.pvp_manager.pending_challenges.clear()
    key = pvp.pvp_manager.create_challenge("999", "111", "222", 100.0)
    cv = pvp.ChallengeView(cog, key, member(111), member(222), 100.0)
    dm.save_all_async = AsyncMock(return_value=False)
    i = inter(222)
    assert await cv.start_pvp_game(i) is False
    assert dm.balance["999"] == {"111": 1000.0, "222": 1000.0}
    assert not pvp.pvp_manager.active_games
    msg = text_of(i.followup.send)
    assert "已退還雙方賭注" not in msg, msg
    assert "保存失敗" in msg, msg


async def test_minor1_on_ready_dm_retry():
    import events.on_ready as on_ready_mod
    dm, tmp = fresh_dm()
    p = os.path.join(tmp, "balance.json")
    open(p, "w").write("{bad")
    dm.balance = DM._load_json(p)
    orig_author = os.environ.get("AUTHOR_ID")
    os.environ["AUTHOR_ID"] = "777"
    try:
        owner = MagicMock()
        owner.send = AsyncMock(side_effect=[RuntimeError("network blip"), None, None])
        bot = MagicMock()
        bot.data_manager = dm
        bot._data_integrity_dm_sent = False
        bot.get_user = MagicMock(return_value=owner)
        bot.change_presence = AsyncMock()
        bot.user = MagicMock(id=1, name="Yuyuko")
        bot.guilds = []
        bot.start_time = 0.0
        cog = on_ready_mod.SakuraAwakening(bot)
        # First on_ready: DM fails -> flag remains False
        await cog.on_ready()
        assert bot._data_integrity_dm_sent is False
        assert owner.send.call_count == 1
        # Second on_ready (reconnect): retries DM and succeeds -> flag becomes True
        await cog.on_ready()
        assert bot._data_integrity_dm_sent is True
        assert owner.send.call_count == 2
        # Third on_ready: does not re-send
        await cog.on_ready()
        assert owner.send.call_count == 2
    finally:
        if orig_author is None:
            os.environ.pop("AUTHOR_ID", None)
        else:
            os.environ["AUTHOR_ID"] = orig_author
        clear_prot(tmp)


async def test_minor3_solo_timeout_save_fail():
    dm, tmp = fresh_dm()
    dm.balance = {"999": {"111": 900.0}}
    dm.blackjack_data = {"999": {"111": {"game_status": "ongoing", "actual_bet": 100.0, "game_id": "g1"}}}
    dm.save_all_async = AsyncMock(return_value=False)
    v = bj.BlackjackButtons(bj.BlackjackGame(), dm, "999", "111")
    v.message = MagicMock()
    v.message.edit = AsyncMock()
    await v.on_timeout()
    assert dm.balance["999"]["111"] == 900.0
    assert dm.blackjack_data["999"]["111"]["game_status"] == "ongoing"
    txt = text_of(v.message.edit)
    assert "退還你的實際賭注" not in txt
    assert "保存失敗" in txt


async def test_minor2_save_failure_messages():
    import commands.addmoney as addmoney_mod
    import commands.removemoney as removemoney_mod
    import commands.shop as shop_mod
    import commands.fish as fish_mod
    import commands.reset_job as reset_job_mod

    dm, tmp = fresh_dm()
    dm.save_all_async = AsyncMock(return_value=False)
    bot = MagicMock(data_manager=dm)
    bot.user = MagicMock(id=99999, display_avatar=MagicMock(url="x"))
    orig_am = addmoney_mod.AUTHOR_ID
    orig_rm = removemoney_mod.AUTHOR_ID
    addmoney_mod.AUTHOR_ID = 111
    removemoney_mod.AUTHOR_ID = 111
    try:
        # addmoney
        am = addmoney_mod.EconomyAdmin(bot)
        c = ctx(111, 999)
        await am.addmoney.callback(am, c, member(222), "50")
        assert "保存失敗" in text_of(c.respond) and "悄悄增加" not in text_of(c.respond)

        # setmoney
        c = ctx(111, 999)
        await am.setmoney.callback(am, c, member(222), "50")
        assert "保存失敗" in text_of(c.respond) and "已設置" not in text_of(c.respond)

        # removemoney
        rm = removemoney_mod.RemoveMoney(bot)
        c = ctx(111, 999)
        await rm.removemoney.callback(rm, c, member(222), "10")
        assert "保存失敗" in text_of(c.respond) and "飄散" not in text_of(c.respond)

        # shop eat
        dm.user_config = {"999": {"111": {"backpack": [{"name": "糰子"}], "stamina": 5, "max_stamina": 20}}}
        scog = shop_mod.Shop.__new__(shop_mod.Shop)
        scog.data_manager = dm
        v = shop_mod.UseOrBackpackView({"name": "糰子", "Stamina": 5}, 1, scog, "999", "111")
        i = inter(111, 999)
        await v.eat.callback(i)
        assert "保存失敗" in text_of(i.followup.send) and "享用美味" not in text_of(i.followup.send)

        # fish save
        fcog = MagicMock(TIMEZONE=timezone(timedelta(hours=8)))
        fv = fish_mod.FishingButtons(111, {"name": "櫻花魚", "rarity": "common", "size": 1.0}, [], "rod", dm, fcog, "無職業", "無副職")
        save_btn = next(ch for ch in fv.children if "保存" in (ch.label or ""))
        i = inter(111, 999)
        await save_btn.callback(i)
        assert "保存失敗" in text_of(i.followup.send)
        assert save_btn.label != "✅ 已封存"

        # reset_job
        dm.user_config = {"999": {"111": {"job": "廚師"}}}
        rcog = MagicMock(data_manager=dm)
        rv = reset_job_mod.ConfirmResetView(rcog, ctx(111, 999), "999", "111", "廚師")
        i = inter(111, 999)
        await rv.confirm.callback(i)
        assert "保存失敗" in text_of(i.followup.send) and "飄散" not in text_of(i.followup.send)
    finally:
        addmoney_mod.AUTHOR_ID = orig_am
        removemoney_mod.AUTHOR_ID = orig_rm


async def main_():
    await test_c1_c2_c3_c4_pvp_conservation()
    await test_m1_overdue_check_skips_when_corrupt()
    await test_m2_solo_retry_refund_on_blackjack_command()
    await test_m3_corrupt_pvp_file_and_start_save_fail()
    await test_minor1_on_ready_dm_retry()
    await test_minor3_solo_timeout_save_fail()
    await test_minor2_save_failure_messages()
    print("PR8_R3_FIXES_OK")


if __name__ == "__main__":
    asyncio.run(main_())
