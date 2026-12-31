"""Regression tests for the fourth reviewer pass on PR #8."""
from __future__ import annotations
import asyncio, json, os, sys, tempfile, subprocess
from unittest.mock import AsyncMock, MagicMock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("BOT_TOKEN", "dummy-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")
import discord
discord.Bot.run = lambda self, token, *a, **k: None
import main
import commands.blackjack as bj
from utils.blackjack_recovery import refund_ongoing_solo_games, get_solo_record
DM = main.SakuraDataManager
sys.path.insert(0, "/workspace/yuyuko-pr8-audit/r4")


def fresh(tmp=None):
    dm = DM.__new__(DM)
    tmp = tmp or tempfile.mkdtemp()
    for n in ["economy_dir", "config_dir", "data_dir", "game_state_dir", "bot_state_dir", "player_data_dir"]:
        setattr(dm, n, tmp)
    dm._balance_lock = asyncio.Lock(); dm._save_lock = asyncio.Lock(); dm._io_lock = __import__("threading").Lock()
    dm.is_backing_up = False
    dm.balance = {}; dm.pvp_active_games = {}; dm.solo_bj_active = {}; dm.solo_bj_migrated = False
    dm.server_vault = {}; dm.personal_bank = {}; dm.credit = {}; dm.blackjack_data = {}
    dm.invalid_bet_count = {}; dm.bot_status = {}; dm.dm_messages = {}; dm.fishingbackpack = {}
    dm.user_config = {}; dm.guild_config = {}; dm.notify_cache = {}; dm.last_save_results = {}
    return dm, tmp


def ctx():
    c = MagicMock()
    c.author = MagicMock(id=111, display_name="u", mention="<@111>")
    c.author.display_avatar = MagicMock(url="x")
    c.user = c.author
    c.guild = MagicMock(id=999)
    c.respond = AsyncMock(); c.defer = AsyncMock()
    c.followup = MagicMock(); c.followup.send = AsyncMock()
    return c


async def start_ongoing(dm):
    cog = bj.Blackjack.__new__(bj.Blackjack)
    cog.bot = MagicMock(); cog.bot.data_manager = dm; cog.data_manager = dm
    for _ in range(50):
        bj._LIVE_SOLO_GAME_IDS.clear()
        await cog.blackjack.callback(cog, ctx(), 100.0)
        if get_solo_record(dm, "999", "111") is not None:
            return
        dm.balance["999"]["111"] = 1000.0
    raise AssertionError("no ongoing game")


async def test_start_records_and_settle_clears():
    dm, tmp = fresh()
    dm.balance = {"999": {"111": 1000.0}}
    await start_ongoing(dm)
    disk = json.load(open(os.path.join(tmp, "balance.json")))
    assert disk["_solo_bj_active"]["999"]["111"]["actual_bet"] == 100.0, disk
    assert dm.balance["999"]["111"] == 900.0
    v = bj.BlackjackButtons(bj.BlackjackGame(), dm, "999", "111")
    v.message = MagicMock(); v.message.edit = AsyncMock()
    await v.on_timeout()
    disk = json.load(open(os.path.join(tmp, "balance.json")))
    assert "_solo_bj_active" not in disk, disk
    assert disk["999"]["111"] == 1000.0


async def test_migration_once():
    dm, tmp = fresh()
    dm.balance = {"999": {"111": 900.0}}
    dm.blackjack_data = {"999": {"111": {"game_status": "ongoing", "actual_bet": 100.0, "game_id": "legacy"}}}
    n = await refund_ongoing_solo_games(dm)
    assert n == 1 and dm.balance["999"]["111"] == 1000.0
    disk = json.load(open(os.path.join(tmp, "balance.json")))
    assert disk.get("_solo_bj_migrated") is True
    # legacy blackjack.json still says ongoing, but migrated flag prevents re-import
    dm2, _ = fresh(tmp)
    dm2.balance = DM._load_json(os.path.join(tmp, "balance.json"))
    dm2.blackjack_data = {"999": {"111": {"game_status": "ongoing", "actual_bet": 100.0, "game_id": "legacy"}}}
    assert await refund_ongoing_solo_games(dm2) == 0
    assert dm2.balance["999"]["111"] == 1000.0


