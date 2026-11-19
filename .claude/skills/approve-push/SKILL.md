---
name: approve-push
description: Add the gate evidence that, with the owner's word, lets one git push per repo through. Used inside /push after a green gate — rarely needed on its own.
user-invocable: true
allowed-tools: Bash
---
<!-- template-managed: solo/.claude/skills/approve-push/SKILL.md — edit in _Claude-Template, not here -->

```bash
python scripts/approve.py push
```

It refuses unless the owner's own message said **push** (or **release**) within
`approval.consent_minutes` — the `consent` hook records that, and only that hook can. Then it binds
the approval to the current HEAD of every repo here; each repo can be pushed once, and the evidence
expires after `approval.ttl_minutes`. An approval earned by yesterday's green gate must not be
spendable on today's unchecked change.

**Only ever run it over a green gate.** Running it first and checking later inverts the arrangement —
the marker is evidence that the checks passed, not a way around them.

Normally `/push` does this. Reach for it alone only when a push failed after the marker was consumed
(rejected, then rebased) and you have re-run the gate.

> Releasing uses its own marker: `/release`.
