#!/usr/bin/env python3
# template-managed: core/.claude/hooks/guard-git.py — edit in _Claude-Template, not here
"""PreToolUse(Bash|PowerShell) guard on everything that leaves this machine or cannot be undone.

Always, in every profile:
  1) dangerous git is refused — force-push (any spelling), --no-verify, --no-gpg-sign,
     reset --hard <remote>, clean -f, discarding the whole working tree;
  2) the author is the human — a commit, tag, PR or issue text may not carry Co-Authored-By or
     mention the assistant (`.claude/project.json` → attribution);
  3) a push needs the owner's word and a green gate: the consent part of the marker is written only
     by consent.py from the owner's own message ("push" / "release" / "/approve"), the gate part
     by `scripts/approve.py` — bound to the HEAD of the repo the push really goes to, after every
     `cd` and `-C` (an unknowable target is refused);
  4) pushing a release tag needs the release marker, i.e. the owner's word "release".

In a workspace (`workspace.repos` at the root) consent and consumption are per repo, and the tag
pattern is the target repo's own.

Team profile (`git.protected_branches` non-empty) adds:
  5) `gh pr merge` / `gh pr ready` are the owner's — refused outright;
  6) closing an issue by hand needs the approval;
  7) a shell write into a repo parked on a protected branch is the same edit guard-branch refuses.

Commits stay free: they are local savepoints. The approval gates the push, not the commit.

WHAT THIS IS AND ISN'T. It stops the command an agent reaches for on autopilot. It cannot stop a
deliberate evasion — `python -c "subprocess.run(['git','push','-f'])"` has nothing in its text to
match. The rules live in the docs; this is the tripwire. A passing command is not a permission.

Wired to BOTH shell tools: a guard on Bash alone is walked past by picking PowerShell.
Deny = JSON + exit 2, allow = exit 0. Stdlib only.
"""
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib  # noqa: E402

# Paths and the harness's own variable names contain "claude" and are machinery, not attribution:
# `git add CLAUDE.md && git commit` and `$CLAUDE_PROJECT_DIR` must not block a commit.
PATHISH = re.compile(r"\S*[/\\]\S*|\bCLAUDE\.md\b|\.claude\b", re.I)
ENVISH = re.compile(r"\bCLAUDE_[A-Z0-9_]+\b")
HEREDOC = re.compile(r"""<<-?\s*['"]?(\w+)['"]?[^\n]*\n(.*?)\n\s*\1\b""", re.S)
MSG_FLAGS = {"-m", "--message", "-b", "--body", "-t", "--title"}
FILE_FLAGS = {"-F", "--file", "--body-file"}


def option_tokens(rest):
    """The flags of a subcommand — skipping the values of -m/-F/-C/... so a message is never a flag."""
    out, skip = [], False
    for a in rest:
        if skip:
            skip = False
            continue
        if a == "--":
            break
        if a in ("-m", "-F", "-C", "-c", "--message", "--file", "-t", "--template"):
            skip = True
            continue
        if a.startswith("-"):
            out.append(a)
    return out


