#!/usr/bin/env python3
# template-managed: core/.claude/hooks/_lib.py — edit in _Claude-Template, not here
"""Shared machinery for every guard: the project config, the shell parser, approvals, deny.

Every hook in `.claude/hooks/` is the same file in every project. What differs between projects
lives in `.claude/project.json`, and this module is the only place that reads it. That is the whole
point: a fix to a guard is made once, in the template, and copied over unchanged — instead of being
re-applied by hand to seven diverged copies.

Stdlib only. Nothing here may raise into a hook: a crashing guard is a guard that guards nothing.
"""
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# <root>/.claude/hooks/_lib.py -> <root>. Derived from this file, never from the shell's cwd: the
# Bash tool's cwd persists between calls, so a stray earlier `cd sub` would move every lookup.
ROOT = os.path.dirname(os.path.dirname(HERE))

DEFAULTS = {
    "template": {"version": "0.0.0", "profile": "solo", "addons": [], "overrides": []},
    "project": {"name": "", "owner_language": "Russian", "ui_language": None},
    "git": {
        "main_branch": "main",
        # Non-empty turns on the team rules: no edits (tool or shell) on these branches.
        "protected_branches": [],
        "release_tag_pattern": r"^v\d+\.\d+\.\d+",
    },
    "approval": {
        # How long the owner's word ("push", "release") stays good: the gate and the release prep
        # run after it.
        "consent_minutes": 30,
        # How long a green gate's evidence stays good.
        "ttl_minutes": 15,
        # solo: one approval = one push. team: one approval covers every repo of a feature.
        "consume": True,
        # The marker records HEAD; a commit made after approving makes it stale.
        "bind_head": True,
    },
    "attribution": {"forbid": True, "extra_words": []},
    "secrets": {"extra_path_patterns": []},
    # notify.py: a toast while the owner is at the PC, the bot (NOTIFY_API_TOKEN) when away for
    # away_after seconds; `telegram` is the direct Bot API, for machines without the bot.
    "notify": {"windows": True, "bot": True, "away_after": 300, "telegram": False, "telegram_delete_after": 15},
    "team": {"forbid_merge": True, "forbid_ready": True, "issue_close_needs_approval": True},
    # Where the version lives. One version for the product → `VERSION`. A part released on its own
    # (a workspace repo with its own tags) keeps it in its manifest: `pyproject.toml` | `package.json`.
    "release": {"version_file": "VERSION"},
}


