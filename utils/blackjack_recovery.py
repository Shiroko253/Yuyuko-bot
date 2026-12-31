"""Refund unfinished blackjack bets after a restart or shutdown.

PVP persistence invariant
-------------------------
Active PVP game records are stored in memory on dm.pvp_active_games and
embedded into balance.json under the reserved top-level key
"_pvp_active_games" during SakuraDataManager._save_snapshot.

Because player balances and "_pvp_active_games" are written together in a
single fsync + os.replace of balance.json:
- On disk, a PVP record with status == "active" exists inside
  balance.json if and only if both players' bet deductions are present in
  balance.json and neither payout nor refund has been written to
  balance.json.
- In memory, every mutation of (dm.balance, dm.pvp_active_games) happens
  synchronously under dm.balance_lock with no await in between.
- Consequently, a crash or failed save at any step never creates money:
  either the deduction is absent on disk (no record -> no refund), the
  deduction is present with an active record (restarted bot refunds once and
  atomically clears the record), or the payout/refund is present with no
  active record (restarted bot does nothing).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from typing import Any

logger = logging.getLogger("SakuraBot.BlackjackRecovery")

PVP_STATE_FILE = "pvp_active_games.json"
EMBEDDED_PVP_KEY = "_pvp_active_games"
_file_lock = threading.Lock()


def _pvp_state_path(dm: Any) -> str:
    return os.path.join(dm.economy_dir, PVP_STATE_FILE)


def _get_pvp_store(dm: Any) -> dict:
    """Return dm.pvp_active_games, absorbing any embedded key still in dm.balance."""
    store = getattr(dm, "pvp_active_games", None)
    if not isinstance(store, dict):
        store = {}
        setattr(dm, "pvp_active_games", store)
    bal = getattr(dm, "balance", None)
    if isinstance(bal, dict) and EMBEDDED_PVP_KEY in bal:
        embedded = bal.pop(EMBEDDED_PVP_KEY, None)
        if isinstance(embedded, dict):
            for k, v in embedded.items():
                if isinstance(v, dict) and k not in store:
                    store[k] = v
    return store


def _balance_save_succeeded(dm: Any, save_ok: bool) -> bool:
    results = getattr(dm, "last_save_results", None)
    if isinstance(results, dict) and "balance" in results:
        return results["balance"] is not False
    return save_ok is not False


def _read_pvp_state(dm: Any) -> dict:
    """Read legacy economy/pvp_active_games.json safely, protecting it if corrupt."""
    path = _pvp_state_path(dm)
    if not os.path.exists(path):
        return {}
    dm_cls = type(dm)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            logger.critical("PVP 進行中紀錄 %s 格式非 dict，已保留副本並保護原檔", path)
            if hasattr(dm_cls, "_protect_corrupt_json"):
                dm_cls._protect_corrupt_json(path)
            return {}
        return data
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        logger.critical("無法讀取 PVP 進行中紀錄 %s：%s", path, e)
        if hasattr(dm_cls, "_protect_corrupt_json"):
            dm_cls._protect_corrupt_json(path)
        return {}
    except Exception as e:
        logger.critical("無法讀取 PVP 進行中紀錄 %s：%s", path, e)
        if hasattr(dm_cls, "_protected_json_files"):
            dm_cls._protected_json_files.add(os.path.abspath(path))
        return {}


def _write_pvp_state(dm: Any, data: dict) -> bool:
    """Write legacy pvp_active_games.json only if it is not protected."""
    path = _pvp_state_path(dm)
    dm_cls = type(dm)
    if hasattr(dm_cls, "_protected_json_files") and os.path.abspath(path) in dm_cls._protected_json_files:
        logger.error("略過寫入 %s：此檔案載入時內容損壞，為避免覆蓋原始資料而不寫入", path)
        return False
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with _file_lock:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        return True
    except Exception as e:
        logger.error("無法寫入 %s：%s", path, e)
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return False


def record_pvp_game(dm: Any, game: Any) -> None:
    """Record an active PVP game in memory so save_all_async commits it atomically with balance.json."""
    store = _get_pvp_store(dm)
    store[game.game_key] = {
        "guild_id": getattr(game, "guild_id", str(game.game_key).split(":")[0]),
        "player1_id": game.player1_id,
        "player2_id": game.player2_id,
        "actual_bet_p1": float(getattr(game, "actual_bet_p1", game.bet_amount) or 0),
        "actual_bet_p2": float(getattr(game, "actual_bet_p2", game.bet_amount) or 0),
        "status": "active",
    }


def clear_pvp_game(dm: Any, game_key: str, status: str = "settled") -> None:
    """Mark a PVP game settled/refunded and remove it from the active set in memory."""
    store = _get_pvp_store(dm)
    rec = store.pop(game_key, None)
    if isinstance(rec, dict):
        rec["status"] = status


async def refund_ongoing_solo_games(dm: Any) -> int:
    """Refund actual_bet of every solo blackjack game whose embedded record is still active.

    The refund and the removal of the record happen together in memory under
    balance_lock and are written together in balance.json. If balance.json fails
    to save, both are rolled back in memory so a later restart or /blackjack can retry.
    """
    if getattr(type(dm), "economy_data_corrupted", lambda: False)():
        logger.critical("經濟資料檔損壞，暫不退還未完成的單人 21 點賭注，修復並重新啟動後會再試")
        return 0
    refunded = 0
    undo = []
    async with dm.balance_lock:
        store = _get_solo_store(dm)
        for gid, users in list(store.items()):
            if not isinstance(users, dict):
                continue
            for uid, rec in list(users.items()):
                if not isinstance(rec, dict):
                    users.pop(uid, None)
                    continue
                try:
                    amount = round(float(rec.get("actual_bet", 0) or 0), 2)
                except (TypeError, ValueError):
                    amount = 0.0
                dm.balance.setdefault(gid, {}).setdefault(uid, 0.0)
                dm.balance[gid][uid] = round(float(dm.balance[gid][uid]) + amount, 2)
                users.pop(uid, None)
                gd = (getattr(dm, "blackjack_data", None) or {}).get(gid, {}).get(uid)
                prev_status = None
                if isinstance(gd, dict) and gd.get("game_status") == "ongoing":
                    prev_status = "ongoing"
                    gd["game_status"] = "ended"
                undo.append((gid, uid, rec, amount, gd, prev_status))
                refunded += 1
                logger.info("退還未完成的單人 21 點賭注: guild=%s user=%s amount=%.2f", gid, uid, amount)
            if not users:
                store.pop(gid, None)
    if refunded:
        ok = await dm.save_all_async()
        balance_ok = _balance_save_succeeded(dm, ok)
        if not balance_ok:
            async with dm.balance_lock:
                store = _get_solo_store(dm)
                for gid, uid, rec, amount, gd, prev_status in undo:
                    dm.balance[gid][uid] = round(float(dm.balance[gid][uid]) - amount, 2)
                    store.setdefault(gid, {})[uid] = rec
                    if prev_status and isinstance(gd, dict):
                        gd["game_status"] = prev_status
            logger.critical("單人 21 點退款保存失敗，已撤回記憶體中的退款並保留進行中紀錄，等待下次重試")
            return 0
        if ok is False:
            logger.critical("單人 21 點退款已寫入 balance.json，但其他資料檔保存失敗，不撤回以避免重複退款")
    return refunded


def _refund_pvp_record_locked(dm: Any, guild_id: str, p1: str, p2: str, a1: float, a2: float) -> None:
    dm.balance.setdefault(guild_id, {}).setdefault(p1, 0.0)
    dm.balance.setdefault(guild_id, {}).setdefault(p2, 0.0)
    dm.balance[guild_id][p1] = round(float(dm.balance[guild_id][p1]) + a1, 2)
    dm.balance[guild_id][p2] = round(float(dm.balance[guild_id][p2]) + a2, 2)


async def refund_active_pvp_games(dm: Any) -> int:
    """Refund both players' actual bets for every PVP game still in memory (shutdown hook)."""
    if getattr(type(dm), "economy_data_corrupted", lambda: False)():
        logger.critical("經濟資料檔損壞，暫不執行關機 PVP 21 點退款，修復並重新啟動後會再試")
        return 0
    from commands.blackjack_pvp import pvp_manager

    refunded = 0
    undo = []
    async with dm.balance_lock:
        store = _get_pvp_store(dm)
        for game_key, game in list(pvp_manager.active_games.items()):
            if getattr(game, "game_over", False) or getattr(game, "_refunded_on_shutdown", False):
                pvp_manager.end_game(game_key)
                clear_pvp_game(dm, game_key, status="settled")
                continue
            guild_id = getattr(game, "guild_id", None) or str(game_key).split(":")[0]
            p1 = game.player1_id
            p2 = game.player2_id
            a1 = float(getattr(game, "actual_bet_p1", game.bet_amount) or 0)
            a2 = float(getattr(game, "actual_bet_p2", game.bet_amount) or 0)
            prev_rec = store.get(game_key)
            _refund_pvp_record_locked(dm, guild_id, p1, p2, a1, a2)
            clear_pvp_game(dm, game_key, status="refunded")
            game.game_over = True
            game._refunded_on_shutdown = True
            pvp_manager.end_game(game_key)
            undo.append((guild_id, p1, p2, a1, a2, game_key, prev_rec))
            refunded += 1
            logger.info("關機退還 PVP 賭注: %s p1=%.2f p2=%.2f", game_key, a1, a2)
    if refunded:
        ok = await dm.save_all_async()
        balance_ok = _balance_save_succeeded(dm, ok)
        if not balance_ok:
            async with dm.balance_lock:
                store = _get_pvp_store(dm)
                for guild_id, p1, p2, a1, a2, game_key, prev_rec in undo:
                    dm.balance[guild_id][p1] = round(float(dm.balance[guild_id][p1]) - a1, 2)
                    dm.balance[guild_id][p2] = round(float(dm.balance[guild_id][p2]) - a2, 2)
                    if prev_rec is not None:
                        prev_rec["status"] = "active"
                        store[game_key] = prev_rec
            logger.critical("PVP 關機退款保存失敗，已撤回記憶體中的退款並保留 active 紀錄供下次啟動退款")
            return 0
        if ok is False:
            logger.critical("PVP 關機退款已原子寫入 balance.json，但其他資料檔保存失敗，不撤回餘額以避免重複退款")
    return refunded


