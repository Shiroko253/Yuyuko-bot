"""Per-guild voice music playback for Yuyuko."""

from __future__ import annotations

import asyncio
import logging
import shutil
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

import discord
from discord.ext import commands

logger = logging.getLogger("SakuraBot.commands.music")

IDLE_DISCONNECT_SECONDS = 180
MAX_QUEUE_SIZE = 50
DEFAULT_VOLUME = 50
FFMPEG_BEFORE = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
FFMPEG_OPTIONS = "-vn"
SEARCH_LIMIT = 5
SOUNDCLOUD_HOSTS = {
    "soundcloud.com",
    "www.soundcloud.com",
    "m.soundcloud.com",
    "on.soundcloud.com",
}
UNSUPPORTED_LINK_MESSAGE = "只支援 SoundCloud 的歌名或連結哦～"
PREVIEW_MESSAGE = "這首歌在 SoundCloud 只能試聽片段，可能是 Go+ 限制，幽幽子沒辦法完整播放～"
BLOCKED_MESSAGE = "這首歌在 SoundCloud 無法播放，可能是地區或版權限制～"


@dataclass
class Track:
    title: str
    webpage_url: str
    requester_id: int
    requester_name: str
    uploader: str = "未知上傳者"
    duration: Optional[int] = None
    thumbnail: Optional[str] = None


@dataclass
class GuildQueue:
    """In-memory queue state. Playback itself stays in the Music cog."""

    items: list[Track] = field(default_factory=list)
    current: Optional[Track] = None
    volume: int = DEFAULT_VOLUME
    text_channel_id: Optional[int] = None
    starting: bool = False

    def enqueue(self, track: Track) -> int:
        if len(self.items) >= MAX_QUEUE_SIZE:
            raise ValueError("queue_full")
        self.items.append(track)
        return len(self.items)

    def pop_next(self) -> Optional[Track]:
        if not self.items:
            self.current = None
            return None
        self.current = self.items.pop(0)
        return self.current

    def clear(self) -> None:
        self.items.clear()
        self.current = None
        self.starting = False

    def set_volume(self, value: int) -> int:
        self.volume = max(0, min(100, int(value)))
        return self.volume

    def snapshot(self) -> list[Track]:
        return list(self.items)


def looks_like_url(query: str) -> bool:
    text = (query or "").strip().lower()
    return text.startswith("http://") or text.startswith("https://")


def is_soundcloud_url(query: str) -> bool:
    if not looks_like_url(query):
        return False
    host = (urlparse(query.strip()).hostname or "").lower()
    return host in SOUNDCLOUD_HOSTS or host.endswith(".soundcloud.com")


def is_soundcloud_playlist_url(query: str) -> bool:
    if not is_soundcloud_url(query):
        return False
    path = (urlparse(query.strip()).path or "").lower()
    return "/sets/" in path