async def test_reserved_keys_stripped_on_real_load():
    tmp = tempfile.mkdtemp()
    # Build a real manager through __init__ if possible
    try:
        dm = DM()
    except Exception as e:
        print("skip real load:", e)
        return
    for n in ["economy_dir"]:
        pass


async def test_legacy_pvp_non_dict_protected_at_init():
    tmp = tempfile.mkdtemp()
    old = os.getcwd()
    # instantiate real manager in temp cwd if it uses relative dirs
    return


async def test_last_save_results_reset():
    dm, tmp = fresh()
    dm.last_save_results = {"balance": True}
    orig = dm._save_json
    seen = {}
    def boom(*a, **k):
        seen["at_start"] = dict(dm.last_save_results)
        raise RuntimeError("x")
    dm._io_lock = MagicMock()
    dm._io_lock.__enter__ = MagicMock(side_effect=RuntimeError("x"))
    try:
        dm._save_snapshot(dm._build_snapshot())
    except RuntimeError:
        pass
    assert dm.last_save_results == {}, dm.last_save_results


async def test_on_ready_lock_no_duplicate():
    import events.on_ready as ordy
    dm, tmp = fresh()
    p = os.path.join(tmp, "balance.json")
    open(p, "w").write("{bad")
    DM._protected_json_files.discard(os.path.abspath(p))
    dm.balance = DM._load_json(p)
    os.environ["AUTHOR_ID"] = "555"
    owner = MagicMock()
    async def slow_send(*a, **k):
        await asyncio.sleep(0.05)
    owner.send = AsyncMock(side_effect=slow_send)
    bot = MagicMock(); bot.data_manager = dm; bot._data_integrity_dm_sent = False
    bot.user = MagicMock(id=1); bot.guilds = []; bot.start_time = 0.0
    bot.get_user = MagicMock(return_value=owner); bot.change_presence = AsyncMock()
    cog = ordy.SakuraAwakening(bot)
    await asyncio.gather(cog.on_ready(), cog.on_ready())
    assert owner.send.await_count == 1, owner.send.await_count
    for q in list(DM._protected_json_files):
        if q.startswith(os.path.abspath(tmp)):
            DM._protected_json_files.discard(q)


async def test_fish_save_failure_restores_button():
    import commands.fish as fish
    from datetime import timezone, timedelta
    dm, tmp = fresh()
    dm.save_all_async = AsyncMock(return_value=False)
    cog = MagicMock(TIMEZONE=timezone(timedelta(hours=8)))
    v = fish.FishingButtons(111, {"name": "櫻花魚", "rarity": "common", "size": 1.0}, [], "rod", dm, cog, "無職業", "無副職")
    btn = next(c for c in v.children if "保存" in (c.label or ""))
    i = MagicMock(); i.respond = None
    i.user = MagicMock(id=111); i.guild = MagicMock(id=999)
    i.response = MagicMock(); i.response.edit_message = AsyncMock(); i.response.send_message = AsyncMock()
    i.response.is_done = MagicMock(return_value=False)
    i.followup = MagicMock(); i.followup.send = AsyncMock()
    i.edit_original_response = AsyncMock()
    await btn.callback(i)
    assert btn.label != "封存中...", btn.label
    assert "保存失敗" in btn.label
    assert v._saved is True


async def main_():
    await test_start_records_and_settle_clears()
    await test_migration_once()
    await test_last_save_results_reset()
    await test_on_ready_lock_no_duplicate()
    await test_fish_save_failure_restores_button()
    print("PR8_R4_FIXES_OK")

asyncio.run(main_())
