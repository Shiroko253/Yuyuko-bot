"""Regression tests for the second reviewer pass on PR #8."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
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
DM = main.SakuraDataManager

MSG = "經濟系統資料異常，已暫停使用，請通知管理員～"


def fresh_dm():
    dm = DM.__new__(DM)
    tmp = tempfile.mkdtemp()
    for n in ["economy_dir", "config_dir", "data_dir", "game_state_dir", "bot_state_dir", "player_data_dir"]:
        setattr(dm, n, tmp)
    dm.db_path = os.path.join(tmp, "x.db")
    dm._balance_lock = asyncio.Lock()
    dm._save_lock = asyncio.Lock()
    dm._io_lock = __import__("threading").Lock()
    dm.is_backing_up = False
    dm.balance = {}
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
    dm.notify_cache = {}
    return dm, tmp


def inter(uid=111, gid=999):
    i = MagicMock()
    i.user = MagicMock(id=uid, name="u", display_name="u", mention=f"<@{uid}>")
    i.guild = MagicMock(id=gid, name="g", owner_id=1)
    i.respond = None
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
    c.author = MagicMock(id=uid, name="u", display_name="u", mention=f"<@{uid}>")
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


def replies(mock_obj):
    out = []
    for call in mock_obj.call_args_list:
        out.extend(str(a) for a in call.args)
        out.extend(str(v) for v in call.kwargs.values())
    return out


def corrupt_balance(dm):
    p = os.path.join(dm.economy_dir, "balance.json")
    with open(p, "w") as f:
        f.write("{bad")
    DM._protected_json_files.discard(os.path.abspath(p))
    dm.balance = DM._load_json(p)
    return p


def clear_protection(dm):
    for n in os.listdir(dm.economy_dir):
        DM._protected_json_files.discard(os.path.abspath(os.path.join(dm.economy_dir, n)))
    DM._protected_json_files.discard(os.path.abspath(os.path.join(dm.player_data_dir, "user_config.yml")))


async def test_corrupt_gate_blocks_buy():
    import commands.shop as shop
    dm, tmp = fresh_dm()
    p = corrupt_balance(dm)
    dm.balance["999"] = {"111": 1000.0}
    cog = shop.Shop.__new__(shop.Shop)
    cog.data_manager = dm
    v = shop.ConfirmBuyView(ctx(), {"name": "糰子", "Stamina": 5}, 1, 100.0, dm, cog, "999", "111")
    i = inter()
    await v.confirm.callback(i)
    assert dm.balance["999"]["111"] == 1000.0, dm.balance
    assert not os.path.exists(os.path.join(dm.player_data_dir, "user_config.yml"))
    msgs = replies(i.response.send_message) + replies(i.followup.send)
    assert any(MSG in m for m in msgs), msgs
    assert not any("購買成功" in m for m in msgs)
    assert open(p).read() == "{bad"
    clear_protection(dm)


async def test_corrupt_yaml_protected():
    dm, tmp = fresh_dm()
    p = os.path.join(dm.player_data_dir, "user_config.yml")
    with open(p, "w") as f:
        f.write("a: [unclosed\n")
    DM._protected_json_files.discard(os.path.abspath(p))
    dm.user_config = DM._load_yaml(p)
    assert DM.economy_data_corrupted()
    assert DM._save_yaml(p, {"x": 1}) is False
    assert open(p).read().startswith("a: [unclosed")
    assert ".corrupt." in dm.protected_files_report()
    clear_protection(dm)


async def test_refund_not_ended_when_save_fails():
    from utils.blackjack_recovery import refund_ongoing_solo_games
    dm, tmp = fresh_dm()
    corrupt_balance(dm)
    dm.blackjack_data = {"999": {"111": {"game_status": "ongoing", "actual_bet": 30.0}}}
    n = await refund_ongoing_solo_games(dm)
    assert n == 0
    assert dm.blackjack_data["999"]["111"]["game_status"] == "ongoing"
    bj_path = os.path.join(dm.game_state_dir, "blackjack.json")
    if os.path.exists(bj_path):
        assert json.load(open(bj_path))["999"]["111"]["game_status"] == "ongoing"
    clear_protection(dm)
    n = await refund_ongoing_solo_games(dm)
    assert n == 1
    assert dm.balance["999"]["111"] == 30.0
    assert dm.blackjack_data["999"]["111"]["game_status"] == "ended"


async def test_pvp_persisted_refund_once():
    from utils.blackjack_recovery import record_pvp_game, refund_persisted_pvp_games, refund_active_pvp_games
    import commands.blackjack_pvp as pvp
    dm, tmp = fresh_dm()
    dm.balance = {"999": {"111": 0.0, "222": 0.0}}
    pvp.pvp_manager.active_games.clear()
    pvp.pvp_manager.player_in_game.clear()
    g = pvp.pvp_manager.start_game("999", "111", "222", 100.0)
    record_pvp_game(dm, g)
    # simulate crash: memory games disappear
    pvp.pvp_manager.active_games.clear()
    pvp.pvp_manager.player_in_game.clear()
    assert await refund_persisted_pvp_games(dm) == 1
    assert dm.balance["999"] == {"111": 100.0, "222": 100.0}
    assert await refund_persisted_pvp_games(dm) == 0
    assert dm.balance["999"] == {"111": 100.0, "222": 100.0}

    # shutdown refund clears the record, so startup does not refund again
    g = pvp.pvp_manager.start_game("999", "111", "222", 50.0)
    record_pvp_game(dm, g)
    await refund_active_pvp_games(dm)
    assert dm.balance["999"] == {"111": 150.0, "222": 150.0}
    assert await refund_persisted_pvp_games(dm) == 0
    assert dm.balance["999"] == {"111": 150.0, "222": 150.0}


async def test_fish_repeat_does_not_duplicate():
    import commands.fish as fish
    dm, tmp = fresh_dm()
    cog = MagicMock()
    cog.TIMEZONE = timezone(timedelta(hours=8))
    view = fish.FishingButtons(111, {"name": "櫻花魚", "rarity": "common", "size": 1.0}, [], "rod", dm, cog, "無職業", "無副職")
    save_btn = next(c for c in view.children if "保存" in (c.label or ""))
    rep_btn = next(c for c in view.children if "再釣" in (c.label or ""))
    cog.generate_fish_data = MagicMock(return_value={"name": "新魚", "rarity": "common", "size": 2.0})
    cog.create_fishing_embed = MagicMock(return_value=discord.Embed())
    await save_btn.callback(inter())
    await rep_btn.callback(inter())
    await save_btn.callback(inter())
    fishes = dm.fishingbackpack["111"]["999"]["fishes"]
    assert len(fishes) == 1, fishes


async def test_pvp_rollback_clears_blacklist():
    import commands.blackjack_pvp as pvp
    import commands.server_bank as sb
    dm, tmp = fresh_dm()
    bot = MagicMock()
    bot.data_manager = dm
    bank = sb.ServerBank.__new__(sb.ServerBank)
    bank.bot = bot
    bank.data_manager = dm
    bank.tz = ZoneInfo("Asia/Taipei")
    bot.get_cog = MagicMock(return_value=bank)
    cog = pvp.BlackjackPVP(bot)
    gid, uid = "999", "222"
    dm.balance = {gid: {"111": 1000.0, uid: 0.0}}
    dm.server_vault = {gid: {"vault": {"total": 1000.0}, "blacklist": []}}
    dm.credit = {gid: {uid: {"score": 2}}}
    dm.personal_bank = {gid: {uid: {"balance": 0.0, "loan": {"amount": 50.0, "interest_rate": 0.1, "repaid": False, "due_date": (datetime.now(bank.tz) + timedelta(days=3)).isoformat(), "last_penalty_cycle": 0}}}}
    pvp.pvp_manager.pending_challenges.clear()
    key = pvp.pvp_manager.create_challenge(gid, "111", uid, 100.0)
    cv = pvp.ChallengeView(cog, key, MagicMock(id=111, display_name="c", mention="c"), MagicMock(id=222, display_name="o", mention="o"), 100.0)
    lv = pvp.LoanConfirmView(cog, cv, inter(222), 100.0)
    pvp.pvp_manager.pending_challenges.clear()
    await lv.confirm_loan.callback(inter(222))
    assert dm.credit[gid][uid]["score"] == 2
    assert uid not in dm.server_vault[gid]["blacklist"], dm.server_vault[gid]["blacklist"]


async def test_bank_missing_balance_key():
    import commands.server_bank as sb
    dm, tmp = fresh_dm()
    bot = MagicMock()
    bot.data_manager = dm
    bot.user = MagicMock(display_avatar=MagicMock(url="x"))
    cog = sb.ServerBank(bot)
    cog.check_overdue_loans.cancel()
    gid, uid = "999", "111"
    dm.balance[gid] = {uid: 100.0}
    dm.personal_bank[gid] = {uid: {"loan": None}}
    dm.server_vault[gid] = {"vault": {"total": 100.0}}
    await cog.server_bank.callback(cog, ctx())
    view = sb.BankButtonsView(cog, ctx(), gid, uid, has_loan=False)
    m = sb.DepositModal(cog, gid, uid, view)
    m.children[0]._value = "10"; m.children[0].value = "10"
    await m.callback(inter())
    assert dm.personal_bank[gid][uid]["balance"] == 10.0, dm.personal_bank[gid][uid]
    assert dm.balance[gid][uid] == 90.0


async def main_():
    await test_corrupt_gate_blocks_buy()
    await test_corrupt_yaml_protected()
    await test_refund_not_ended_when_save_fails()
    await test_pvp_persisted_refund_once()
    await test_fish_repeat_does_not_duplicate()
    await test_pvp_rollback_clears_blacklist()
    await test_bank_missing_balance_key()
    print("PR8_R2_FIXES_OK")


if __name__ == "__main__":
    asyncio.run(main_())