def dangerous(cmd):
    for _seg, (sub, rest, opts) in _lib.git_calls(cmd):
        flags = option_tokens(rest)
        low = [a.lower() for a in flags]
        cfg_opts = [v.lower().replace(" ", "").partition("=") for v in opts.get("-c", [])]
        # Checked across all of `rest`, not only flags: a value the skipper thought it saw must not hide it.
        raw = [a.lower() for a in rest]
        if "--no-verify" in raw:
            return "--no-verify"
        # `-n` is --no-verify for these; for push it is --dry-run, which is harmless.
        if sub in ("commit", "merge", "revert", "cherry-pick") and any(re.match(r"^-[a-zA-Z]*n[a-zA-Z]*$", a) for a in flags):
            return "-n (= --no-verify)"
        if any(k.startswith("alias.") for k, _eq, _v in cfg_opts):
            return "an inline git alias (-c alias.* / --config-env alias.*) — it can rename push"
        # The guard reads aliases before the command runs, so one written in the same call is invisible.
        if sub == "config" and any(a.lower().startswith("alias.") for a in rest):
            return "writing a git alias — it can rename push; the owner adds aliases by hand"
        # include.* / includeIf.* pull in another config file — aliases and all.
        if any(k.startswith(("include.", "includeif.")) for k, _eq, _v in cfg_opts) or (
                sub == "config" and any(a.lower().startswith(("include.", "includeif.")) for a in rest)):
            return "including another git config (include.* / includeIf.*) — it can bring aliases in"
        if "--no-gpg-sign" in raw or any(k == "core.hookspath" or (k == "commit.gpgsign" and _lib.git_bool(v) is not True)
                                         for k, _eq, v in cfg_opts):
            return "skipping hooks or signing (--no-gpg-sign / -c core.hooksPath / -c commit.gpgsign=false)"
        if sub == "push":
            for a in rest:
                if a.startswith("--force") or re.match(r"^-[a-zA-Z]*f[a-zA-Z]*$", a):
                    return "force-push"
                if a.startswith("+") and len(a) > 1:
                    return "force-push (+refspec)"
                if a in ("--mirror", "--delete", "-d", "--prune") or (a.startswith(":") and len(a) > 1):
                    return f"destructive push ({a}: deletes remote refs)"
        if sub == "reset" and "--hard" in low:
            refs = [a for a in rest if not a.startswith("-")]
            if any("/" in r or r == "origin" or "@{" in r or r.upper() == "FETCH_HEAD" for r in refs):
                return "reset --hard <remote>"
        if sub == "clean" and any(a == "--force" or re.match(r"^-[a-zA-Z]*f", a) for a in rest):
            return "git clean -f (deletes untracked files)"
        if sub in ("checkout", "restore") and "--staged" not in low:
            paths = rest[rest.index("--") + 1:] if "--" in rest else [a for a in rest if not a.startswith("-")]
            if any(p in (".", "*", ":/") for p in paths):
                return f"git {sub} of the whole tree (discards every uncommitted change)"
    return None


def message_texts(seg, cwd):
    """Every piece of text this segment would write into history or onto GitHub."""
    toks = [_lib.unquote(t) for t in _lib.TOKEN.findall(seg)]
    texts = []
    for i, t in enumerate(toks):
        flag, _, inline = t.partition("=")
        if flag in MSG_FLAGS or re.match(r"^-[a-z]*m$", t):
            val = inline if inline else (toks[i + 1] if i + 1 < len(toks) else "")
            texts.append(val)
        elif flag in FILE_FLAGS:
            path = inline if inline else (toks[i + 1] if i + 1 < len(toks) else "")
            if path and path != "-":
                try:
                    with open(os.path.join(cwd, path), encoding="utf-8", errors="replace") as f:
                        texts.append(f.read())
                except OSError:
                    pass
    return texts


def writes_text(seg):
    gc = _lib.git_call(seg)
    if gc and gc[0] in ("commit", "tag", "notes"):
        return True
    return bool(re.match(r"^\s*(?:\S*[/\\])?gh(?:\.exe)?\s+(?:pr|issue|release)\s+(?:create|edit|comment)\b", seg))


def attribution_hit(cmd, cwd, cfg):
    if not cfg["attribution"]["forbid"]:
        return False
    words = [r"co-authored-by", r"generated with", "\U0001F916", r"\bclaude\b", r"\banthropic\b"]
    words += [rf"\b{re.escape(w)}\b" for w in cfg["attribution"]["extra_words"]]
    pat = re.compile("|".join(words), re.I)
    heredocs = [m.group(2) for m in HEREDOC.finditer(cmd)]
    for seg in _lib.segments(cmd):
        if not writes_text(seg):
            continue
        for text in message_texts(seg, cwd) + heredocs:
            if pat.search(ENVISH.sub(" ", PATHISH.sub(" ", text))):
                return True
    return False


def pushes(cmd, cwd):
    """[(dir_or_None, pushes_a_tag, args)] for every `git push` — dir after every `cd` and `-C`."""
    out = []
    for _seg, (sub, rest, opts), where in _lib.git_calls_at(cmd, cwd):
        sub, rest = expand(sub, rest, where)
        if sub != "push":
            continue
        # A wildcard refspec (`refs/*:refs/*`) can carry tags too, so it counts as a release push.
        tag = any(a in ("--tags", "--follow-tags") or "refs/tags/" in a or "*" in a for a in rest) or any(
            k.strip().lower() == "push.followtags" and _lib.git_bool(v) is not False
            for k, _eq, v in (o.partition("=") for o in opts.get("-c", [])))
        out.append((where, tag, rest))
    return out


