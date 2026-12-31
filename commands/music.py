"""Per-guild voice music playback for Yuyuko (SoundCloud only)."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

import discord
from discord.ext import commands
from discord.utils import escape_markdown

logger = logging.getLogger("SakuraBot.commands.music")

IDLE_DISCONNECT_SECONDS = 180
PAUSE_TIMEOUT_SECONDS = 600
STREAM_CACHE_TTL_SECONDS = 60
RESUME_REFRESH_SECONDS = 360
MAX_QUEUE_SIZE = 50
DEFAULT_VOLUME = 50
FFMPEG_BEFORE = "-reconnect 1 -reconnect_streamed 1 -reconnect_on_network_error 1 -reconnect_delay_max 5"
FFMPEG_OPTIONS = "-vn"
SEARCH_LIMIT = 5
QUEUE_DESCRIPTION_LIMIT = 3800
SKIPPED_MESSAGE_LIMIT = 1800
METADATA_BATCH_SIZE = 50
SHORT_LINK_TIMEOUT = 8
SOUNDCLOUD_HOSTS = {
    "soundcloud.com",
    "www.soundcloud.com",
    "m.soundcloud.com",
    "on.soundcloud.com",
}
UNSUPPORTED_LINK_MESSAGE = "只支援 SoundCloud 的歌名或連結哦～"
PREVIEW_MESSAGE = "這首歌在 SoundCloud 只能試聽片段，可能是 Go+ 限制，幽幽子沒辦法完整播放～"
BLOCKED_MESSAGE = "這首歌在 SoundCloud 無法播放，可能是地區或版權限制～"
PINK = discord.Color.from_rgb(255, 182, 193)


@dataclass
class Track:
    title: str
    webpage_url: str
    requester_id: int
    requester_name: str
    uploader: str = "未知上傳者"
    duration: Optional[int] = None
    thumbnail: Optional[str] = None
    # Stream resolved by /play, reused by _start_next while it is fresh.
    stream_url: Optional[str] = None
    resolved_at: float = 0.0
    # Playlist entries are queued lazily and resolved when they start playing.
    lazy: bool = False

    def fresh_stream_url(self, now: Optional[float] = None) -> Optional[str]:
        if not self.stream_url:
            return None
        now = time.monotonic() if now is None else now
        if now - self.resolved_at > STREAM_CACHE_TTL_SECONDS:
            return None
        return self.stream_url

    def cache_stream(self, stream_url: Optional[str]) -> None:
        self.stream_url = stream_url
        self.resolved_at = time.monotonic() if stream_url else 0.0

    def apply_info(self, info: dict) -> None:
        if info.get("title"):
            self.title = info["title"]
        if info.get("uploader"):
            self.uploader = info["uploader"]
        if info.get("duration") is not None:
            self.duration = info["duration"]
        if info.get("thumbnail"):
            self.thumbnail = info["thumbnail"]
        webpage_url = info.get("webpage_url")
        if webpage_url and is_soundcloud_url(webpage_url):
            self.webpage_url = webpage_url
        self.lazy = False


@dataclass
class GuildQueue:
    """In-memory queue state. Playback itself stays in the Music cog."""

    items: list[Track] = field(default_factory=list)
    current: Optional[Track] = None
    volume: int = DEFAULT_VOLUME
    text_channel_id: Optional[int] = None
    starting: bool = False
    announce_start: bool = True
    paused_at: Optional[float] = None
    empty_leaving: bool = False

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
        self.announce_start = True
        self.paused_at = None

    def set_volume(self, value: int) -> int:
        self.volume = max(0, min(100, int(value)))
        return self.volume

    def snapshot(self) -> list[Track]:
        return list(self.items)


@dataclass
class ResolveResult:
    """Tracks to queue, plus playlist entries skipped or cut past the limit."""

    tracks: list[dict] = field(default_factory=list)
    skipped: int = 0
    truncated: int = 0
    is_playlist: bool = False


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


def is_short_soundcloud_url(query: str) -> bool:
    if not is_soundcloud_url(query):
        return False
    host = (urlparse(query.strip()).hostname or "").lower()
    return host == "on.soundcloud.com"


def is_playlist_info(info: Optional[dict]) -> bool:
    if not info:
        return False
    return info.get("_type") in ("playlist", "multi_video") or info.get("entries") is not None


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


def _safe_duration(value) -> Optional[int]:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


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

    return {
        "title": info.get("title") or "未命名的歌曲",
        "uploader": info.get("uploader") or info.get("channel") or "未知上傳者",
        "webpage_url": webpage_url,
        "stream_url": pick_stream_url(info),
        "duration": _safe_duration(info.get("duration")),
        "thumbnail": info.get("thumbnail"),
        "lazy": False,
    }


def _title_from_url(url: str) -> str:
    path = (urlparse(url).path or "").rstrip("/")
    slug = path.rsplit("/", 1)[-1] if path else ""
    slug = slug.replace("-", " ").replace("_", " ").strip()
    return slug or "未命名的歌曲"


def lazy_track_from_entry(entry: dict) -> Optional[dict]:
    """Queue metadata from a flat playlist entry, without resolving its stream."""
    url = entry.get("webpage_url") or entry.get("url") or ""
    if not url or not looks_like_url(url):
        return None
    host = (urlparse(url).hostname or "").lower()
    if not is_soundcloud_url(url) and host != "api.soundcloud.com":
        return None
    return {
        "title": entry.get("title") or _title_from_url(url),
        "uploader": entry.get("uploader") or entry.get("channel") or entry.get("album_artist") or "未知上傳者",
        "webpage_url": url,
        "stream_url": None,
        "duration": _safe_duration(entry.get("duration")),
        "thumbnail": entry.get("thumbnail"),
        "lazy": True,
    }


def _ydl_options(*, playlist: bool, flat: bool = False) -> dict:
    return {
        "format": "bestaudio/best",
        "noplaylist": not playlist,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        # Flat playlist entries are cheap; each track is resolved when it plays.
        "extract_flat": "in_playlist" if flat else False,
        "ignoreerrors": bool(flat),
        "playlistend": None,
    }


def _extract_info(query: str, *, playlist: bool, flat: bool = False) -> dict:
    import yt_dlp

    with yt_dlp.YoutubeDL(_ydl_options(playlist=playlist, flat=flat)) as ydl:
        info = ydl.extract_info(query, download=False)
    if not info:
        raise MusicResolveError("找不到這首歌")
    return info


def _entries_from_info(info: dict) -> list:
    if info.get("entries") is None and info.get("_type") != "playlist":
        return [info]
    return list(info.get("entries") or [])


def _friendly_extract_error(exc: Exception, fallback: str) -> MusicResolveError:
    message = str(exc).lower()
    if "drm" in message:
        return MusicResolveError("這首歌在 SoundCloud 有加密保護，幽幽子沒辦法播放～")
    if "geo" in message or "block" in message or "not available" in message:
        return MusicResolveError(BLOCKED_MESSAGE)
    return MusicResolveError(fallback)


def _resolve_single_entry(entry: dict) -> dict:
    if not entry.get("formats"):
        url = entry.get("webpage_url") or entry.get("url")
        if url:
            entry = _extract_info(url, playlist=False)
            if is_playlist_info(entry):
                nested = [item for item in _entries_from_info(entry) if item]
                if not nested:
                    raise MusicResolveError("找不到這首歌")
                entry = nested[0]
    return track_info_from_soundcloud(entry)


def _entry_track_id(entry: dict) -> Optional[str]:
    if entry.get("id"):
        return str(entry["id"])
    url = entry.get("url") or entry.get("webpage_url") or ""
    match = re.search(r"/tracks/(?:soundcloud(?:%3A|:)tracks(?:%3A|:))?(\d+)", url)
    return match.group(1) if match else None


def fetch_tracks_metadata(track_ids: list[str], playlist_id: Optional[str] = None) -> dict[str, dict]:
    """Batch-fetch api-v2 track metadata through yt-dlp's SoundCloud extractor."""
    import yt_dlp
    from yt_dlp.extractor.soundcloud import SoundcloudIE

    found: dict[str, dict] = {}
    ids = [tid for tid in dict.fromkeys(track_ids) if tid]
    if not ids:
        return found
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True}) as ydl:
        ie = SoundcloudIE(ydl)
        ie.initialize()
        for start in range(0, len(ids), METADATA_BATCH_SIZE):
            batch = ids[start:start + METADATA_BATCH_SIZE]
            query = {"ids": ",".join(batch)}
            if playlist_id:
                query["playlistId"] = str(playlist_id)
            data = ie._call_api(
                ie._API_V2_BASE + "tracks",
                None,
                "Downloading track metadata",
                query=query,
                headers=getattr(ie, "_HEADERS", {}),
            )
            for item in data or []:
                if isinstance(item, dict) and item.get("id") is not None:
                    found[str(item["id"])] = item
    return found


