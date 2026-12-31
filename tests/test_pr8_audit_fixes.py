"""Regression tests for the full PR #8 audit fixes not covered by the repro probe."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("BOT_TOKEN", "dummy-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")
os.environ["AUTHOR_ID"] = "42"


def interaction(uid=111, gid=999):
    inter = MagicMock()
    inter.user = MagicMock(id=uid, name="u", display_name="u", mention=f"<@{uid}>")
    inter.guild = MagicMock(id=gid, name="g", owner_id=1)
    inter.response = MagicMock()
    inter.response.defer = AsyncMock()
    inter.response.send_message = AsyncMock()
    inter.response.edit_message = AsyncMock()
    inter.response.is_done = MagicMock(return_value=False)
    inter.followup = MagicMock()
    inter.followup.send = AsyncMock()
    inter.edit_original_response = AsyncMock()
    inter.original_response = AsyncMock(return_value=MagicMock())
    return inter


class DM:
    def __init__(self, tmp):
        self.economy_dir = tmp
        self.config_dir = tmp
        self.balance_lock = asyncio.Lock()
        self.is_backing_up = False
        self.balance = {}
        self.server_vault = {}
        self.personal_bank = {}
        self.credit = {}
        self.blackjack_data = {}
        self.fishingbackpack = {}
        self.user_config = {}

    async def check_backup_status(self, ctx, name):
        return not self.is_backing_up

    async def check_economy_enabled(self, ctx, name):
        return True

    async def save_all_async(self):
        return True

    def _load_json(self, path, default=None):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {} if default is None else default

    def _save_json(self, path, data):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return True


async def test_fish_save_once():
    import commands.fish as fish
    dm = DM(tempfile.mkdtemp())
    cog = MagicMock()
    from datetime import timezone, timedelta as _td
    cog.TIMEZONE = timezone(_td(hours=8))
    view = fish.FishingButtons(111, {"name": "櫻花魚", "rarity": "common", "size": 1.0}, [], "rod", dm, cog, "無職業", "無副職")
    button = next(c for c in view.children if "保存" in (c.label or ""))
    await asyncio.gather(button.callback(interaction()), button.callback(interaction()))
    fishes = dm.fishingbackpack["111"]["999"]["fishes"]
    assert len(fishes) == 1, fishes
    view._saved = False  # repeat_fishing resets this
    await button.callback(interaction())
    assert len(dm.fishingbackpack["111"]["999"]["fishes"]) == 2


async def test_corrupt_json_protected():
    import discord
    original_run = discord.Bot.run
    discord.Bot.run = lambda self, token, *a, **k: None
    try:
        import main
    finally:
        discord.Bot.run = original_run
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "balance.json")
    with open(path, "w", encoding="utf-8") as f:
        f.write("{not json")
    loaded = main.SakuraDataManager._load_json(path, {})
    assert loaded == {}
    copies = [n for n in os.listdir(tmp) if n.startswith("balance.json.corrupt.")]
    assert copies, os.listdir(tmp)
    ok = main.SakuraDataManager._save_json(path, {})
    assert ok is False
    with open(path, encoding="utf-8") as f:
        assert f.read() == "{not json"
    good = os.path.join(tmp, "ok.json")
    assert main.SakuraDataManager._save_json(good, {"a": 1}) is True


async def test_refunds():
    from utils.blackjack_recovery import refund_ongoing_solo_games, refund_active_pvp_games
    import commands.blackjack_pvp as pvp
    dm = DM(tempfile.mkdtemp())
    dm.balance = {"999": {"111": 10.0, "222": 5.0}}
    dm.blackjack_data = {"999": {"111": {"game_status": "ongoing", "actual_bet": 30.0}}}
    n = await refund_ongoing_solo_games(dm)
    assert n == 1
    assert dm.balance["999"]["111"] == 40.0
    assert dm.blackjack_data["999"]["111"]["game_status"] == "ended"
    assert await refund_ongoing_solo_games(dm) == 0
    assert dm.balance["999"]["111"] == 40.0

    game = pvp.pvp_manager.start_game("999", "111", "222", 100.0)
    game.actual_bet_p1 = 300.0
    game.actual_bet_p2 = 100.0
    n = await refund_active_pvp_games(dm)
    assert n == 1
    assert dm.balance["999"]["111"] == 340.0
    assert dm.balance["999"]["222"] == 105.0
    assert await refund_active_pvp_games(dm) == 0


async def test_transactions_lock():
    from utils.transactions import append_transaction
    tmp = tempfile.mkdtemp()
    dm = DM(tmp)
    await asyncio.gather(*[append_transaction(dm, "999", {"n": i}) for i in range(20)])
    with open(os.path.join(tmp, "transactions.json"), encoding="utf-8") as f:
        data = json.load(f)
    assert len(data["999"]) == 20, len(data["999"])


async def test_shop_quantity_cap():
    import commands.shop as shop
    assert shop.MAX_QUANTITY == 999


async def test_credit_work_and_time_clear_blacklist():
    import commands.credit as cred
    dm = DM(tempfile.mkdtemp())
    bot = MagicMock()
    bot.data_manager = dm
    c = cred.Credit(bot)
    dm.credit = {"999": {"111": {"score": 0}}}
    dm.server_vault = {"999": {"blacklist": ["111"]}}
    await c.recover_on_work("999", "111", "漁夫")
    assert dm.credit["999"]["111"]["score"] == 1
    assert "111" not in dm.server_vault["999"]["blacklist"]

    dm.credit = {"999": {"222": {"score": 0}}}
    dm.server_vault = {"999": {"blacklist": ["222"]}}
    await c.try_time_recovery("999", "222")
    assert dm.credit["999"]["222"]["score"] == 1
    assert "222" not in dm.server_vault["999"]["blacklist"]


async def main():
    await test_fish_save_once()
    await test_corrupt_json_protected()
    await test_refunds()
    await test_transactions_lock()
    await test_shop_quantity_cap()
    await test_credit_work_and_time_clear_blacklist()
    print("PR8_AUDIT_FIXES_OK")


if __name__ == "__main__":
    asyncio.run(main())
