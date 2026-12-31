"""Refund unfinished blackjack bets after a restart or shutdown."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from typing import Any

logger = logging.getLogger("SakuraBot.BlackjackRecovery")

PVP_STATE_FILE = "pvp_active_games.json"
_file_lock = threading.Lock()


def _pvp_state_path(dm: Any) -> str:
    return os.path.join(dm.economy_dir, PVP_STATE_FILE)


def _read_pvp_state(dm: Any) -> dict:
    path = _pvp_state_path(dm)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.critical("無法讀取 PVP 進行中紀錄 %s：%s", path, e)
        return {}


def _write_pvp_state(dm: Any, data: dict) -> None:
    path = _pvp_state_path(dm)
    tmp = f"{path}.{os.getpid()}.tmp"
    with _file_lock:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)


def record_pvp_game(dm: Any, game: Any) -> None:
    """Persist a minimal record of an active PVP game so a crash can still refund it."""
    try:
        data = _read_pvp_state(dm)
        data[game.game_key] = {
            "guild_id": getattr(game, "guild_id", str(game.game_key).split(":")[0]),
            "player1_id": game.player1_id,
            "player2_id": game.player2_id,
            "actual_bet_p1": float(getattr(game, "actual_bet_p1", game.bet_amount) or 0),
            "actual_bet_p2": float(getattr(game, "actual_bet_p2", game.bet_amount) or 0),
        }
        _write_pvp_state(dm, data)
    except Exception as e:
        logger.error("無法寫入 PVP 進行中紀錄：%s", e)


def clear_pvp_game(dm: Any, game_key: str) -> None:
    """Remove a settled or refunded PVP game from the persisted record."""
    try:
        data = _read_pvp_state(dm)
        if game_key in data:
            del data[game_key]
            _write_pvp_state(dm, data)
    except Exception as e:
        logger.error("無法清除 PVP 進行中紀錄：%s", e)


async def refund_ongoing_solo_games(dm: Any) -> int:
    """Refund actual_bet of every solo blackjack game still marked ongoing, then mark it ended.

    If the save fails, the refund is rolled back in memory and the game stays ongoing,
    so a later restart can retry instead of losing the bet.
    """
    if getattr(type(dm), "economy_data_corrupted", lambda: False)():
        # 資料檔損壞時不退款也不改狀態，避免 blackjack.json 被寫成 ended 而餘額沒寫入
        logger.critical("經濟資料檔損壞，暫不退還未完成的單人 21 點賭注，修復並重新啟動後會再試")
        return 0
    refunded = 0
    undo = []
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
                undo.append((gid, uid, gd, amount))
                refunded += 1
                logger.info("退還未完成的單人 21 點賭注: guild=%s user=%s amount=%.2f", gid, uid, amount)
    if refunded:
        ok = await dm.save_all_async()
        if ok is False:
            async with dm.balance_lock:
                for gid, uid, gd, amount in undo:
                    dm.balance[gid][uid] = round(float(dm.balance[gid][uid]) - amount, 2)
                    gd["game_status"] = "ongoing"
            logger.critical("單人 21 點退款保存失敗，已撤回記憶體中的退款並保留進行中狀態，等待下次重試")
            # 把進行中狀態重新寫回 blackjack.json（若該檔可寫）
            await dm.save_all_async()
            return 0
    return refunded


def _refund_pvp_record_locked(dm: Any, guild_id: str, p1: str, p2: str, a1: float, a2: float) -> None:
    dm.balance.setdefault(guild_id, {}).setdefault(p1, 0.0)
    dm.balance.setdefault(guild_id, {}).setdefault(p2, 0.0)
    dm.balance[guild_id][p1] = round(float(dm.balance[guild_id][p1]) + a1, 2)
    dm.balance[guild_id][p2] = round(float(dm.balance[guild_id][p2]) + a2, 2)


async def refund_active_pvp_games(dm: Any) -> int:
    """Refund both players' actual bets for every PVP game still in memory (shutdown hook)."""
    from commands.blackjack_pvp import pvp_manager

    refunded = 0
    undo = []
    cleared = []
    async with dm.balance_lock:
        for game_key, game in list(pvp_manager.active_games.items()):
            if getattr(game, "game_over", False) or getattr(game, "_refunded_on_shutdown", False):
                pvp_manager.end_game(game_key)
                cleared.append(game_key)
                continue
            guild_id = getattr(game, "guild_id", None) or str(game_key).split(":")[0]
            p1 = game.player1_id
            p2 = game.player2_id
            a1 = float(getattr(game, "actual_bet_p1", game.bet_amount) or 0)
            a2 = float(getattr(game, "actual_bet_p2", game.bet_amount) or 0)
            _refund_pvp_record_locked(dm, guild_id, p1, p2, a1, a2)
            game.game_over = True
            game._refunded_on_shutdown = True
            pvp_manager.end_game(game_key)
            undo.append((guild_id, p1, p2, a1, a2, game_key))
            refunded += 1
            logger.info("關機退還 PVP 賭注: %s p1=%.2f p2=%.2f", game_key, a1, a2)
    if refunded:
        ok = await dm.save_all_async()
        if ok is False:
            async with dm.balance_lock:
                for guild_id, p1, p2, a1, a2, game_key in undo:
                    dm.balance[guild_id][p1] = round(float(dm.balance[guild_id][p1]) - a1, 2)
                    dm.balance[guild_id][p2] = round(float(dm.balance[guild_id][p2]) - a2, 2)
            logger.critical("PVP 關機退款保存失敗，已撤回記憶體中的退款；保留 economy/%s 供下次啟動退款", PVP_STATE_FILE)
            for game_key in cleared:
                clear_pvp_game(dm, game_key)
            return 0
    for game_key in cleared + [u[5] for u in undo]:
        clear_pvp_game(dm, game_key)
    return refunded