def _merge(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


MAX_MINUTES = 60  # an approval window the config may shorten, never stretch past this


def _clamped(cfg):
    # A section of the wrong type (`"approval": "x"`) would crash a guard, and a crashed hook lets the
    # command through. Every section is the default's shape, or the default.
    for section, default in DEFAULTS.items():
        if not isinstance(cfg.get(section), dict):
            cfg[section] = dict(default)
            continue
        for key, value in default.items():
            if type(cfg[section].get(key)) is not type(value) and not (
                    isinstance(value, (int, float)) and isinstance(cfg[section].get(key), (int, float))
                    and not isinstance(cfg[section].get(key), bool)) and value is not None:
                cfg[section][key] = value
    for key in ("ttl_minutes", "consent_minutes"):
        try:
            cfg["approval"][key] = max(0.0, min(float(cfg["approval"][key]), MAX_MINUTES))
        except (TypeError, ValueError):
            cfg["approval"][key] = DEFAULTS["approval"][key]
    return cfg


def load_config(root=None):
    """project.json merged over DEFAULTS. A missing or broken file means defaults (solo)."""
    return _clamped(_merge(DEFAULTS, _read_json(os.path.join(root or project_root(), ".claude", "project.json"))))


def project_root():
    return os.environ.get("CLAUDE_PROJECT_DIR") or ROOT


# --- workspace ------------------------------------------------------------------------------------
# A workspace root holds the harness for several repos (`workspace.repos` in its project.json). Policy
# is the owner's and comes from the root; facts (main branch, tag pattern, gate) are each repo's own.
POLICY_KEYS = ("approval", "attribution", "notify", "team")


def workspace_repos(root=None):
    """{key: absolute dir} from workspace.repos; {} in the single layout."""
    root = root or project_root()
    repos = (_read_json(os.path.join(root, ".claude", "project.json")).get("workspace") or {}).get("repos")
    out = {}
    for key, spec in (repos or {}).items() if isinstance(repos, dict) else ():
        d = spec.get("dir") if isinstance(spec, dict) else None
        if isinstance(d, str) and d:
            out[str(key)] = os.path.normpath(os.path.join(root, d))
    return out


def same_path(a, b):
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def config_for(root, repo=None):
    """The config a command on `repo` runs under. Single layout or the root itself: the root's config."""
    base = load_config(root)
    if not repo or same_path(repo, root) or not workspace_repos(root):
        return base
    own = _merge(DEFAULTS, _read_json(os.path.join(repo, ".claude", "project.json")))
    for key in POLICY_KEYS:
        own[key] = base[key]
    own["secrets"] = {"extra_path_patterns": list(base["secrets"]["extra_path_patterns"])
                      + list(own["secrets"]["extra_path_patterns"])}
    return own


def read_event():
    """The hook payload as a dict, or None for anything malformed (the caller then allows)."""
    try:
        raw = "" if sys.stdin.isatty() else sys.stdin.buffer.read().decode("utf-8", "replace")
        data = json.loads(raw) if raw.strip() else None
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def tool_input(data):
    ti = (data or {}).get("tool_input")
    return ti if isinstance(ti, dict) else {}


def command_of(data):
    cmd = tool_input(data).get("command")
    return cmd if isinstance(cmd, str) else ""


# --- deny -----------------------------------------------------------------------------------------

CHAINED = re.compile(r"&&|\|\||;")
# A deny kills the WHOLE tool call before execution, but the reason names only the offending part —
# so a denied push at the end of `git commit … && git push` reads as "the commit went through". It did
# not, and an `--amend` afterwards rewrites an older commit. Learned the hard way in Director-Mode-AI.
CHAIN_NOTE = ("\nNOTHING in this command ran: a refusal cancels the whole call, including every part "
              "chained with && / || / ;. A `git commit` in front of a blocked push was NOT created — do "
              "not `--amend` afterwards. Re-run the parts you still need as separate calls.")


def deny(reason, cmd=""):
    if cmd and CHAINED.search(cmd):
        reason += CHAIN_NOTE
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}))
    sys.exit(2)


# --- shell parsing --------------------------------------------------------------------------------

TOKEN = re.compile(r'''"(?:[^"\\]|\\.)*"|'[^']*'|\S+''')


def unquote(tok):
    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "\"'":
        return tok[1:-1]
    return tok


