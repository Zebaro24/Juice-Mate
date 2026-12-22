"""Where the taskbar has room: the edges of the Widgets (weather) button and of the app buttons.

Windows 11 draws its taskbar in XAML; its buttons have no windows of their own, only UI Automation
elements: the children of "TaskbarFrame" — "WidgetsButton", Start, Search and one per app (seen
2026-12-22). The notification area is not among them. Raw COM through ctypes: one call, no
dependency. The vtable slots are those of UIAutomationClient.h.

UI Automation talks to Explorer across processes and may take a moment, so this runs on its own
thread, never on the panel thread (window.py must not block).
"""

import ctypes
import logging
import sys
import threading
import winreg
from collections.abc import Callable
from ctypes import wintypes as w
from dataclasses import dataclass, replace

from juice_mate.panel import win32 as api

log = logging.getLogger(__name__)

_CLSID_CUIAUTOMATION = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
_IID_IUIAUTOMATION = "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}"
_AUTOMATION_ID_PROPERTY = 30011
_TREE_SCOPE_CHILDREN, _TREE_SCOPE_DESCENDANTS = 2, 4
_VT_BSTR = 8
_CLSCTX_INPROC_SERVER = 1
# vtable slots
_ELEMENT_FROM_HANDLE = 6  # IUIAutomation
_CREATE_TRUE_CONDITION = 21  # IUIAutomation
_CREATE_PROPERTY_CONDITION = 23  # IUIAutomation
_FIND_FIRST = 5  # IUIAutomationElement
_FIND_ALL = 6  # IUIAutomationElement
_AUTOMATION_ID = 29  # IUIAutomationElement::get_CurrentAutomationId
_ARRAY_LENGTH, _ARRAY_ELEMENT = 3, 4  # IUIAutomationElementArray
_BOUNDING_RECTANGLE = 43  # IUIAutomationElement::get_CurrentBoundingRectangle
_RELEASE = 2

REFRESH_SECONDS = 1.0  # an app opened moves the buttons: the panel must give way soon
MISSES = 3  # lookups in a row without the Widgets button before it counts as gone
_WINDOWS_11 = 22000  # the first Windows 11 build


class _Variant(ctypes.Structure):
    _fields_ = [
        ("vt", w.USHORT),
        ("r1", w.USHORT),
        ("r2", w.USHORT),
        ("r3", w.USHORT),
        ("value", ctypes.c_void_p),
        ("pad", ctypes.c_void_p),
    ]


def _guid(text: str) -> ctypes.Array[ctypes.c_byte]:
    buffer = (ctypes.c_byte * 16)()
    ctypes.oledll.ole32.CLSIDFromString(ctypes.c_wchar_p(text), buffer)
    return buffer


def _call(obj: ctypes.c_void_p, slot: int, *args: object, argtypes: tuple[object, ...] = ()) -> int:
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    prototype = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *argtypes)  # type: ignore[arg-type]
    result: int = prototype(vtable[slot])(obj, *args)
    return result


def _release(*objects: ctypes.c_void_p) -> None:
    for obj in objects:
        if obj:
            vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[_RELEASE])(obj)


def centred_taskbar() -> bool:
    """Windows 11 centres the app buttons unless TaskbarAl is 0; a left-aligned taskbar has no free left end."""
    if sys.getwindowsversion().build < _WINDOWS_11:
        return False  # Windows 10: Start sits at the left end, and TaskbarAl does not exist
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced")
        return bool(winreg.QueryValueEx(key, "TaskbarAl")[0])
    except OSError:
        return True  # the value is absent until the owner changes it; centred is the default


@dataclass(frozen=True)
class Edges:
    """Screen pixels; None: there is no such button, or this Windows does not say."""

    widgets: tuple[int, int] | None = None  # the Widgets button's left and right edge
    buttons: tuple[int, int] | None = None  # from Start to the last app button


def edges_of(children: list[tuple[str, int, int]]) -> Edges:
    """From the taskbar's children: (AutomationId, left, right). One off the screen has no width."""
    seen = [c for c in children if c[2] > c[1]]
    widgets = next(((left, right) for name, left, right in seen if name == "WidgetsButton"), None)
    buttons = [(left, right) for name, left, right in seen if name != "WidgetsButton"]
    return Edges(widgets, (min(b[0] for b in buttons), max(b[1] for b in buttons)) if buttons else None)


