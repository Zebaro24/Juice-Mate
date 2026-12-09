---
name: gate
description: Run the quality gate and relay its pass/fail table. Runs on its own before any commit, and piecemeal while building. The only way checks are ever run here.
user-invocable: true
allowed-tools: Bash, Read
---
<!-- template-managed: core/.claude/skills/gate/SKILL.md — edit in _Claude-Template, not here -->

One checker, one command: `python scripts/gate.py`. Never call a linter, type checker or test
runner by hand — a green that the gate did not produce is not the green CI produces.

**In a workspace** each repo has its own gate — the one its CI runs: `python <dir>/scripts/gate.py`.
The root's `python scripts/gate.py --target hooks` checks the harness itself.

The checks are declared in `.claude/project.json` → `gate.targets`. `python scripts/gate.py --list`
shows them.

1. **Pick the scope from what the change touched**, not from habit:

   | When                                   | Run                                                  |
   | -------------------------------------- | ---------------------------------------------------- |
   | while building                         | `--changed`, or `--target <t> --lint`, or `--only <check> -- <args>` |
   | the change is finished (`/finish`)     | `--changed` — what the next commit holds (since HEAD) |
   | before a push (`/push`)                | `--outgoing` — what the push sends (since `base_ref`), or no flag |
   | before a release or a submit           | `--strict` — adds the checks marked `strict`          |
   | touched `scripts/` or `.claude/hooks/` | `--target hooks` — no CI ever sees the guards         |

   `--changed` and `--outgoing` map every touched path to its target; a path no target owns runs
   everything, so they cannot lie. `--jobs 1` runs one check at a time when you need to see who
   actually broke.

2. **A full gate runs in the background** (`run_in_background`), never in the foreground: while it
   runs, do the work that does not depend on it — the review agents, the docs, the "how to check"
   block. Nothing that depends on it happens before it reports: no commit, no approval, no push.
   Wait for its notification; do not poll it and do not start another one.

   **One gate at a time.** Checks share caches (in some projects containers too), so a second gate
   refuses at once with exit code 3 and names the running one. That is not a red to fix: wait for the
   first one's result. A quick `--only <check> -- <args>` while building is the one gate that may
   run in the foreground.

3. **One test, one check:** `--only pytest -- tests/test_x.py::test_y`. This replaces a manual
   `pytest`, it does not sit next to it.

4. **Relay the table as it printed.** Never summarise a red as "almost green".

5. **Fix the reds, then run again.** A failing check is the answer, not an obstacle. Loosening a
   test or skipping a rule to get green turns a caught bug into a shipped one — if a rule is truly
   wrong, that is a conversation with the owner, not an edit.

A target whose directory does not exist yet prints `— no directory` and fails nothing. A check
whose tool is not installed prints `MISSING` and does fail: an absent check is not a passed one.
