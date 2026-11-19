#!/usr/bin/env python3
# template-managed: core/.claude/hooks/notify.py — edit in _Claude-Template, not here
"""notify — tell the owner when Claude actually needs them, where they are.

Deliberately quiet. It speaks only when the owner has something to do:

  Stop                                      -> the task is finished, your turn
  PreToolUse(AskUserQuestion|ExitPlanMode)  -> Claude is blocked on a question / a plan
  Notification(permission_prompt|elicitation_dialog)  -> Claude needs attention (never a toast);
                                            idle_prompt / auth_success are not pings: idle_prompt
                                            follows every Stop a minute later and would ping twice
  UserPromptSubmit, PostToolUse(AskUserQuestion|ExitPlanMode)  -> the owner answered: that session's
                                            pings go

A notifier that fires on everything gets muted within a day, and then it is worse than none.

Where it goes — one place, never two (only Windows can tell whether the owner is there):
  input within notify.away_after seconds  and Claude's window in front  -> nothing, they see it
                                          and another window in front   -> a toast (notify.windows)
  away, or presence unknown                                             -> Telegram

Telegram, in this order:
  notify.bot       the owner's bot (Zebaro-Core-Bot: docs/contracts/notify.md): one live message per
                   project, "Project · repo — title", deleted when the owner answers in Claude, taps ✓,
                   or after 12 h. Needs NOTIFY_API_TOKEN.
  notify.telegram  straight to the Bot API with TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID — for a machine
                   without the bot, and the fallback when the bot does not answer. Deletes itself after
                   notify.telegram_delete_after seconds (0 keeps it).

Credentials: the environment, else the project's `_secrets/hooks.env`, else `~/.claude/_secrets/hooks.env`
(one file for every project); KEY=value per line. Never in settings.local.json — that file is config, it
is loaded and quotable. A variable set-but-empty in the environment means "stay silent" (self-checks).

The repo, in a workspace: the one the session touched last (an Edit/Write path, or a command naming the
repo's dir, read from the end of the transcript), as its key in workspace.repos.

The hook never waits: the toast and every network call run in detached children, because a slow hook
stalls the whole turn. Always exits 0 — a notifier must never fail a turn. Stdlib only.

Manual test:  echo '{"hook_event_name":"Stop","cwd":"."}' | python .claude/hooks/notify.py
"""
import json
import os
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib  # noqa: E402

BOT_URL = "https://bot.zebaro.dev/notify"

# Speech to the owner, so it is in the owner's language (see CLAUDE.md → language).
TEXT = {
    "done": ("готово", "Задача закончена, жду тебя."),
    "question": ("вопрос", "Нужен твой ответ."),
    "plan": ("план готов", "Нужно твоё «го»."),
    "attention": ("нужно внимание", "Claude ждёт тебя."),
}

# Built-in PowerShell AppId: always registered, so the toast always shows. A made-up one is dropped.
APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
PS_SHOW = (
    "[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]>$null;"
    "[Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom.XmlDocument,ContentType=WindowsRuntime]>$null;"
    "$x=New-Object Windows.Data.Xml.Dom.XmlDocument;$x.LoadXml($env:CT_TOAST_XML);"
    "$t=New-Object Windows.UI.Notifications.ToastNotification $x;"
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:CT_TOAST_APPID).Show($t)"
)
DETACHED = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED_PROCESS | NEW_PROCESS_GROUP | NO_WINDOW
TRANSCRIPT_TAIL = 512 * 1024  # bytes read from the end of the transcript to find the repo
PATH_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
ATTENTION = ("permission_prompt", "elicitation_dialog")  # Notification types worth a ping
SHELL_TOOLS = ("Bash", "PowerShell")


def spawn(args, env=None):
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    if os.name == "nt":
        kw["creationflags"] = DETACHED
    else:
        kw["start_new_session"] = True
    try:
        subprocess.Popen(args, env=env, **kw)  # type: ignore[arg-type]
    except Exception:
        pass


def worker(*args):
    spawn([sys.executable, os.path.abspath(__file__), *args])


# --- credentials ----------------------------------------------------------------------------------


def secret_files(root):
    return [os.path.join(root, "_secrets", "hooks.env"),
            os.path.join(os.path.expanduser("~"), ".claude", "_secrets", "hooks.env")]


def secret(name, root):
    if name in os.environ:
        return os.environ[name]
    for path in secret_files(root):
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    key, sep, value = line.strip().partition("=")
                    if sep and key.strip() == name and not key.startswith("#"):
                        return value.strip().strip("\"'")
        except OSError:
            pass
    return None


