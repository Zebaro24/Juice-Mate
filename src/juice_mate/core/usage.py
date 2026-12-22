"""Claude usage windows: parsing the `/usage` answer and saying it in a tooltip (docs/architecture.md §3.3).

The answer carries a dozen experimental keys with code names; only `five_hour`, `seven_day`, the list
`limits` (seen 2026-12-22: the same windows again, plus weekly limits of single models) and
`seven_day_breakdown` are read. Anything unexpected in the two windows → `UsageFormatError`, which the
source shows as "data unavailable"; the extras are skipped quietly when they do not fit.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

WEEK = timedelta(days=7)
# key → (tooltip label, panel tag, the same window's `kind` in `limits`, how long it runs)
WINDOWS = {
    "five_hour": ("5 h", "5h", "session", timedelta(hours=5)),
    "seven_day": ("week", "7d", "weekly_all", WEEK),
}


class UsageFormatError(ValueError):
    """The answer no longer looks like the one this code was written against."""


@dataclass(frozen=True)
class Window:
    key: str
    label: str
    tag: str
    used: float  # percent of the window's limit already spent
    resets_at: datetime | None
    precise: float | None = None  # `used` before the server rounded it
    length: timedelta | None = None  # how long the window runs


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _limits(answer: dict[str, Any]) -> list[dict[str, Any]]:
    raw = answer.get("limits")
    return [entry for entry in raw if isinstance(entry, dict)] if isinstance(raw, list) else []


def _from_limits(answer: dict[str, Any], kind: str) -> dict[str, Any] | None:
    """A window in the shape of `five_hour`, taken from `limits` — for the day the old keys go."""
    for entry in _limits(answer):
        if entry.get("kind") == kind and not entry.get("scope"):
            return {
                "utilization": entry.get("percent"),
                "utilization_precise": entry.get("percent_precise"),
                "resets_at": entry.get("resets_at"),
            }
    return None


def _model_windows(answer: dict[str, Any]) -> list[Window]:
    """Weekly limits of one model, on the plans that have them. An entry that does not fit is skipped:
    an extra must never cost the two main windows."""
    found: dict[str, Window] = {}
    for entry in _limits(answer):
        scope = entry.get("scope")
        model = scope.get("model") if isinstance(scope, dict) else None
        name = model.get("display_name") if isinstance(model, dict) else None
        used, resets = _number(entry.get("percent")), entry.get("resets_at")
        if entry.get("group") != "weekly" or not isinstance(name, str) or not name.strip() or used is None:
            continue
        try:
            resets_at = datetime.fromisoformat(resets) if isinstance(resets, str) else None
        except ValueError:
            continue
        name = name.strip()
        key = "weekly_" + "_".join(name.lower().split())
        found[key] = Window(key, f"{name} week", name[:8], used, resets_at, _number(entry.get("percent_precise")), WEEK)
    return list(found.values())


def breakdown(answer: Any) -> str:
    """`Claude Code 96% · Chats 2%` — what the week went on; "" when the answer does not say."""
    raw = answer.get("seven_day_breakdown") if isinstance(answer, dict) else None
    rows = raw.get("rows") if isinstance(raw, dict) else None
    parts = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        name, share = row.get("display_name"), _number(row.get("percent"))
        if isinstance(name, str) and share is not None and share >= 1:
            parts.append(f"{name} {share:.0f}%")
    return " · ".join(parts[:3])


def parse(answer: Any) -> list[Window]:
    if not isinstance(answer, dict):
        raise UsageFormatError(f"expected an object, got {type(answer).__name__}")
    windows = []
    for key, (label, tag, kind, length) in WINDOWS.items():
        raw = answer.get(key) or _from_limits(answer, kind)
        if raw is None:
            continue  # a plan without this window
        if not isinstance(raw, dict) or not isinstance(raw.get("utilization"), int | float):
            raise UsageFormatError(f"{key}: no numeric utilization")
        resets = raw.get("resets_at")
        try:
            resets_at = datetime.fromisoformat(resets) if isinstance(resets, str) else None
        except ValueError as e:
            raise UsageFormatError(f"{key}: bad resets_at {resets!r}") from e
        precise = _number(raw.get("utilization_precise"))
        windows.append(Window(key, label, tag, float(raw["utilization"]), resets_at, precise, length))
    if not windows:
        raise UsageFormatError("neither five_hour nor seven_day in the answer")
    return windows + _model_windows(answer)


PACE_MIN_USED = 50.0  # % used: below this a busy hour is not a warning (6 % of a week was red, 2026-12-22)
PACE_WINDOW = timedelta(minutes=60)  # recent samples only: this hour's pace, not this morning's
PACE_MIN_SPAN = timedelta(minutes=10)  # less than this and two samples are noise, not a pace


def limit_at(samples: list[tuple[datetime, float]], window: Window, now: datetime) -> datetime | None:
    """When the window runs out at the recent pace — only if that is before it resets.

    `samples` are (time, % used) of this window, oldest first. The pace is the straight line from the
    oldest recent sample to the newest; a flat or falling line means no forecast.

    Nothing before half the window is spent. A week's pace is the average since the week began: one
    busy hour drawn out over days, nights included, said "runs out" on every working day.
    """
    if window.used < PACE_MIN_USED:
        return None
    if window.length is not None and window.length > timedelta(days=1):
        if window.resets_at is None:
            return None
        recent = [(window.resets_at - window.length, 0.0), (now, window.used)]
    else:
        recent = [(t, used) for t, used in samples if now - t <= PACE_WINDOW]
    if len(recent) < 2:
        return None
    (t0, u0), (t1, u1) = recent[0], recent[-1]
    span = t1 - t0
    if span < PACE_MIN_SPAN or u1 <= u0:
        return None
    per_second = (u1 - u0) / span.total_seconds()
    eta = t1 + timedelta(seconds=(100.0 - window.used) / per_second)
    if eta <= now:
        return None  # anchored at an old sample while fetches fail: a time already past says nothing
    if window.resets_at is not None and eta >= window.resets_at:
        return None
    return eta


def moment_text(moment: datetime, now: datetime | None) -> str:
    """`at 16:00`, or `on 26.12` when it is over a day away: a week's limit is not "at 16:00" today."""
    if now is not None and moment - now >= timedelta(days=1):
        return f"on {moment:%d.%m}"
    return f"at {moment:%H:%M}"


def until(moment: datetime, now: datetime) -> str:
    """`2 h 05 min`, `40 min`, `3 d 4 h` — how long until a reset."""
    left = max(moment - now, timedelta(0))
    minutes = int(left.total_seconds() // 60)
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days} d {hours} h"
    if hours:
        return f"{hours} h {minutes:02d} min"
    return f"{minutes} min"


def summary(windows: list[Window], now: datetime) -> str:
    """`5 h 10% (resets in 2 h 05 min) · week 54% (resets in 4 d 23 h)`; `now` must be timezone-aware."""
    parts = []
    for w in windows:
        reset = f" (resets in {until(w.resets_at, now)})" if w.resets_at else ""
        parts.append(f"{w.label} {w.used:.0f}%{reset}")
    return " · ".join(parts)