def look(taskbar: int) -> Edges:
    """The taskbar's edges now; empty on Windows 10. Raises OSError when the look failed."""
    held: list[ctypes.c_void_p] = []

    def out() -> ctypes.c_void_p:
        held.append(ctypes.c_void_p())
        return held[-1]

    pointer = ctypes.c_void_p
    alloc = ctypes.windll.oleaut32.SysAllocString
    alloc.restype = ctypes.c_void_p
    name = alloc(ctypes.c_wchar_p("TaskbarFrame"))
    try:
        automation, element, condition, every, frame, array = (out() for _ in range(6))
        ctypes.oledll.ole32.CoCreateInstance(
            _guid(_CLSID_CUIAUTOMATION),
            None,
            _CLSCTX_INPROC_SERVER,
            _guid(_IID_IUIAUTOMATION),
            ctypes.byref(automation),
        )
        _call(automation, _ELEMENT_FROM_HANDLE, w.HWND(taskbar), ctypes.byref(element), argtypes=(w.HWND, pointer))
        value = _Variant(vt=_VT_BSTR, value=name)
        _call(
            automation,
            _CREATE_PROPERTY_CONDITION,
            _AUTOMATION_ID_PROPERTY,
            ctypes.byref(value),  # a VARIANT larger than 8 bytes goes by reference in the x64 ABI
            ctypes.byref(condition),
            argtypes=(ctypes.c_int, pointer, pointer),
        )
        find = (ctypes.c_int, pointer, pointer)
        _call(element, _FIND_FIRST, _TREE_SCOPE_DESCENDANTS, condition, ctypes.byref(frame), argtypes=find)
        if not frame:
            if sys.getwindowsversion().build >= _WINDOWS_11:
                raise OSError("no TaskbarFrame")  # Explorer is redrawing: a failed look, not an empty taskbar
            return Edges()
        _call(automation, _CREATE_TRUE_CONDITION, ctypes.byref(every), argtypes=(pointer,))
        _call(frame, _FIND_ALL, _TREE_SCOPE_CHILDREN, every, ctypes.byref(array), argtypes=find)
        if not array:
            raise OSError("no buttons in TaskbarFrame")
        count = ctypes.c_int()
        _call(array, _ARRAY_LENGTH, ctypes.byref(count), argtypes=(pointer,))
        children = []
        for i in range(count.value):
            child = out()
            _call(array, _ARRAY_ELEMENT, i, ctypes.byref(child), argtypes=(ctypes.c_int, pointer))
            children.append(_child(child))
        return edges_of(children)
    finally:
        _release(*reversed(held))
        ctypes.windll.oleaut32.SysFreeString(ctypes.c_void_p(name))


def _child(element: ctypes.c_void_p) -> tuple[str, int, int]:
    """(AutomationId, left, right); no width when it went away in between."""
    text, rect = ctypes.c_void_p(), w.RECT()
    try:
        _call(element, _BOUNDING_RECTANGLE, ctypes.byref(rect), argtypes=(ctypes.c_void_p,))
        _call(element, _AUTOMATION_ID, ctypes.byref(text), argtypes=(ctypes.c_void_p,))
        return (ctypes.wstring_at(text.value) if text.value else ""), rect.left, rect.right
    except OSError:
        return "", 0, 0
    finally:
        if text.value:
            ctypes.windll.oleaut32.SysFreeString(text)


class TaskbarEdges:
    """Keeps `value` fresh from a thread of its own. None until the first answer: the left strip
    waits for it, or it would sit on the weather until the button is found."""

    def __init__(self, taskbar: Callable[[], int | None]) -> None:
        self._taskbar = taskbar
        self.value: Edges | None = None
        self._missed = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="taskbar-edges", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def take(self, seen: Edges | None) -> None:
        """One lookup's answer, None for a failed one. A miss is not news: while Explorer redraws, the
        buttons are gone for a moment, and the strips used to jump onto the weather. So a failure keeps
        what is known, and only answers without the Widgets button, several in a row, remove it."""
        last = self.value
        if seen is None:
            if last is None:  # nothing known yet: after a few tries the strips show without the edges
                self._missed += 1
                if self._missed >= MISSES:
                    self.value, self._missed = Edges(), 0
            return
        seen = replace(seen, buttons=seen.buttons or (last.buttons if last else None))  # Start never goes away
        if seen.widgets is None and (last is None or last.widgets is not None):
            # At start-up too: the button may come later than the rest.
            self._missed += 1
            if self._missed < MISSES:
                if last is not None:
                    self.value = replace(seen, widgets=last.widgets)
                return
        self.value, self._missed = seen, 0

    def _loop(self) -> None:
        # The panel thread works in physical pixels; a DPI-unaware thread would get scaled ones from
        # UI Automation, and at 125 % the sensors strip would land on the Widgets button.
        api.user32.SetThreadDpiAwarenessContext(api.DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
        ctypes.oledll.ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        failed = False
        while not self._stop.is_set():
            taskbar = self._taskbar()
            try:
                self.take(look(taskbar) if taskbar else None)
                failed = False
            except Exception:  # the thread must outlive any failure, or `value` would freeze
                if not failed:  # once per outage, not every second
                    log.exception("UI Automation: could not read the taskbar's buttons")
                failed = True
                self.take(None)
            self._stop.wait(REFRESH_SECONDS)