# git never lets an alias shadow a built-in, so these need no alias lookup.
BUILTINS = {"push", "status", "log", "diff", "show", "add", "commit", "switch", "checkout", "branch", "fetch",
            "pull", "stash", "rev-parse", "restore", "reset", "merge", "rebase", "tag", "config", "remote",
            "init", "clone", "describe", "rev-list", "ls-files", "blame", "grep", "mv", "rm", "cherry-pick",
            "revert", "worktree", "submodule", "apply", "am", "bisect", "clean", "gc", "help", "version",
            "notes", "shortlog", "show-ref", "for-each-ref", "cat-file", "ls-remote", "archive", "reflog",
            "format-patch", "range-diff", "check-ignore", "count-objects", "fsck", "prune", "lfs", "var"}
UNKNOWN, SHELL = "?alias", "!alias"


def expand(sub, rest, where, depth=0):
    """(subcommand, args) after resolving a configured alias, in the repo the call runs in.

    An alias is checked as what it expands to — `fp = push --force` is a force-push. A shell alias
    (`!…`) is SHELL: what it runs cannot be read. A non-built-in in a directory that cannot be known
    is UNKNOWN: it may be an alias there."""
    if not sub or sub in BUILTINS:
        return sub, rest
    if where is None:
        return UNKNOWN, rest
    try:
        r = subprocess.run(["git", "-C", _lib.repo_root(where) or where, "config", "--get", f"alias.{sub}"],
                           capture_output=True, text=True, timeout=8)
    except Exception:
        return UNKNOWN, rest
    if r.returncode == 1 and not r.stdout.strip():
        return sub, rest  # exit 1 = no such key: not an alias
    if r.returncode != 0:
        return UNKNOWN, rest  # the lookup itself failed: cannot say it is harmless
    value = r.stdout.strip()
    if value.lstrip().startswith("!"):
        return SHELL, rest
    toks = [_lib.unquote(t) for t in _lib.TOKEN.findall(value)]
    # An expansion that opens with an option (`-c x=y push`) hides its subcommand: refuse, not guess.
    if not toks or depth >= 3 or toks[0].startswith("-"):
        return UNKNOWN, rest
    return expand(toks[0], toks[1:] + list(rest), where, depth + 1)


def aliases(cmd, cwd):
    """A refusal reason for an alias that hides what it does, else None."""
    # A nested shell or an encoded payload can hold several commands inside one outer segment.
    several = len(_lib.segments(cmd)) > 1 or any(
        _lib.NESTED.match(s) or _lib.ENCODED.match(s) for s in _lib.segments(cmd))
    for _seg, (sub, rest, _opts), where in _lib.git_calls_at(cmd, cwd):
        if several and sub and sub not in BUILTINS:
            # Another part of the same call may rewrite config (a redirect into .git/config, a script)
            # before this one runs — the alias read now would not be the one executed.
            return f"`git {sub}` (not a built-in) shares a call with other commands — run it on its own"
        new_sub, new_rest = expand(sub, rest, where)
        if new_sub == UNKNOWN:
            return (f"`git {sub}` may be an alias, and the directory it runs in cannot be known — "
                    "use `git -C <literal path>`")
        if new_sub == SHELL:
            return f"`git {sub}` is a shell alias — what it runs cannot be checked; run the command itself"
        if new_sub != sub:
            reason = dangerous(" ".join(["git", new_sub, *(f'"{a}"' if " " in a else a for a in new_rest)]))
            if reason:
                return f"`git {sub}` expands to: {reason}"
    return None


# A search that only prints: it may name an approval marker without writing one.
SEARCH = re.compile(r"^\s*(?:git\s+grep|grep|egrep|fgrep|rg|findstr|Select-String|sls)\s", re.I)
# What makes a "search" run something: a substitution (in double quotes too), git grep's pager, rg's
# preprocessor.
RUNS = re.compile(r"\$\(|`|[<>]\(|\s-[a-zA-Z]*O|--op[\w-]*|--pre(?:-glob)?\b")  # git takes `--op` for the pager


# What may read a search's output: none of these writes a file or runs anything (`sort -o`, `uniq in out`
# and `tee` do, so they are not here).
FILTER = re.compile(r"^\s*(?:head|tail|wc|cut)(?:\s|$)", re.I)