# --- presence (Windows) ---------------------------------------------------------------------------


def idle_seconds():
    """Seconds since the owner last typed or moved the mouse; None where it cannot be known."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class LastInput(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        info = LastInput()
        info.cbSize = ctypes.sizeof(info)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):  # type: ignore[attr-defined]
            return None
        now = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF  # type: ignore[attr-defined]
        return ((now - info.dwTime) & 0xFFFFFFFF) / 1000.0
    except Exception:
        return None


def _ancestors(pid):
    """This process and its parents, from a snapshot of the process table."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        return [pid]
    parent = {}
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(entry)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            parent[entry.th32ProcessID] = entry.th32ParentProcessID
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    chain = []
    while pid and pid not in chain and len(chain) < 64:
        chain.append(pid)
        pid = parent.get(pid)
    return chain


def claude_in_front():
    """Is the window in front Claude's own (its terminal, editor or app)? False when unsure."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.GetConsoleWindow.restype = wintypes.HWND
        if kernel32.GetConsoleWindow() == hwnd:
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value in _ancestors(os.getpid())
    except Exception:
        return False


def route(kind, notify, idle, in_front, remote, windows_os=None):
    """'none' | 'toast' | 'remote' — one place, never two. `idle` None = presence unknown."""
    windows_os = os.name == "nt" if windows_os is None else windows_os
    present = idle is not None and idle < float(notify["away_after"])
    toast_ok = bool(notify["windows"]) and windows_os and kind != "attention"
    if present and in_front:
        return "none"
    if present and toast_ok:
        return "toast"
    if remote:
        return "remote"
    return "toast" if toast_ok else "none"


# --- which project, which repo --------------------------------------------------------------------


def _tail_lines(path):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - TRANSCRIPT_TAIL))
            data = f.read().decode("utf-8", "replace")
    except (OSError, TypeError, ValueError):
        return []
    return data.splitlines()


def _touched(line):
    """The paths and commands of the tool calls on one transcript line, last first."""
    try:
        entry = json.loads(line)
    except ValueError:
        return []
    message = entry.get("message") if isinstance(entry, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    out = []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        ti = block.get("input") if isinstance(block.get("input"), dict) else {}
        if block.get("name") in PATH_TOOLS:
            out.append(str(ti.get("file_path") or ti.get("notebook_path") or ""))
        elif block.get("name") in SHELL_TOOLS:
            out.append(str(ti.get("command") or ""))
    return out[::-1]


def repo_in(text, repos):
    """The key of the workspace repo `text` (a path or a command) names, or None."""
    low = os.path.normcase(text.replace("/", os.sep))
    for key, d in repos.items():
        if os.path.normcase(d) in low:
            return key
    for key, d in repos.items():
        name = re.escape(os.path.basename(d))
        if re.search(r"(?<![\w.-])" + name + r"(?=[/\\\s\"']|$)", text, re.I):
            return key
    return None


def repo_of(transcript, repos, cwd=None):
    if not repos:
        return None
    for line in reversed(_tail_lines(transcript)):
        for text in _touched(line):
            key = repo_in(text, repos)
            if key:
                return key
    for key, d in repos.items():
        if cwd and _lib.same_path(cwd, d):
            return key
    return None


def classify(data):
    event = data.get("hook_event_name") or ""
    if event == "Stop":
        return "done", None
    if event == "Notification":
        kind = data.get("notification_type")
        return ("attention", data.get("message")) if kind is None or kind in ATTENTION else (None, None)
    if event == "UserPromptSubmit":
        return "answered", None
    if event == "PostToolUse" and data.get("tool_name") in ("AskUserQuestion", "ExitPlanMode"):
        return "answered", None
    if event == "PreToolUse":
        tool = data.get("tool_name") or ""
        ti = _lib.tool_input(data)
        if tool == "AskUserQuestion":
            qs = [q.get("question", "") for q in (ti.get("questions") or []) if isinstance(q, dict)]
            qs = [q for q in qs if q]
            body = (qs[0] + ("  (+%d)" % (len(qs) - 1) if len(qs) > 1 else "")) if qs else None
            return "question", body
        if tool == "ExitPlanMode":
            return "plan", None
    return None, None


def payload(kind, detail, project, repo, session):
    """The body of POST /notify, cut to the contract's limits."""
    title, body = TEXT[kind]
    return {"project": project[:80], "repo": repo[:80] if repo else None, "event": kind, "title": title,
            "text": (detail or body)[:1000], "session": (session or "unknown")[:128]}


