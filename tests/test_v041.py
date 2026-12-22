"""v0.4.1: the panel holds still and gives way, Claude's new answer, red only when it means something."""

import ctypes
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from juice_mate import folders
from juice_mate.app import panel_items
from juice_mate.core.alerts import LOGIN, Alerts
from juice_mate.core.arrange import LEFT, RIGHT
from juice_mate.core.card import ago, usage_card
from juice_mate.core.display import Item, Tone, item, metric_item
from juice_mate.core.fit import fit
from juice_mate.core.metric import Metric, Unit
from juice_mate.core.reading import Kind, Reading
from juice_mate.core.usage import Window, breakdown, limit_at, moment_text, parse
from juice_mate.panel.motion import FADE, Motion
from juice_mate.panel.render import Theme, measure, render
from juice_mate.panel.uia import MISSES, Edges, TaskbarEdges, edges_of
from juice_mate.panel.window import free_room
from juice_mate.settings import Settings
from juice_mate.sources import claude_run, system

NOW = datetime(2026, 12, 22, 17, 0, tzinfo=UTC)

# Trimmed from the real answer of 2026-12-22; the scoped entry is made up: this account has none.
ANSWER: dict[str, Any] = {
    "five_hour": {"utilization": 57.0, "utilization_precise": 56.2, "resets_at": "2026-12-22T19:30:00+00:00"},
    "seven_day": {"utilization": 6.0, "utilization_precise": 5.6, "resets_at": "2026-12-28T15:00:00+00:00"},
    "limits": [
        {"kind": "session", "group": "session", "percent": 57, "percent_precise": 56.2, "scope": None},
        {"kind": "weekly_all", "group": "weekly", "percent": 6, "scope": None},
        {"kind": "weekly_scoped", "group": "weekly", "percent": 12, "scope": {"model": {"display_name": "Opus"}}},
    ],
    "seven_day_breakdown": {
        "rows": [
            {"display_name": "Claude Code", "percent": 96},
            {"display_name": "Chats", "percent": 4},
            {"display_name": "Other", "percent": 0},
        ]
    },
}


# ── Claude's answer ─────────────────────────────────────────────────────────


def test_the_new_answer_adds_precise_numbers_and_model_limits() -> None:
    windows = parse(ANSWER)
    assert [(w.key, w.used, w.precise) for w in windows] == [
        ("five_hour", 57.0, 56.2),
        ("seven_day", 6.0, 5.6),
        ("weekly_opus", 12.0, None),
    ]
    assert breakdown(ANSWER) == "Claude Code 96% · Chats 4%"


def test_the_windows_survive_losing_their_old_keys() -> None:
    windows = parse({"limits": ANSWER["limits"]})
    assert [(w.key, w.used) for w in windows][:2] == [("five_hour", 57.0), ("seven_day", 6.0)]


@pytest.mark.parametrize(
    "extra", [{"limits": "x"}, {"limits": [1, {"group": "weekly", "scope": {"model": 3}}]}, {"seven_day_breakdown": 5}]
)
def test_odd_extras_never_cost_the_two_windows(extra: dict[str, Any]) -> None:
    answer = {**ANSWER, **extra}
    assert [w.key for w in parse(answer)][:2] == ["five_hour", "seven_day"]
    breakdown(answer)


def week(used: float, days_in: float) -> Window:
    length = timedelta(days=7)
    return Window("seven_day", "week", "7d", used, NOW + length - timedelta(days=days_in), None, length)


def test_a_busy_hour_early_in_the_week_is_not_red() -> None:
    # Owner, 2026-12-22: "6 % used and already red".
    busy = [(NOW - timedelta(minutes=50), 1.0), (NOW, 6.0)]
    assert limit_at(busy, week(6.0, 1), NOW) is None
    assert limit_at(busy, week(60.0, 6), NOW) is None, "60 % on the sixth day lasts, whatever this hour was"
    assert limit_at(busy, week(75.0, 3), NOW) == NOW + timedelta(days=1), "75 % in three days: one day more"


def test_the_card_says_used_and_left_and_how_old_it_is() -> None:
    r = Reading("claude", "seven_day", "Claude week", 6, kind=Kind.CLAUDE, precise=5.6, updated=1000.0, details=("x",))
    lines = usage_card(item(r, NOW), r, [], 1025.0, str).lines
    assert lines == ["Used 5.6% · 94.4% left", "x", "Updated 20 s ago"]
    assert (ago(3), ago(300)) == ("just now", "5 min ago")