async def refund_persisted_pvp_games(dm: Any) -> int:
    """On startup, refund PVP games recorded as active in balance.json (or legacy file)."""
    if getattr(type(dm), "economy_data_corrupted", lambda: False)():
        logger.critical("經濟資料檔損壞，暫不退還未完成的 PVP 21 點賭注，修復並重新啟動後會再試")
        return 0
    from commands.blackjack_pvp import pvp_manager

    # 若有舊版獨立 pvp_active_games.json，安全讀取（若損壞則保留副本並保護，不覆寫）
    legacy_path = _pvp_state_path(dm)
    had_legacy = os.path.exists(legacy_path)
    legacy_data = await asyncio.to_thread(_read_pvp_state, dm) if had_legacy else {}
    if getattr(type(dm), "economy_data_corrupted", lambda: False)():
        logger.critical("PVP 進行中紀錄檔損壞，暫不退還未完成的 PVP 21 點賭注，請通知管理員修復")
        return 0

    refunded = 0
    undo = []
    async with dm.balance_lock:
        store = _get_pvp_store(dm)
        for game_key, rec in legacy_data.items():
            if isinstance(rec, dict) and game_key not in store:
                rec_copy = dict(rec)
                rec_copy.setdefault("status", "active")
                store[game_key] = rec_copy

        for game_key, rec in list(store.items()):
            if not isinstance(rec, dict):
                store.pop(game_key, None)
                continue
            if rec.get("status", "active") != "active":
                store.pop(game_key, None)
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
                store.pop(game_key, None)
                continue
            _refund_pvp_record_locked(dm, guild_id, p1, p2, a1, a2)
            rec["status"] = "refunded"
            store.pop(game_key, None)
            undo.append((guild_id, p1, p2, a1, a2, game_key, rec))
            refunded += 1
            logger.info("啟動退還未完成的 PVP 賭注: %s p1=%.2f p2=%.2f", game_key, a1, a2)

    if refunded:
        ok = await dm.save_all_async()
        balance_ok = _balance_save_succeeded(dm, ok)
        if not balance_ok:
            async with dm.balance_lock:
                store = _get_pvp_store(dm)
                for guild_id, p1, p2, a1, a2, game_key, rec in undo:
                    dm.balance[guild_id][p1] = round(float(dm.balance[guild_id][p1]) - a1, 2)
                    dm.balance[guild_id][p2] = round(float(dm.balance[guild_id][p2]) - a2, 2)
                    rec["status"] = "active"
                    store[game_key] = rec
            logger.critical("啟動退還 PVP 賭注保存失敗，已撤回記憶體中的退款並保留 active 紀錄，等待下次重試")
            return 0
        if ok is False:
            logger.critical("啟動退還 PVP 賭注已原子寫入 balance.json，但其他資料檔保存失敗，不撤回餘額以避免重複退款")

    if had_legacy and legacy_data and not getattr(type(dm), "economy_data_corrupted", lambda: False)():
        # Legacy file entries have been refunded and persisted into balance.json; clear legacy file
        await asyncio.to_thread(_write_pvp_state, dm, {})
    return refunded


