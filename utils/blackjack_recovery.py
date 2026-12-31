"""Refund unfinished blackjack bets after a restart or shutdown."""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("SakuraBot.BlackjackRecovery")


async def refund_ongoing_solo_games(dm: Any) -> int:
    """Refund actual_bet of every solo blackjack game still marked ongoing, then mark it ended."""
    refunded = 0
    async with dm.balance_lock:
        data = getattr(dm, "blackjack_data", None) or {}
        for gid, users in list(data.items()):
            if not isinstance(users, dict):
                continue
            for uid, gd in list(users.items()):
                if not isinstance(gd, dict) or gd.get("game_status") != "ongoing":
                    continue
                try:
                    amount = float(gd.get("actual_bet", gd.get("bet", 0)) or 0)
                except (TypeError, ValueError):
                    amount = 0.0
                dm.balance.setdefault(gid, {}).setdefault(uid, 0.0)
                dm.balance[gid][uid] = round(float(dm.balance[gid][uid]) + amount, 2)
                gd["game_status"] = "ended"
                refunded += 1
                logger.info("退還未完成的單人 21 點賭注: guild=%s user=%s amount=%.2f", gid, uid, amount)
    if refunded:
        await dm.save_all_async()
    return refunded


async def refund_active_pvp_games(dm: Any) -> int:
    """Refund both players' actual bets for every PVP game still in memory."""
    from commands.blackjack_pvp import pvp_manager

    refunded = 0
    async with dm.balance_lock:
        for game_key, game in list(pvp_manager.active_games.items()):
            if getattr(game, "game_over", False) or getattr(game, "_refunded_on_shutdown", False):
                pvp_manager.end_game(game_key)
                continue
            guild_id = getattr(game, "guild_id", None) or str(game_key).split(":")[0]
            p1 = game.player1_id
            p2 = game.player2_id
            a1 = float(getattr(game, "actual_bet_p1", game.bet_amount) or 0)
            a2 = float(getattr(game, "actual_bet_p2", game.bet_amount) or 0)
            dm.balance.setdefault(guild_id, {}).setdefault(p1, 0.0)
            dm.balance.setdefault(guild_id, {}).setdefault(p2, 0.0)
            dm.balance[guild_id][p1] = round(float(dm.balance[guild_id][p1]) + a1, 2)
            dm.balance[guild_id][p2] = round(float(dm.balance[guild_id][p2]) + a2, 2)
            game.game_over = True
            game._refunded_on_shutdown = True
            pvp_manager.end_game(game_key)
            refunded += 1
            logger.info("關機退還 PVP 賭注: %s p1=%.2f p2=%.2f", game_key, a1, a2)
    if refunded:
        await dm.save_all_async()
    return refunded