def metadata_unplayable(meta: dict) -> bool:
    """True when a track is blocked, preview-only, or has no playable stream."""
    policy = str(meta.get("policy") or "").upper()
    if policy in ("BLOCK", "SNIP"):
        return True
    transcodings = [t for t in ((meta.get("media") or {}).get("transcodings") or []) if isinstance(t, dict)]
    if not transcodings:
        return False
    if not any(
        (not t.get("snipped"))
        and "encrypted-hls" not in str((t.get("format") or {}).get("protocol") or "").lower()
        for t in transcodings
    ):
        return True
    return False


def _track_from_metadata(meta: dict, fallback: dict) -> dict:
    duration = meta.get("duration")
    try:
        duration = int(duration) // 1000 if duration is not None else fallback.get("duration")
    except (TypeError, ValueError):
        duration = fallback.get("duration")
    permalink = meta.get("permalink_url") or ""
    webpage_url = permalink if permalink and is_soundcloud_url(permalink) else fallback["webpage_url"]
    user = meta.get("user") or {}
    return {
        "title": meta.get("title") or fallback["title"],
        "uploader": user.get("username") or fallback.get("uploader") or "未知上傳者",
        "webpage_url": webpage_url,
        "stream_url": None,
        "duration": duration,
        "thumbnail": meta.get("artwork_url") or fallback.get("thumbnail"),
        "lazy": True,
    }


def _playlist_result(info: dict) -> ResolveResult:
    result = ResolveResult(is_playlist=True)
    candidates: list[tuple[dict, dict]] = []
    for entry in _entries_from_info(info):
        if not entry:
            result.skipped += 1
            continue
        lazy = lazy_track_from_entry(entry)
        if lazy is None:
            result.skipped += 1
            continue
        candidates.append((entry, lazy))

    for start in range(0, len(candidates), METADATA_BATCH_SIZE):
        batch = candidates[start:start + METADATA_BATCH_SIZE]
        ids = [_entry_track_id(entry) for entry, _ in batch]
        metadata: dict[str, dict] = {}
        if any(ids):
            try:
                metadata = fetch_tracks_metadata([tid for tid in ids if tid], info.get("id")) or {}
            except Exception as exc:
                # Only this batch falls back to lazy per-track resolving.
                logger.warning("批次取得歌單曲目資料失敗，這一批改用逐首解析: %s", exc)
                metadata = {}
        for index, ((entry, lazy), track_id) in enumerate(zip(batch, ids)):
            meta = metadata.get(track_id) if (metadata and track_id) else None
            if meta is not None:
                if metadata_unplayable(meta):
                    result.skipped += 1
                    continue
                lazy = _track_from_metadata(meta, lazy)
            result.tracks.append(lazy)
            if len(result.tracks) >= MAX_QUEUE_SIZE:
                result.truncated += len(candidates) - (start + index + 1)
                break
        if len(result.tracks) >= MAX_QUEUE_SIZE:
            break

    if not result.tracks:
        raise MusicResolveError("這個 SoundCloud 歌單裡沒有可以播放的歌～")
    return result


