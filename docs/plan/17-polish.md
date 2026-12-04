---
owns: Step 17 — the owner's polish round of 2026-12-04: what was asked, what is done, what waits for the owner.
not:  The behaviour itself (docs/architecture.md) · what was seen working (docs/status.md)
---

# Step 17 — polish round (2026-12-04)

The owner asked, while away: bring the project fully onto the Claude template, everything written in
English, fix "Claude updates too slowly" and "Claude pops up on the right though nobody asked", run
several reviews by part and fix what is clear. Questions were collected for the owner's return.

## Done

- **Usage refresh** (`sources/claude.py`, `app.py`): every minute while Claude Code is in use (its
  transcripts or prompt history written in the last 10 min), three minutes when idle; the source is
  polled every tick instead of every 30-second battery round; "Refresh now" really asks Claude
  (before, it waited for the three-minute interval). A 429 slows the busy pace 1 → 2 → 3 min. An
  expired token keeps the last numbers ("as of") instead of a "!".
- **No unasked pop-ups** (`sources/claude_run.py`, `app.py`): the automatic runs (expired token at
  every start, the kept 5-hour window) no longer toast; news still lands in Recent news. Only "Ask
  Claude now" toasts. Root cause, from the log: every app start ran Claude Code for the expired token
  and showed the news toast.
- **English**: every tracked file checked. Cyrillic is left only where it is the owner's: trigger
  words in `.claude/hooks/consent.py` / `scripts/check_hooks.py`, the Russian notifications to the
  owner in `.claude/hooks/notify.py`, device names in two tests (Unicode test data).
- **Review fixes** — update/settings: `--settings` skips Velopack startup (it applied a downloaded
  update and stopped the panel); startup hook failures are caught; "Restart to update" saves the
  history; Quit from the settings window works in the tray fallback; autostart honours Task
  Manager's "Disabled"; no WebView2 → a message box; a failed save says "Not saved"; Escape while
  typing no longer closes the window; moving an item keeps unplugged devices' places; the settings
  change detection no longer misses a write in the same clock tick. Panel: empty strips hidden;
  second-monitor left strip merged on a left-aligned taskbar; hover reset on detach; a card whose item
  vanished hides; submenu switches no longer come back stale; the UIA thread is DPI-aware; the panel
  thread stops on the tray fallback. Sources/core: the drain rate closes the gaps of nights off and
  sees slow cable charges; `speed()` never prints `1000K` / `10.0M`; devices sort by name; a crashing
  source keeps its own key; NVML reopens once a minute after a driver update.

## Waiting for the owner

1. **Template sync** — `tpl.py audit`: `scripts/gate.py`, `scripts/arch_lint.py` and
   `template.version` are behind (1.5.4 → 1.8.2). `sync --apply` was refused by the permission
   classifier (it rewrites the gate). Run: `! python D:/Projects/_Claude-Template/tools/tpl.py sync . --apply`,
   then `python scripts/gate.py --target hooks`. The diff is small: gate resolves the exe path
   (pnpm.cmd), arch_lint gets `exclude` and a UTF-8 console.
2. **Was "on the right" the toast?** Assumed yes (the log matches). If it was the Claude item jumping
   on the taskbar instead — say so.
3. **Busy pace** — 60 s while Claude Code works. Faster (30 s) risks 429; slower is safer.
4. **News at all on automatic runs?** Now silent into Recent news. Alternative: automatic runs ask
   only "ok" (cheaper), news only on "Ask Claude now".

## Open — not done, needs a decision or a real-PC test

- **Free space on the taskbar** (`panel/window.py` `_paint`): the right strip can cover app buttons on
  a left-aligned taskbar full of apps, and always on Windows 10. Needs the task-button edge
  (`MSTaskSwWClass`) and a rule: trim the strip, or hide the lowest-priority items.
- **Hover card cost** (`panel/card.py`): a full redraw with blur every 2 s while open, on the
  taskbar's input thread. Cache shadow + frame by size, skip unchanged refreshes.
- **`WM_DISPLAYCHANGE` / `WM_DPICHANGED`** not handled — up to 2 s in the wrong place after a monitor
  change.
- **Network speed counts VPN / WSL / VMware adapters twice** (`sources/system.py` `NetworkSpeed`): on
  the owner's PC Radmin VPN, WSL, two VMware and OpenVPN adapters. Fix: hardware interfaces only
  (`GetIfTable2`), difference per adapter. Changes what the owner sees — worth a look together.
- **Hator jumps after sleep** (`sources/hator.py`): the median filter resets when the mouse sleeps;
  the raw first reading can fake a "charged" in the card. Keep the median through sleep.
- **CPU/GPU at 100 %** prints `100%` against the `00%` slot — one-time shift of the neighbours.
  Cap at 99, or reserve `100%` (wider panel).
- **Settings window**: the question is saved only by its button (closing loses it); a failed save
  shows "Not saved" but the switch keeps the new position until reopened.
- **Flaky test fixed** in passing: `test_a_menu_click_does_not_undo_the_windows_change` (same-tick
  mtime).

**Done when** `python scripts/gate.py` is GREEN, the owner sees the usage move within a minute of a
Claude Code answer, no Claude toast appears at an app start, and the open points above are decided.