def segments(cmd):
    """Split a command line into simple commands at && || ; | & and newlines — outside quotes.

    Quote-aware on purpose: `git commit -m "a; b"` is one segment, and a split inside the quotes
    used to turn the second half of a message into a "command".
    """
    out, buf, quote, i = [], [], None, 0
    while i < len(cmd):
        ch = cmd[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < len(cmd) and cmd[i + 1] in "\"'":
            # `\"` does not open a quote in bash. A backslash before a separator is NOT honoured:
            # PowerShell treats `\` as a literal, so splitting there anyway errs toward checking more.
            buf.append(cmd[i:i + 2])
            i += 2
            continue
        if ch in "\"'":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in ";|&\n":
            out.append("".join(buf))
            buf = []
            while i + 1 < len(cmd) and cmd[i + 1] in "|&":
                i += 1
            i += 1
            continue
        buf.append(ch)
        i += 1
    out.append("".join(buf))
    return [s.strip() for s in out if s.strip()]


def git_call(seg):
    """For a `git ...` segment: (subcommand, args_after_it, global_opts dict); else None.

    Walks past global options (`-C dir`, `-c k=v`, `--no-pager`, ...) so `git -C sub -c x=y push`
    is still a push — a regex expecting `git\\s+push` let exactly that through.
    """
    # Grouping and substitution openers are not the command: `(git push)`, `{ git push; }`, `$(git push)`.
    seg = re.sub(r"^[\s({`$]+", "", seg)
    toks = [unquote(t) for t in TOKEN.findall(seg)]
    # Leading env assignments and wrappers: `GIT_X=1 git push`, `sudo git push`, `& git push`.
    # A wrapper's own flags and numbers go too: `timeout 30 git push`, `nice -n 5 git push`.
    after_wrapper, env = False, []
    while toks and (re.match(r"^\w+=", toks[0]) or toks[0] in WRAPPERS
                    or after_wrapper and re.match(r"^(-\S*|\d+[smhd]?)$", toks[0])):
        after_wrapper = after_wrapper or toks[0] in WRAPPERS
        if re.match(r"^\w+=", toks[0]):
            env.append(toks[0])
        toks = toks[1:]
    if not toks:
        return None
    name = os.path.basename(toks[0].replace("\\", "/").strip("\"'")).lower()
    if name not in ("git", "git.exe"):
        return None
    # `GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=x git commit` is `-c core.hooksPath=x`.
    keys = {m.group(1): v for e in env for m in [re.match(r"^GIT_CONFIG_KEY_(\d+)=(.*)$", e)] if m for v in [m.group(2)]}
    vals = {m.group(1): m.group(2) for e in env for m in [re.match(r"^GIT_CONFIG_VALUE_(\d+)=(.*)$", e)] if m}
    opts, i = {"-c": [f"{k}={vals.get(n, '')}" for n, k in keys.items()]} if keys else {}, 1
    while i < len(toks):
        t = toks[i]
        if t in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env") and i + 1 < len(toks):
            opts.setdefault("-c" if t == "--config-env" else t, []).append(toks[i + 1])
            i += 2
            continue
        if t.startswith("--config-env="):
            opts.setdefault("-c", []).append(t.split("=", 1)[1])
            i += 1
            continue
        if t.startswith("-"):
            i += 1
            continue
        return t, toks[i + 1:], opts
    return None, [], opts


WRAPPERS = {"sudo", "&", "command", "env", "exec", "nohup", "nice", "time", "timeout", "stdbuf", "xargs", "ionice"}
# `bash -c "git push"`, `pwsh -Command "git push"`: the payload is a command line of its own.
NESTED = re.compile(r"^\s*(?:\S*[/\\])?(?:bash|sh|zsh|dash|pwsh|powershell)(?:\.exe)?\b.*?\s-(?:[a-z]*c|Command)\s+(.+)$",
                    re.I | re.S)
ENCODED = re.compile(r"^\s*(?:\S*[/\\])?(?:pwsh|powershell)(?:\.exe)?\b.*?\s-(?:e|ec|enc|encodedcommand)\s+(\S+)", re.I)


def decode_ps(b64):
    """`powershell -EncodedCommand` takes base64 of UTF-16LE."""
    import base64
    try:
        return base64.b64decode(b64 + "=" * (-len(b64) % 4)).decode("utf-16-le", "replace")
    except Exception:
        return ""


def git_calls(cmd, _depth=0):
    for seg in segments(cmd):
        enc = ENCODED.match(seg) if _depth < 3 else None
        if enc:
            yield from git_calls(decode_ps(unquote(enc.group(1))), _depth + 1)
            continue
        m = NESTED.match(seg) if _depth < 3 else None
        if m:
            yield from git_calls(unquote(m.group(1).strip()), _depth + 1)
            continue
        gc = git_call(seg)
        if gc is not None:
            yield seg, gc


CD_NAMES = {"cd", "chdir", "pushd", "sl", "set-location", "push-location"}
UNKNOWABLE = re.compile(r"[$`%*?]")


def native_path(p):
    """Git Bash spells `D:\\x` as `/d/x`; on Windows that must become `D:/x` before joining."""
    m = re.match(r"^/([a-zA-Z])(/.*)?$", p) if os.name == "nt" else None
    return f"{m.group(1).upper()}:{m.group(2) or '/'}" if m else p


def moved_dir(seg, cur):
    """Where a `cd`-like segment leaves the shell: a path, None (cannot be known), or False (not a cd)."""
    toks = [unquote(t) for t in TOKEN.findall(re.sub(r"^[\s({]+", "", seg))]
    if not toks:
        return False
    name = toks[0].lower()
    if name in ("popd", "pop-location"):
        return None
    if name not in CD_NAMES:
        return False
    args = [t for t in toks[1:] if not t.startswith("-") or t == "-"]
    args = [t for t in args if t.lower() not in ("/d",)]
    if not args:
        return os.path.expanduser("~")
    arg = args[0]
    if arg == "-" or UNKNOWABLE.search(arg):
        return None
    arg = os.path.expanduser(native_path(arg))
    if os.path.isabs(arg):
        return os.path.normpath(arg)
    return os.path.normpath(os.path.join(cur, arg)) if cur else None


def git_calls_at(cmd, cwd, _depth=0):
    """Like git_calls, plus the directory each git call acts on — the payload cwd moved by every
    `cd` / `Set-Location` / `pushd` before it, then by `git -C`. None = cannot be known from the text
    (`cd $X`, `cd -`): the caller must refuse rather than guess.

    segments() drops the separators, so it cannot tell `(cd x); git push` (the cd dies with the
    subshell) from `cd x; git push`. Any grouping or background `&` in a command that changes
    directory therefore makes the directory unknowable — a pipe too (every stage is a subshell). So
    does naming the repo past `-C`: `--git-dir`, `--work-tree`, `-c core.worktree`, GIT_DIR /
    GIT_WORK_TREE / GIT_COMMON_DIR (any case: Windows environment names are case-insensitive)."""
    plain = blank_quotes(cmd)
    grouped = bool(re.search(r"[(){}]|(?<![&>|])[&|](?![&>|])", plain))
    # Any variable that can move the repo, its index, its objects or its config (core.worktree) out of
    # what the text shows — the config ones too, since they can carry core.worktree.
    elsewhere = bool(re.search(r"\bGIT_(?:DIR|WORK_TREE|COMMON_DIR|INDEX_FILE|OBJECT_DIRECTORY|NAMESPACE|"
                               r"CEILING_DIRECTORIES|CONFIG(?:_PARAMETERS|_COUNT|_KEY_\d+|_VALUE_\d+|_GLOBAL|_SYSTEM)?)\b"
                               r"|\b(?:HOME|USERPROFILE|XDG_CONFIG_HOME)\s*=", cmd, re.I))
    cur = cwd
    for seg in segments(cmd):
        enc = ENCODED.match(seg) if _depth < 3 else None
        if enc:
            yield from git_calls_at(decode_ps(unquote(enc.group(1))), cur, _depth + 1)
            continue
        m = NESTED.match(seg) if _depth < 3 else None
        if m:
            yield from git_calls_at(unquote(m.group(1).strip()), cur, _depth + 1)
            continue
        moved = moved_dir(seg, cur)
        if moved is not False:
            cur = None if grouped else moved
            continue
        gc = git_call(seg)
        if gc is None:
            continue
        where = cur
        toks = [unquote(t).lower() for t in TOKEN.findall(seg)]
        if (elsewhere or any(t.startswith(("--git-dir", "--work-tree")) for t in toks)
                or any(c.lower().replace(" ", "").startswith("core.worktree") for c in gc[2].get("-c", []))):
            yield seg, gc, None
            continue
        for c in gc[2].get("-C", []):
            if UNKNOWABLE.search(c):
                where = None
                break
            c = os.path.expanduser(native_path(c))
            if os.path.isabs(c):
                where = os.path.normpath(c)
            elif where is not None:
                where = os.path.normpath(os.path.join(where, c))
        yield seg, gc, where


def gh_verb(cmd, noun, verb):
    """True when some segment runs `gh <noun> ... <verb>` with only flags in between.

    `gh pr --repo o/n merge 12` is a working invocation, so adjacency is not required. Only flags may
    sit between, which keeps `gh pr comment 1 --body "ready to merge"` from matching.
    """
    flags = r"(?:\s+(?:--[\w-]+(?:=\S+)?|-\w)(?:\s+[^-\s]\S*)?)*"
    pat = re.compile(rf"^\s*(?:\S*[/\\])?gh(?:\.exe)?\s+{noun}{flags}\s+{verb}\b")
    return any(pat.search(s) for s in segments(blank_quotes(cmd)))


QUOTED = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'")


def blank_quotes(cmd):
    """Quoted runs are data, not syntax — `grep "gh pr merge"` must not read as a merge."""
    return QUOTED.sub('""', cmd)


# --- git state ------------------------------------------------------------------------------------

_branch_cache = {}


def git_out(repo, *args):
    try:
        r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=8)
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        return None


