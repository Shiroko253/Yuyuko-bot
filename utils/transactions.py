"""Shared, lock-protected read-modify-write for economy/transactions.json."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Dict

logger = logging.getLogger("SakuraBot.Transactions")

# One lock shared by every writer of transactions.json (bank, shop, ...).
transactions_lock = asyncio.Lock()


def _append_sync(dm: Any, path: str, guild_id: str, entry: Dict[str, Any]) -> None:
    transactions = dm._load_json(path, {})
    if not isinstance(transactions, dict):
        transactions = {}
    transactions.setdefault(str(guild_id), []).append(entry)
    dm._save_json(path, transactions)


async def append_transaction(dm: Any, guild_id: str, entry: Dict[str, Any]) -> None:
    path = os.path.join(dm.economy_dir, "transactions.json")
    try:
        async with transactions_lock:
            await asyncio.to_thread(_append_sync, dm, path, guild_id, entry)
    except Exception as e:
        logger.error(f"❌ 交易記錄失敗: {e}")
