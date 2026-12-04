import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from juice_mate.core.display import Tone, item
from juice_mate.core.reading import Kind, Level, Reading, level
from juice_mate.core.usage import UsageFormatError, Window, parse, summary, until
from juice_mate.sources.claude import BETA, BUSY_INTERVAL, INTERVAL, URL, Claude, last_activity

# Trimmed from the real answer of 2026-10-21; the code-named keys are what must be ignored.
ANSWER = {
    "five_hour": {"utilization": 10.0, "resets_at": "2026-10-21T16:19:59.792890+00:00", "limit_dollars": None},
    "seven_day": {"utilization": 54.0, "resets_at": "2026-10-26T14:59:59.792909+00:00"},
    "seven_day_opus": None,
    "iguana_necktie": {"utilization": 100.0, "resets_at": "2026-11-05T07:59:00+00:00"},
    "extra_usage": {"is_enabled": False},
}
NOW = datetime(2026, 10, 21, 14, 14, 59, tzinfo=UTC)


def test_parse_reads_only_the_two_windows() -> None:
    windows = parse(ANSWER)
    assert [(w.key, w.label, w.tag, w.used) for w in windows] == [
        ("five_hour", "5 h", "5h", 10.0),
        ("seven_day", "week", "7d", 54.0),
    ]


@pytest.mark.parametrize(
    "answer",
    [[], {}, {"five_hour": {"utilization": "ten"}}, {"seven_day": {"utilization": 5, "resets_at": "soon"}}],
)
def test_a_changed_answer_is_a_format_error(answer: Any) -> None:
    with pytest.raises(UsageFormatError):
        parse(answer)


def test_summary_and_until() -> None:
    assert summary(parse(ANSWER), NOW) == "5 h 10% (resets in 2 h 05 min) · week 54% (resets in 5 d 0 h)"
    assert until(datetime(2026, 10, 21, 14, 50, tzinfo=UTC), NOW) == "35 min"
    assert until(datetime(2026, 10, 21, 13, 0, tzinfo=UTC), NOW) == "0 min"
    assert summary([Window("five_hour", "5 h", "5h", 3.0, None)], NOW) == "5 h 3%"


def test_high_usage_is_the_critical_end() -> None:
    def claude(percent: int) -> Reading:
        return Reading("claude", "claude", "Claude", percent, kind=Kind.CLAUDE)

    assert level(claude(79)) is Level.OK
    assert level(claude(80)) is Level.LOW
    assert item(claude(5), NOW).tone is Tone.NORMAL  # a battery at 5 % would be red
    assert item(claude(91), NOW).tone is Tone.CRITICAL


class Http:
    def __init__(self, status: int = 200, body: Any = ANSWER, error: Exception | None = None) -> None:
        self.status, self.body, self.error = status, body, error
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url: str, **kw: Any) -> httpx.Response:
        self.calls.append({"url": url, **kw})
        if self.error:
            raise self.error
        return httpx.Response(self.status, json=self.body, request=httpx.Request("GET", url))


def credentials(tmp_path: Path, expires_ms: float = 4e12, token: str = "tok") -> Path:
    path = tmp_path / ".credentials.json"
    path.write_text(json.dumps({"claudeAiOauth": {"accessToken": token, "expiresAt": expires_ms, "refreshToken": "r"}}))
    return path


def test_reads_usage_with_the_token_and_never_touches_the_file(tmp_path: Path) -> None:
    path = credentials(tmp_path)
    before = path.read_bytes()
    http = Http()
    session, week = Claude(path, http, clock=lambda: 1.8e9).poll()
    assert (session.device_id, session.tag, session.percent) == ("five_hour", "5h", 10)
    assert (week.device_id, week.tag, week.percent) == ("seven_day", "7d", 54)
    assert week.note is not None
    assert week.note.startswith("week 54%")
    assert http.calls[0]["url"] == URL
    assert http.calls[0]["headers"] == {"Authorization": "Bearer tok", "anthropic-beta": BETA}
    assert path.read_bytes() == before, "the credentials file must never be written"


def test_no_login_on_this_pc_means_no_item(tmp_path: Path) -> None:
    assert Claude(tmp_path / "missing.json", Http()).poll() == []