# ---------------------------------------------------------------------------
# Solo blackjack active records
# ---------------------------------------------------------------------------
# Invariant: solo blackjack refund state lives in dm.solo_bj_active
# ({guild_id: {user_id: {"actual_bet": float, "game_id": str}}}) and is embedded
# in balance.json under the reserved key "_solo_bj_active", written by the same
# fsync + os.replace as the balances. Every change to a balance and to the
# matching solo record happens synchronously under dm.balance_lock.
# On disk, a solo record exists iff the bet was deducted and the game has not
# yet been paid out or refunded. blackjack.json keeps display/game details only
# and never drives refunds (except the one-time legacy migration below).
# "_solo_bj_migrated" records that legacy ongoing games from blackjack.json
# were imported once.
EMBEDDED_SOLO_KEY = "_solo_bj_active"
SOLO_MIGRATED_KEY = "_solo_bj_migrated"


def _get_solo_store(dm: Any) -> dict:
    store = getattr(dm, "solo_bj_active", None)
    if not isinstance(store, dict):
        store = {}
        setattr(dm, "solo_bj_active", store)
    bal = getattr(dm, "balance", None)
    if isinstance(bal, dict):
        embedded = bal.pop(EMBEDDED_SOLO_KEY, None)
        if isinstance(embedded, dict):
            for gid, users in embedded.items():
                if isinstance(users, dict):
                    dst = store.setdefault(str(gid), {})
                    for uid, rec in users.items():
                        dst.setdefault(str(uid), rec)
        if bal.pop(SOLO_MIGRATED_KEY, None):
            setattr(dm, "solo_bj_migrated", True)
    if not getattr(dm, "solo_bj_migrated", False):
        _migrate_legacy_solo(dm, store)
    return store