def test_one_note_before_the_sign_in_ends() -> None:
    def claude(days: float) -> list[Reading]:
        ends = NOW + timedelta(days=days)
        return [Reading("claude", w, w, 5, kind=Kind.CLAUDE, login_ends=ends) for w in ("five_hour", "seven_day")]

    alerts = Alerts()
    assert alerts.check(claude(10), now=NOW) == []
    assert [a.kind for a in alerts.check(claude(2), now=NOW)] == [LOGIN]
    assert alerts.check(claude(1.9), now=NOW) == []
    alerts.check(claude(30), now=NOW)  # signed in again
    assert len(alerts.check(claude(2), now=NOW)) == 1


# ── signed out: the error stands where Claude stood ─────────────────────────


def test_the_claude_error_takes_the_place_of_claude() -> None:
    error = Reading("claude", "claude", "Claude", None, kind=Kind.CLAUDE, error="signed out")
    moment = NOW.replace(tzinfo=None)
    moved = Settings(placement={"claude:five_hour": LEFT})
    assert [it.text for it in panel_items([error], [], moved, moment)[LEFT]] == ["!"]
    assert [it.text for it in panel_items([error], [], Settings(), moment)[RIGHT]] == ["!"]
    hidden = {"claude:five_hour": {"hidden": True}}
    second = Settings(placement={"claude:seven_day": LEFT}, devices=hidden)
    assert len(panel_items([error], [], second, moment)[LEFT]) == 1
    both = Settings(devices={**hidden, "claude:seven_day": {"hidden": True}})
    assert not any(panel_items([error], [], both, moment).values()), "Claude is hidden: so is its error"


# ── room on the taskbar ─────────────────────────────────────────────────────


def thing(name: str, group: str, tone: Tone = Tone.NORMAL, suffix: str = "") -> Item:
    return Item(name, "\ue962", "50%", tone, False, "", group, "", suffix=suffix)


def test_short_of_room_sensors_go_first_claude_and_red_last() -> None:
    items = [
        thing("claude", "usage", suffix="→16:00"),
        thing("mouse", "devices"),
        thing("low", "devices", Tone.CRITICAL),
        thing("cpu", "system"),
        thing("gpu", "system", Tone.CRITICAL),
    ]

    def width(shown: list[Item]) -> int:
        return sum(10 + (5 if it.suffix else 0) for it in shown)

    def names(room: int | None) -> list[str]:
        return [it.key for it in fit(items, room, width)]

    assert fit(items, None, width) == items == fit(items, 55, width)
    assert names(50) == ["claude", "mouse", "low", "cpu", "gpu"], "the reset time goes before any item"
    assert names(40) == ["claude", "mouse", "low", "cpu"], "the last sensor"
    assert names(20) == ["claude", "low"]
    assert names(5) == []


def test_measuring_agrees_with_drawing() -> None:
    items = [thing("claude", "usage", suffix="→16:00"), thing("mouse", "devices"), thing("cpu", "system")]
    for scale in (1.0, 1.5):
        assert measure(items, scale) == render(items, 48, Theme.for_taskbar(False), scale)[0].width


BAR = (0, 1392, 2560, 1440)


def test_free_room_between_the_weather_the_buttons_and_the_clock() -> None:
    edges = edges_of([("WidgetsButton", 6, 158), ("StartButton", 948, 993), ("Appid: x", 1569, 1613), ("gone", 0, 0)])
    assert edges == Edges((6, 158), (948, 1613))
    room = free_room(edges, BAR, 2244, 8)
    assert (room.left_edge, room.left) == (166, 774)
    assert (room.right_edge, room.right) == (2236, 615)
    unknown = free_room(Edges(), BAR, 2244, 8)
    assert (unknown.left_edge, unknown.left, unknown.right) == (8, None, None)


def test_a_left_aligned_taskbar_has_the_weather_on_the_right() -> None:
    room = free_room(Edges((2080, 2236), (0, 700)), BAR, 2244, 8)
    assert (room.right_edge, room.right) == (2072, 1364), "the strip ends before the weather"


def test_a_moment_without_the_weather_button_moves_nothing() -> None:
    edges = TaskbarEdges(lambda: None)
    both, bare = Edges((6, 158), (948, 1613)), Edges(None, (900, 1700))
    seen = []
    for answer in (bare, both, bare, None):
        edges.take(answer)
        seen.append(edges.value)
    followed = Edges((6, 158), (900, 1700))
    assert seen == [None, both, followed, followed], "waits at the start, then remembers the weather"
    for _ in range(2 * MISSES):
        edges.take(None)
    assert edges.value == followed, "a failed look says nothing: hidden sensors must not flash back"
    edges.take(both)
    edges.take(Edges())
    assert edges.value == both
    for _ in range(MISSES):
        edges.take(bare)
    assert edges.value == bare, "switched off for real"


def test_when_nothing_can_be_read_the_strips_still_show() -> None:
    edges = TaskbarEdges(lambda: None)
    for _ in range(MISSES):
        assert edges.value is None
        edges.take(None)
    assert edges.value == Edges()


