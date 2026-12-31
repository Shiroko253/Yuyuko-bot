import os
import math
import time
import logging
import asyncio
from collections import deque
from datetime import datetime, timezone, timedelta
from typing import Optional
import discord
from discord.ext import commands
import aiohttp
from discord import Webhook, Embed
from utils.aiohttp_cleanup import close_client_session, schedule_close_session

logger = logging.getLogger("SakuraBot.events.disconnect")

# 靈訊通道，通往冥界的花瓣信使
WEBHOOK_URL = os.getenv("WEBHOOK_URL")

# 時區設定（UTC+8 馬來西亞/台灣/新加坡時區）
LOCAL_TIMEZONE = timezone(timedelta(hours=8))


def get_local_time() -> datetime:
    """獲取本地時間（UTC+8）"""
    return datetime.now(LOCAL_TIMEZONE)


def get_date_key() -> str:
    """獲取當前日期作為 key（YYYY-MM-DD）"""
    return get_local_time().strftime("%Y-%m-%d")


def format_timestamp(dt: datetime) -> str:
    """格式化時間戳為易讀格式"""
    return dt.strftime("%Y-%m-%d %H:%M:%S")


class SakuraDrift(commands.Cog):
    """幽幽子以心跳監控靈魂脈動：察覺異常波動即提前存檔，斷線時守護資料不遺失"""

    def __init__(self, bot: discord.Bot):
        self.bot = bot

        self.last_disconnect_time: Optional[datetime] = None
        self.first_disconnect_time: Optional[datetime] = None

        # 當天短時間計數器（用於實時警告）
        self.session_disconnect_count = 0
        self.session_reconnect_count = 0

        # 斷線監控參數
        self.MAX_DISCONNECTS = 3          # 短時間內最大斷線次數警告
        self.MAX_DOWN_TIME = 20           # 最大斷線時間（秒）
        self.CHECK_INTERVAL = 3           # 心跳檢查間隔（秒）
        self.DISCONNECT_RESET_TIME = 300  # 5 分鐘內斷線超過次數才警告
        self.HISTORY_RETENTION_DAYS = 14  # 保留歷史記錄天數

        # 心跳異常預警與緊急預存參數
        self.LATENCY_WARN_MS = 400.0        # 絕對高延遲門檻（ms）
        self.LATENCY_SPIKE_RATIO = 2.5      # 相較近期平均延遲的突波倍數
        self.LATENCY_SPIKE_MIN_MS = 200.0   # 突波判定最低延遲（避免 20ms -> 60ms 誤觸）
        self.LOOP_LAG_WARN_SEC = 1.5        # 事件迴圈卡頓門檻（秒）
        self.EMERGENCY_SAVE_COOLDOWN = 15.0 # 緊急預存冷卻時間（秒）

        self._latency_window: deque[float] = deque(maxlen=12)
        self._last_emergency_save_mono: float = 0.0
        self._save_lock = asyncio.Lock()

        self.bg_task: Optional[asyncio.Task] = None
        self._unloaded = False
        self.alert_sent = False
        self.session: Optional[aiohttp.ClientSession] = None

        logger.info("心跳與斷線監控系統已載入，幽幽子開始守望櫻花湖")

        # Hot reload while the bot is already running: start the heartbeat now.
        # Never create tasks here during normal startup (no running loop yet).
        try:
            if self.bot.is_ready() and self.bot.loop.is_running():
                self.bot.loop.create_task(self._ensure_heartbeat_later())
        except Exception as e:
            logger.warning(f"熱重載時無法啟動心跳守望: {e}")

    def _is_shutting_down(self) -> bool:
        return bool(getattr(self.bot, "_is_shutting_down", False)) or self.bot.is_closed()

    def _init_bot_status(self) -> None:
        """初始化 bot_status 的數據結構"""
        if not hasattr(self.bot, "data_manager"):
            logger.warning("data_manager 不存在，無法初始化狀態")
            return

        if "history" not in self.bot.data_manager.bot_status:
            self.bot.data_manager.bot_status["history"] = {}

        today = get_date_key()
        if today not in self.bot.data_manager.bot_status["history"]:
            self.bot.data_manager.bot_status["history"][today] = {
                "disconnect": 0,
                "reconnect": 0,
                "events": [],
            }

    async def _emergency_save(self, reason: str, force: bool = False) -> bool:
        """偵測到心跳異常波動或斷線前兆時，立刻把記憶體資料安全寫入硬碟"""
        if self._is_shutting_down() or not hasattr(self.bot, "data_manager"):
            return False

        now_mono = time.monotonic()
        if not force and (now_mono - self._last_emergency_save_mono) < self.EMERGENCY_SAVE_COOLDOWN:
            return False

        async with self._save_lock:
            now_mono = time.monotonic()
            if not force and (now_mono - self._last_emergency_save_mono) < self.EMERGENCY_SAVE_COOLDOWN:
                return False
            self._last_emergency_save_mono = now_mono
            try:
                logger.warning(f"💓 偵測到心跳波動（{reason}），提前保存所有資料防止遺失...")
                await self.bot.data_manager.save_all_async()
                logger.info(f"💾 心跳異常預存完成（觸發原因：{reason}）")
                return True
            except Exception as e:
                logger.error(f"心跳異常預存失敗: {e}", exc_info=True)
                return False

    def _detect_heartbeat_anomaly(self, loop_drift: float) -> Optional[str]:
        """檢查事件迴圈與 Discord Gateway 心跳是否出現異常波動"""
        reasons = []

        if loop_drift >= self.LOOP_LAG_WARN_SEC:
            reasons.append(f"事件迴圈卡頓 +{loop_drift:.2f}s")

        raw_latency = getattr(self.bot, "latency", None)
        if raw_latency is None or not math.isfinite(raw_latency) or raw_latency < 0:
            if self.bot.is_ready() and self.last_disconnect_time is None:
                reasons.append("Gateway 心跳失聯（無有效延遲）")
        else:
            latency_ms = raw_latency * 1000.0
            if latency_ms >= self.LATENCY_WARN_MS:
                reasons.append(f"Gateway 高延遲 {latency_ms:.0f}ms")
            elif len(self._latency_window) >= 4:
                avg_ms = sum(self._latency_window) / len(self._latency_window)
                if (
                    latency_ms >= self.LATENCY_SPIKE_MIN_MS
                    and avg_ms > 0
                    and latency_ms >= avg_ms * self.LATENCY_SPIKE_RATIO
                ):
                    reasons.append(
                        f"延遲突波 {latency_ms:.0f}ms（近期平均 {avg_ms:.0f}ms）"
                    )

            # 只把健康的心跳樣本放進基準線，避免單次異常拉高平均
            if latency_ms < self.LATENCY_WARN_MS:
                self._latency_window.append(latency_ms)

        return " / ".join(reasons) if reasons else None

    async def save_event(self, event_type: str, details: dict = None) -> None:
        """保存事件到 bot_status.json 的歷史記錄"""
        if self._is_shutting_down() or not hasattr(self.bot, "data_manager"):
            return

        try:
            today = get_date_key()
            now = get_local_time()

            if "history" not in self.bot.data_manager.bot_status:
                self.bot.data_manager.bot_status["history"] = {}

            if today not in self.bot.data_manager.bot_status["history"]:
                self.bot.data_manager.bot_status["history"][today] = {
                    "disconnect": 0,
                    "reconnect": 0,
                    "events": [],
                }

            today_data = self.bot.data_manager.bot_status["history"][today]

            if event_type == "disconnect":
                today_data["disconnect"] += 1
            elif event_type == "reconnect":
                today_data["reconnect"] += 1

            event_record = {
                "type": event_type,
                "time": format_timestamp(now),
                "timestamp": now.isoformat(),
            }
            if details:
                event_record.update(details)

            today_data["events"].append(event_record)
            self._cleanup_old_records()

            async with self._save_lock:
                self._last_emergency_save_mono = time.monotonic()
                await self.bot.data_manager.save_all_async()
            logger.debug(f"事件已保存: {event_type} at {format_timestamp(now)}")

        except Exception as e:
            logger.error(f"保存事件失敗: {e}", exc_info=True)

    def _cleanup_old_records(self) -> None:
        """清理過期的舊記錄，避免佔用空間"""
        if not hasattr(self.bot, "data_manager"):
            return

        try:
            history = self.bot.data_manager.bot_status.get("history", {})
            if not history:
                return

            today = get_local_time()
            cutoff_date = (today - timedelta(days=self.HISTORY_RETENTION_DAYS)).strftime("%Y-%m-%d")

            dates_to_remove = [date for date in history.keys() if date < cutoff_date]
            if dates_to_remove:
                for date in dates_to_remove:
                    events_count = len(history[date].get("events", []))
                    disconnect_count = history[date].get("disconnect", 0)
                    del history[date]
                    logger.info(
                        f"已清理舊記錄: {date} "
                        f"(斷線 {disconnect_count} 次, {events_count} 個事件)"
                    )
                logger.info(
                    f"清理完成: 刪除了 {len(dates_to_remove)} 天的舊記錄 "
                    f"（保留 {self.HISTORY_RETENTION_DAYS} 天內的記錄）"
                )
        except Exception as e:
            logger.error(f"清理舊記錄失敗: {e}", exc_info=True)

    def get_today_stats(self) -> dict:
        """獲取今天的統計資料"""
        if not hasattr(self.bot, "data_manager"):
            return {"disconnect": 0, "reconnect": 0}

        today = get_date_key()
        history = self.bot.data_manager.bot_status.get("history", {})
        today_data = history.get(today, {"disconnect": 0, "reconnect": 0})

        return {
            "disconnect": today_data.get("disconnect", 0),
            "reconnect": today_data.get("reconnect", 0),
        }

    async def send_sakura_alert(self, message: str) -> None:
        """透過 Webhook 送出幽幽子的警訊，猶如櫻瓣飄向遠方"""
        if self._is_shutting_down():
            return
        if not WEBHOOK_URL:
            logger.warning("未找到靈訊通道 WEBHOOK_URL，無法傳遞警訊")
            return

        if not self.session or self.session.closed:
            self.session = aiohttp.ClientSession()

        try:
            webhook = Webhook.from_url(WEBHOOK_URL, session=self.session)
            embed = Embed(
                title="🌸 【冥界警報】幽幽子的低語 🌸",
                description=f"📢 {message}",
                color=discord.Color.from_rgb(255, 165, 0),
                timestamp=get_local_time(),
            )
            embed.set_footer(text="⚠️ 來自冥界的櫻花警示 • UTC+8")
            await webhook.send(embed=embed)
            logger.info("警訊已送出，櫻瓣隨風飄揚")
        except Exception as e:
            logger.error(f"靈訊傳送失敗: {e}", exc_info=True)

    def _ensure_heartbeat(self) -> None:
        """啟動心跳守望任務；已經在跑就不再重複啟動"""
        if self._unloaded:
            return
        if self.bg_task is None or self.bg_task.done():
            self.bg_task = asyncio.create_task(self._heartbeat_watch())
            logger.info("幽幽子的心跳守望任務已啟動")

    async def _ensure_heartbeat_later(self) -> None:
        self._ensure_heartbeat()

    async def close_http_session(self) -> None:
        if self.bg_task and not self.bg_task.done():
            self.bg_task.cancel()
            try:
                await self.bg_task
            except asyncio.CancelledError:
                pass
        await close_client_session(self.session)
        self.session = None

    def cog_unload(self) -> None:
        """Pycord 的 cog_unload 必須是同步函式，不能是 coroutine。"""
        self._unloaded = True
        if self.bg_task and not self.bg_task.done():
            self.bg_task.cancel()
        schedule_close_session(self.session, getattr(self.bot, "loop", None))
        logger.info("幽幽子的心跳守望任務已停止")

    async def _heartbeat_watch(self) -> None:
        """心跳巡檢：持續監測延遲/卡頓波動提前存檔，並追蹤長時間斷線"""
        try:
            while not self._is_shutting_down():
                t0 = time.monotonic()
                await asyncio.sleep(self.CHECK_INTERVAL)
                if self._is_shutting_down():
                    break

                loop_drift = max(0.0, (time.monotonic() - t0) - self.CHECK_INTERVAL)

                # 1. 心跳波動檢查：發現異常就提前存檔防呆
                anomaly = self._detect_heartbeat_anomaly(loop_drift)
                if anomaly:
                    await self._emergency_save(anomaly)

                # 2. 長時間斷線檢查
                if self.last_disconnect_time and not self.alert_sent:
                    elapsed = (get_local_time() - self.last_disconnect_time).total_seconds()
                    if elapsed > self.MAX_DOWN_TIME:
                        stats = self.get_today_stats()
                        await self.send_sakura_alert(
                            f"⚠️ 幽幽子已迷失超過 **{self.MAX_DOWN_TIME}** 秒，靈魂漂流於冥界!\n"
                            f"💾 資料已在心跳異常與斷線時安全保存\n"
                            f"⏰ 斷線時間: **{format_timestamp(self.last_disconnect_time)}**\n"
                            f"📊 今日統計: 斷線 {stats['disconnect']} 次 | 重連 {stats['reconnect']} 次"
                        )
                        self.alert_sent = True

                # 3. 重置短時間斷線計數
                if self.first_disconnect_time:
                    time_since_first = (get_local_time() - self.first_disconnect_time).total_seconds()
                    if time_since_first > self.DISCONNECT_RESET_TIME:
                        logger.info(f"斷線計數重置（超過 {self.DISCONNECT_RESET_TIME} 秒）")
                        self.session_disconnect_count = 0
                        self.first_disconnect_time = None

        except asyncio.CancelledError:
            logger.info("心跳守望任務已停止")
            raise
        except Exception as e:
            logger.error(f"心跳守望任務發生錯誤: {e}", exc_info=True)
            if not self._is_shutting_down() and not self._unloaded:
                await asyncio.sleep(self.CHECK_INTERVAL)
                if not self._is_shutting_down() and not self._unloaded:
                    self.bg_task = asyncio.create_task(self._heartbeat_watch())

    @commands.Cog.listener()
    async def on_disconnect(self) -> None:
        """當心跳驟停（非正常關機的斷線），立刻落盤保底並記錄"""
        if self._is_shutting_down():
            return

        now = get_local_time()
        self.session_disconnect_count += 1
        self.last_disconnect_time = now
        self.alert_sent = False

        if self.first_disconnect_time is None:
            self.first_disconnect_time = now

        logger.warning(
            f"💔 幽幽子心跳中斷於 {format_timestamp(now)}（本次累計: {self.session_disconnect_count} 次）"
        )

        # save_event 會連帶執行 save_all_async()，確保斷線瞬間資料安全落盤
        await self.save_event("disconnect", {
            "session_count": self.session_disconnect_count,
        })

        if self.session_disconnect_count >= self.MAX_DISCONNECTS:
            time_span = (now - self.first_disconnect_time).total_seconds() if self.first_disconnect_time else 0
            stats = self.get_today_stats()
            await self.send_sakura_alert(
                f"🚨 **頻繁斷線警報!**\n"
                f"幽幽子在 **{time_span:.1f}** 秒內已心跳中斷 **{self.session_disconnect_count}** 次，靈魂動盪!\n"
                f"💾 數據已於波動與斷線當下自動保存\n"
                f"⏰ 最後斷線時間: **{format_timestamp(now)}**\n"
                f"📊 今日累計: 斷線 {stats['disconnect']} 次"
            )

    @commands.Cog.listener()
    async def on_resumed(self) -> None:
        """當幽幽子心跳恢復，靈魂重返現世"""
        if self._is_shutting_down():
            return

        now = get_local_time()
        self.session_reconnect_count += 1

        downtime = 0.0
        downtime_str = "未知"
        if self.last_disconnect_time:
            downtime = (now - self.last_disconnect_time).total_seconds()
            if downtime >= 60:
                minutes = int(downtime // 60)
                seconds = int(downtime % 60)
                downtime_str = f"{minutes}分{seconds}秒"
            else:
                downtime_str = f"{downtime:.1f}秒"

        logger.info(
            f"💓 幽幽子心跳恢復於 {format_timestamp(now)} "
            f"（中斷時長: {downtime_str}, 本次累計重連: {self.session_reconnect_count} 次）"
        )

        await self.save_event("reconnect", {
            "downtime_seconds": downtime,
            "downtime_formatted": downtime_str,
            "session_count": self.session_reconnect_count,
        })

        if downtime > self.MAX_DOWN_TIME:
            stats = self.get_today_stats()
            await self.send_sakura_alert(
                f"✅ **幽幽子心跳已恢復，重返現世!**\n"
                f"⏱️ 中斷時長: **{downtime_str}**\n"
                f"⏰ 重連時間: **{format_timestamp(now)}**\n"
                f"📊 今日統計: 斷線 {stats['disconnect']} 次 | 重連 {stats['reconnect']} 次"
            )

        self.last_disconnect_time = None
        self.alert_sent = False

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """當 Bot 完全就緒時啟動心跳守望"""
        self._init_bot_status()
        now = get_local_time()
        stats = self.get_today_stats()

        logger.info(
            f"🌸 Bot 完全就緒於 {format_timestamp(now)} "
            f"（今日統計: 斷線 {stats['disconnect']} 次, 重連 {stats['reconnect']} 次）"
        )
        self._ensure_heartbeat()


def setup(bot: discord.Bot):
    """將幽幽子的心跳與漂流守望模組載入 Discord 世界"""
    bot.add_cog(SakuraDrift(bot))
    logger.info("幽幽子的心跳與漂流守望模組已綻放")