def plain_search(cmd):
    """A search, piped into filters at most: nothing in it runs a command or writes a file."""
    segs = [s for s in _lib.segments(cmd) if s.strip()]
    return bool(segs) and bool(SEARCH.match(segs[0])) and all(
        (SEARCH.match(s) or FILTER.match(s)) and not RUNS.search(s)
        and not RUNS.search(re.sub(r"[\"'\\]", "", s))  # `"-Otouch"` is still -O
        and ">" not in re.sub(r"'[^']*'", "", s)
        for s in segs)


def tag_pattern(cfg):
    try:
        return re.compile(str(cfg["git"]["release_tag_pattern"]))
    except re.error:
        return re.compile(_lib.DEFAULTS["git"]["release_tag_pattern"])


REFUSED = {
    "absent": "the owner has not said it",
    "no-consent": "the owner has not said it (or it was more than approval.consent_minutes ago)",
    "not-consented": "the owner's word named other repos, not this one",
    "used": "this repo was already pushed on this approval — a new gate + approve.py reopens it",
    "ungated": "no green gate since the owner's word — run /gate, then `python scripts/approve.py`",
    "expired": "the gate evidence lapsed — run /gate again, then `python scripts/approve.py`",
    "stale": "a commit was made after approving — run /gate again, then `python scripts/approve.py`",
}


def main():
    data = _lib.read_event()
    cmd = _lib.command_of(data)
    if not cmd:
        return 0
    root = _lib.project_root()
    cwd = data.get("cwd") or root
    cfg = _lib.load_config(root)
    team = bool(cfg["git"]["protected_branches"])

    reason = dangerous(cmd) or aliases(cmd, cwd)
    if reason:
        _lib.deny(f"Dangerous git blocked ({reason}). If it is truly needed, the owner types it by hand.", cmd)

    # The marker is evidence that a gate ran; only scripts/approve.py writes it. A shell write would
    # be a forgery (the Edit/Write tools are denied in settings.json).
    # Matched on the raw text, quotes and escapes removed: any command that names a marker, except the
    # one script that mints it and a plain search (grep / git grep / rg, no redirect) — those write nothing.
    if ".approve-" in re.sub(r"[\"'`\\]", "", cmd) and not re.match(
            r"^\s*(?:python3?|py)(?:\.exe)?\s+(?:\S*[/\\])?scripts[/\\](?:approve|release)\.py(?:\s+[\w-]+)*\s*$",
            cmd) and not plain_search(cmd):
        _lib.deny("Approval markers are written only by `scripts/approve.py`, through /push or the owner's "
                  "/approve — never by hand.", cmd)

    if attribution_hit(cmd, cwd, cfg):
        _lib.deny("The text of a commit, tag, PR or issue must not carry Co-Authored-By or mention the "
                  "assistant or its vendor — the author is the human. Commit format: one line, "
                  "`type(scope): summary`.", cmd)

    planned = []
    for where, tag_flag, rest in pushes(cmd, cwd):
        if where is None:
            _lib.deny("Cannot tell which repo this push goes to (`cd $X`, `cd -`, `-C $X`). Run it as "
                      "`git -C <literal path> push …` so the approval can be checked against that repo.", cmd)
        target = _lib.repo_root(where) or root
        tcfg = _lib.config_for(root, target)
        # push.followTags set in the repo's own config sends tags with a plain push.
        follow = _lib.git_out(target, "config", "--type=bool", "--get", "push.followTags") == "true"
        # The repo's own pattern adds to the root's; it can never make a v-tag an ordinary push.
        patterns = {tag_pattern(tcfg), tag_pattern(cfg)}
        is_release = tag_flag or follow or any(p.search(a.split(":")[-1]) for p in patterns
                                               for a in rest if not a.startswith("-"))
        action = "release" if is_release else "push"
        state = _lib.check_approval(root, action, cfg, target)
        if state != "fresh":
            name = _lib.repo_key(root, target)
            if is_release:
                _lib.deny(f"Pushing a release tag deploys ({name}). It goes only through /release, on the "
                          f"owner's word \"release\": {REFUSED.get(state, state)}.", cmd)
            how = "/approve (the owner runs it)" if team else "the owner's word \"push\" (or \"release\")"
            _lib.deny(f"git push ({name}) leaves this machine. It needs {how} and a green gate: "
                      f"{REFUSED.get(state, state)}. Only the owner can give the word — ask, do not work "
                      f"around it.", cmd)
        planned.append((action, target))

    if team:
        tc = cfg["team"]
        if tc["forbid_merge"] and (_lib.gh_verb(cmd, "pr", "merge") or re.search(
                r"\bgh\s+api\b[^|&;\n]*(?:pulls/\d+/merge|mergePullRequest)", cmd)):
            _lib.deny("Merging is the owner's step (/merge-task). A raw merge skips every check it makes.", cmd)
        if tc["forbid_ready"] and (_lib.gh_verb(cmd, "pr", "ready") or "markPullRequestReadyForReview" in cmd):
            _lib.deny("Taking a PR out of draft is the owner's step — leave it a draft and say so.", cmd)
        if tc["issue_close_needs_approval"] and _lib.gh_verb(cmd, "issue", "close"):
            if _lib.check_approval(root, "push", cfg) != "fresh":
                _lib.deny("Closing an issue by hand needs the owner's /approve — normally a merged PR "
                          "closes it via `Closes #n`.", cmd)
        for target in shell_write_targets(cmd):
            path = target if os.path.isabs(target) else os.path.join(cwd, target)
            hit = _lib.protected_branch_for(path, cfg)
            if hit:
                _lib.deny(f"Writing to '{target}' is blocked: its repo ({hit[0]}) is on '{hit[1]}'. Switch "
                          f"to a task branch first — the same rule guard-branch applies to Edit/Write.", cmd)

    # Consume only once nothing in the command was refused.
    for action, target in planned:
        _lib.consume_approval(root, action, cfg, target)
    return 0


