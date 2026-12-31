import os
import sys
import logging
import json
import yaml
import sqlite3
import copy  # [Debug 修復 #3] 引入 copy 模組用於深拷貝
import threading
import shutil
from datetime import datetime
from time import time
from pathlib import Path  # [Debug 修復 #1] 引入 pathlib 處理絕對路徑
from typing import Optional  # [Debug 修復 #2] 引入 Optional 相容 Python 3.9
from dotenv import load_dotenv
import discord
from discord.ext import commands
import asyncio
from utils.aiohttp_cleanup import install_bot_close_hook

# ----------- 靈魂日誌的啟動 -----------
os.makedirs("logs", exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(filename='logs/Sakura-error.log', encoding='utf-8', mode='a'),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger("SakuraBot")

# ----------- 建立專門的 Commands 錯誤日誌記錄器 -----------
commands_error_logger = logging.getLogger("SakuraBot.CommandsError")
commands_error_handler = logging.FileHandler(
    filename='logs/commands_error.log',
    encoding='utf-8',
    mode='a'
)
commands_error_handler.setFormatter(
    logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
)
commands_error_logger.addHandler(commands_error_handler)
commands_error_logger.setLevel(logging.ERROR)
commands_error_logger.propagate = False

# ----------- 喚醒幽幽子的密鑰 -----------
load_dotenv()

_raw_arg = sys.argv[1].lower() if len(sys.argv) > 1 else "main"
if _raw_arg not in ("main", "test"):
    logger.warning(f"未知的啟動參數 '{sys.argv[1]}'，已回退為 main 模式")
    RUN_MODE = "main"
else:
    RUN_MODE = _raw_arg

if RUN_MODE == "main":
    BOT_TOKEN = os.getenv("BOT_TOKEN")
    token_name = "BOT_TOKEN"
    logger.info("🌸 幽幽子將以【正式模式】甦醒")
else:
    BOT_TOKEN = os.getenv("TEST_BOT_TOKEN")
    token_name = "TEST_BOT_TOKEN"
    logger.info("🌸 幽幽子將以【測試模式】甦醒")

if not BOT_TOKEN:
    logger.error(f"未找到靈魂密鑰 {token_name}，幽幽子無法甦醒")
    raise RuntimeError(f"Missing {token_name} in .env file")

# ----------- 設定靈魂的感知能力 -----------
intents = discord.Intents.default()
intents.message_content = True
intents.guilds = True
intents.members = True
intents.voice_states = True

bot = discord.Bot(intents=intents, auto_sync_commands=True)
bot.commands_error_logger = commands_error_logger
install_bot_close_hook(bot)

# ----------- 各資料檔案的預設值常數 -----------
BOT_STATUS_DEFAULT = {
    "last_event_time": None,
    "history": {}
}


# ----------- 冥界資料管理之靈魂核心 -----------
class SakuraDataManager:
    """管理幽幽子花園中的資料，猶如櫻瓣隨風飄舞"""

    def __init__(self):
        self.config_dir = "config"
        self.data_dir = "data"
        self.economy_dir = "economy"
        self.game_state_dir = os.path.join(self.data_dir, "game_state")
        self.bot_state_dir = os.path.join(self.data_dir, "bot_state")
        self.player_data_dir = os.path.join(self.data_dir, "player_data")

        for directory in [
            self.config_dir, self.data_dir, self.economy_dir,
            self.game_state_dir, self.bot_state_dir, self.player_data_dir
        ]:
            os.makedirs(directory, exist_ok=True)

        self._balance_lock: Optional[asyncio.Lock] = None
        self._save_lock: Optional[asyncio.Lock] = None
        self._io_lock = threading.Lock()
        self.is_backing_up = False

        # 1. Economy - Balance, Vault, Bank
        self._initialize_json(f"{self.economy_dir}/balance.json")
        self.balance = self._load_json(f"{self.economy_dir}/balance.json")
        # PVP 進行中紀錄內嵌於 balance.json 的 "_pvp_active_games"，載入時抽離以免污染 guild->balance 結構
        _embedded_pvp = self.balance.pop("_pvp_active_games", None) if isinstance(self.balance, dict) else None
        self.pvp_active_games = _embedded_pvp if isinstance(_embedded_pvp, dict) else {}
        # 單人 21 點退款紀錄同樣內嵌（"_solo_bj_active" / "_solo_bj_migrated"），在這裡一起抽離，
        # 避免啟動時其他檔案損毀、恢復流程提早返回時，保留鍵一直留在 balance 裡
        _embedded_solo = self.balance.pop("_solo_bj_active", None) if isinstance(self.balance, dict) else None
        self.solo_bj_active = {}
        if isinstance(_embedded_solo, dict):
            for _gid, _users in _embedded_solo.items():
                if isinstance(_users, dict):
                    self.solo_bj_active[str(_gid)] = {str(_u): _r for _u, _r in _users.items()}
        self.solo_bj_migrated = bool(self.balance.pop("_solo_bj_migrated", False)) if isinstance(self.balance, dict) else False
        self.last_save_results = {}
        _legacy_pvp_path = os.path.join(self.economy_dir, "pvp_active_games.json")
        if os.path.exists(_legacy_pvp_path):
            _legacy_pvp = self._load_json(_legacy_pvp_path)
            if not isinstance(_legacy_pvp, dict):
                # 合法 JSON 但不是 dict：立即保護，讓 on_ready 的主人私訊包含此檔
                logger.critical("PVP 進行中紀錄 %s 格式非 dict，已保留副本並保護原檔", _legacy_pvp_path)
                self._protect_corrupt_json(_legacy_pvp_path)
            else:
                for _k, _v in _legacy_pvp.items():
                    if isinstance(_v, dict) and _k not in self.pvp_active_games:
                        _v.setdefault("status", "active")
                        self.pvp_active_games[_k] = _v

        self._initialize_json(f"{self.economy_dir}/server_vault.json")
        self.server_vault = self._load_json(f"{self.economy_dir}/server_vault.json")

        self._initialize_json(f"{self.economy_dir}/personal_bank.json")
        self.personal_bank = self._load_json(f"{self.economy_dir}/personal_bank.json")

        # 1.2 Economy - Credit (信譽系統)
        self._initialize_json(f"{self.economy_dir}/credit.json")
        self.credit = self._load_json(f"{self.economy_dir}/credit.json")

        # 2. Game State
        self._initialize_json(f"{self.game_state_dir}/blackjack.json")
        self._initialize_json(f"{self.game_state_dir}/invalid_bets.json")
        self.blackjack_data = self._load_json(f"{self.game_state_dir}/blackjack.json")
        self.invalid_bet_count = self._load_json(f"{self.game_state_dir}/invalid_bets.json")

        # 3. Bot State
        self._initialize_json(f"{self.bot_state_dir}/bot_status.json", BOT_STATUS_DEFAULT)
        self.bot_status = self._load_json(f"{self.bot_state_dir}/bot_status.json", BOT_STATUS_DEFAULT)

        # 4. Player Data
        self._initialize_json(f"{self.player_data_dir}/fishingbackpack.json")
        self.fishingbackpack = self._load_json(f"{self.player_data_dir}/fishingbackpack.json")

        self._initialize_yaml(f"{self.player_data_dir}/user_config.yml")
        self.user_config = self._load_yaml(f"{self.player_data_dir}/user_config.yml")

        # 5. Config
        self._initialize_json(f"{self.config_dir}/dm_messages.json")
        self.dm_messages = self._load_json(f"{self.config_dir}/dm_messages.json")

        # 6. Guild Config（伺服器經濟系統開關等）
        self._initialize_json(f"{self.data_dir}/guild_config.json")
        self.guild_config = self._load_json(f"{self.data_dir}/guild_config.json")

        self.black_hole_users = set()
        self._init_db()

        locations_path = f"{self.config_dir}/locations.json"
        self._initialize_json(locations_path, {
            "default_country": "US-California",
            "regions": {},
        })
        self.locations = self._load_json(locations_path, {
            "default_country": "US-California",
            "regions": {},
        })

        notify_cache_path = f"{self.data_dir}/notify_cache.json"
        self._initialize_json(notify_cache_path, {"air": {}, "weather": {}})
        self.notify_cache = self._load_json(
            notify_cache_path, {"air": {}, "weather": {}}
        )
        if "air" not in self.notify_cache:
            self.notify_cache["air"] = {}
        if "weather" not in self.notify_cache:
            self.notify_cache["weather"] = {}

    def get_default_country(self) -> str:
        return self.locations.get("default_country") or "US-California"

    def get_regions(self) -> dict:
        return self.locations.get("regions") or {}

    def get_region(self, country_key: str | None) -> tuple[str, dict]:
        regions = self.get_regions()
        key = country_key or self.get_default_country()
        region = regions.get(key)
        if not region:
            key = self.get_default_country()
            region = regions.get(key) or {"label": key, "group": "Other", "cities": []}
        return key, region

    def resolve_cities(self, country: str | None, city: str | None) -> list:
        """只讀記憶體，不修改 locations"""
        _, region = self.get_region(country)
        cities = list(region.get("cities") or [])
        if city:
            filtered = [
                c for c in cities
                if (c.get("name") or "").lower() == city.lower()
            ]
            if filtered:
                return filtered
            logger.warning(
                "城市「%s」不在清單，改用全部重點城市", city
            )
        return cities

    def regions_by_group(self) -> dict[str, list[tuple[str, dict]]]:
        """依 group 分組，供多個 Select 使用"""
        grouped: dict[str, list] = {}
        for key, region in self.get_regions().items():
            g = region.get("group") or "Other"
            grouped.setdefault(g, []).append((key, region))
        return grouped

    def get_air_cache(self, city: str) -> Optional[dict]:
        return (self.notify_cache.get("air") or {}).get(city)

    def set_air_cache(self, city: str, aqi: int) -> None:
        from datetime import datetime, timezone, timedelta
        tz = timezone(timedelta(hours=8))
        self.notify_cache.setdefault("air", {})[city] = {
            "aqi": int(aqi),
            "ts": datetime.now(tz).isoformat(),
        }

    def get_weather_cache(self, city: str) -> Optional[dict]:
        return (self.notify_cache.get("weather") or {}).get(city)

    def set_weather_cache(
        self,
        city: str,
        temp,
        feels,
        humidity=None,
        rain_prob=None,
    ) -> None:
        from datetime import datetime, timezone, timedelta
        tz = timezone(timedelta(hours=8))
        self.notify_cache.setdefault("weather", {})[city] = {
            "temp": temp,
            "feels": feels,
            "humidity": humidity,
            "rain_prob": rain_prob,
            "ts": datetime.now(tz).isoformat(),
        }

    def setup_locks(self):
        self.ensure_locks()
        logger.info("asyncio.Lock 已在事件循環中初始化")

    @property
    def balance_lock(self) -> asyncio.Lock:
        if self._balance_lock is None:
            self._balance_lock = asyncio.Lock()
        return self._balance_lock

    @balance_lock.setter
    def balance_lock(self, value: Optional[asyncio.Lock]) -> None:
        self._balance_lock = value

    @property
    def save_lock(self) -> asyncio.Lock:
        if self._save_lock is None:
            self._save_lock = asyncio.Lock()
        return self._save_lock

    @save_lock.setter
    def save_lock(self, value: Optional[asyncio.Lock]) -> None:
        self._save_lock = value

    def ensure_locks(self) -> None:
        """在事件循環中確保鎖已建立，避免指令早於 on_ready 時崩潰。"""
        _ = self.balance_lock
        _ = self.save_lock

    async def _safe_reply(self, ctx_or_interaction, message: str) -> None:
        """相容 ApplicationContext / Interaction，並處理已回應或已 defer 的情況。"""
        try:
            response = getattr(ctx_or_interaction, "response", None)
            followup = getattr(ctx_or_interaction, "followup", None)
            respond = getattr(ctx_or_interaction, "respond", None)
            if response is not None and response.is_done():
                if followup is not None:
                    await followup.send(message, ephemeral=True)
                    return
            if respond is not None:
                await respond(message, ephemeral=True)
                return
            if response is not None and not response.is_done():
                await response.send_message(message, ephemeral=True)
        except Exception as e:
            logger.warning(f"無法送出攔截訊息：{e}")

    async def check_backup_status(self, interaction, command_name: str) -> bool:
        if self.economy_data_corrupted():
            await self._safe_reply(interaction, self.DATA_INTEGRITY_MESSAGE)
            return False
        if self.is_backing_up:
            await self._safe_reply(
                interaction,
                f"⚠️ 幽幽子正在進行數據備份，`/{command_name}` 暫時無法使用，請稍候再試哦～🌸",
            )
            return False
        return True

    async def check_economy_enabled(self, ctx_or_interaction, command_name: str) -> bool:
        """檢查該伺服器是否啟用經濟系統。關閉則攔截並回覆。"""
        if self.economy_data_corrupted():
            await self._safe_reply(ctx_or_interaction, self.DATA_INTEGRITY_MESSAGE)
            return False
        guild = getattr(ctx_or_interaction, "guild", None)
        if guild is None:
            await self._safe_reply(ctx_or_interaction, "🌸 幽靈幣系統只能在伺服器裡使用哦～")
            return False

        guild_id = str(guild.id)
        enabled = self.guild_config.get(guild_id, {}).get("economy_enabled", True)

        if not enabled:
            msg = (
                f"🌸 這個伺服器的幽靈幣系統目前已關閉～\n"
                f"`/{command_name}` 暫時無法使用。\n"
                f"想重新開啟的話，請管理員使用 `/toggle_economy` 哦。"
            )
            await self._safe_reply(ctx_or_interaction, msg)
            return False

        return True

    @staticmethod
    def _initialize_json(file_path: str, default: dict = None):
        if default is None:
            default = {}
        if not os.path.exists(file_path):
            try:
                os.makedirs(os.path.dirname(file_path), exist_ok=True)
                with open(file_path, "w", encoding="utf-8") as f:
                    json.dump(default, f, indent=4, ensure_ascii=False)
                logger.info(f"已創建 JSON 檔案：{file_path}")
            except Exception as e:
                logger.error(f"無法創建 JSON 檔案 {file_path}：{e}")

    @staticmethod
    def _initialize_yaml(file_path: str, default: dict = None):
        if default is None:
            default = {}
        if not os.path.exists(file_path):
            try:
                os.makedirs(os.path.dirname(file_path), exist_ok=True)
                with open(file_path, "w", encoding="utf-8") as f:
                    yaml.safe_dump(default, f, allow_unicode=True)
                logger.info(f"已創建 YAML 檔案：{file_path}")
            except Exception as e:
                logger.error(f"無法創建 YAML 檔案 {file_path}：{e}")

    # 載入時發現內容損壞的資料檔案（絕對路徑）。這些檔案在修復前不會被覆寫。
    _protected_json_files = set()
    # 受保護檔案 -> 保留的 .corrupt 副本路徑（若有）
    _protected_corrupt_copies = {}
    DATA_INTEGRITY_MESSAGE = "經濟系統資料異常，已暫停使用，請通知管理員～"

    @classmethod
    def _protect_corrupt_json(cls, file_path: str) -> None:
        abs_path = os.path.abspath(file_path)
        try:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_path = f"{file_path}.corrupt.{stamp}"
            shutil.copy2(file_path, backup_path)
            cls._protected_corrupt_copies[abs_path] = backup_path
            logger.error(f"JSON 檔案 {file_path} 內容損壞，已保留副本：{backup_path}；修復前不會覆寫原檔")
        except Exception as copy_error:
            logger.error(f"JSON 檔案 {file_path} 內容損壞，且無法建立副本：{copy_error}；修復前不會覆寫原檔")
        cls._protected_json_files.add(abs_path)

    @classmethod
    def _load_json(cls, file_path: str, default: dict = None) -> dict:
        if default is None:
            default = {}
        if not os.path.exists(file_path):
            return default
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if data is not None else default
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            logger.error(f"無法載入 JSON 檔案 {file_path}：{e}")
            cls._protect_corrupt_json(file_path)
            return default
        except Exception as e:
            # 讀取失敗（例如權限問題）也保護原檔，避免用空資料覆寫
            logger.error(f"無法載入 JSON 檔案 {file_path}：{e}")
            cls._protected_json_files.add(os.path.abspath(file_path))
            return default

    @classmethod
    def economy_data_corrupted(cls) -> bool:
        """是否有載入時損壞、目前受保護的資料檔案。"""
        return bool(cls._protected_json_files)

    @classmethod
    def protected_files_report(cls) -> str:
        lines = []
        for path in sorted(cls._protected_json_files):
            copy_path = cls._protected_corrupt_copies.get(path)
            lines.append(f"• {path}" + (f"（副本：{copy_path}）" if copy_path else "（未能建立副本）"))
        return "\n".join(lines)

    async def check_data_integrity(self, interaction) -> bool:
        """資料檔損壞時暫停經濟操作並回覆。回傳 True 表示可以繼續。"""
        if not self.economy_data_corrupted():
            return True
        await self._safe_reply(interaction, self.DATA_INTEGRITY_MESSAGE)
        return False

    @classmethod
    def _save_json(cls, file_path: str, data: dict) -> bool:
        if os.path.abspath(file_path) in cls._protected_json_files:
            logger.error(f"略過保存 {file_path}：此檔案載入時內容損壞，為避免覆蓋原始資料而不寫入")
            return False
        tmp_path = f"{file_path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            directory = os.path.dirname(file_path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, file_path)
            return True
        except Exception as e:
            logger.error(f"無法保存 JSON 檔案 {file_path}：{e}")
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            return False

    @classmethod
    def _load_yaml(cls, file_path: str, default: dict = None) -> dict:
        if default is None:
            default = {}
        if not os.path.exists(file_path):
            return default
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                return yaml.safe_load(f) or default
        except (yaml.YAMLError, UnicodeDecodeError) as e:
            logger.error(f"無法載入 YAML 檔案 {file_path}：{e}")
            cls._protect_corrupt_json(file_path)
            return default
        except Exception as e:
            logger.error(f"無法載入 YAML 檔案 {file_path}：{e}")
            cls._protected_json_files.add(os.path.abspath(file_path))
            return default

    @classmethod
    def _save_yaml(cls, file_path: str, data: dict) -> bool:
        if os.path.abspath(file_path) in cls._protected_json_files:
            logger.error(f"略過保存 {file_path}：此檔案載入時內容損壞，為避免覆蓋原始資料而不寫入")
            return False
        tmp_path = f"{file_path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            directory = os.path.dirname(file_path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                yaml.safe_dump(data, f, allow_unicode=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, file_path)
            return True
        except Exception as e:
            logger.error(f"無法保存 YAML 檔案 {file_path}：{e}")
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            return False

    def _init_db(self):
        self.db_path = os.path.join(self.config_dir, "sakura_bot.db")
        try:
            with sqlite3.connect(self.db_path, check_same_thread=False) as conn:
                cursor = conn.cursor()
                cursor.execute(
                    '''CREATE TABLE IF NOT EXISTS UserMessages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id TEXT,
                        message TEXT,
                        repeat_count INTEGER DEFAULT 0,
                        is_permanent BOOLEAN DEFAULT FALSE,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )'''
                )
                cursor.execute(
                    '''CREATE TABLE IF NOT EXISTS BackgroundInfo (
                        user_id TEXT PRIMARY KEY,
                        info TEXT
                    )'''
                )
                conn.commit()
                logger.info("已初始化 SQLite 資料庫")
        except sqlite3.Error as e:
            logger.error(f"無法初始化資料庫：{e}")

    def _save_snapshot(self, snapshot: dict) -> bool:
        # Invariant: active PVP records are embedded in balance.json ("_pvp_active_games")
        # and written in the same fsync + os.replace as player balances, so disk never has
        # an active record without the matching bet deduction, nor after payout/refund.
        self.last_save_results = {}
        balance_payload = dict(snapshot["balance"])
        # Solo blackjack refund state is embedded the same way ("_solo_bj_active").
        solo_active = {
            gid: dict(users) for gid, users in (snapshot.get("solo_bj_active") or {}).items()
            if isinstance(users, dict) and users
        }
        balance_payload.pop("_solo_bj_active", None)
        if solo_active:
            balance_payload["_solo_bj_active"] = solo_active
        if snapshot.get("solo_bj_migrated"):
            balance_payload["_solo_bj_migrated"] = True
        active_pvp = {
            k: v for k, v in (snapshot.get("pvp_active_games") or {}).items()
            if isinstance(v, dict) and v.get("status", "active") == "active"
        }
        if active_pvp:
            balance_payload["_pvp_active_games"] = active_pvp
        else:
            balance_payload.pop("_pvp_active_games", None)

        results_map = {}
        with self._io_lock:
            results_map["balance"] = self._save_json(f"{self.economy_dir}/balance.json", balance_payload)
            results_map["server_vault"] = self._save_json(f"{self.economy_dir}/server_vault.json", snapshot["server_vault"])
            results_map["personal_bank"] = self._save_json(f"{self.economy_dir}/personal_bank.json", snapshot["personal_bank"])
            results_map["credit"] = self._save_json(f"{self.economy_dir}/credit.json", snapshot["credit"])
            results_map["blackjack_data"] = self._save_json(f"{self.game_state_dir}/blackjack.json", snapshot["blackjack_data"])
            results_map["invalid_bet_count"] = self._save_json(f"{self.game_state_dir}/invalid_bets.json", snapshot["invalid_bet_count"])
            results_map["bot_status"] = self._save_json(f"{self.bot_state_dir}/bot_status.json", snapshot["bot_status"])
            results_map["dm_messages"] = self._save_json(f"{self.config_dir}/dm_messages.json", snapshot["dm_messages"])
            results_map["fishingbackpack"] = self._save_json(f"{self.player_data_dir}/fishingbackpack.json", snapshot["fishingbackpack"])
            results_map["user_config"] = self._save_yaml(f"{self.player_data_dir}/user_config.yml", snapshot["user_config"])
            results_map["guild_config"] = self._save_json(f"{self.data_dir}/guild_config.json", snapshot["guild_config"])
            results_map["notify_cache"] = self._save_json(
                f"{self.data_dir}/notify_cache.json",
                snapshot["notify_cache"],
            )
        self.last_save_results = results_map
        return all(r is not False for r in results_map.values())

    def _build_snapshot(self) -> dict:
        # 確保舊版 blackjack.json 的進行中單人對局已遷移到內嵌紀錄
        try:
            from utils.blackjack_recovery import _get_solo_store
            _get_solo_store(self)
        except Exception:
            logger.exception("遷移單人 21 點進行中紀錄失敗")
        return {
            "balance": copy.deepcopy(self.balance),
            "pvp_active_games": copy.deepcopy(getattr(self, "pvp_active_games", {})),
            "solo_bj_active": copy.deepcopy(getattr(self, "solo_bj_active", {})),
            "solo_bj_migrated": bool(getattr(self, "solo_bj_migrated", False)),
            "server_vault": copy.deepcopy(self.server_vault),
            "personal_bank": copy.deepcopy(self.personal_bank),
            "credit": copy.deepcopy(self.credit),
            "blackjack_data": copy.deepcopy(self.blackjack_data),
            "invalid_bet_count": copy.deepcopy(self.invalid_bet_count),
            "bot_status": copy.deepcopy(self.bot_status),
            "dm_messages": copy.deepcopy(self.dm_messages),
            "fishingbackpack": copy.deepcopy(self.fishingbackpack),
            "user_config": copy.deepcopy(self.user_config),
            "guild_config": copy.deepcopy(self.guild_config),
            "notify_cache": copy.deepcopy(self.notify_cache),
        }

    def save_all(self) -> bool:
        ok = self._save_snapshot(self._build_snapshot())
        if ok:
            logger.info("數據已安全保存")
        else:
            logger.critical("數據保存未完全成功，請檢查上方的錯誤紀錄")
        return ok

    async def save_all_async(self) -> bool:
        self.ensure_locks()
        async with self.save_lock:
            snapshot = self._build_snapshot()
            ok = await asyncio.to_thread(self._save_snapshot, snapshot)
        if ok:
            logger.info("數據已安全保存")
        else:
            logger.critical("數據保存未完全成功，請檢查上方的錯誤紀錄")
        return ok


# ----------- 幽幽子的靈魂啟動 -----------
bot.data_manager = SakuraDataManager()
bot.start_time = time()
bot.last_activity_time = bot.start_time
bot.run_mode = RUN_MODE

# ----------- 載入指令與事件的花瓣 -----------
BASE_DIR = Path(__file__).parent.resolve()
CRITICAL_EXTENSIONS = {
    # "commands.economy",
}
load_errors = []

for folder_name in ['commands', 'events']:
    folder_path = BASE_DIR / folder_name
    if not folder_path.exists():
        logger.warning(f"未找到花園路徑 {folder_path}，略過載入")
        continue

    for file_path in folder_path.rglob('*.py'):
        if file_path.name == '__init__.py':
            continue

        relative_path = file_path.relative_to(BASE_DIR)
        extension_name = str(relative_path).replace(os.sep, '.')[:-3]

        try:
            bot.load_extension(extension_name)
            logger.info(f"已載入花瓣模組：{extension_name}")
        except Exception as e:
            logger.error(f"無法載入模組 {extension_name}：{e}", exc_info=True)
            if extension_name in CRITICAL_EXTENSIONS:
                load_errors.append(extension_name)

if load_errors:
    logger.critical(f"以下必要模組載入失敗，幽幽子拒絕以殘缺狀態甦醒：{load_errors}")
    sys.exit(1)

# ----------- 喚醒幽幽子，步入 Discord 世界 -----------
try:
    bot.run(BOT_TOKEN)
except KeyboardInterrupt:
    logger.info("幽幽子正在優雅地離去... (KeyboardInterrupt)")
except Exception as e:
    logger.critical(f"幽幽子遭遇致命錯誤：{e}", exc_info=True)
finally:
    logger.info("正在封存所有記憶...")
    bot.data_manager.save_all()
    logger.info("靈魂已歸於寂靜")

if getattr(bot, "_should_restart", False):
    logger.info("🔄 幽幽子即將重生，執行進程替換...")
    os.execv(sys.executable, [sys.executable] + sys.argv)