class MusicResolveError(Exception):
    """User-facing SoundCloud resolve failure."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def format_duration(seconds: Optional[int]) -> str:
    if seconds is None or seconds < 0:
        return "未知"
    seconds = int(seconds)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def channel_has_listeners(channel: Optional[discord.abc.GuildChannel], bot_id: Optional[int]) -> bool:
    if channel is None:
        return False
    members = getattr(channel, "members", []) or []
    for member in members:
        if getattr(member, "bot", False):
            continue
        if bot_id is not None and member.id == bot_id:
            continue
        return True
    return False


def is_preview_format(fmt: dict) -> bool:
    format_id = str(fmt.get("format_id") or "").lower()
    url = str(fmt.get("url") or "")
    return (
        "preview" in format_id
        or "/preview/" in url
        or "/playlist/0/30/" in url
        or "/preview/0/30/" in url
    )


def pick_stream_url(info: dict) -> str:
    """Return a full-length stream URL, or raise if the track is preview-only."""
    formats = [fmt for fmt in (info.get("formats") or []) if isinstance(fmt, dict) and fmt.get("url")]
    full_formats = [fmt for fmt in formats if not is_preview_format(fmt)]
    if full_formats:
        full_formats.sort(key=lambda fmt: fmt.get("abr") or 0)
        return full_formats[-1]["url"]
    if formats and all(is_preview_format(fmt) for fmt in formats):
        raise MusicResolveError(PREVIEW_MESSAGE)
    stream_url = info.get("url")
    if stream_url and not is_preview_format(info):
        return stream_url
    if stream_url and is_preview_format(info):
        raise MusicResolveError(PREVIEW_MESSAGE)
    raise MusicResolveError(BLOCKED_MESSAGE)


def track_info_from_soundcloud(info: dict) -> dict:
    if not info:
        raise MusicResolveError("找不到這首歌")
    extractor = str(info.get("extractor_key") or info.get("extractor") or "").lower()
    webpage_url = info.get("webpage_url") or info.get("original_url") or ""
    if extractor and "soundcloud" not in extractor:
        raise MusicResolveError(UNSUPPORTED_LINK_MESSAGE)
    if webpage_url and looks_like_url(webpage_url) and not is_soundcloud_url(webpage_url):
        raise MusicResolveError(UNSUPPORTED_LINK_MESSAGE)
    if info.get("is_live"):
        raise MusicResolveError("直播目前不能加入歌單～")

    duration = info.get("duration")
    try:
        duration = int(duration) if duration is not None else None
    except (TypeError, ValueError):
        duration = None

    return {
        "title": info.get("title") or "未命名的歌曲",
        "uploader": info.get("uploader") or info.get("channel") or "未知上傳者",
        "webpage_url": webpage_url,
        "stream_url": pick_stream_url(info),
        "duration": duration,
        "thumbnail": info.get("thumbnail"),
    }


def _ydl_options(*, playlist: bool) -> dict:
    return {
        "format": "bestaudio/best",
        "noplaylist": not playlist,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": False,
        "playlistend": MAX_QUEUE_SIZE if playlist else None,
    }


def _extract_info(query: str, *, playlist: bool) -> dict:
    import yt_dlp

    with yt_dlp.YoutubeDL(_ydl_options(playlist=playlist)) as ydl:
        info = ydl.extract_info(query, download=False)
    if not info:
        raise MusicResolveError("找不到這首歌")
    return info


def _entries_from_info(info: dict) -> list[dict]:
    if info.get("entries") is None and info.get("_type") != "playlist":
        return [info]
    return [entry for entry in (info.get("entries") or []) if entry]


def resolve_soundcloud_query(query: str) -> list[dict]:
    """Resolve a SoundCloud search, track, or set. Call this off the event loop."""
    text = (query or "").strip()
    if not text:
        raise MusicResolveError("請輸入 SoundCloud 歌名或連結～")
    if looks_like_url(text) and not is_soundcloud_url(text):
        raise MusicResolveError(UNSUPPORTED_LINK_MESSAGE)

    if is_soundcloud_playlist_url(text):
        info = _extract_info(text, playlist=True)
        resolved = []
        last_error = None
        for entry in _entries_from_info(info)[:MAX_QUEUE_SIZE]:
            try:
                if not entry.get("formats") and entry.get("webpage_url"):
                    entry = _extract_info(entry["webpage_url"], playlist=False)
                resolved.append(track_info_from_soundcloud(entry))
            except MusicResolveError as exc:
                last_error = exc
                continue
            except Exception:
                continue
        if not resolved:
            raise last_error or MusicResolveError(BLOCKED_MESSAGE)
        return resolved

    if is_soundcloud_url(text):
        try:
            info = _extract_info(text, playlist=False)
        except MusicResolveError:
            raise
        except Exception as exc:
            message = str(exc).lower()
            if "geo" in message or "block" in message or "not available" in message:
                raise MusicResolveError(BLOCKED_MESSAGE) from exc
            raise MusicResolveError("幽幽子找不到這首 SoundCloud 歌曲～") from exc
        if info.get("entries") is not None:
            entries = _entries_from_info(info)
            if not entries:
                raise MusicResolveError("找不到這首歌")
            info = entries[0]
        return [track_info_from_soundcloud(info)]

    try:
        info = _extract_info(f"scsearch{SEARCH_LIMIT}:{text}", playlist=True)
    except Exception as exc:
        raise MusicResolveError("幽幽子在 SoundCloud 搜尋時出了點狀況～") from exc

    last_error = MusicResolveError("幽幽子在 SoundCloud 找不到可以播放的歌～")
    for entry in _entries_from_info(info):
        try:
            if not entry.get("formats") and (entry.get("webpage_url") or entry.get("url")):
                entry = _extract_info(entry.get("webpage_url") or entry.get("url"), playlist=False)
            return [track_info_from_soundcloud(entry)]
        except MusicResolveError as exc:
            last_error = exc
            continue
        except Exception:
            continue
    raise last_error


def extract_track_info(query: str) -> dict:
    """Resolve one queued SoundCloud track URL back into a fresh stream."""
    results = resolve_soundcloud_query(query)
    if not results:
        raise MusicResolveError("找不到這首歌")
    return results[0]


def ensure_opus_loaded() -> None:
    if discord.opus.is_loaded():
        return
    for name in ("libopus.so.0", "libopus.so", "opus"):
        try:
            discord.opus.load_opus(name)
            if discord.opus.is_loaded():
                return
        except Exception:
            continue
    logger.warning("找不到 libopus，語音播放可能無法使用")


class Music(commands.Cog):
    """幽幽子的櫻花留聲機：只負責在語音頻道播放歌曲。"""

    def __init__(self, bot: discord.Bot):
        self.bot = bot
        self.states: dict[int, GuildQueue] = {}
        self.locks: dict[int, asyncio.Lock] = {}
        self.idle_tasks: dict[int, asyncio.Task] = {}
        self.generations: dict[int, int] = {}
        ensure_opus_loaded()
        logger.info("🌸 櫻花留聲機已醒，等著在語音頻道唱歌～")

    def cog_unload(self) -> None:
        for task in list(self.idle_tasks.values()):
            task.cancel()
        self.idle_tasks.clear()
        for voice in list(getattr(self.bot, "voice_clients", []) or []):
            try:
                voice.stop()
            except Exception:
                pass

    async def cog_load(self) -> None:
        self._install_close_hook()

    def _install_close_hook(self) -> None:
        """Disconnect voice before the existing bot.close cleanup runs."""
        if getattr(self.bot, "_music_close_hook_installed", False):
            return
        original_close = self.bot.close

        async def close_with_music(*args, **kwargs):
            try:
                await self.disconnect_all()
            except Exception:
                logger.exception("關閉語音連線失敗")
            result = original_close(*args, **kwargs)
            if asyncio.iscoroutine(result):
                await result

        self.bot.close = close_with_music
        self.bot._music_close_hook_installed = True

    def _state(self, guild_id: int) -> GuildQueue:
        return self.states.setdefault(guild_id, GuildQueue())

    def _lock(self, guild_id: int) -> asyncio.Lock:
        return self.locks.setdefault(guild_id, asyncio.Lock())

    def _bump_generation(self, guild_id: int) -> int:
        self.generations[guild_id] = self.generations.get(guild_id, 0) + 1
        return self.generations[guild_id]

    def _cancel_idle(self, guild_id: int) -> None:
        task = self.idle_tasks.pop(guild_id, None)
        if task and not task.done():
            task.cancel()

    def _schedule_idle(self, guild_id: int) -> None:
        self._cancel_idle(guild_id)
        self.idle_tasks[guild_id] = asyncio.create_task(self._idle_disconnect(guild_id))

    async def _idle_disconnect(self, guild_id: int) -> None:
        try:
            await asyncio.sleep(IDLE_DISCONNECT_SECONDS)
            guild = self.bot.get_guild(guild_id)
            voice = guild.voice_client if guild else None
            state = self.states.get(guild_id)
            if voice is None or (state and (state.current or state.items)):
                return
            if voice.is_playing() or voice.is_paused():
                return
            await self._announce(guild_id, "🌸 頻道安靜了一陣子，幽幽子先回去休息囉～")
            await self._disconnect_guild(guild_id, clear=True)
        except asyncio.CancelledError:
            return

    async def disconnect_all(self) -> None:
        guild_ids = set(self.states) | {
            voice.guild.id for voice in list(getattr(self.bot, "voice_clients", []) or []) if voice.guild
        }
        for guild_id in guild_ids:
            await self._disconnect_guild(guild_id, clear=True)

    async def _disconnect_guild(self, guild_id: int, *, clear: bool) -> None:
        self._cancel_idle(guild_id)
        self._bump_generation(guild_id)
        guild = self.bot.get_guild(guild_id)
        voice = guild.voice_client if guild else None
        if voice is not None:
            try:
                if voice.is_playing() or voice.is_paused():
                    voice.stop()
            except Exception:
                pass
            try:
                await voice.disconnect(force=True)
            except Exception as e:
                logger.warning("離開語音頻道失敗: %s", e)
        if clear:
            state = self.states.get(guild_id)
            if state:
                state.clear()

    async def _announce(self, guild_id: int, content: str = "", embed: Optional[discord.Embed] = None) -> None:
        state = self.states.get(guild_id)
        channel_id = state.text_channel_id if state else None
        if not channel_id:
            return
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            return
        try:
            await channel.send(content=content or None, embed=embed)
        except Exception as e:
            logger.warning("無法送出播放訊息: %s", e)

    def _voice_channel_of(self, ctx: discord.ApplicationContext):
        author = ctx.author
        voice_state = getattr(author, "voice", None)
        channel = getattr(voice_state, "channel", None)
        return channel

    async def _ensure_same_voice(self, ctx: discord.ApplicationContext) -> Optional[discord.VoiceClient]:
        if not ctx.guild:
            await self._reply(ctx, "🌸 語音指令只能在伺服器裡使用哦～")
            return None
        channel = self._voice_channel_of(ctx)
        voice = ctx.guild.voice_client
        if channel is None:
            await self._reply(ctx, "🌸 先進入一個語音頻道，幽幽子才找得到你哦～")
            return None
        if voice is None or not voice.is_connected():
            await self._reply(ctx, "🌸 幽幽子還沒進語音頻道，先用 `/join` 或 `/play` 叫她過來吧～")
            return None
        if voice.channel and voice.channel.id != channel.id:
            await self._reply(ctx, "🌸 要和幽幽子待在同一個語音頻道，才能點歌哦～")
            return None
        return voice

    async def _reply(self, ctx: discord.ApplicationContext, message: str, *, embed: Optional[discord.Embed] = None) -> None:
        kwargs = {"ephemeral": True}
        if embed is not None:
            kwargs = {"embed": embed, "ephemeral": False}
        if ctx.response.is_done():
            await ctx.followup.send(message if embed is None else None, **kwargs)
        else:
            await ctx.respond(message if embed is None else None, **kwargs)

    async def _connect_to_author(self, ctx: discord.ApplicationContext) -> Optional[discord.VoiceClient]:
        if not ctx.guild:
            await self._reply(ctx, "🌸 語音指令只能在伺服器裡使用哦～")
            return None
        channel = self._voice_channel_of(ctx)
        if channel is None:
            await self._reply(ctx, "🌸 先進入一個語音頻道，幽幽子才過得去哦～")
            return None

        me = ctx.guild.me
        if me is not None:
            perms = channel.permissions_for(me)
            if not perms.connect or not perms.speak:
                await self._reply(ctx, "🌸 幽幽子沒有進入或說話的權限，請管理員幫她打開哦～")
                return None

        voice = ctx.guild.voice_client
        try:
            if voice and voice.is_connected():
                if voice.channel and voice.channel.id != channel.id:
                    await voice.move_to(channel)
            else:
                voice = await channel.connect(reconnect=True, timeout=20.0)
        except Exception as e:
            logger.error("加入語音頻道失敗: %s", e, exc_info=True)
            await self._reply(ctx, "🌸 幽幽子沒能走進語音頻道，請稍後再試一次～")
            return None
        return voice

    def _make_source(self, stream_url: str, volume: int) -> discord.PCMVolumeTransformer:
        audio = discord.FFmpegPCMAudio(
            stream_url,
            before_options=FFMPEG_BEFORE,
            options=FFMPEG_OPTIONS,
        )
        return discord.PCMVolumeTransformer(audio, volume=volume / 100)

    async def _resolve(self, query: str) -> dict:
        return await asyncio.to_thread(extract_track_info, query)

    async def _resolve_query(self, query: str) -> list[dict]:
        return await asyncio.to_thread(resolve_soundcloud_query, query)

    async def _start_next(self, guild_id: int) -> None:
        async with self._lock(guild_id):
            guild = self.bot.get_guild(guild_id)
            voice = guild.voice_client if guild else None
            state = self._state(guild_id)
            if voice is None or not voice.is_connected():
                state.clear()
                return
            if voice.is_playing() or voice.is_paused() or state.starting:
                return
            track = state.pop_next()
            if track is None:
                self._schedule_idle(guild_id)
                return
            state.starting = True
            generation = self._bump_generation(guild_id)
            self._cancel_idle(guild_id)

        try:
            info = await self._resolve(track.webpage_url)
        except MusicResolveError as e:
            logger.warning("重新解析歌曲失敗 %s: %s", track.title, e.message)
            state = self._state(guild_id)
            state.starting = False
            state.current = None
            await self._announce(guild_id, f"🌸 《{track.title}》{e.message} 先跳到下一首～")
            await self._start_next(guild_id)
            return
        except Exception as e:
            logger.warning("重新解析歌曲失敗 %s: %s", track.title, e)
            state = self._state(guild_id)
            state.starting = False
            state.current = None
            await self._announce(guild_id, f"🌸 《{track.title}》這首歌幽幽子唱不出來，先跳到下一首～")
            await self._start_next(guild_id)
            return

        async with self._lock(guild_id):
            state = self._state(guild_id)
            if self.generations.get(guild_id) != generation:
                state.starting = False
                if state.current is track:
                    state.items.insert(0, track)
                    state.current = None
                return
            guild = self.bot.get_guild(guild_id)
            voice = guild.voice_client if guild else None
            if voice is None or not voice.is_connected() or state.current is not track:
                state.starting = False
                return
            try:
                source = self._make_source(info["stream_url"], state.volume)
                voice.play(source, after=lambda error, gid=guild_id, gen=generation: self._after_play(gid, gen, error))
                state.starting = False
            except Exception as e:
                logger.error("開始播放失敗: %s", e, exc_info=True)
                state.starting = False
                state.current = None
                await self._announce(guild_id, "🌸 播放時出了點狀況，幽幽子先換下一首～")
                asyncio.create_task(self._start_next(guild_id))
                return

        embed = discord.Embed(
            title="🎶 現在播放",
            description=f"**{track.title}**\n{track.webpage_url}",
            color=discord.Color.from_rgb(255, 182, 193),
        )
        embed.add_field(name="上傳者", value=track.uploader, inline=True)
        embed.add_field(name="長度", value=format_duration(track.duration), inline=True)
        embed.add_field(name="點歌的靈魂", value=track.requester_name, inline=True)
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        embed.set_footer(text="SoundCloud · 櫻花留聲機 · 幽幽子")
        await self._announce(guild_id, embed=embed)

    def _after_play(self, guild_id: int, generation: int, error: Optional[Exception]) -> None:
        if error:
            logger.warning("播放結束時發生錯誤: %s", error)
        loop = getattr(self.bot, "loop", None)
        if loop is None or loop.is_closed():
            return

        async def _continue():
            if self.generations.get(guild_id) != generation:
                return
            state = self.states.get(guild_id)
            if state:
                state.current = None
            await self._start_next(guild_id)

        asyncio.run_coroutine_threadsafe(_continue(), loop)

    async def join_voice(self, ctx: discord.ApplicationContext) -> None:
        await ctx.defer()
        voice = await self._connect_to_author(ctx)
        if voice is None:
            return
        state = self._state(ctx.guild.id)
        state.text_channel_id = ctx.channel.id if ctx.channel else state.text_channel_id
        self._schedule_idle(ctx.guild.id)
        embed = discord.Embed(
            title="🌸 幽幽子來了",
            description=f"幽幽子飄進了 **{voice.channel.name}**，想聽歌的話用 `/play` 點一首吧～",
            color=discord.Color.from_rgb(255, 182, 193),
        )
        await ctx.followup.send(embed=embed)

    async def leave_voice(self, ctx: discord.ApplicationContext) -> None:
        if not ctx.guild or ctx.guild.voice_client is None:
            await ctx.respond("🌸 幽幽子現在不在語音頻道裡哦～", ephemeral=True)
            return
        await self._disconnect_guild(ctx.guild.id, clear=True)
        embed = discord.Embed(
            title="🌸 幽幽子離開了",
            description="歌單收起來了，幽幽子先回白玉樓休息～",
            color=discord.Color.from_rgb(255, 182, 193),
        )
        await ctx.respond(embed=embed)

    @discord.slash_command(name="play", description="🌸 點一首歌，讓幽幽子在語音頻道唱給你聽～")
    async def play(
        self,
        ctx: discord.ApplicationContext,
        query: str = discord.Option(str, "SoundCloud 歌名或連結"),
    ):
        await ctx.defer()
        if shutil.which("ffmpeg") is None:
            await ctx.followup.send("🌸 這台主機還沒安裝 FFmpeg，幽幽子暫時沒辦法唱歌～", ephemeral=True)
            return
        if not discord.opus.is_loaded():
            ensure_opus_loaded()
        if not discord.opus.is_loaded():
            await ctx.followup.send("🌸 這台主機還沒準備好 libopus，幽幽子暫時沒辦法唱歌～", ephemeral=True)
            return

        voice = await self._connect_to_author(ctx)
        if voice is None:
            return

        try:
            infos = await self._resolve_query(query)
        except MusicResolveError as e:
            await ctx.followup.send(f"🌸 {e.message}", ephemeral=True)
            return
        except Exception as e:
            logger.warning("解析歌曲失敗 %s: %s", query, e)
            await ctx.followup.send("🌸 幽幽子找不到這首 SoundCloud 歌曲，換個名字或連結再試試吧～", ephemeral=True)
            return

        state = self._state(ctx.guild.id)
        state.text_channel_id = ctx.channel.id if ctx.channel else state.text_channel_id
        queued = []
        for info in infos:
            track = Track(
                title=info["title"],
                webpage_url=info["webpage_url"],
                requester_id=ctx.author.id,
                requester_name=ctx.author.display_name,
                uploader=info.get("uploader") or "未知上傳者",
                duration=info.get("duration"),
                thumbnail=info.get("thumbnail"),
            )
            try:
                state.enqueue(track)
            except ValueError:
                break
            queued.append(track)

        if not queued:
            await ctx.followup.send("🌸 歌單已經滿了，先聽完幾首再點吧～", ephemeral=True)
            return

        busy = voice.is_playing() or voice.is_paused() or state.current is not None
        first = queued[0]
        if busy or len(queued) > 1:
            embed = discord.Embed(
                title="🌸 已加入歌單",
                description=(
                    f"**{first.title}**\n"
                    f"上傳者：{first.uploader}\n"
                    f"{first.webpage_url}\n"
                    f"這次加入了 **{len(queued)}** 首～"
                ),
                color=discord.Color.from_rgb(255, 182, 193),
            )
            embed.add_field(name="長度", value=format_duration(first.duration), inline=True)
            await ctx.followup.send(embed=embed)
            if not busy:
                await self._start_next(ctx.guild.id)
            return

        await ctx.followup.send(
            f"🌸 找到 **{first.title}**（{first.uploader}）了，幽幽子準備開唱～\n{first.webpage_url}"
        )
        await self._start_next(ctx.guild.id)

    @discord.slash_command(name="skip", description="🌸 跳過現在這首歌，換下一首～")
    async def skip(self, ctx: discord.ApplicationContext):
        voice = await self._ensure_same_voice(ctx)
        if voice is None:
            return
        state = self._state(ctx.guild.id)
        if state.current is None and not voice.is_playing() and not voice.is_paused():
            await ctx.respond("🌸 現在沒有正在唱的歌哦～", ephemeral=True)
            return
        title = state.current.title if state.current else "這首歌"
        # Invalidate the current track's end callback, then start the next song here.
        self._bump_generation(ctx.guild.id)
        state.current = None
        state.starting = False
        if voice.is_playing() or voice.is_paused():
            voice.stop()
        await ctx.respond(f"🌸 跳過 **{title}**，換下一首～")
        await self._start_next(ctx.guild.id)

    @discord.slash_command(name="stop", description="🌸 停止播放並清空歌單，但先留在語音頻道～")
    async def stop(self, ctx: discord.ApplicationContext):
        voice = await self._ensure_same_voice(ctx)
        if voice is None:
            return
        state = self._state(ctx.guild.id)
        self._bump_generation(ctx.guild.id)
        state.clear()
        if voice.is_playing() or voice.is_paused():
            voice.stop()
        self._schedule_idle(ctx.guild.id)
        await ctx.respond("🌸 歌聲停下來了，歌單也清空囉～")

    @discord.slash_command(name="queue", description="🌸 看看幽幽子等等要唱哪些歌～")
    async def queue(self, ctx: discord.ApplicationContext):
        if not ctx.guild:
            await ctx.respond("🌸 語音指令只能在伺服器裡使用哦～", ephemeral=True)
            return
        state = self._state(ctx.guild.id)
        lines = []
        if state.current:
            lines.append(
                f"**正在唱：** {state.current.title} · {state.current.uploader} "
                f"`{format_duration(state.current.duration)}`\n{state.current.webpage_url}"
            )
        if state.items:
            for index, track in enumerate(state.snapshot()[:10], start=1):
                lines.append(
                    f"`{index}.` {track.title} · {track.uploader} "
                    f"`{format_duration(track.duration)}` · {track.requester_name}\n{track.webpage_url}"
                )
            if len(state.items) > 10:
                lines.append(f"……還有 {len(state.items) - 10} 首")
        if not lines:
            await ctx.respond("🌸 歌單是空的，用 `/play` 點一首吧～", ephemeral=True)
            return
        embed = discord.Embed(
            title="🌸 櫻花歌單",
            description="\n".join(lines),
            color=discord.Color.from_rgb(255, 182, 193),
        )
        await ctx.respond(embed=embed)

    @discord.slash_command(name="nowplaying", description="🌸 看看幽幽子現在在唱哪一首～")
    async def nowplaying(self, ctx: discord.ApplicationContext):
        if not ctx.guild:
            await ctx.respond("🌸 語音指令只能在伺服器裡使用哦～", ephemeral=True)
            return
        state = self._state(ctx.guild.id)
        track = state.current
        if track is None:
            await ctx.respond("🌸 現在沒有正在唱的歌哦～", ephemeral=True)
            return
        voice = ctx.guild.voice_client
        status = "暫停中" if voice and voice.is_paused() else "播放中"
        embed = discord.Embed(
            title="🎶 現在播放",
            description=f"**{track.title}**\n{track.webpage_url}",
            color=discord.Color.from_rgb(255, 182, 193),
        )
        embed.add_field(name="上傳者", value=track.uploader, inline=True)
        embed.add_field(name="狀態", value=status, inline=True)
        embed.add_field(name="長度", value=format_duration(track.duration), inline=True)
        embed.add_field(name="音量", value=f"{state.volume}%", inline=True)
        embed.add_field(name="點歌的靈魂", value=track.requester_name, inline=True)
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        await ctx.respond(embed=embed)

    @discord.slash_command(name="pause", description="🌸 先把歌聲暫停一下～")
    async def pause(self, ctx: discord.ApplicationContext):
        voice = await self._ensure_same_voice(ctx)
        if voice is None:
            return
        if not voice.is_playing():
            await ctx.respond("🌸 現在沒有正在唱的歌哦～", ephemeral=True)
            return
        voice.pause()
        await ctx.respond("🌸 歌聲先停在這裡，想繼續就用 `/resume`～")

    @discord.slash_command(name="resume", description="🌸 繼續剛才停下的歌～")
    async def resume(self, ctx: discord.ApplicationContext):
        voice = await self._ensure_same_voice(ctx)
        if voice is None:
            return
        if not voice.is_paused():
            await ctx.respond("🌸 現在沒有暫停中的歌哦～", ephemeral=True)
            return
        voice.resume()
        await ctx.respond("🌸 歌聲繼續飄起來囉～")

    @discord.slash_command(name="volume", description="🌸 調整幽幽子唱歌的音量～")
    async def volume(
        self,
        ctx: discord.ApplicationContext,
        level: int = discord.Option(int, "音量 0 到 100", min_value=0, max_value=100),
    ):
        voice = await self._ensure_same_voice(ctx)
        if voice is None:
            return
        state = self._state(ctx.guild.id)
        state.set_volume(level)
        source = getattr(voice, "source", None)
        if isinstance(source, discord.PCMVolumeTransformer):
            source.volume = state.volume / 100
        await ctx.respond(f"🌸 音量調成 **{state.volume}%** 囉～")

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        guild = getattr(member, "guild", None)
        if guild is None:
            return
        voice = guild.voice_client
        if voice is None or not voice.is_connected() or voice.channel is None:
            return
        bot_id = self.bot.user.id if self.bot.user else None
        if member.id == bot_id and after.channel is None:
            state = self.states.get(guild.id)
            if state:
                state.clear()
            self._cancel_idle(guild.id)
            self._bump_generation(guild.id)
            return
        if not channel_has_listeners(voice.channel, bot_id):
            await self._announce(guild.id, "🌸 語音頻道裡沒有人了，幽幽子先離開囉～")
            await self._disconnect_guild(guild.id, clear=True)


def setup(bot: discord.Bot):
    bot.add_cog(Music(bot))