# --- shell writes (team) --------------------------------------------------------------------------

INPLACE = re.compile(r"(?:^|\s)(?:sed\s[^|&;\n]*?-\w*i\w*|tee|Set-Content|Add-Content|Out-File)\b(?P<rest>[^|&;\n]*)")
SED_EXPR = re.compile(r"^[a-z]\W.*\W$", re.I)


def redirect_targets(cmd):
    """Targets of `>` / `>>` outside quotes. `$VAR` targets are skipped: their value is unknowable here
    and guessing in the blocking direction is the worse failure."""
    targets, quote, i = [], None, 0
    while i < len(cmd):
        ch = cmd[i]
        if quote:
            quote = None if ch == quote else quote
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            i += 1
            continue
        if ch == ">":
            i += 1
            if i < len(cmd) and cmd[i] == ">":
                i += 1
            while i < len(cmd) and cmd[i] in " \t":
                i += 1
            start = i
            while i < len(cmd) and cmd[i] not in " \t|&;<>\n":
                i += 1
            tok = cmd[start:i].strip("\"'")
            if tok and tok not in ("&1", "&2") and "$" not in tok and "`" not in tok and tok != "/dev/null":
                targets.append(tok)
            continue
        i += 1
    return targets


def shell_write_targets(cmd):
    targets = redirect_targets(cmd)
    for seg in _lib.segments(cmd):
        for m in INPLACE.finditer(_lib.blank_quotes(seg)):
            targets += [t for t in m.group("rest").split() if not t.startswith("-") and not SED_EXPR.match(t)
                        and t != '""']
        toks = [_lib.unquote(t) for t in _lib.TOKEN.findall(seg)]
        operands = [t for t in toks[1:] if not t.startswith("-")]
        name = os.path.basename(toks[0]).lower() if toks else ""
        if name in ("cp", "mv", "copy", "move", "copy-item", "move-item") and operands:
            targets.append(operands[-1])                      # the destination
        elif name in ("rm", "del", "remove-item", "ri", "perl", "truncate") and operands:
            targets += [t for t in operands if not SED_EXPR.match(t)]
    for _seg, (sub, rest, opts) in _lib.git_calls(cmd):
        if sub in ("checkout", "restore") and "--" in rest:
            base = (opts.get("-C") or [""])[-1]
            targets += [os.path.join(base, p) if base else p for p in rest[rest.index("--") + 1:]]
    return targets



if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:  # a crashed guard must refuse, not wave the command through
        _lib.deny(f"guard-git crashed ({type(e).__name__}) — refusing. Fix the config or the guard; "
                  "the owner can run the command by hand.")
