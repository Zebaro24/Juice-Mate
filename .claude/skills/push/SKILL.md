---
name: push
description: Send committed work to GitHub — gate, approval bound to HEAD, push. Triggered by the owner saying "push"; never on your own initiative. Not needed before /release, which includes the push.
user-invocable: true
allowed-tools: Bash, Read
---
<!-- template-managed: solo/.claude/skills/push/SKILL.md — edit in _Claude-Template, not here -->

Pushing is the first of two ways work leaves this machine. It runs CI. It does **not** deploy —
nothing reaches production without a release tag.

Trigger: the owner's own message **push** (or `/push`, `push <repo> …` in a workspace). The `consent`
hook records it; you cannot. Never push because it seemed like a good moment.

**In a workspace** every step runs per named repo (no repo named → every repo with unpushed commits):
`git -C <dir> …`, `python <dir>/scripts/gate.py`. Never a bare `cd` — the shell's cwd persists.

**One step, one call.** Every command below is its own tool call — never chained with `&&`, `;` or
a pipe. The auto-mode classifier refuses an approval minted in the same call as other work, and
guard-git judges a push on its own; a refused chain runs none of its parts.

1. **Show what goes out:** `git log origin/<main>..HEAD --oneline` and `git status`. No remote branch
   yet → say this is the first push.
2. **`/gate`** — `python scripts/gate.py --outgoing` (everything the outgoing commits touched), or no
   flag at all. Not `--changed`: that is only the next commit, and the commits already made would go
   out unchecked. It may run in the background; step 3 waits for its result. Red → stop and report.
   The approval is only ever minted over a green gate; that is its entire value.
3. **Approve:** `python scripts/approve.py push` (from the harness root). It adds the gate evidence to
   the owner's consent, bound to the current HEADs; one push per repo; expires after
   `approval.ttl_minutes`. `guard-git` refuses a push without both halves, typed by hand or not.
4. **Push:** `git push origin <main>` (`-u` the first time).
5. **Report** what went out and that CI is running. Offer `gh run list --limit 3`; do not poll it.

## When it refuses

- **the owner has not said it** — there is no consent, or it lapsed (`approval.consent_minutes`).
  Ask the owner; nothing you run can stand in for their word.
- **no green gate / stale / expired** — step 3 was skipped, a commit came after it, or it lapsed.
  Re-run the gate and approve again; never work around the guard.
- **Rejected, remote is ahead** — `git pull --rebase`, gate again, approve again, push. Never
  `--force`: the guard refuses it, and on a single-author repo it destroys history for nothing.

> Deploying is `/release` — the owner's word "release", which includes this push.
