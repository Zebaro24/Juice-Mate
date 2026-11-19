#!/usr/bin/env python3
# template-managed: core/.claude/hooks/consent.py — edit in _Claude-Template, not here
"""UserPromptSubmit — the owner's word, recorded where only the owner's message can put it.

A push or a release needs two things (see `_lib` → approvals): the owner's consent and a green gate.
The gate is evidence the model can produce (`scripts/approve.py`). The consent is not: it is written
here, from the text the owner typed, and nowhere else.

What counts — the whole message is a command word, optionally followed by repo keys and a bump:

  push · пуш · /push · approve · /approve        -> consent to push
  release · релиз · deploy · деплой · /release   -> consent to release, which includes the push

  "push bot mcp"      -> only those repos (workspace keys or dir names); bare word -> every repo
  "release site minor" / "релиз патч"   -> the bump is for /release; consent is the same

Anything else is not consent: "don't push yet", "what does release do?", "fix it and push". A new
consent replaces the old marker, dropping any earlier gate evidence — the gate runs after the word.

How far this holds: no tool may edit a marker, the hooks, settings.json or approve.py (settings
deny), and guard-git refuses any shell command that names a marker. What it cannot stop is a script
the model writes and then runs, which writes the marker itself: like every guard here it is a
tripwire for the autopilot, not a boundary against deliberate evasion (PRACTICES, security level).

Prints one line of context for the model, always exits 0. Stdlib only.
"""
import os
import re
import sys
import time

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib  # noqa: E402

PUSH = {"push", "пуш", "approve"}
RELEASE = {"release", "релиз", "deploy", "деплой"}
BUMPS = {"patch", "minor", "major", "патч", "минор", "мажор"}


def parse(prompt, repos):
    """(actions, repo keys | ["*"]) or None when the message is not a bare command."""
    words = re.sub(r"[.!\s]+$", "", (prompt or "").strip()).split()
    if not words:
        return None
    verb = words[0].lower().lstrip("/")
    actions = ["push", "release"] if verb in RELEASE else ["push"] if verb in PUSH else None
    if not actions:
        return None
    by_name = {}
    for key, path in repos.items():
        by_name[key.lower()] = path
        by_name[os.path.basename(path).lower()] = path
    chosen = []
    for w in words[1:]:
        low = w.lower().strip(",")
        if low in BUMPS and "release" in actions:
            continue
        if low in by_name:
            chosen.append(by_name[low])
            continue
        return None  # an unknown word: a sentence, not a command
    return actions, chosen


def main():
    data = _lib.read_event() or {}
    root = _lib.project_root()
    repos = _lib.workspace_repos(root)
    parsed = parse(data.get("prompt"), repos)
    if not parsed:
        return 0
    actions, chosen = parsed
    keys = sorted({_lib.repo_key(root, p) for p in chosen}) or ["*"]
    now = int(time.time())
    for action in actions:
        _lib.write_marker(root, action, {"consent": {"at": now, "repos": keys}})
    cfg = _lib.load_config(root)
    scope = "every repo" if keys == ["*"] else ", ".join(keys)
    print(f"[consent] The owner said {' + '.join(actions)} for {scope}; valid "
          f"{cfg['approval']['consent_minutes']} min. Run the gate, then `python scripts/approve.py "
          f"{actions[-1]}` — the guard needs both.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit(0)  # a crashing prompt hook must never eat the owner's message