def repo_root(path):
    """The git repo enclosing `path`, walking up. Works for files that do not exist yet."""
    d = os.path.abspath(path)
    if not os.path.isdir(d):
        d = os.path.dirname(d)
    while d:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent
    return None


def branch_of(repo):
    if repo not in _branch_cache:
        _branch_cache[repo] = git_out(repo, "rev-parse", "--abbrev-ref", "HEAD")
    return _branch_cache[repo]


def protected_branch_for(path, cfg):
    """(repo, branch) when `path` sits in a repo parked on a protected branch, else None."""
    protected = cfg["git"]["protected_branches"]
    if not protected:
        return None
    repo = repo_root(path)
    if not repo:
        return None
    branch = branch_of(repo)
    return (repo, branch) if branch in protected else None


def repos_under(root):
    """The root itself if it is a repo, plus every repo one level below (multi-repo workspaces)."""
    found = []
    if os.path.exists(os.path.join(root, ".git")):
        found.append(root)
    try:
        for name in sorted(os.listdir(root)):
            sub = os.path.join(root, name)
            if os.path.isdir(sub) and os.path.exists(os.path.join(sub, ".git")):
                found.append(sub)
    except OSError:
        pass
    return found


def repo_key(root, repo):
    rel = os.path.relpath(repo, root).replace("\\", "/")
    return "." if rel == "." else rel