async def refund_persisted_pvp_games(dm: Any) -> int:
    """On startup, refund PVP games recorded on disk that were never settled (crash/kill)."""
    from commands.blackjack_pvp import pvp_manager

    data = await asyncio.to_thread(_read_pvp_state, dm)
    if not data:
        return 0
    refunded = 0
    undo = []
    done = []
    async with dm.balance_lock:
        for game_key, rec in list(data.items()):
            if not isinstance(rec, dict):
                done.append(game_key)
                continue
            # A game still live in this process is handled by the shutdown hook, not here.
            if game_key in pvp_manager.active_games:
                continue
            guild_id = str(rec.get("guild_id") or str(game_key).split(":")[0])
            p1 = str(rec.get("player1_id"))
            p2 = str(rec.get("player2_id"))
            try:
                a1 = float(rec.get("actual_bet_p1") or 0)
                a2 = float(rec.get("actual_bet_p2") or 0)
            except (TypeError, ValueError):
                done.append(game_key)
                continue
            _refund_pvp_record_locked(dm, guild_id, p1, p2, a1, a2)
            undo.append((guild_id, p1, p2, a1, a2))
            done.append(game_key)
            refunded += 1
            logger.info("啟動退還未完成的 PVP 賭注: %s p1=%.2f p2=%.2f", game_key, a1, a2)
    if refunded:
        ok = await dm.save_all_async()
        if ok is False:
            async with dm.balance_lock:
                for guild_id, p1, p2, a1, a2 in undo:
                    dm.balance[guild_id][p1] = round(float(dm.balance[guild_id][p1]) - a1, 2)
                    dm.balance[guild_id][p2] = round(float(dm.balance[guild_id][p2]) - a2, 2)
            logger.critical("啟動退還 PVP 賭注保存失敗，已撤回記憶體中的退款並保留紀錄，等待下次重試")
            return 0
    for game_key in done:
        clear_pvp_game(dm, game_key)
    return refunded