def test_a_forecast_days_away_names_the_day() -> None:
    soon, later = NOW + timedelta(hours=2), NOW + timedelta(days=3)
    assert (moment_text(soon, NOW), moment_text(later, NOW)) == ("at 19:00", "on 25.12")


# ── motion ──────────────────────────────────────────────────────────────────


def picture(width: int, shade: int) -> Image.Image:
    return Image.new("RGBa", (width, 4), (shade, shade, shade, 255))


def shade_at(image: Image.Image | None, x: int) -> int:
    assert image is not None
    pixel = image.getpixel((x, 0))
    assert isinstance(pixel, tuple)
    return int(pixel[0])


def test_the_canvas_never_shrinks_and_the_fixed_end_stays() -> None:
    motion = Motion(right=True)
    motion.show(picture(100, 200), None, 4, 0.0, animate=False)
    size = motion.capacity
    motion.show(picture(60, 200), None, 4, 1.0, animate=False)
    frame = motion.frame(1.0)
    assert frame is not None and frame.width == motion.capacity == size
    assert (shade_at(frame, size - 1), shade_at(frame, size - 60), shade_at(frame, size - 61)) == (200, 200, 0)


def test_a_new_number_fades_in_and_then_rests() -> None:
    motion = Motion(right=False)
    motion.show(picture(50, 0), None, 4, 0.0, animate=True)
    motion.show(picture(50, 200), None, 4, 10.0, animate=True)
    assert shade_at(motion.frame(10.0), 5) == 0
    assert 60 < shade_at(motion.frame(10.0 + FADE / 2), 5) < 140
    assert shade_at(motion.frame(10.0 + 2 * FADE), 5) == 200
    assert not motion.fading(10.0 + 2 * FADE)


def test_a_charging_bolt_breathes_and_windows_can_switch_it_off() -> None:
    motion = Motion(right=False)
    motion.show(picture(50, 200), picture(50, 100), 4, 0.0, animate=True)
    seen = {shade_at(motion.frame(1.0 + t / 10), 5) for t in range(27)}
    assert min(seen) <= 102 and max(seen) >= 198
    before = shade_at(motion.frame(4.0), 5)
    motion.show(picture(50, 200), picture(50, 100), 4, 4.0, animate=True)
    assert abs(shade_at(motion.frame(4.0 + 2 * FADE), 5) - before) < 90, "a new number does not restart the breath"
    motion.show(picture(50, 200), picture(50, 100), 4, 5.0, animate=False)
    assert not motion.breathing() and not motion.fading(5.0)


def test_ordinary_values_keep_the_width() -> None:
    def width(speed: float, load: float) -> int:
        up = Metric("net.up", "Upload", speed, Unit.BYTES_PER_SECOND)
        return measure([metric_item(up, NOW), metric_item(Metric("cpu.load", "CPU", load, Unit.PERCENT), NOW)])

    assert len({width(s, p) for s, p in ((0, 3), (9.4 * 1024**2, 50), (999 * 1024**2, 100))}) == 1


def test_only_the_tooltips_clock_tells_two_readings_apart() -> None:
    # The panel skips a strip whose look is the same (window.py `_update`).
    r = Reading("bluetooth", "k", "K", 50)
    a, b = item(r, NOW), item(r, NOW + timedelta(minutes=1))
    assert a != b and replace(a, tooltip="") == replace(b, tooltip="")


# ── sources ─────────────────────────────────────────────────────────────────


def test_speed_counts_only_real_cards(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ctypes.sizeof(system._IfRow2) == 1352, "MIB_IF_ROW2 of the Windows SDK"
    monkeypatch.setattr(system, "hardware_octets", lambda: [(1000, 10), (500, 5)])
    assert system.NetworkSpeed("down")._total() == 1500
    assert system.NetworkSpeed("up")._total() == 15


def test_a_failed_run_is_repeated_sooner_and_logs_the_reason(
    caplog: pytest.LogCaptureFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(folders, "data", lambda: tmp_path)
    clock, calls, code = [0.0], [0], [1]

    def run(*_a: Any, **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls[0] += 1
        return subprocess.CompletedProcess([], code[0], "the real reason", "Warning: this sign-in ends soon")

    source = claude_run.ClaudeRun(lambda: "", run, lambda: "claude.exe", lambda: clock[0], background=False)
    source.request("x")
    assert "the real reason" in caplog.text
    source.request("x")
    assert calls[0] == 1
    clock[0], code[0] = claude_run.RETRY_FIRST, 0
    source.request("x")
    assert calls[0] == 2
    clock[0] += claude_run.RETRY_FIRST
    source.request("x")
    assert calls[0] == 2, "after a good run the usual pause holds"
