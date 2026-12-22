"""When to tell the user something, once (docs/architecture.md §6).

Batteries: a device that drops below ALERT_PERCENT raises one alert. It is not raised again until the
device has recovered — charged back to REARM_PERCENT, or put on the charger — so a battery hovering
around the threshold does not nag every poll.

Usage limits: one warning when the current pace runs a window out before it resets, and one "back"
note when a window that was nearly spent resets — the moment to start the heavy task you held back.

Claude's sign-in: one note when it ends within LOGIN_DAYS — after that date the numbers would just stop.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from juice_mate.core.reading import Kind, Reading
from juice_mate.core.usage import moment_text

ALERT_PERCENT = 15
REARM_PERCENT = 20
SPENT_PERCENT = 80  # a window this used, then reset, earns a "back" note
FRESH_PERCENT = 20
LOGIN_DAYS = 3
NEW_WINDOW_DROP = 5  # usage only goes down when a window resets; a smaller dip is rounding


# Alert kinds — each one the owner can switch off on its own (settings.py `alerts`).
BATTERY, USAGE_PACE, USAGE_BACK, NEWS, LOGIN = "battery", "usage_pace", "usage_back", "news", "claude_login"
KINDS = (BATTERY, USAGE_PACE, USAGE_BACK, NEWS, LOGIN)


@dataclass(frozen=True)
class Alert:
    key: str
    title: str
    body: str
    kind: str = BATTERY


class Alerts:
    def __init__(self) -> None:
        self._raised: set[str] = set()
        self._usage: dict[str, int] = {}  # last % used per usage window

    def check(
        self, readings: list[Reading], battery_at: int = ALERT_PERCENT, now: datetime | None = None
    ) -> list[Alert]:
        """`battery_at`: a battery below it raises the alert (the owner's threshold). `now` (aware)
        is for the sign-in's end; without it that is not checked."""
        alerts = self._login_alert(readings, now) if now is not None else []
        for r in readings:
            if r.percent is None or not r.connected or r.error:
                continue
            key = f"{r.source}:{r.device_id}"
            if r.kind is Kind.CLAUDE:
                alerts.extend(self._usage_alerts(key, r, r.percent, now))
            elif r.charging or r.percent >= max(REARM_PERCENT, battery_at + 5):
                self._raised.discard(key)
            elif r.percent < battery_at and key not in self._raised:
                self._raised.add(key)
                alerts.append(Alert(key, f"{r.name} — {r.percent}%", "Time to charge it."))
        return alerts

    def _login_alert(self, readings: list[Reading], now: datetime) -> list[Alert]:
        ends = next((r.login_ends for r in readings if r.login_ends is not None), None)
        if ends is None:
            return []
        if ends - now > timedelta(days=LOGIN_DAYS):
            self._raised.discard(LOGIN)  # signed in again
            return []
        if LOGIN in self._raised:
            return []
        self._raised.add(LOGIN)
        title = f"Claude sign-in ends {ends:%d.%m}" if ends > now else "Claude sign-in has ended"
        return [Alert(LOGIN, title, "Sign in to Claude Code again to keep the limits on the panel.", LOGIN)]

    def _usage_alerts(self, key: str, r: Reading, used: int, now: datetime | None) -> list[Alert]:
        alerts = []
        before = self._usage.get(key)
        self._usage[key] = used
        pace_key = key + ":pace"
        if before is not None and used < before - NEW_WINDOW_DROP:
            self._raised.discard(pace_key)  # the window reset: a new one may warn once again
            if before >= SPENT_PERCENT and used < FRESH_PERCENT:
                alerts.append(
                    Alert(key, f"{r.name} limit is back", f"Now {used}% used — go for the heavy task.", USAGE_BACK)
                )
        if r.limit_at is not None and pace_key not in self._raised:
            self._raised.add(pace_key)
            # limit_at arrives in local time from the source: core/ stays free of the machine's time zone.
            alerts.append(
                Alert(
                    pace_key,
                    f"{r.name}: limit {moment_text(r.limit_at, now)} at this pace",
                    f"{used}% used so far.",
                    USAGE_PACE,
                )
            )
        return alerts