# --- approvals ------------------------------------------------------------------------------------
# A marker is `.claude/.approve-<action>`, JSON, written in two steps by two different hands:
#
#   {"consent": {"at": <unix>, "repos": ["*"] | ["<repo key>", ...]},   <- consent.py, from the OWNER's
#                                                                         own message ("push", "release")
#    "created": <unix>, "heads": {"<repo>": "<sha>"},                    <- approve.py, after a green gate
#    "pushed": ["<repo>", ...]}                                          <- guard-git, one push per repo
#
# The model can run the gate and approve.py, but cannot write the consent: no tool and no shell
# command may touch a marker (settings.json deny + guard-git), and consent.py runs only on a prompt.
# Repo keys are paths relative to the root ("." is the root repo itself).

def marker_path(root, action):
    return os.path.join(root, ".claude", f".approve-{action}")


def read_marker(root, action):
    return _read_json(marker_path(root, action))


def write_marker(root, action, marker):
    path = marker_path(root, action)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(marker, f)


def consent_state(marker, cfg, key=None):
    """'fresh' | 'no-consent' | 'not-consented' for one repo key (None = any)."""
    consent = marker.get("consent") if isinstance(marker.get("consent"), dict) else None
    try:
        age = time.time() - float((consent or {}).get("at") or 0)
    except (TypeError, ValueError):
        age = float("inf")
    if not consent or age > float(cfg["approval"]["consent_minutes"]) * 60:
        return "no-consent"
    repos = consent.get("repos") or []
    if key is not None and "*" not in repos and key not in repos:
        return "not-consented"
    return "fresh"