# --- the detached children ------------------------------------------------------------------------


def toast(title, body):
    if os.name != "nt":
        return
    xml = ('<toast><visual><binding template="ToastGeneric"><text>%s</text><text>%s</text>'
           '</binding></visual><audio src="ms-winsoundevent:Notification.Default"/></toast>'
           % (escape(title), escape(body)))
    env = dict(os.environ, CT_TOAST_XML=xml, CT_TOAST_APPID=APP_ID)
    spawn(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-WindowStyle", "Hidden", "-Command", PS_SHOW], env)


def bot_call(method, url, token, body=None):
    """'ok' | 'timeout' (it may have arrived — no second channel) | 'failed'."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json",
        "User-Agent": "claude-notify/1"})  # Cloudflare turns away the default Python-urllib agent
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return "ok" if 200 <= r.status < 300 else "failed"
    except (socket.timeout, TimeoutError):
        return "timeout"
    except urllib.error.URLError as e:
        return "timeout" if isinstance(e.reason, (socket.timeout, TimeoutError)) else "failed"
    except Exception:
        return "failed"


def telegram_api(token, method, params):
    data = urllib.parse.urlencode(params).encode()
    url = "https://api.telegram.org/bot%s/%s" % (token, method)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=8) as r:
            return json.load(r)
    except Exception:
        return None


def telegram_worker(text, delete_after):
    """Send, wait, delete."""
    import time
    root = _lib.project_root()
    token, chat = secret("TELEGRAM_BOT_TOKEN", root), secret("TELEGRAM_CHAT_ID", root)
    if not (token and chat):
        return
    resp = telegram_api(token, "sendMessage", {"chat_id": chat, "text": text, "disable_web_page_preview": "true"})
    if delete_after > 0 and resp and resp.get("ok"):
        time.sleep(delete_after)
        telegram_api(token, "deleteMessage", {"chat_id": chat, "message_id": resp["result"]["message_id"]})


def remote_worker(raw):
    """The bot first; the direct Bot API when the bot is off, has no token, or does not answer."""
    job = json.loads(raw)
    token = secret("NOTIFY_API_TOKEN", _lib.project_root()) if job["bot"] else None
    if token and bot_call("POST", BOT_URL, token, job["payload"]) != "failed":
        return
    if job["telegram"]:
        telegram_worker(job["text"], int(job["delete_after"]))


def clear_worker(session):
    token = secret("NOTIFY_API_TOKEN", _lib.project_root())
    if token:
        bot_call("DELETE", BOT_URL + "?" + urllib.parse.urlencode({"session": session}), token)


def has_remote(notify, root):
    if notify["bot"] and secret("NOTIFY_API_TOKEN", root):
        return True
    return bool(notify["telegram"] and secret("TELEGRAM_BOT_TOKEN", root) and secret("TELEGRAM_CHAT_ID", root))


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--remote-worker":
        remote_worker(sys.argv[2])
        return 0
    if len(sys.argv) >= 3 and sys.argv[1] == "--clear-worker":
        clear_worker(sys.argv[2])
        return 0
    data = _lib.read_event() or {}
    kind, detail = classify(data)
    if not kind:
        return 0
    root = _lib.project_root()
    cfg = _lib.load_config()
    notify = cfg["notify"]
    session = data.get("session_id") or ""
    if kind == "answered":
        if notify["bot"] and session and secret("NOTIFY_API_TOKEN", root):
            worker("--clear-worker", session)
        return 0
    where = route(kind, notify, idle_seconds(), claude_in_front(), has_remote(notify, root))
    if where == "none":
        return 0
    project = cfg["project"]["name"] or os.path.basename((data.get("cwd") or "").rstrip("/\\")) or "Claude"
    repo = repo_of(data.get("transcript_path"), _lib.workspace_repos(root), data.get("cwd"))
    body = payload(kind, detail, project, repo, session)
    head = "%s · %s — %s" % (project, repo, body["title"]) if repo else "%s — %s" % (project, body["title"])
    if where == "toast":
        toast(head, body["text"])
    else:
        worker("--remote-worker", json.dumps({
            "bot": bool(notify["bot"]), "telegram": bool(notify["telegram"]), "payload": body,
            "text": "%s\n%s" % (head, body["text"]), "delete_after": int(notify["telegram_delete_after"])}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        sys.exit(0)