def test_an_expired_token_is_not_refreshed(tmp_path: Path) -> None:
    http = Http()
    [reading] = Claude(credentials(tmp_path, expires_ms=1000), http, clock=lambda: 1.8e9).poll()
    assert reading.error is not None
    assert "opening Claude Code" in reading.error
    assert http.calls == []


def test_a_renewed_token_is_picked_up_on_the_next_poll(tmp_path: Path) -> None:
    path, now = credentials(tmp_path, expires_ms=1000), [1.8e9]
    claude = Claude(path, Http(), clock=lambda: now[0])
    [reading] = claude.poll()
    assert reading.error is not None
    credentials(tmp_path)  # Claude Code ran and renewed the token
    now[0] += 1
    session, _ = claude.poll()
    assert (session.error, session.percent) == (None, 10)


@pytest.mark.parametrize(
    ("http", "fragment"),
    [
        (Http(status=401), "open Claude Code"),
        (Http(status=500), "HTTPStatusError"),
        (Http(body={"weird": 1}), "usage answer changed"),
        (Http(error=httpx.ConnectError("offline")), "ConnectError"),
    ],
)
def test_failures_become_error_readings(tmp_path: Path, http: Http, fragment: str) -> None:
    [reading] = Claude(credentials(tmp_path), http, clock=lambda: 1.8e9).poll()
    assert reading.error is not None
    assert fragment in reading.error


def test_one_request_per_three_minutes_and_a_growing_pause_after_429(tmp_path: Path) -> None:
    now = [1.8e9]
    http = Http()
    source = Claude(credentials(tmp_path), http, clock=lambda: now[0])
    source.poll()
    now[0] += 170
    source.poll()
    assert len(http.calls) == 1
    now[0] += 10
    http.status = 429
    source.poll()
    assert len(http.calls) == 2
    now[0] += 290  # inside the first 5-minute pause
    source.poll()
    assert len(http.calls) == 2
    now[0] += 10
    source.poll()  # 429 again → the pause doubles to 10 minutes
    now[0] += 590
    source.poll()
    assert len(http.calls) == 3


def test_a_rate_limit_keeps_the_last_numbers_on_the_panel(tmp_path: Path) -> None:
    # 2026-10-21: after an hour of one request a minute the endpoint answered 429 and the panel lost
    # both numbers behind a "!" — what it knew was still true.
    now = [1.8e9]
    http = Http()
    source = Claude(credentials(tmp_path), http, clock=lambda: now[0])
    source.poll()
    http.status = 429
    now[0] += 180
    session, week = source.poll()
    assert (session.percent, week.percent, week.error) == (10, 54, None)
    assert week.note is not None
    assert "as of" in week.note
    assert "rate limited" in week.note


def test_numbers_older_than_an_hour_give_way_to_the_error(tmp_path: Path) -> None:
    now = [1.8e9]
    http = Http()
    source = Claude(credentials(tmp_path), http, clock=lambda: now[0])
    source.poll()
    http.error = httpx.ConnectError("offline")
    now[0] += 3700
    [reading] = source.poll()
    assert reading.error is not None
    assert "ConnectError" in reading.error


def test_signing_out_drops_the_old_numbers(tmp_path: Path) -> None:
    now = [1.8e9]
    http = Http()
    source = Claude(credentials(tmp_path), http, clock=lambda: now[0])
    source.poll()
    http.status = 401
    now[0] += 180
    [reading] = source.poll()
    assert reading.error is not None
    assert "open Claude Code" in reading.error


def test_the_percent_is_rounded_down_like_claude_codes_usage(tmp_path: Path) -> None:
    body = {"five_hour": {"utilization": 2.9, "resets_at": None}}
    [session] = Claude(credentials(tmp_path), Http(body=body), clock=lambda: 1.8e9).poll()
    assert session.percent == 2


class FakeRun:
    def __init__(self) -> None:
        self.reasons: list[str] = []
        self.finished = 0

    def request(self, reason: str) -> None:
        self.reasons.append(reason)


def test_an_expired_token_runs_claude_code_and_its_end_asks_again(tmp_path: Path) -> None:
    run, now = FakeRun(), [1.8e9]
    claude = Claude(credentials(tmp_path, expires_ms=1000), Http(), clock=lambda: now[0], run=run)  # type: ignore[arg-type]
    claude.poll()
    assert run.reasons == ["the token has expired"]
    credentials(tmp_path)
    run.finished = 1  # Claude Code renewed the token
    now[0] += 1
    session, _ = claude.poll()
    assert session.percent == 10