def check_approval(root, action, cfg, target_repo=None):
    """'fresh' | 'absent' | 'no-consent' | 'not-consented' | 'used' | 'ungated' | 'expired' | 'stale'."""
    if not os.path.exists(marker_path(root, action)):
        return "absent"
    marker = read_marker(root, action)
    key = repo_key(root, target_repo) if target_repo else "."
    state = consent_state(marker, cfg, key)
    if state != "fresh":
        if state == "no-consent":
            _remove(marker_path(root, action))
        return state
    if key in (marker.get("pushed") or []):
        return "used"
    try:
        created = float(marker.get("created") or 0)
    except (TypeError, ValueError):
        created = 0
    if not created:
        return "ungated"
    if time.time() - created > float(cfg["approval"]["ttl_minutes"]) * 60:
        return "expired"
    if cfg["approval"]["bind_head"] and target_repo:
        expected = (marker.get("heads") or {}).get(key)
        actual = git_out(target_repo, "rev-parse", "HEAD")
        # approve.py records every repo it can see, so a marker that does not know this repo was not
        # minted for it. Only an unreadable HEAD fails open.
        if actual and (not expected or actual != expected):
            return "stale"
    return "fresh"


def git_bool(value):
    """git's own boolean spellings: true/yes/on/1 and false/no/off/0/empty."""
    v = (value or "").strip().lower()
    return True if v in ("true", "yes", "on", "1") else False if v in ("false", "no", "off", "0", "") else None


def consume_approval(root, action, cfg, target_repo=None):
    """One push per repo per approval. The owner's consent stays (it is the owner's, for its time);
    a new gate + approve.py reopens the repo — e.g. after a rejected push and a rebase."""
    if not cfg["approval"]["consume"] or not os.path.exists(marker_path(root, action)):
        return
    marker = read_marker(root, action)
    key = repo_key(root, target_repo) if target_repo else "."
    marker["pushed"] = sorted(set(marker.get("pushed") or []) | {key})
    write_marker(root, action, marker)


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


# --- the version: one file, read and bumped in place ---------------------------------------------

VERSION_FILES = ("VERSION", "pyproject.toml", "package.json")


def version_file(cfg):
    """`release.version_file`, if it is one of the plain names above; else VERSION. project.json is
    editable, so a path like `../.env` must never reach a read or a write."""
    name = (cfg.get("release") or {}).get("version_file")
    return name if name in VERSION_FILES else "VERSION"


def _version_span(name, text):
    """(start, end) of the version string inside `text`, or None."""
    if name.endswith("pyproject.toml"):
        # [project] or [tool.poetry] — never a dependency's `version = "^1.0"` in another table.
        for head in re.finditer(r"^\[(project|tool\.poetry)\]\s*$", text, re.M):
            nxt = re.compile(r"^\[", re.M).search(text, head.end())
            body_end = nxt.start() if nxt else len(text)
            m = re.compile(r'^version\s*=\s*"([^"]*)"', re.M).search(text, head.end(), body_end)
            if m:
                return m.span(1)
        return None
    if name.endswith("package.json"):
        try:
            value = json.loads(text).get("version")
        except ValueError:
            return None
        m = re.search(r'"version"\s*:\s*"' + re.escape(str(value)) + '"', text) if value else None
        return (m.end() - 1 - len(value), m.end() - 1) if m else None
    stripped = text.strip()
    return (text.index(stripped), text.index(stripped) + len(stripped)) if stripped else None


def read_version(path):
    """The version in `path` (VERSION, pyproject.toml or package.json) as a string, or None."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None
    span = _version_span(os.path.basename(path), text)
    return text[span[0]:span[1]].lstrip("v") if span else None


def write_version(path, version):
    """Replace the version in place; a missing VERSION file is created. False if there is no version to replace."""
    name = os.path.basename(path)
    try:
        with open(path, encoding="utf-8", newline="") as f:
            text = f.read()
    except OSError:
        if name != "VERSION":
            return False
        text = ""
    span = _version_span(name, text) if text else None
    if span is None:
        if name != "VERSION":
            return False
        text, span = version + "\n", (0, len(version))
    else:
        text = text[:span[0]] + version + text[span[1]:]
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    return True
