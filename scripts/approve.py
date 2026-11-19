#!/usr/bin/env python3
# template-managed: core/scripts/approve.py — edit in _Claude-Template, not here
"""Add the gate evidence to an approval marker — the second half of what unlocks an outward action.

guard-git refuses `git push` and pushing a release tag unless the marker carries BOTH:
  - the owner's consent — written only by the consent.py hook from the owner's own message
    ("push", "release", "/approve"); this script cannot create it and refuses without it;
  - the gate evidence — written here, after a green gate: the HEAD of every repo here (the root, and
    repos one level below), so a commit made after approving makes it stale.

  push      one push per repo (solo: consumed by it; team: every repo of the feature until expiry)
  release   one release-tag push = a deploy (also `push`: the release commit goes out first)

Evidence TTL: approval.ttl_minutes; consent TTL: approval.consent_minutes (`.claude/project.json`).

Usage:  python scripts/approve.py push | release
Stdlib only.
"""
import os
import sys

# The script's own folder is first on sys.path: a stray `scripts/json.py` would shadow the stdlib in
# the process that writes approvals. Drop it before importing anything else (os and sys are loaded).
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.curdir) != _HERE]

import time  # noqa: E402

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass

# Root from this file, not the cwd: a marker dropped in the wrong .claude/ is one no guard reads.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, ".claude", "hooks"))
import _lib  # noqa: E402


class NoConsent(Exception):
    pass


def mint(action):
    """Add gate evidence over the owner's fresh consent. Raises NoConsent without it."""
    cfg = _lib.load_config(ROOT)
    marker = _lib.read_marker(ROOT, action)
    if _lib.consent_state(marker, cfg) != "fresh":
        raise NoConsent(action)
    heads = {}
    for repo in _lib.repos_under(ROOT):
        sha = _lib.git_out(repo, "rev-parse", "HEAD")
        if sha:
            heads[_lib.repo_key(ROOT, repo)] = sha
    marker.update({"created": int(time.time()), "heads": heads, "pushed": []})
    _lib.write_marker(ROOT, action, marker)
    return _lib.marker_path(ROOT, action), heads


def main():
    actions = [a for a in sys.argv[1:] if not a.startswith("-")] or [""]
    action = actions[0].lstrip("-")
    if action not in ("push", "release"):
        print("usage: python scripts/approve.py push | release")
        return 2
    cfg = _lib.load_config(ROOT)
    ttl = cfg["approval"]["ttl_minutes"]
    for name in (["push", "release"] if action == "release" else ["push"]):
        try:
            path, heads = mint(name)
        except NoConsent:
            print(f"  ✗ no owner consent for {name}: the owner types \"{name}\" (or \"release\") themselves. "
                  "Ask — this script cannot give it.")
            return 1
        bound = ", ".join(f"{k}@{v[:7]}" for k, v in heads.items()) or "no git repo"
        print(f"  ✓ {os.path.relpath(path, ROOT)} — gate evidence valid {ttl} min, bound to {bound}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
