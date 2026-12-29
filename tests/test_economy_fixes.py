"""Reproduce admin balance writes and partial forced loan repayment."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("BOT_TOKEN", "dummy-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")
os.environ["AUTHOR_ID"] = "42"


class _Avatar:
    url = "https://example.com/a.png"


class _User:
    def __init__(self, user_id: int, *, bot: bool = False):
        self.id = user_id
        self.mention = f"<@{user_id}>"
        self.display_avatar = _Avatar()
        self.bot = bot
        self.name = "tester"


class _Guild:
    def __init__(self, guild_id: int):
        self.id = guild_id


class _Ctx:
    def __init__(self, guild_id: int, user_id: int):
        self.user = _User(user_id)
        self.author = self.user
        self.guild = _Guild(guild_id)
        self.responses = []

    async def respond(self, *args, **kwargs):
        self.responses.append((args, kwargs))


def _load_bot():
    import discord

    original_run = discord.Bot.run
    discord.Bot.run = lambda self, token, *a, **k: None
    try:
        import main
    finally:
        discord.Bot.run = original_run
    main.bot._connection.user = _User(999, bot=True)
    return main.bot


async def _exercise() -> None:
    bot = _load_bot()
    dm = bot.data_manager
    guild_id = "4242"
    user_id = "1001"
    dm.balance[guild_id] = {user_id: 50.0, "2002": 8.0}
    dm.guild_config[guild_id] = {"economy_enabled": True}

    admin = bot.get_cog("EconomyAdmin")
    bank = bot.get_cog("ServerBank")
    balance_cog = bot.get_cog("Balance")
    assert admin and bank and balance_cog

    ctx = _Ctx(4242, 42)
    await admin.addmoney(ctx, _User(1001), "25")
    assert dm.balance[guild_id][user_id] == 75.0
    assert json.loads((ROOT / "economy" / "balance.json").read_text())[guild_id][user_id] == 75.0
    # /balance reads the same in-memory wallet the admin commands write.
    assert dm.balance.get(guild_id, {}).get(user_id, 0.0) == 75.0

    ctx = _Ctx(4242, 42)
    await admin.setmoney(ctx, _User(1001), "12.50")
    assert dm.balance[guild_id][user_id] == 12.5
    assert json.loads((ROOT / "economy" / "balance.json").read_text())[guild_id][user_id] == 12.5
    assert dm.balance.get(guild_id, {}).get(user_id, 0.0) == 12.5

    tz = ZoneInfo("Asia/Taipei")
    due = (datetime.now(tz) - timedelta(days=31)).isoformat()
    loan = {
        "amount": 100.0,
        "interest_rate": 0.10,
        "due_date": due,
        "repaid": False,
        "last_penalty_cycle": 0,
    }
    dm.balance[guild_id][user_id] = 30.0
    dm.personal_bank[guild_id] = {user_id: {"balance": 20.0, "loan": loan}}
    dm.server_vault[guild_id] = {"vault": {"total": 1000.0, "contributions": {}}, "blacklist": []}
    dm.credit[guild_id] = {user_id: {"score": 10}}

    async with dm.balance_lock:
        await bank._force_repay_in_lock(guild_id, user_id, loan, 31, None)

    assert dm.balance[guild_id][user_id] == 0.0
    assert dm.personal_bank[guild_id][user_id]["balance"] == 0.0
    assert dm.server_vault[guild_id]["vault"]["total"] == 1050.0
    assert dm.credit[guild_id][user_id]["score"] == 9
    kept = dm.personal_bank[guild_id][user_id]["loan"]
    assert kept is not None and not kept.get("repaid")
    remaining_due = round(kept["amount"] * (1 + kept["interest_rate"]), 2)
    assert remaining_due == 60.0

    # A later collection that covers the rest must clear the loan.
    dm.balance[guild_id][user_id] = 60.0
    async with dm.balance_lock:
        await bank._force_repay_in_lock(guild_id, user_id, kept, 38, None)
    assert dm.personal_bank[guild_id][user_id]["loan"] is None
    assert dm.balance[guild_id][user_id] == 0.0
    assert dm.server_vault[guild_id]["vault"]["total"] == 1110.0

    await bot.close()


def main() -> None:
    asyncio.run(_exercise())
    print("ECONOMY_FIXES_OK")


if __name__ == "__main__":
    main()
