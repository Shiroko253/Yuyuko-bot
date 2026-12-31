"""Offline checks for the voice music queue helpers."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from commands.music import (  # noqa: E402
    GuildQueue,
    Track,
    channel_has_listeners,
    format_duration,
    looks_like_url,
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
    assert looks_like_url("https://youtu.be/demo")
    assert not looks_like_url("幽幽子 櫻花")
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


def main() -> None:
    test_queue_advance_skip_and_clear()
    test_volume_clamp_and_helpers()
    test_empty_channel_detection()
    test_queue_limit()
    print("MUSIC_QUEUE_OK")


if __name__ == "__main__":
    main()
