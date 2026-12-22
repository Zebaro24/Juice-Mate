"""Running Claude Code itself, invisibly, so its login and the 5-hour window keep going (§3.3).

Juice-Mate never refreshes the token (that would log Claude Code out). Claude Code does refresh it
whenever it runs — so when the token has expired, or the 5-hour window is not running, Juice-Mate runs
`claude -p <prompt>` once on Haiku: Claude Code renews its own token, the request opens a new window,
and the answer to the owner's prompt goes to the menu's Recent news. Only a run the owner asked for
("Ask Claude now") comes back as a notification: an answer nobody asked for must not pop up.

One run costs a fraction of a percent of the 5-hour window. At most one run per PING_EVERY; a failed run
may be repeated sooner (RETRY_FIRST, doubling), since until one succeeds the numbers stand still.
"""

import logging
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from juice_mate import folders
from juice_mate.core.news import Story, stories
from juice_mate.sources.news import Headline, fetch, numbered

log = logging.getLogger(__name__)

PING_EVERY = 1800.0  # seconds between runs, however often one is asked for
RETRY_FIRST = 120.0  # ... after a failed run; doubles with each failure in a row, up to PING_EVERY
TIMEOUT = 120.0
MODEL = "haiku"
QUIET_PROMPT = "Reply with just: ok"  # an empty prompt in the settings: renew, no notification
NEWS = "{news}"  # in the prompt: replaced by the last day's tech headlines
TOLD_KEPT = 3  # answers remembered (two stories each) so a news prompt does not repeat itself
_NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW: no console flashes up from a windowed app


def find_claude() -> str | None:
    """The native claude.exe only. Its installer puts it in ~/.local/bin (autostart may not see an
    updated PATH). An npm install's claude.cmd is skipped: on a timeout only cmd.exe would be killed,
    node would keep the pipes open, and the run would never end."""
    default = Path.home() / ".local" / "bin" / "claude.exe"
    if default.is_file():
        return str(default)
    found = shutil.which("claude.exe")
    return found if found and found.lower().endswith(".exe") else None


def command(exe: str, prompt: str) -> list[str]:
    # No tools, no MCP servers, no session file, no user or project settings (their hooks would run):
    # only the request itself.
    return [
        exe,
        "-p",
        prompt,
        "--model",
        MODEL,
        "--tools",
        "",
        "--no-session-persistence",
        "--strict-mcp-config",
        "--setting-sources",
        "local",
    ]


@dataclass(frozen=True)
class Reply:
    """The answer, line by line; for a news prompt each line knows its article."""

    stories: list[Story]
    news: bool
    asked: bool = False  # the owner asked for this run from the menu: its answer is a notification

    @property
    def text(self) -> str:
        return "\n".join(s.text for s in self.stories)


class ClaudeRun:
    def __init__(
        self,
        prompt: Callable[[], str],
        run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        exe: Callable[[], str | None] = find_claude,
        clock: Callable[[], float] = time.time,
        background: bool = True,
        news: Callable[[], list[Headline]] = fetch,
        topics: Callable[[], list[str]] = lambda: [],
    ) -> None:
        """`prompt` is asked at each run, so a change in the settings takes effect without a restart.
        A `{news}` in it becomes the last day's tech headlines (news.py), numbered so the answer can
        point at its articles; `topics` (the owner's picks, in words) steer which stories it picks."""
        self._prompt = prompt
        self._news = news
        self._topics = topics
        self._run = run
        self._exe = exe
        self._clock = clock
        self._background = background
        self._next = 0.0
        self._retry = RETRY_FIRST
        self._busy = False
        self._asked = False
        self._reply: Reply | None = None
        self._told: list[str] = []  # the last answers to a `{news}` prompt, so the next one differs
        self.finished = 0  # counts finished runs: a new value means "ask for the usage again now"

    def request(self, reason: str, now_please: bool = False) -> None:
        """`now_please` (the owner's menu item) skips the wait between runs, not a run in progress."""
        now = self._clock()
        if self._busy or (now < self._next and not now_please):
            return
        exe = self._exe()
        if exe is None:
            return
        self._next, self._busy, self._asked = now + PING_EVERY, True, now_please
        log.info("running Claude Code: %s", reason)
        if self._background:
            threading.Thread(target=self._go, args=(exe,), name="claude-run", daemon=True).start()
        else:
            self._go(exe)

    def take_reply(self) -> "Reply | None":
        """The answer of the last run, once; None when there is none to show."""
        reply, self._reply = self._reply, None
        return reply

    def _go(self, exe: str) -> None:
        folder = folders.data()
        ok = False
        try:
            prompt = self._prompt().strip()
            links: list[tuple[str, str | None]] = []
            if NEWS in prompt:
                news = self._news()
                links = [(h.source, h.url) for h in news]
                prompt = prompt.replace(NEWS, numbered(news)) if news else ""  # no headlines: renew silently
                topics = self._topics()
                if prompt and topics:
                    prompt += "\n\nPrefer stories about: " + ", ".join(topics) + "."
                if prompt and self._told:
                    # The day's headlines barely change, so the same two stories would win every time.
                    prompt += "\n\nAlready told — pick other stories:\n" + "\n".join(self._told)
            folder.mkdir(parents=True, exist_ok=True)
            done = self._run(
                command(exe, prompt or QUIET_PROMPT),
                cwd=folder,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=TIMEOUT,
                creationflags=_NO_WINDOW,
            )
            if done.returncode != 0:
                # Both streams: stderr often holds only a warning about the sign-in, the reason is in stdout.
                said = " | ".join(s.strip()[:300] for s in (done.stdout, done.stderr) if s and s.strip())
                log.warning("Claude Code run failed (%s): %s", done.returncode, said)
            ok = done.returncode == 0
            if ok and prompt and done.stdout.strip():
                reply = Reply(stories(done.stdout.strip(), links), bool(links), self._asked)
                self._reply = reply
                self._told = (self._told + [reply.text])[-TOLD_KEPT:]
        except Exception:  # whatever happens, the run must end and free the next one
            log.exception("could not run Claude Code")
        finally:
            if ok:
                self._retry = RETRY_FIRST
            else:
                self._next = min(self._next, self._clock() + self._retry)
                self._retry = min(self._retry * 2, PING_EVERY)
            self._busy = False
            self.finished += 1