def _migrate_legacy_solo(dm: Any, store: dict) -> None:
    """One-time import of ongoing games from legacy blackjack.json."""
    data = getattr(dm, "blackjack_data", None) or {}
    if isinstance(data, dict):
        for gid, users in data.items():
            if not isinstance(users, dict):
                continue
            for uid, gd in users.items():
                if not isinstance(gd, dict) or gd.get("game_status") != "ongoing":
                    continue
                dst = store.setdefault(str(gid), {})
                if str(uid) in dst:
                    continue
                try:
                    amount = float(gd.get("actual_bet", gd.get("bet", 0)) or 0)
                except (TypeError, ValueError):
                    amount = 0.0
                dst[str(uid)] = {"actual_bet": amount, "game_id": gd.get("game_id")}
                logger.info("遷移舊版進行中的單人 21 點紀錄: guild=%s user=%s amount=%.2f", gid, uid, amount)
    setattr(dm, "solo_bj_migrated", True)


def get_solo_record(dm: Any, guild_id: str, user_id: str):
    rec = _get_solo_store(dm).get(str(guild_id), {}).get(str(user_id))
    return rec if isinstance(rec, dict) else None


def record_solo_game(dm: Any, guild_id: str, user_id: str, actual_bet: float, game_id: Any) -> None:
    """Call under balance_lock right after deducting the bet."""
    store = _get_solo_store(dm)
    store.setdefault(str(guild_id), {})[str(user_id)] = {
        "actual_bet": round(float(actual_bet), 2),
        "game_id": game_id,
    }


def update_solo_bet(dm: Any, guild_id: str, user_id: str, actual_bet: float) -> None:
    """Call under balance_lock when double down deducts an extra bet."""
    rec = get_solo_record(dm, guild_id, user_id)
    if rec is not None:
        rec["actual_bet"] = round(float(actual_bet), 2)


def clear_solo_game(dm: Any, guild_id: str, user_id: str):
    """Call under balance_lock together with the payout/refund. Returns the removed record."""
    store = _get_solo_store(dm)
    users = store.get(str(guild_id))
    if not isinstance(users, dict):
        return None
    rec = users.pop(str(user_id), None)
    if not users:
        store.pop(str(guild_id), None)
    return rec
