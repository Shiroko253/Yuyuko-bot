"""Offline checks for the voice music queue helpers."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from commands.music import (  # noqa: E402
    BLOCKED_MESSAGE,
    PREVIEW_MESSAGE,
    UNSUPPORTED_LINK_MESSAGE,
    GuildQueue,
    MusicResolveError,
    Track,
    channel_has_listeners,
    format_duration,
    is_soundcloud_playlist_url,
    is_soundcloud_url,
    looks_like_url,
    pick_stream_url,
    resolve_soundcloud_query,
    track_info_from_soundcloud,
)


def _track(title: str) -> Track:
    return Track(title=title, webpage_url=f"https://example.com/{title}", requester_id=1, requester_name="幽幽子")


def test_queue_advance_skip_and_clear() -> None:
    queue = GuildQueue()
    queue.enqueue(_track("第一首"))
    queue.enqueue(_track("第二首"))
    queue.enqueue(_track("第三首"))

    first = queue.pop_next()
    assert first is not None and first.title == "第一首"
    assert queue.current is first
    assert [item.title for item in queue.snapshot()] == ["第二首", "第三首"]

    second = queue.pop_next()
    assert second is not None and second.title == "第二首"
    queue.clear()
    assert queue.current is None
    assert queue.snapshot() == []
    assert queue.pop_next() is None


def test_volume_clamp_and_helpers() -> None:
    queue = GuildQueue()
    assert queue.set_volume(150) == 100
    assert queue.set_volume(-3) == 0
    assert queue.set_volume(42) == 42
    assert looks_like_url("https://soundcloud.com/artist/song")
    assert not looks_like_url("幽幽子 櫻花")
    assert is_soundcloud_url("https://soundcloud.com/artist/song")
    assert is_soundcloud_url("https://m.soundcloud.com/artist/song")
    assert is_soundcloud_url("https://on.soundcloud.com/abcd")
    assert not is_soundcloud_url("https://www.youtube.com/watch?v=demo")
    assert not is_soundcloud_url("https://youtu.be/demo")
    assert is_soundcloud_playlist_url("https://soundcloud.com/artist/sets/demo")
    assert not is_soundcloud_playlist_url("https://soundcloud.com/artist/song")
    assert format_duration(65) == "1:05"
    assert format_duration(3661) == "1:01:01"
    assert format_duration(None) == "未知"


def test_empty_channel_detection() -> None:
    bot_member = SimpleNamespace(id=9, bot=True)
    listener = SimpleNamespace(id=3, bot=False)
    empty = SimpleNamespace(members=[bot_member])
    occupied = SimpleNamespace(members=[bot_member, listener])
    assert channel_has_listeners(empty, 9) is False
    assert channel_has_listeners(occupied, 9) is True
    assert channel_has_listeners(None, 9) is False


def test_queue_limit() -> None:
    queue = GuildQueue()
    for index in range(50):
        queue.enqueue(_track(str(index)))
    try:
        queue.enqueue(_track("overflow"))
    except ValueError as exc:
        assert str(exc) == "queue_full"
    else:
        raise AssertionError("queue should reject the 51st song")


def _soundcloud_info(**overrides) -> dict:
    info = {
        "extractor_key": "Soundcloud",
        "title": "夜櫻",
        "uploader": "幽幽子",
        "duration": 125,
        "webpage_url": "https://soundcloud.com/yuyuko/yozakura",
        "formats": [
            {
                "format_id": "hls_aac_160k",
                "url": "https://cf-media.sndcdn.com/full.m3u8",
                "abr": 160,
            }
        ],
    }
    info.update(overrides)
    return info


def test_soundcloud_parse_and_rejects() -> None:
    parsed = track_info_from_soundcloud(_soundcloud_info())
    assert parsed["title"] == "夜櫻"
    assert parsed["uploader"] == "幽幽子"
    assert parsed["stream_url"].endswith("full.m3u8")
    assert parsed["webpage_url"].startswith("https://soundcloud.com/")

    try:
        resolve_soundcloud_query("https://www.youtube.com/watch?v=demo")
    except MusicResolveError as exc:
        assert exc.message == UNSUPPORTED_LINK_MESSAGE
    else:
        raise AssertionError("YouTube links must be rejected")

    try:
        pick_stream_url(
            {
                "formats": [
                    {
                        "format_id": "http_mp3_preview",
                        "url": "https://cf-media.sndcdn.com/preview/0/30/clip.mp3",
                    }
                ]
            }
        )
    except MusicResolveError as exc:
        assert exc.message == PREVIEW_MESSAGE
    else:
        raise AssertionError("preview-only tracks must be rejected")

    try:
        pick_stream_url({"formats": []})
    except MusicResolveError as exc:
        assert exc.message == BLOCKED_MESSAGE
    else:
        raise AssertionError("tracks without a stream must be rejected")

    mixed = pick_stream_url(
        {
            "formats": [
                {"format_id": "hls_preview", "url": "https://cf-media.sndcdn.com/preview/clip.m3u8", "abr": 64},
                {"format_id": "hls_aac_160k", "url": "https://cf-media.sndcdn.com/full.m3u8", "abr": 160},
            ]
        }
    )
    assert mixed.endswith("full.m3u8")


def main() -> None:
    test_queue_advance_skip_and_clear()
    test_volume_clamp_and_helpers()
    test_empty_channel_detection()
    test_queue_limit()
    test_soundcloud_parse_and_rejects()
    test_playlist_skips_bad_entries_and_truncates()
    test_playlist_fetch_error_is_friendly()
    test_short_link_playlist_detected_from_result()
    test_search_is_flat_and_skips_preview()
    test_stream_cache_ttl()
    test_queue_description_links_and_truncation()
    test_generation_race_skip_during_resolve()
    test_failed_resolves_loop_and_cached_stream()
    test_kick_cleanup_without_voice_client()
    test_playlist_metadata_filters_and_titles()
    test_playlist_metadata_failure_falls_back_to_lazy()
    test_link_title_escaping_and_api_urls()
    test_skipped_message_length_cap()
    test_short_link_redirect_fallback()
    test_single_song_failure_reported_once_and_interrupt_silent()
    test_idle_disconnect_real_path()
    test_play_single_interrupted_replies_and_resets()
    test_play_playlist_starts_with_now_playing_announcement()
    test_metadata_policy_and_mixed_transcodings()
    test_playlist_batches_stop_and_partial_failure()
    test_short_link_redirect_validation()
    test_single_skip_message_is_capped()
    test_unloaded_heartbeat_does_not_restart()
    test_pause_timeout_rechecks_under_lock()
    test_close_hook_uses_current_cog()
    print("MUSIC_QUEUE_OK")



# ---------------------------------------------------------------------------
# Mock-based checks for the SoundCloud fixes
# ---------------------------------------------------------------------------

import asyncio  # noqa: E402
from unittest import mock  # noqa: E402

import commands.music as music  # noqa: E402
from commands.music import (  # noqa: E402
    GuildQueue as _GQ,
    ResolveResult,
    build_queue_description,
    resolve_soundcloud_request,
)


def _flat_entry(slug: str) -> dict:
    return {"_type": "url_transparent", "url": f"https://soundcloud.com/artist/{slug}", "ie_key": "Soundcloud"}


def _full_info(slug: str, preview: bool = False) -> dict:
    fmt = (
        {"format_id": "http_mp3_preview", "url": f"https://cf-media.sndcdn.com/preview/0/30/{slug}.mp3", "abr": 128}
        if preview
        else {"format_id": "hls_aac_160k", "url": f"https://cf-media.sndcdn.com/{slug}.m3u8", "abr": 160}
    )
    return {
        "extractor_key": "Soundcloud",
        "title": f"歌 {slug}",
        "uploader": "幽幽子",
        "duration": 100,
        "webpage_url": f"https://soundcloud.com/artist/{slug}",
        "formats": [fmt],
    }


def test_playlist_skips_bad_entries_and_truncates() -> None:
    entries = [None, _flat_entry("a"), {"url": "https://www.youtube.com/watch?v=x"}] + [
        _flat_entry(f"t{i}") for i in range(60)
    ]
    fake = mock.Mock(return_value={"_type": "playlist", "entries": entries})
    with mock.patch.object(music, "_extract_info", fake):
        result = resolve_soundcloud_request("https://soundcloud.com/artist/sets/mix")
    assert isinstance(result, ResolveResult)
    assert result.is_playlist
    assert len(result.tracks) == 50, len(result.tracks)
    assert result.skipped == 2, result.skipped
    assert result.truncated == 11, result.truncated
    assert all(track["lazy"] and track["stream_url"] is None for track in result.tracks)
    # Only the flat listing is fetched; entries are resolved lazily at play time.
    assert fake.call_count == 1
    assert fake.call_args.kwargs.get("flat") is True


def test_playlist_fetch_error_is_friendly() -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("ERROR: [soundcloud] 1: This video is DRM protected")

    with mock.patch.object(music, "_extract_info", boom):
        try:
            resolve_soundcloud_request("https://soundcloud.com/artist/sets/mix")
        except MusicResolveError as exc:
            assert "加密" in exc.message
        else:
            raise AssertionError("playlist failure should become MusicResolveError")


def test_short_link_playlist_detected_from_result() -> None:
    calls = []

    def fake(query, *, playlist, flat=False):
        calls.append((query, playlist, flat))
        if "on.soundcloud.com" in query:
            return {"_type": "playlist", "entries": [_flat_entry("p1"), _flat_entry("p2")]}
        return _full_info("single")

    with mock.patch.object(music, "_extract_info", fake):
        result = resolve_soundcloud_request("https://on.soundcloud.com/abc123")
    assert result.is_playlist and len(result.tracks) == 2
    assert calls[0][1] is True and calls[0][2] is True

    def fake_track(query, *, playlist, flat=False):
        return _full_info("single")

    with mock.patch.object(music, "_extract_info", fake_track):
        single = resolve_soundcloud_request("https://on.soundcloud.com/trackonly")
    assert not single.is_playlist and len(single.tracks) == 1
    assert single.tracks[0]["stream_url"].endswith("single.m3u8")


def test_search_is_flat_and_skips_preview() -> None:
    calls = []

    def fake(query, *, playlist, flat=False):
        calls.append((query, flat))
        if query.startswith("scsearch"):
            assert flat is True
            return {
                "_type": "playlist",
                "entries": [
                    {"url": "https://api.soundcloud.com/tracks/1", "webpage_url": "https://soundcloud.com/artist/prev"},
                    {"url": "https://api.soundcloud.com/tracks/2", "webpage_url": "https://soundcloud.com/artist/good"},
                ],
            }
        if query.endswith("/prev"):
            return _full_info("prev", preview=True)
        return _full_info("good")

    with mock.patch.object(music, "_extract_info", fake):
        result = resolve_soundcloud_request("lofi")
    assert len(result.tracks) == 1
    assert result.tracks[0]["webpage_url"].endswith("/good")
    assert len(calls) == 3


def test_stream_cache_ttl() -> None:
    track = _track("cache")
    track.cache_stream("https://stream/1")
    assert track.fresh_stream_url() == "https://stream/1"
    assert track.fresh_stream_url(track.resolved_at + 61) is None


def test_queue_description_links_and_truncation() -> None:
    state = _GQ()
    state.current = Track(title="現*在", webpage_url="https://soundcloud.com/a/now", requester_id=1, requester_name="A")
    for i in range(50):
        state.enqueue(
            Track(
                title=f"很長的歌名{i}_" + "字" * 120,
                webpage_url=f"https://soundcloud.com/a/{i}",
                requester_id=1,
                requester_name="點歌*人",
            )
        )
    text = build_queue_description(state)
    assert len(text) <= 3800, len(text)
    assert "[現\\*在](https://soundcloud.com/a/now)" in text, text[:200]
    assert "還有" in text
    hidden = int(text.rsplit("還有 ", 1)[1].split(" ", 1)[0])
    shown = sum(1 for line in text.split("\n") if line.startswith("`") and "` " in line)
    assert hidden + shown == 50, (hidden, shown)


class _FakeVoice:
    def __init__(self, channel):
        self.channel = channel
        self.playing = False
        self.paused = False
        self.played = []

    def is_connected(self):
        return True

    def is_playing(self):
        return self.playing

    def is_paused(self):
        return self.paused

    def play(self, source, after=None):
        self.playing = True
        self.played.append(source)

    def stop(self):
        self.playing = False
        self.paused = False


def _fake_music():
    bot = SimpleNamespace(user=SimpleNamespace(id=99), loop=None, close=None, voice_clients=[])
    channel = SimpleNamespace(id=5, members=[])
    voice = _FakeVoice(channel)
    guild = SimpleNamespace(id=1, voice_client=voice)
    bot.get_guild = lambda gid: guild if gid == 1 else None
    bot.get_channel = lambda cid: None
    with mock.patch.object(music, "ensure_opus_loaded"):
        cog = music.Music(bot)
    cog._make_source = lambda url, volume: ("source", url)
    return cog, voice


def test_generation_race_skip_during_resolve() -> None:
    async def scenario():
        cog, voice = _fake_music()
        state = cog._state(1)
        state.enqueue(Track(title="A", webpage_url="https://soundcloud.com/a/a", requester_id=1, requester_name="x"))
        state.enqueue(Track(title="B", webpage_url="https://soundcloud.com/a/b", requester_id=1, requester_name="x"))
        gate = asyncio.Event()

        async def slow_resolve(url):
            await gate.wait()
            return {"stream_url": "https://stream/a", "title": "A"}

        cog._resolve = slow_resolve
        task = asyncio.create_task(cog._start_next(1))
        await asyncio.sleep(0.01)
        assert state.starting and state.current is not None and state.current.title == "A"
        # Simulate /skip while A is resolving.
        async with cog._lock(1):
            cog._bump_generation(1)
            state.current = None
            state.starting = False
        gate.set()
        await task
        # The stale resolve must not touch state or start A.
        assert voice.played == [], voice.played
        assert state.current is None
        assert [t.title for t in state.items] == ["B"], [t.title for t in state.items]
        assert state.starting is False

    asyncio.run(scenario())


def test_failed_resolves_loop_and_cached_stream() -> None:
    async def scenario():
        cog, voice = _fake_music()
        state = cog._state(1)
        for name in ("bad1", "bad2", "good"):
            state.enqueue(Track(title=name, webpage_url=f"https://soundcloud.com/a/{name}", requester_id=1, requester_name="x"))
        good = state.items[-1]
        good.cache_stream("https://stream/cached")
        resolved = []

        async def resolve(url):
            resolved.append(url)
            raise MusicResolveError(PREVIEW_MESSAGE)

        cog._resolve = resolve
        started = await cog._start_next(1)
        assert started is good
        assert resolved == ["https://soundcloud.com/a/bad1", "https://soundcloud.com/a/bad2"], resolved
        assert voice.played == [("source", "https://stream/cached")]

    asyncio.run(scenario())


def test_kick_cleanup_without_voice_client() -> None:
    async def scenario():
        cog, voice = _fake_music()
        state = cog._state(1)
        state.enqueue(_track("x"))
        before_gen = cog.generations.get(1, 0)
        guild = SimpleNamespace(id=1, voice_client=None)
        member = SimpleNamespace(id=99, guild=guild)
        await cog.on_voice_state_update(member, SimpleNamespace(channel=voice.channel), SimpleNamespace(channel=None))
        assert state.items == []
        assert cog.generations.get(1, 0) == before_gen + 1

    asyncio.run(scenario())

def _meta(track_id, title, policy="ALLOW", protocols=("hls",), snipped=False):
    return {
        "id": int(track_id),
        "title": title,
        "duration": 123000,
        "permalink_url": f"https://soundcloud.com/artist/{track_id}",
        "policy": policy,
        "user": {"username": f"user{track_id}"},
        "media": {"transcodings": [{"snipped": snipped, "format": {"protocol": p}} for p in protocols]},
    }


def test_playlist_metadata_filters_and_titles() -> None:
    entries = [
        {"id": "1", "url": "https://soundcloud.com/artist/ok"},
        {"id": "2", "url": "https://api-v2.soundcloud.com/tracks/2"},
        {"id": "3", "url": "https://api-v2.soundcloud.com/tracks/3"},
        {"id": "4", "url": "https://api-v2.soundcloud.com/tracks/4"},
        {"id": "5", "url": "https://api-v2.soundcloud.com/tracks/5"},
    ]
    metas = {
        "1": _meta(1, "可以播"),
        "2": _meta(2, "試聽", policy="SNIP", snipped=True),
        "3": _meta(3, "封鎖", policy="BLOCK"),
        "4": _meta(4, "加密", protocols=("cbc-encrypted-hls", "ctr-encrypted-hls")),
        "5": _meta(5, "也可以播"),
    }
    with mock.patch.object(music, "_extract_info", mock.Mock(return_value={"_type": "playlist", "id": "9", "entries": entries})):
        with mock.patch.object(music, "fetch_tracks_metadata", mock.Mock(return_value=metas)) as fetch:
            result = resolve_soundcloud_request("https://soundcloud.com/artist/sets/mix")
    assert fetch.call_count == 1
    assert [t["title"] for t in result.tracks] == ["可以播", "也可以播"], result.tracks
    assert result.skipped == 3, result.skipped
    assert result.tracks[1]["uploader"] == "user5"
    assert result.tracks[1]["duration"] == 123
    assert all(t["webpage_url"].startswith("https://soundcloud.com/") for t in result.tracks)


def test_playlist_metadata_failure_falls_back_to_lazy() -> None:
    entries = [{"id": "1", "url": "https://soundcloud.com/artist/some-song", "album_artist": "專輯作者"}]

    def boom(*args, **kwargs):
        raise RuntimeError("api down")

    with mock.patch.object(music, "_extract_info", mock.Mock(return_value={"_type": "playlist", "entries": entries})):
        with mock.patch.object(music, "fetch_tracks_metadata", boom):
            result = resolve_soundcloud_request("https://soundcloud.com/artist/sets/mix")
    assert len(result.tracks) == 1 and result.skipped == 0
    assert result.tracks[0]["lazy"] is True
    assert result.tracks[0]["uploader"] == "專輯作者"


def test_link_title_escaping_and_api_urls() -> None:
    track = Track(title="[夜*櫻]", webpage_url="https://soundcloud.com/a/b", requester_id=1, requester_name="x")
    text = music.link_title(track)
    assert text.startswith("[\\[夜\\*櫻\\]](https://soundcloud.com/a/b)"), text
    api = Track(title="歌", webpage_url="https://api-v2.soundcloud.com/tracks/5", requester_id=1, requester_name="x")
    assert music.link_title(api) == "**歌**"
    api1 = Track(title="歌", webpage_url="https://api.soundcloud.com/tracks/5", requester_id=1, requester_name="x")
    assert music.link_title(api1) == "**歌**"


def test_skipped_message_length_cap() -> None:
    skipped = [f"《{'長' * 190}{i}》這首歌幽幽子唱不出來，" for i in range(10)]
    message = music.Music._skipped_message(skipped)
    assert len(message) <= music.SKIPPED_MESSAGE_LIMIT + 20, len(message)
    short = music.Music._skipped_message(["《a》x，", "《b》y，"])
    assert "有 2 首" in short


def test_short_link_redirect_fallback() -> None:
    calls = []

    def fake(query, *, playlist, flat=False):
        calls.append(query)
        if "on.soundcloud.com" in query:
            raise RuntimeError("Unable to download webpage: redirect page")
        return {"_type": "playlist", "entries": [_flat_entry("s1"), _flat_entry("s2")]}

    with mock.patch.object(music, "_extract_info", fake):
        with mock.patch.object(music, "resolve_short_link", mock.Mock(return_value="https://soundcloud.com/artist/sets/mix")):
            with mock.patch.object(music, "fetch_tracks_metadata", mock.Mock(return_value={})):
                result = resolve_soundcloud_request("https://on.soundcloud.com/shortset")
    assert result.is_playlist and len(result.tracks) == 2
    assert calls[-1] == "https://soundcloud.com/artist/sets/mix"


def test_single_song_failure_reported_once_and_interrupt_silent() -> None:
    async def scenario():
        cog, voice = _fake_music()
        state = cog._state(1)
        state.enqueue(Track(title="bad", webpage_url="https://soundcloud.com/a/bad", requester_id=1, requester_name="x"))
        state.announce_start = False

        async def fail(url):
            raise MusicResolveError(PREVIEW_MESSAGE)

        cog._resolve = fail
        announced = []

        async def announce(gid, content="", embed=None, channel_id=None):
            announced.append(content)

        cog._announce = announce
        outcome = {}
        started = await cog._start_next(1, outcome)
        assert started is None and outcome.get("status") == "failed", outcome
        assert announced == [], announced

        # Interrupted by /skip while resolving.
        state.enqueue(Track(title="slow", webpage_url="https://soundcloud.com/a/slow", requester_id=1, requester_name="x"))
        gate = asyncio.Event()

        async def slow(url):
            await gate.wait()
            raise MusicResolveError(PREVIEW_MESSAGE)

        cog._resolve = slow
        outcome = {}
        task = asyncio.create_task(cog._start_next(1, outcome))
        await asyncio.sleep(0.01)
        async with cog._lock(1):
            cog._bump_generation(1)
            state.current = None
            state.starting = False
        gate.set()
        assert await task is None
        assert outcome.get("status") == "interrupted", outcome
        assert announced == []

    asyncio.run(scenario())


def test_pause_timeout_rechecks_under_lock() -> None:
    async def scenario():
        cog, voice = _fake_music()
        voice.paused = True
        disconnected = []

        async def disconnect(gid, clear):
            disconnected.append(gid)

        cog._disconnect_guild = disconnect
        with mock.patch.object(music, "PAUSE_TIMEOUT_SECONDS", 0.05):
            task = asyncio.create_task(cog._pause_timeout(1))
            # Hold the lock and resume before the timeout body runs.
            async with cog._lock(1):
                await asyncio.sleep(0.1)
                voice.paused = False
                voice.playing = True
            await task
        assert disconnected == [], disconnected

    asyncio.run(scenario())


def test_close_hook_uses_current_cog() -> None:
    async def scenario():
        cog, voice = _fake_music()
        bot = cog.bot
        calls = []
        current = SimpleNamespace(disconnect_all=None)

        async def new_disconnect():
            calls.append("new")

        current.disconnect_all = new_disconnect
        bot.get_cog = lambda name: current if name == "Music" else None

        async def original_close(*a, **k):
            calls.append("original")

        bot.close = original_close
        bot._music_close_hook_installed = False
        cog._install_close_hook()
        wrapped = bot.close
        cog._install_close_hook()
        assert bot.close is wrapped
        await bot.close()
        assert calls == ["new", "original"], calls

    asyncio.run(scenario())



def _play_context(cog, voice):
    guild = cog.bot.get_guild(1)
    replies = []

    async def noop(*args, **kwargs):
        return None

    async def followup(*args, **kwargs):
        replies.append((args, kwargs))

    async def connect(ctx):
        return voice

    cog._connect_to_author = connect
    ctx = SimpleNamespace(
        guild=guild,
        author=SimpleNamespace(id=1, display_name="幽幽子", voice=SimpleNamespace(channel=voice.channel)),
        channel=SimpleNamespace(id=7),
        defer=noop,
        followup=SimpleNamespace(send=followup),
        respond=followup,
    )
    return ctx, replies


async def _cleanup_idle(cog):
    tasks = list(cog.idle_tasks.values()) + list(cog.pause_tasks.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def test_idle_disconnect_real_path() -> None:
    async def scenario():
        cog, voice = _fake_music()
        state = cog._state(1)
        state.text_channel_id = 7
        events = []

        async def disconnect(force=False):
            await asyncio.sleep(0)
            events.append(("disconnect", force))

        class Channel:
            async def send(self, content=None, embed=None):
                await asyncio.sleep(0)
                events.append(("announce", content))

        voice.disconnect = disconnect
        cog.bot.get_channel = lambda cid: Channel() if cid == 7 else None
        with mock.patch.object(music, "IDLE_DISCONNECT_SECONDS", 0.01):
            cog._schedule_idle(1)
            await asyncio.wait_for(cog.idle_tasks[1], timeout=2)
        assert events == [
            ("disconnect", True),
            ("announce", "🌸 頻道安靜了一陣子，幽幽子先回去休息囉～"),
        ], events

    asyncio.run(scenario())


def test_play_single_interrupted_replies_and_resets() -> None:
    async def scenario():
        cog, voice = _fake_music()
        ctx, replies = _play_context(cog, voice)
        state = cog._state(1)
        gate = asyncio.Event()
        resolving = asyncio.Event()

        async def query(text):
            return ResolveResult(tracks=[dict(title="單曲", webpage_url="https://soundcloud.com/a/one", uploader="u")])

        async def slow(url):
            resolving.set()
            await gate.wait()
            return {"stream_url": "https://stream/one", "title": "單曲"}

        cog._resolve_query = query
        cog._resolve = slow
        task = asyncio.create_task(music.Music.play.callback(cog, ctx, "single"))
        await asyncio.wait_for(resolving.wait(), 2)
        assert state.announce_start is False
        async with cog._lock(1):
            cog._bump_generation(1)
            state.current = None
            state.starting = False
            # Keep the flag off to prove the early return itself resets it.
            state.announce_start = False
        gate.set()
        await asyncio.wait_for(task, 2)
        assert voice.played == []
        assert len(replies) == 1 and replies[0][0] == ("🌸 已取消播放這首～",), replies
        assert state.announce_start is True
        await _cleanup_idle(cog)

    asyncio.run(scenario())


def test_play_playlist_starts_with_now_playing_announcement() -> None:
    async def scenario():
        for count in (1, 2):
            cog, voice = _fake_music()
            ctx, replies = _play_context(cog, voice)
            embeds = []

            async def announce(gid, content="", embed=None, channel_id=None):
                if embed is not None:
                    assert not cog._lock(gid).locked()
                    embeds.append(embed.title)

            async def resolve(url):
                return {"stream_url": "https://stream/p", "title": "p"}

            tracks = [
                dict(title=f"p{i}", webpage_url=f"https://soundcloud.com/a/p{i}", uploader="u", lazy=True)
                for i in range(count)
            ]

            async def query(text):
                return ResolveResult(tracks=tracks, is_playlist=True)

            cog._announce = announce
            cog._resolve = resolve
            cog._resolve_query = query
            await music.Music.play.callback(cog, ctx, "https://soundcloud.com/a/sets/demo")
            assert embeds == ["🎶 現在播放"], (count, embeds)
            assert len(replies) == 1 and replies[0][1]["embed"].title == "🌸 已加入歌單", replies
            await _cleanup_idle(cog)

    asyncio.run(scenario())


def test_metadata_policy_and_mixed_transcodings() -> None:
    assert not music.metadata_unplayable(_meta(1, "monetize", policy="MONETIZE"))
    assert not music.metadata_unplayable(_meta(1, "allow", policy="ALLOW"))
    assert music.metadata_unplayable(_meta(1, "block", policy="BLOCK"))
    assert music.metadata_unplayable(_meta(1, "snip", policy="SNIP"))
    assert not music.metadata_unplayable(_meta(1, "none", protocols=()))  # no transcodings -> lazy fallback
    mixed = _meta(1, "mixed", protocols=("hls", "cbc-encrypted-hls"))
    mixed["media"]["transcodings"][0]["snipped"] = True
    assert music.metadata_unplayable(mixed)


def test_playlist_batches_stop_and_partial_failure() -> None:
    entries = [{"id": str(i), "url": f"https://soundcloud.com/artist/s{i}"} for i in range(1, 201)]
    calls = []

    def fetch(ids, playlist_id=None):
        calls.append(list(ids))
        if ids[0] == "51":
            raise RuntimeError("second batch down")
        return {tid: _meta(tid, f"真歌名{tid}", policy="BLOCK" if int(tid) <= 10 else "ALLOW") for tid in ids}

    with mock.patch.object(music, "fetch_tracks_metadata", fetch):
        result = music._playlist_result({"_type": "playlist", "id": "9", "entries": entries})
    assert [len(c) for c in calls] == [50, 50], calls
    assert len(result.tracks) == 50
    assert result.skipped == 10
    assert result.truncated == 140, result.truncated
    assert result.tracks[0]["title"] == "真歌名11"
    assert result.tracks[39]["title"] == "真歌名50"
    assert result.tracks[40]["webpage_url"] == "https://soundcloud.com/artist/s51"
    assert result.tracks[40]["lazy"] is True


def test_short_link_redirect_validation() -> None:
    import urllib.error
    import urllib.request

    class Opener:
        def __init__(self, handler):
            self.handler = handler

        def open(self, request, timeout=None):
            methods.append(request.get_method())
            if request.get_method() == "HEAD" and mode[0] == "fallback":
                raise urllib.error.URLError("HEAD unsupported")
            req = request
            for target in hops[0]:
                req = self.handler.redirect_request(req, None, 302, "Found", {}, target)
                req.full_url = target

            class Response:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def geturl(self):
                    return req.full_url

            return Response()

    methods = []
    mode = ["ok"]
    hops = [["https://soundcloud.com/artist/sets/mix"]]
    with mock.patch.object(urllib.request, "build_opener", lambda handler: Opener(handler)):
        assert music.resolve_short_link("https://on.soundcloud.com/x") == hops[0][0]
        assert methods == ["HEAD"]
        methods.clear()
        mode[0] = "fallback"
        assert music.resolve_short_link("https://on.soundcloud.com/x") == hops[0][0]
        assert methods == ["HEAD", "GET"]
        methods.clear()
        mode[0] = "ok"
        hops[0] = ["https://example.com/elsewhere"]
        assert music.resolve_short_link("https://on.soundcloud.com/x") is None
        assert methods == ["HEAD"]
        hops[0] = [f"https://soundcloud.com/a/{i}" for i in range(5)]
        assert music.resolve_short_link("https://on.soundcloud.com/x") == hops[0][-1]
        hops[0] = [f"https://soundcloud.com/a/{i}" for i in range(6)]
        assert music.resolve_short_link("https://on.soundcloud.com/x") is None


def test_single_skip_message_is_capped() -> None:
    message = music.Music._skipped_message(["《" + "長" * 3000 + "》播放時出了點狀況，"])
    assert len(message) <= music.SKIPPED_MESSAGE_LIMIT, len(message)
    assert message.endswith("先跳到下一首～")


def test_unloaded_heartbeat_does_not_restart() -> None:
    from events.disconnect import SakuraDrift

    async def scenario():
        cog = SakuraDrift.__new__(SakuraDrift)
        cog.bot = SimpleNamespace(loop=asyncio.get_running_loop())
        cog._unloaded = False

        async def watch():
            await asyncio.sleep(3600)

        cog._heartbeat_watch = watch
        cog.bg_task = None
        cog.session = None
        with mock.patch("events.disconnect.schedule_close_session"):
            cog._ensure_heartbeat()
            assert cog.bg_task is not None
            cog.cog_unload()
            await asyncio.gather(cog.bg_task, return_exceptions=True)
            cog._ensure_heartbeat()
            assert cog.bg_task.done()
            assert cog._unloaded is True

    asyncio.run(scenario())


if __name__ == "__main__":
    main()