@pytest.mark.parametrize(
    ("five_hour", "keep", "runs"),
    [
        ({"utilization": 0.0, "resets_at": None}, True, True),
        ({"utilization": 0.0, "resets_at": "2020-01-01T00:00:00+00:00"}, True, True),
        ({"utilization": 4.0, "resets_at": "2099-01-01T00:00:00+00:00"}, True, False),
        ({"utilization": 0.0, "resets_at": None}, False, False),
    ],
)
def test_an_idle_five_hour_window_is_started_only_when_asked(
    tmp_path: Path, five_hour: dict[str, Any], keep: bool, runs: bool
) -> None:
    run = FakeRun()
    body = {"five_hour": five_hour, "seven_day": ANSWER["seven_day"]}
    Claude(credentials(tmp_path), Http(body=body), clock=lambda: 1.8e9, run=run, keep_window=lambda: keep).poll()  # type: ignore[arg-type]
    assert bool(run.reasons) is runs


def test_while_claude_code_is_in_use_the_numbers_are_asked_for_every_minute(tmp_path: Path) -> None:
    # 2026-12-04, the owner: the usage moved too slowly — three minutes is long while Claude Code works.
    now: list[float] = [1.8e9]
    used_at: list[float | None] = [None]
    http = Http()
    source = Claude(credentials(tmp_path), http, clock=lambda: now[0], activity=lambda: used_at[0])
    source.poll()
    now[0] += BUSY_INTERVAL
    source.poll()
    assert len(http.calls) == 1  # idle: the three minutes hold
    used_at[0] = now[0] - 5
    now[0] += 20  # the next look at Claude Code's files
    source.poll()
    assert len(http.calls) == 2
    now[0] += BUSY_INTERVAL - 1
    source.poll()
    assert len(http.calls) == 2
    now[0] += 1
    source.poll()
    assert len(http.calls) == 3


def test_a_rate_limit_holds_even_while_busy_and_slows_the_busy_pace(tmp_path: Path) -> None:
    now = [1.8e9]
    http = Http(status=429)
    source = Claude(credentials(tmp_path), http, clock=lambda: now[0], activity=lambda: now[0])
    source.poll()
    now[0] += 299  # inside the five-minute pause
    source.poll()
    assert len(http.calls) == 1
    http.status = 200
    now[0] += 1
    source.poll()
    now[0] += BUSY_INTERVAL
    source.poll()
    assert len(http.calls) == 2  # the busy pace is two minutes now
    now[0] += BUSY_INTERVAL
    source.poll()
    assert len(http.calls) == 3


def test_refresh_asks_at_once_but_not_through_a_rate_limit(tmp_path: Path) -> None:
    now = [1.8e9]
    http = Http()
    source = Claude(credentials(tmp_path), http, clock=lambda: now[0])
    source.poll()
    now[0] += 10
    source.refresh()
    source.poll()
    assert len(http.calls) == 2
    http.status = 429
    now[0] += INTERVAL
    source.poll()
    now[0] += 10
    source.refresh()
    source.poll()
    assert len(http.calls) == 3


def test_last_activity_is_the_newest_transcript_or_prompt(tmp_path: Path) -> None:
    import os

    projects, prompts = tmp_path / "projects", tmp_path / "history.jsonl"
    assert last_activity(projects, prompts) is None
    (projects / "p").mkdir(parents=True)
    transcript = projects / "p" / "a.jsonl"
    transcript.write_text("{}")
    prompts.write_text("{}")
    os.utime(prompts, (1000, 1000))
    os.utime(transcript, (2000, 2000))
    assert last_activity(projects, prompts) == 2000


def test_a_token_that_runs_out_keeps_the_last_numbers(tmp_path: Path) -> None:
    now = [1.8e9]
    path = credentials(tmp_path, expires_ms=(1.8e9 + 100) * 1000)
    source = Claude(path, Http(), clock=lambda: now[0], run=FakeRun())  # type: ignore[arg-type]
    source.poll()
    now[0] += INTERVAL
    session, _ = source.poll()
    assert (session.percent, session.error) == (10, None)
    assert session.note is not None and "token expired" in session.note