class UnsafeRedirectError(Exception):
    """A short link redirected outside SoundCloud or too many times."""


def resolve_short_link(url: str) -> Optional[str]:
    """Follow an on.soundcloud.com redirect and return the target SoundCloud URL."""
    import urllib.request

    class SoundCloudRedirectHandler(urllib.request.HTTPRedirectHandler):
        max_redirections = 5

        def __init__(self):
            super().__init__()
            self.hops = 0

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            self.hops += 1
            if self.hops > 5 or not is_soundcloud_url(newurl):
                raise UnsafeRedirectError(f"拒絕不安全的轉址: {newurl}")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    def follow(method: str) -> Optional[str]:
        opener = urllib.request.build_opener(SoundCloudRedirectHandler())
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}, method=method)
        with opener.open(request, timeout=SHORT_LINK_TIMEOUT) as response:
            return response.geturl()

    target = None
    if not is_soundcloud_url(url):
        return None
    try:
        try:
            target = follow("HEAD")
        except UnsafeRedirectError:
            raise
        except Exception:
            target = follow("GET")
    except Exception as exc:
        logger.info("短連結轉址失敗 %s: %s", url, exc)
        return None
    if target and target != url and is_soundcloud_url(target) and not is_short_soundcloud_url(target):
        return target
    return None


def resolve_soundcloud_request(query: str) -> ResolveResult:
    """Resolve a SoundCloud search, track, short link, or set. Call off the event loop."""
    text = (query or "").strip()
    if not text:
        raise MusicResolveError("請輸入 SoundCloud 歌名或連結～")
    if looks_like_url(text) and not is_soundcloud_url(text):
        raise MusicResolveError(UNSUPPORTED_LINK_MESSAGE)

    if is_soundcloud_url(text):
        # Sets and short links may point at a playlist; detect that from the result.
        wants_playlist = is_soundcloud_playlist_url(text) or is_short_soundcloud_url(text)
        try:
            info = _extract_info(text, playlist=wants_playlist, flat=wants_playlist)
        except MusicResolveError:
            raise
        except Exception as exc:
            target = resolve_short_link(text) if is_short_soundcloud_url(text) else None
            if target and target.rstrip("/") != text.rstrip("/"):
                logger.info("短連結 %s 轉到 %s，改用轉址後的連結解析", text, target)
                return resolve_soundcloud_request(target)
            raise _friendly_extract_error(
                exc,
                "幽幽子找不到這個 SoundCloud 歌單～" if wants_playlist else "幽幽子找不到這首 SoundCloud 歌曲～",
            ) from exc
        if is_playlist_info(info):
            return _playlist_result(info)
        try:
            return ResolveResult(tracks=[_resolve_single_entry(info)])
        except MusicResolveError:
            raise
        except Exception as exc:
            raise _friendly_extract_error(exc, "幽幽子找不到這首 SoundCloud 歌曲～") from exc

    try:
        info = _extract_info(f"scsearch{SEARCH_LIMIT}:{text}", playlist=True, flat=True)
    except Exception as exc:
        raise MusicResolveError("幽幽子在 SoundCloud 搜尋時出了點狀況～") from exc

    last_error = MusicResolveError("幽幽子在 SoundCloud 找不到可以播放的歌～")
    for entry in _entries_from_info(info):
        if not entry:
            continue
        try:
            return ResolveResult(tracks=[_resolve_single_entry(entry)])
        except MusicResolveError as exc:
            last_error = exc
            continue
        except Exception:
            continue
    raise last_error


def resolve_soundcloud_query(query: str) -> list[dict]:
    """Resolve a SoundCloud search, track, or set. Call this off the event loop."""
    return resolve_soundcloud_request(query).tracks


def extract_track_info(query: str) -> dict:
    """Resolve one queued SoundCloud track URL back into a fresh stream."""
    text = (query or "").strip()
    if not is_soundcloud_url(text):
        raise MusicResolveError(UNSUPPORTED_LINK_MESSAGE if text else "找不到這首歌")
    try:
        info = _extract_info(text, playlist=False)
    except MusicResolveError:
        raise
    except Exception as exc:
        raise _friendly_extract_error(exc, "幽幽子找不到這首 SoundCloud 歌曲～") from exc
    if is_playlist_info(info):
        entries = [entry for entry in _entries_from_info(info) if entry]
        if not entries:
            raise MusicResolveError("找不到這首歌")
        info = entries[0]
    return _resolve_single_entry(info)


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


def escape_text(text: Optional[str]) -> str:
    """Escape Markdown, including square brackets used by masked links."""
    escaped = escape_markdown(text or "")
    return escaped.replace("[", "\\[").replace("]", "\\]")


def is_api_soundcloud_url(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return host in ("api.soundcloud.com", "api-v2.soundcloud.com")


def link_title(track: Track) -> str:
    title = escape_text(track.title or "未命名的歌曲")
    url = track.webpage_url or ""
    if url and looks_like_url(url) and is_soundcloud_url(url) and not is_api_soundcloud_url(url):
        return f"[{title}]({url})"
    return f"**{title}**"


def build_queue_description(state: GuildQueue, limit: int = QUEUE_DESCRIPTION_LIMIT) -> str:
    lines: list[str] = []
    if state.current:
        current = state.current
        lines.append(
            f"**正在唱：** {link_title(current)} · {escape_text(current.uploader)} "
            f"`{format_duration(current.duration)}`"
        )
    items = state.snapshot()
    shown = 0
    for index, track in enumerate(items, start=1):
        line = (
            f"`{index}.` {link_title(track)} · {escape_text(track.uploader)} "
            f"`{format_duration(track.duration)}` · {escape_text(track.requester_name)}"
        )
        remaining_after = len(items) - (shown + 1)
        tail = len(f"\n……還有 {remaining_after} 首") if remaining_after else 0
        if len("\n".join(lines + [line])) + tail > limit:
            break
        lines.append(line)
        shown += 1
    hidden = len(items) - shown
    if hidden > 0:
        lines.append(f"……還有 {hidden} 首")
    return "\n".join(lines)


class Music(commands.Cog):
    """幽幽子的櫻花留聲機：只負責在語音頻道播放歌曲。"""

    def __init__(self, bot: discord.Bot):
        self.bot = bot
        self.states: dict[int, GuildQueue] = {}
        self.locks: dict[int, asyncio.Lock] = {}
        self.idle_tasks: dict[int, asyncio.Task] = {}
        self.pause_tasks: dict[int, asyncio.Task] = {}
        self.generations: dict[int, int] = {}
        ensure_opus_loaded()
        # py-cord 2.6.1 never calls cog_load, so install the close hook here.
        self._install_close_hook()
        logger.info("🌸 櫻花留聲機已醒，等著在語音頻道唱歌～")

    def cog_unload(self) -> None:
        guild_ids = set(self.states) | set(self.generations)
        for voice in list(getattr(self.bot, "voice_clients", []) or []):
            if getattr(voice, "guild", None) is not None:
                guild_ids.add(voice.guild.id)
        # Invalidate pending end callbacks before stopping players.
        for guild_id in guild_ids:
            self._bump_generation(guild_id)
        for task in list(self.idle_tasks.values()) + list(self.pause_tasks.values()):
            task.cancel()
        self.idle_tasks.clear()
        self.pause_tasks.clear()
        for voice in list(getattr(self.bot, "voice_clients", []) or []):
            try:
                voice.stop()
            except Exception:
                pass

    def _install_close_hook(self) -> None:
        """Disconnect voice before the existing bot.close cleanup runs."""
        if getattr(self.bot, "_music_close_hook_installed", False):
            return
        original_close = self.bot.close
        bot = self.bot

        async def close_with_music(*args, **kwargs):
            # Look the cog up at close time so a reloaded Music cog is used.
            cog = bot.get_cog("Music")
            if cog is not None:
                try:
                    await cog.disconnect_all()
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
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _schedule_idle(self, guild_id: int) -> None:
        """Start the idle timer unless something is playing, paused, queued, or starting."""
        guild = self.bot.get_guild(guild_id)
        voice = guild.voice_client if guild else None
        state = self.states.get(guild_id)
        if voice is not None and (voice.is_playing() or voice.is_paused()):
            return
        if state is not None and (state.current is not None or state.starting or state.items):
            return
        self._cancel_idle(guild_id)
        self.idle_tasks[guild_id] = asyncio.create_task(self._idle_disconnect(guild_id))

    def _cancel_pause_timeout(self, guild_id: int) -> None:
        task = self.pause_tasks.pop(guild_id, None)
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _schedule_pause_timeout(self, guild_id: int) -> None:
        self._cancel_pause_timeout(guild_id)
        self.pause_tasks[guild_id] = asyncio.create_task(self._pause_timeout(guild_id))

    async def _pause_timeout(self, guild_id: int) -> None:
        try:
            await asyncio.sleep(PAUSE_TIMEOUT_SECONDS)
            async with self._lock(guild_id):
                guild = self.bot.get_guild(guild_id)
                voice = guild.voice_client if guild else None
                # Re-check under the lock: /resume may have run after the sleep.
                if voice is None or not voice.is_paused():
                    return
                self._bump_generation(guild_id)
                self._state(guild_id).clear()
                try:
                    voice.stop()
                except Exception:
                    pass
                channel_id = self._state(guild_id).text_channel_id
                await self._disconnect_guild(guild_id, clear=True)
            await self._announce(guild_id, "🌸 暫停太久了，幽幽子先把歌停下來、收起歌單，回去休息囉～", channel_id=channel_id)
        except asyncio.CancelledError:
            return
        finally:
            if self.pause_tasks.get(guild_id) is asyncio.current_task():
                self.pause_tasks.pop(guild_id, None)

    async def _idle_disconnect(self, guild_id: int) -> None:
        try:
            await asyncio.sleep(IDLE_DISCONNECT_SECONDS)
            async with self._lock(guild_id):
                guild = self.bot.get_guild(guild_id)
                voice = guild.voice_client if guild else None
                state = self.states.get(guild_id)
                # Re-check under the lock: /play may have queued something meanwhile.
                if voice is None or not voice.is_connected():
                    return
                if state and (state.current or state.items or state.starting):
                    return
                if voice.is_playing() or voice.is_paused():
                    return
                channel_id = state.text_channel_id if state else None
                await self._disconnect_guild(guild_id, clear=True)
            await self._announce(guild_id, "🌸 頻道安靜了一陣子，幽幽子先回去休息囉～", channel_id=channel_id)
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
        self._cancel_pause_timeout(guild_id)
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
                state.empty_leaving = False

    async def _announce(
        self,
        guild_id: int,
        content: str = "",
        embed: Optional[discord.Embed] = None,
        channel_id: Optional[int] = None,
    ) -> None:
        if channel_id is None:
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
        # A followup cannot be ephemeral after a public defer, so followups are public.
        if ctx.response.is_done():
            if embed is not None:
                await ctx.followup.send(embed=embed)
            else:
                await ctx.followup.send(message)
        elif embed is not None:
            await ctx.respond(embed=embed)
        else:
            await ctx.respond(message, ephemeral=True)

    def _bot_busy_elsewhere(self, voice, channel) -> bool:
        if voice is None or not voice.is_connected() or voice.channel is None:
            return False
        if voice.channel.id == channel.id:
            return False
        bot_id = self.bot.user.id if self.bot.user else None
        guild_id = voice.guild.id if getattr(voice, "guild", None) is not None else None
        state = self.states.get(guild_id) if guild_id is not None else None
        playing = voice.is_playing() or voice.is_paused() or bool(state and state.starting)
        return playing and channel_has_listeners(voice.channel, bot_id)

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
            if voice is not None and not voice.is_connected():
                # Drop a stale client before reconnecting.
                try:
                    await voice.disconnect(force=True)
                except Exception:
                    pass
                voice = ctx.guild.voice_client
                if voice is not None and not voice.is_connected():
                    voice = None
            if voice and voice.is_connected():
                if voice.channel and voice.channel.id != channel.id:
                    if self._bot_busy_elsewhere(voice, channel):
                        await self._reply(
                            ctx,
                            f"🌸 幽幽子正在 **{voice.channel.name}** 唱歌，那邊還有人在聽，先沒辦法過去哦～",
                        )
                        return None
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

    async def _resolve_query(self, query: str) -> ResolveResult:
        return await asyncio.to_thread(resolve_soundcloud_request, query)

    async def _stream_for_track(self, track: Track) -> str:
        cached = track.fresh_stream_url()
        if cached:
            return cached
        info = await self._resolve(track.webpage_url)
        track.apply_info(info)
        track.cache_stream(info["stream_url"])
        return info["stream_url"]

    def _now_playing_embed(self, track: Track) -> discord.Embed:
        embed = discord.Embed(
            title="🎶 現在播放",
            description=link_title(track),
            color=PINK,
        )
        embed.add_field(name="上傳者", value=escape_text(track.uploader), inline=True)
        embed.add_field(name="長度", value=format_duration(track.duration), inline=True)
        embed.add_field(name="點歌的靈魂", value=escape_text(track.requester_name), inline=True)
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        embed.set_footer(text="SoundCloud · 櫻花留聲機 · 幽幽子")
        return embed

    async def _start_next(self, guild_id: int, outcome: Optional[dict] = None) -> Optional[Track]:
        """Play the next queued track. Returns the track that started, if any.

        outcome, when given, receives a "status": started, failed, interrupted,
        busy, disconnected, or idle.
        """
        def _set(status: str) -> None:
            if outcome is not None:
                outcome["status"] = status

        skipped: list[str] = []
        pending_skip_notice: Optional[str] = None
        while True:
            async with self._lock(guild_id):
                guild = self.bot.get_guild(guild_id)
                voice = guild.voice_client if guild else None
                state = self._state(guild_id)
                if voice is None or not voice.is_connected():
                    state.clear()
                    state.announce_start = True
                    _set("disconnected")
                    return None
                if voice.is_playing() or voice.is_paused() or state.starting:
                    state.announce_start = True
                    _set("busy")
                    return None
                track = state.pop_next()
                if track is None:
                    self._schedule_idle(guild_id)
                    if skipped:
                        pending_skip_notice = self._skipped_message(skipped)
                        announce_skips = state.announce_start
                        state.announce_start = True
                    else:
                        announce_skips = False
                    break
                state.starting = True
                generation = self._bump_generation(guild_id)
                self._cancel_idle(guild_id)

            failure = None
            stream_url = None
            try:
                stream_url = await self._stream_for_track(track)
            except MusicResolveError as e:
                logger.warning("重新解析歌曲失敗 %s: %s", track.title, e.message)
                failure = e.message
            except Exception as e:
                logger.warning("重新解析歌曲失敗 %s: %s", track.title, e)
                failure = "這首歌幽幽子唱不出來，"

            if failure is not None:
                async with self._lock(guild_id):
                    if self.generations.get(guild_id) != generation:
                        self._state(guild_id).announce_start = True
                        _set("interrupted")
                        return None
                    state = self._state(guild_id)
                    state.starting = False
                    if state.current is track:
                        state.current = None
                skipped.append(f"《{escape_text(track.title)}》{failure}")
                continue

            retry = False
            async with self._lock(guild_id):
                state = self._state(guild_id)
                if self.generations.get(guild_id) != generation:
                    # /skip, /stop, /leave or a kick took over; leave their state alone.
                    state.announce_start = True
                    _set("interrupted")
                    return None
                guild = self.bot.get_guild(guild_id)
                voice = guild.voice_client if guild else None
                if voice is None or not voice.is_connected() or state.current is not track:
                    state.starting = False
                    state.announce_start = True
                    _set("interrupted")
                    return None
                try:
                    source = self._make_source(stream_url, state.volume)
                    voice.play(
                        source,
                        after=lambda error, gid=guild_id, gen=generation: self._after_play(gid, gen, error),
                    )
                    state.starting = False
                    state.paused_at = None
                    announce = state.announce_start
                    state.announce_start = True
                except Exception as e:
                    logger.error("開始播放失敗: %s", e, exc_info=True)
                    state.starting = False
                    state.current = None
                    retry = True
            if retry:
                skipped.append(f"《{escape_text(track.title)}》播放時出了點狀況，")
                continue

            if skipped:
                await self._announce(guild_id, self._skipped_message(skipped))
            if announce:
                await self._announce(guild_id, embed=self._now_playing_embed(track))
            _set("started")
            return track

        # Queue ran dry after failures; announce outside the lock.
        if pending_skip_notice and announce_skips:
            await self._announce(guild_id, pending_skip_notice)
        _set("failed" if skipped else "idle")
        return None

    @staticmethod
    def _skipped_message(skipped: list[str]) -> str:
        if len(skipped) == 1:
            item = skipped[0]
            if not item.endswith("，"):
                item += " "
            message = f"🌸 {item}先跳到下一首～"
            if len(message) > SKIPPED_MESSAGE_LIMIT:
                suffix = "… 先跳到下一首～"
                message = message[:SKIPPED_MESSAGE_LIMIT - len(suffix)] + suffix
            return message
        header = f"🌸 有 {len(skipped)} 首唱不出來，先跳過囉～"
        lines: list[str] = []
        used = len(header)
        for item in skipped[:10]:
            line = f"・{item.rstrip('，')}"
            if len(line) > 200:
                line = line[:199] + "…"
            hidden_after = len(skipped) - (len(lines) + 1)
            tail = len(f"\n……還有 {hidden_after} 首") if hidden_after else 0
            if used + 1 + len(line) + tail > SKIPPED_MESSAGE_LIMIT:
                break
            lines.append(line)
            used += 1 + len(line)
        hidden = len(skipped) - len(lines)
        extra = f"\n……還有 {hidden} 首" if hidden else ""
        body = ("\n" + "\n".join(lines)) if lines else ""
        return f"{header}{body}{extra}"

    def _after_play(self, guild_id: int, generation: int, error: Optional[Exception]) -> None:
        if error:
            logger.warning("播放結束時發生錯誤: %s", error)
        loop = getattr(self.bot, "loop", None)
        if loop is None or loop.is_closed():
            return

        async def _continue():
            async with self._lock(guild_id):
                if self.generations.get(guild_id) != generation:
                    return
                state = self.states.get(guild_id)
                finished = state.current if state else None
                if state:
                    state.current = None
                    state.paused_at = None
                self._cancel_pause_timeout(guild_id)
            if error:
                title = escape_text(finished.title) if finished else "這首歌"
                await self._announce(guild_id, f"🌸 《{title}》播放時出了點狀況，先換下一首～")
            await self._start_next(guild_id)

        future = asyncio.run_coroutine_threadsafe(_continue(), loop)

        def _log_failure(fut) -> None:
            try:
                fut.result()
            except Exception:
                logger.exception("播放結束後切換下一首失敗")

        future.add_done_callback(_log_failure)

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
            color=PINK,
        )
        await ctx.followup.send(embed=embed)

    async def leave_voice(self, ctx: discord.ApplicationContext) -> None:
        await ctx.defer()
        if not ctx.guild or ctx.guild.voice_client is None:
            await ctx.followup.send("🌸 幽幽子現在不在語音頻道裡哦～")
            return
        voice = await self._ensure_same_voice(ctx)
        if voice is None:
            return
        await self._disconnect_guild(ctx.guild.id, clear=True)
        embed = discord.Embed(
            title="🌸 幽幽子離開了",
            description="歌單收起來了，幽幽子先回白玉樓休息～",
            color=PINK,
        )
        await ctx.followup.send(embed=embed)

    async def _idle_if_connected(self, guild_id: Optional[int]) -> None:
        if guild_id is None:
            return
        guild = self.bot.get_guild(guild_id)
        voice = guild.voice_client if guild else None
        if voice is not None and voice.is_connected():
            self._schedule_idle(guild_id)

    @discord.slash_command(name="play", description="🌸 點一首歌，讓幽幽子在語音頻道唱給你聽～")
    async def play(
        self,
        ctx: discord.ApplicationContext,
        query: str = discord.Option(str, "SoundCloud 歌名或連結"),
    ):
        await ctx.defer()
        if not ctx.guild:
            await ctx.followup.send("🌸 語音指令只能在伺服器裡使用哦～")
            return
        if shutil.which("ffmpeg") is None:
            await ctx.followup.send("🌸 這台主機還沒安裝 FFmpeg，幽幽子暫時沒辦法唱歌～")
            return
        if not discord.opus.is_loaded():
            ensure_opus_loaded()
        if not discord.opus.is_loaded():
            await ctx.followup.send("🌸 這台主機還沒準備好 libopus，幽幽子暫時沒辦法唱歌～")
            return

        text = (query or "").strip()
        if looks_like_url(text) and not is_soundcloud_url(text):
            await ctx.followup.send(f"🌸 {UNSUPPORTED_LINK_MESSAGE}")
            return
        if self._voice_channel_of(ctx) is None:
            await ctx.followup.send("🌸 先進入一個語音頻道，幽幽子才過得去哦～")
            return

        guild_id = ctx.guild.id
        # Resolve before joining voice so a bad query never pulls the bot in.
        try:
            result = await self._resolve_query(text)
        except MusicResolveError as e:
            await ctx.followup.send(f"🌸 {e.message}")
            await self._idle_if_connected(guild_id)
            return
        except Exception as e:
            logger.warning("解析歌曲失敗 %s: %s", query, e)
            await ctx.followup.send("🌸 幽幽子找不到這首 SoundCloud 歌曲，換個名字或連結再試試吧～")
            await self._idle_if_connected(guild_id)
            return

        voice = await self._connect_to_author(ctx)
        if voice is None:
            return

        queued: list[Track] = []
        overflow = 0
        async with self._lock(guild_id):
            current_voice = ctx.guild.voice_client
            if current_voice is None or not current_voice.is_connected():
                # /leave or a kick happened while resolving.
                left = True
            else:
                left = False
                voice = current_voice
                state = self._state(guild_id)
                state.text_channel_id = ctx.channel.id if ctx.channel else state.text_channel_id
                resolved_at = time.monotonic()
                for info in result.tracks:
                    track = Track(
                        title=info["title"],
                        webpage_url=info["webpage_url"],
                        requester_id=ctx.author.id,
                        requester_name=ctx.author.display_name,
                        uploader=info.get("uploader") or "未知上傳者",
                        duration=info.get("duration"),
                        thumbnail=info.get("thumbnail"),
                        lazy=bool(info.get("lazy")),
                    )
                    if info.get("stream_url"):
                        track.stream_url = info["stream_url"]
                        track.resolved_at = resolved_at
                    try:
                        state.enqueue(track)
                    except ValueError:
                        overflow += 1
                        continue
                    queued.append(track)
                busy = (
                    voice.is_playing()
                    or voice.is_paused()
                    or state.current is not None
                    or state.starting
                )
                start_from_idle = bool(queued) and not busy
                if start_from_idle and not (len(queued) > 1 or result.is_playlist):
                    # Single song from idle: /play sends the now-playing message itself.
                    state.announce_start = False

        if left:
            await ctx.followup.send("🌸 幽幽子剛剛離開了語音頻道，再用 `/play` 叫她一次吧～")
            return
        if not queued:
            await ctx.followup.send("🌸 歌單已經滿了，先聽完幾首再點吧～")
            self._schedule_idle(guild_id)
            return

        first = queued[0]
        notes = []
        if result.skipped:
            notes.append(f"有 {result.skipped} 首因為加密或試聽被跳過")
        cut = result.truncated + overflow
        if cut:
            notes.append(f"歌單最多 {MAX_QUEUE_SIZE} 首，有 {cut} 首沒有加入")
        note_text = ("\n" + "；".join(notes) + "～") if notes else ""

        if busy or len(queued) > 1 or result.is_playlist:
            embed = discord.Embed(
                title="🌸 已加入歌單",
                description=(
                    f"{link_title(first)}\n"
                    f"上傳者：{escape_text(first.uploader)}\n"
                    f"這次加入了 **{len(queued)}** 首～{note_text}"
                ),
                color=PINK,
            )
            embed.add_field(name="長度", value=format_duration(first.duration), inline=True)
            await ctx.followup.send(embed=embed)
            if start_from_idle:
                await self._start_next(guild_id)
            return

        outcome: dict = {}
        started = await self._start_next(guild_id, outcome)
        if started is None:
            state = self._state(guild_id)
            status = outcome.get("status")
            if status == "interrupted":
                # /skip, /stop or /leave took over; still finish the deferred reply.
                await ctx.followup.send("🌸 已取消播放這首～")
                return

            if state.current is first or first in state.items or status == "busy":
                await ctx.followup.send(
                    f"🌸 找到 {link_title(first)}（{escape_text(first.uploader)}）了，已經排進歌單～{note_text}"
                )
            elif status == "disconnected":
                await ctx.followup.send("🌸 幽幽子剛剛離開了語音頻道，再用 `/play` 叫她一次吧～")
            else:
                await ctx.followup.send(f"🌸 {link_title(first)} 這首歌幽幽子唱不出來～")
            return
        embed = self._now_playing_embed(started)
        if note_text:
            embed.description = (embed.description or "") + note_text
        await ctx.followup.send(embed=embed)

    @discord.slash_command(name="skip", description="🌸 跳過現在這首歌，換下一首～")
    async def skip(self, ctx: discord.ApplicationContext):
        voice = await self._ensure_same_voice(ctx)
        if voice is None:
            return
        guild_id = ctx.guild.id
        async with self._lock(guild_id):
            state = self._state(guild_id)
            nothing = (
                state.current is None
                and not voice.is_playing()
                and not voice.is_paused()
                and not state.starting
            )
            title = state.current.title if state.current else "這首歌"
            if not nothing:
                # Invalidate the current end callback and any in-flight resolve.
                self._bump_generation(guild_id)
                state.current = None
                state.starting = False
                state.announce_start = True
                self._cancel_pause_timeout(guild_id)
                if voice.is_playing() or voice.is_paused():
                    voice.stop()
        if nothing:
            await ctx.respond("🌸 現在沒有正在唱的歌哦～", ephemeral=True)
            return
        await ctx.respond(f"🌸 跳過 **{escape_text(title)}**，換下一首～")
        await self._start_next(guild_id)

    @discord.slash_command(name="stop", description="🌸 停止播放並清空歌單，但先留在語音頻道～")
    async def stop(self, ctx: discord.ApplicationContext):
        voice = await self._ensure_same_voice(ctx)
        if voice is None:
            return
        guild_id = ctx.guild.id
        async with self._lock(guild_id):
            state = self._state(guild_id)
            self._bump_generation(guild_id)
            state.clear()
            self._cancel_pause_timeout(guild_id)
            if voice.is_playing() or voice.is_paused():
                voice.stop()
        self._schedule_idle(guild_id)
        await ctx.respond("🌸 歌聲停下來了，歌單也清空囉～")

    @discord.slash_command(name="queue", description="🌸 看看幽幽子等等要唱哪些歌～")
    async def queue(self, ctx: discord.ApplicationContext):
        if not ctx.guild:
            await ctx.respond("🌸 語音指令只能在伺服器裡使用哦～", ephemeral=True)
            return
        state = self._state(ctx.guild.id)
        description = build_queue_description(state)
        if not description:
            await ctx.respond("🌸 歌單是空的，用 `/play` 點一首吧～", ephemeral=True)
            return
        embed = discord.Embed(
            title="🌸 櫻花歌單",
            description=description,
            color=PINK,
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
            description=link_title(track),
            color=PINK,
        )
        embed.add_field(name="上傳者", value=escape_text(track.uploader), inline=True)
        embed.add_field(name="狀態", value=status, inline=True)
        embed.add_field(name="長度", value=format_duration(track.duration), inline=True)
        embed.add_field(name="音量", value=f"{state.volume}%", inline=True)
        embed.add_field(name="點歌的靈魂", value=escape_text(track.requester_name), inline=True)
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        await ctx.respond(embed=embed)

    @discord.slash_command(name="pause", description="🌸 先把歌聲暫停一下～")
    async def pause(self, ctx: discord.ApplicationContext):
        voice = await self._ensure_same_voice(ctx)
        if voice is None:
            return
        if voice.is_paused():
            await ctx.respond("🌸 這首歌已經暫停了哦，想繼續就用 `/resume`～", ephemeral=True)
            return
        if not voice.is_playing():
            await ctx.respond("🌸 現在沒有正在唱的歌哦～", ephemeral=True)
            return
        voice.pause()
        self._state(ctx.guild.id).paused_at = time.monotonic()
        self._schedule_pause_timeout(ctx.guild.id)
        await ctx.respond("🌸 歌聲先停在這裡，想繼續就用 `/resume`～")

    @discord.slash_command(name="resume", description="🌸 繼續剛才停下的歌～")
    async def resume(self, ctx: discord.ApplicationContext):
        voice = await self._ensure_same_voice(ctx)
        if voice is None:
            return
        if not voice.is_paused():
            await ctx.respond("🌸 現在沒有暫停中的歌哦～", ephemeral=True)
            return
        guild_id = ctx.guild.id
        state = self._state(guild_id)
        self._cancel_pause_timeout(guild_id)
        paused_for = time.monotonic() - state.paused_at if state.paused_at else 0.0
        track = state.current
        if track is None or paused_for <= RESUME_REFRESH_SECONDS:
            voice.resume()
            state.paused_at = None
            await ctx.respond("🌸 歌聲繼續飄起來囉～")
            return

        # Paused longer than the stream cache: the link may have expired.
        await ctx.defer()
        try:
            info = await self._resolve(track.webpage_url)
        except Exception as e:
            logger.warning("暫停後重新解析失敗 %s: %s", track.title, e)
            info = None

        restart_failed = False
        changed = False
        async with self._lock(guild_id):
            if state.current is not track or not voice.is_paused():
                changed = True
            elif info is None:
                self._bump_generation(guild_id)
                state.current = None
                state.paused_at = None
                try:
                    voice.stop()
                except Exception:
                    pass
                restart_failed = True
            else:
                track.apply_info(info)
                track.cache_stream(info["stream_url"])
                generation = self._bump_generation(guild_id)
                try:
                    voice.stop()
                    source = self._make_source(info["stream_url"], state.volume)
                    voice.play(
                        source,
                        after=lambda error, gid=guild_id, gen=generation: self._after_play(gid, gen, error),
                    )
                    state.paused_at = None
                except Exception as e:
                    logger.error("暫停後重新播放失敗: %s", e, exc_info=True)
                    state.current = None
                    state.paused_at = None
                    restart_failed = True
        if changed:
            await ctx.followup.send("🌸 現在沒有暫停中的歌哦～")
            return
        if restart_failed:
            await ctx.followup.send("🌸 暫停太久，這首歌接不回來了，先換下一首～")
            await self._start_next(guild_id)
            return
        await ctx.followup.send("🌸 暫停有點久，幽幽子重新接上這首歌，從頭唱起囉～")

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
        bot_id = self.bot.user.id if self.bot.user else None

        # The bot itself was disconnected or kicked. Check before looking at
        # guild.voice_client, which may already be gone.
        if bot_id is not None and member.id == bot_id and getattr(after, "channel", None) is None:
            async with self._lock(guild.id):
                state = self.states.get(guild.id)
                if state:
                    state.clear()
                    state.empty_leaving = False
                self._cancel_idle(guild.id)
                self._cancel_pause_timeout(guild.id)
                self._bump_generation(guild.id)
            return

        voice = guild.voice_client
        if voice is None or not voice.is_connected() or voice.channel is None:
            return
        bot_channel_id = voice.channel.id
        touched = {
            getattr(getattr(before, "channel", None), "id", None),
            getattr(getattr(after, "channel", None), "id", None),
        }
        if bot_channel_id not in touched:
            return
        if bot_id is not None and member.id == bot_id:
            return

        async with self._lock(guild.id):
            voice = guild.voice_client
            if voice is None or not voice.is_connected() or voice.channel is None:
                return
            state = self._state(guild.id)
            # Re-check listeners under the lock right before disconnecting.
            if channel_has_listeners(voice.channel, bot_id):
                state.empty_leaving = False
                return
            if state.empty_leaving:
                return
            state.empty_leaving = True
            channel_id = state.text_channel_id
            await self._disconnect_guild(guild.id, clear=True)

        await self._announce(guild.id, "🌸 語音頻道裡沒有人了，幽幽子先離開囉～", channel_id=channel_id)


def setup(bot: discord.Bot):
    bot.add_cog(Music(bot))
