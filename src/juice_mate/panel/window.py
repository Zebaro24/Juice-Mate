"""The panel windows: layered children of the taskbar (docs/architecture.md §4b).

Two strips: batteries and usage just left of the notification area, system sensors at the taskbar's
left end — after the Widgets (weather) button when there is one. A left-aligned taskbar (or Windows
10) keeps its Start button there, so then everything goes into the right strip.

Threading: everything Win32 happens on the panel's own thread, which runs a message loop. Other
threads only call `show()` / `stop()`, which hand data over under a lock and post a message.

**This thread must never block.** A window parented into Explorer's taskbar shares its input queue
with the taskbar; a hang here would freeze the taskbar itself. Sources are polled elsewhere, and the
taskbar's buttons are looked up on a thread of their own (uia.py).

**A strip is touched only when it changes, and never resized to its picture** (motion.py): both made
it blink.
"""

import ctypes
import logging
import threading
import time
import winreg
from collections.abc import Callable
from ctypes import wintypes as w
from dataclasses import dataclass, field, replace

from juice_mate.core.card import Card
from juice_mate.core.display import Item
from juice_mate.core.fit import fit
from juice_mate.panel import win32 as api
from juice_mate.panel.hover import Hover
from juice_mate.panel.layered import blit
from juice_mate.panel.menu import MenuEntry, PopupMenu
from juice_mate.panel.motion import Motion
from juice_mate.panel.render import Span, Theme, measure, render
from juice_mate.panel.uia import Edges, TaskbarEdges, centred_taskbar

log = logging.getLogger(__name__)

_CLASS = "JuiceMatePanel"
_WM_UPDATE = api.WM_APP + 1
_WATCHDOG_TIMER, _FRAME_TIMER, _RAISE_TIMER = 1, 2, 3  # hover.py's start at 11
_WATCHDOG_MS = 2000
_RAISE_MS = 250
_FADE_MS, _BREATH_MS = 16, 80  # between frames: a fade, a breathing bolt
_BOLT_DIM = 0.35
_MARGIN = 8  # gap between a strip and its neighbour (notification area, Widgets button), at 96 DPI
_SECOND_CLOCK = 110  # room for the clock on a second monitor's taskbar, at 96 DPI — an estimate


@dataclass
class _Strip:
    """One layered child window of the taskbar, with its own hover areas."""

    right: bool  # its right end stays put (by the clock), else its left one
    hwnd: int | None = None
    spans: list[Span] = field(default_factory=list)
    tracking: bool = False  # asked Windows for WM_MOUSELEAVE
    taskbar: tuple[int, int, int, int] = (0, 0, 0, 0)  # the taskbar it sits in, screen pixels: the card's anchor
    scale: float = 1.0
    look: object = None  # what the picture was drawn from
    x: int = 0
    visible: bool = False
    moving: bool = False  # a fade is under way
    motion: Motion = field(init=False)

    def __post_init__(self) -> None:
        self.motion = Motion(self.right)


@dataclass(frozen=True)
class Room:
    """Taskbar x of each strip's fixed end, and how wide it may be; None: not known, no limit."""

    left_edge: int
    right_edge: int
    left: int | None
    right: int | None


def free_room(edges: Edges, taskbar: tuple[int, int, int, int], notify_left: int, margin: int) -> Room:
    """The gaps on both sides of the app buttons. With the buttons on the left Windows moves the
    weather to the right, beside the notification area: the right strip then ends before it."""
    right_edge, left_edge = notify_left - margin, taskbar[0] + margin
    if edges.widgets is not None:
        on_the_right = edges.widgets[0] >= (edges.buttons[1] if edges.buttons else (taskbar[0] + taskbar[2]) // 2)
        if on_the_right:
            right_edge = min(right_edge, edges.widgets[0] - margin)
        else:
            left_edge = edges.widgets[1] + margin
    left = right = None
    if edges.buttons is not None:
        left = max(edges.buttons[0] - margin - left_edge, 0)
        right = max(right_edge - edges.buttons[1] - margin, 0)
    return Room(left_edge - taskbar[0], right_edge - taskbar[0], left, right)


@dataclass(frozen=True)
class _Geometry:
    """Everything the layout depends on: a change re-paints (see the watchdog)."""

    taskbar: tuple[int, int, int, int]
    notify_left: int  # screen x where the notification area starts
    left_free: bool  # the taskbar's left end is not the Start button
    edges: Edges | None  # the weather and the app buttons; None: not looked up yet
    scale: float
    light: bool
    second: tuple[int, int, int, int] | None = None  # the second monitor's taskbar, when there is one


def _light_theme() -> bool:
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
        return bool(winreg.QueryValueEx(key, "SystemUsesLightTheme")[0])
    except OSError:
        return False


class Panel:
    def __init__(
        self,
        menu: Callable[[], list[MenuEntry | None]],
        on_click: Callable[[str], None] = lambda _key: None,
        card_for: Callable[[str], Card | None] = lambda _key: None,
    ) -> None:
        """`menu` is asked for the entries each time the menu opens, so a checkmark is always current.
        `on_click` gets the key of the item under a left click; `card_for` the key under the mouse,
        for the hover card (hover.py).

        All three run on the panel thread: they must return at once (set an event, flip a setting,
        start a thread, build a card from what is already in memory).
        """
        self._menu_entries = menu
        self._on_click = on_click
        self._card_for = card_for
        self._hover: Hover | None = None
        self._menus: dict[int, PopupMenu] = {}  # open menu windows by hwnd: their messages go to them
        self._lock = threading.Lock()
        self._right_items: list[Item] = []
        self._left_items: list[Item] = []
        self._second_right_items: list[Item] = []
        self._second_left_items: list[Item] = []
        self._attached = threading.Event()
        self._started = threading.Event()
        self._control: int | None = None  # hidden top-level window: messages, menu owner
        self._right = _Strip(right=True)  # batteries and usage, by the notification area
        self._left = _Strip(right=False)  # system sensors, at the taskbar's left end
        self._second_right = _Strip(right=True)  # the second monitor's taskbar, by its clock
        self._second_left = _Strip(right=False)  # … and at its left end
        self._second_parent: int | None = None
        self._edges = TaskbarEdges(self._taskbar)
        self._pace = 0  # the frame timer's interval now, 0: not running
        self._animated = api.animations_on()
        self._anchor: _Geometry | None = None
        self._light = _light_theme()
        self._proc = api.WNDPROC(self._wndproc)  # keep a reference: the callback must outlive the window
        self._taskbar_created = api.user32.RegisterWindowMessageW("TaskbarCreated")
        self._thread = threading.Thread(target=self._run, name="panel", daemon=True)

    # ── called from other threads ──────────────────────────────────────────

    def start(self, timeout: float = 5.0) -> bool:
        """True once the panel sits in the taskbar."""
        self._thread.start()
        return self._attached.wait(timeout)

    def show(
        self,
        right: list[Item],
        left: list[Item] | None = None,
        second_right: list[Item] | None = None,
        second_left: list[Item] | None = None,
    ) -> None:
        """`right` goes by the notification area, `left` to the taskbar's left end — or in front of
        `right` when the left end is taken. `second_*` go to the second monitor's taskbar, or join the
        main ones when there is none."""
        with self._lock:
            self._right_items, self._left_items = list(right), list(left or [])
            self._second_right_items = list(second_right or [])
            self._second_left_items = list(second_left or [])
        if self._started.is_set() and self._control:
            api.user32.PostMessageW(self._control, _WM_UPDATE, 0, 0)

    def stop(self) -> None:
        self._edges.stop()
        if self._control:
            api.user32.PostMessageW(self._control, api.WM_CLOSE, 0, 0)
        self._thread.join(timeout=3)

    # ── the panel thread ───────────────────────────────────────────────────

    def _run(self) -> None:
        api.user32.SetThreadDpiAwarenessContext(api.DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
        hinst = api.kernel32.GetModuleHandleW(None)
        wc = api.WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(api.WNDCLASSEXW)
        wc.lpfnWndProc = self._proc
        wc.hInstance = hinst
        wc.hCursor = api.user32.LoadCursorW(None, ctypes.c_void_p(api.IDC_ARROW))
        wc.lpszClassName = _CLASS
        api.user32.RegisterClassExW(ctypes.byref(wc))
        self._control = api.user32.CreateWindowExW(
            api.WS_EX_TOOLWINDOW, _CLASS, "Juice-Mate", api.WS_POPUP, 0, 0, 0, 0, None, None, hinst, None
        )
        ctypes.WinDLL("comctl32").InitCommonControls()
        api.user32.SetTimer(self._control, _WATCHDOG_TIMER, _WATCHDOG_MS, None)
        api.user32.SetTimer(self._control, _RAISE_TIMER, _RAISE_MS, None)
        self._hover = Hover(self._control, _CLASS, self._card_for)
        self._started.set()
        self._edges.start()
        self._attach()
        msg = w.MSG()
        while api.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            api.user32.TranslateMessage(ctypes.byref(msg))
            api.user32.DispatchMessageW(ctypes.byref(msg))

    def _taskbar(self) -> int | None:
        found: int | None = api.user32.FindWindowW("Shell_TrayWnd", None)
        return found

    @staticmethod
    def _secondary() -> int | None:
        """The second monitor's taskbar — the first one Windows lists, when there are several."""
        found: int | None = api.user32.FindWindowW("Shell_SecondaryTrayWnd", None)
        return found

    def _attach_second(self) -> None:
        """Strips on the second monitor's taskbar, when it has one and they are not there yet."""
        second = self._secondary()
        if second == self._second_parent and self._second_right.hwnd and self._second_left.hwnd:
            return
        self._detach_second()
        if not second:
            return
        for strip in (self._second_right, self._second_left):
            strip.hwnd = self._child(second)
            if not strip.hwnd:
                self._detach_second()
                return
        self._second_parent = second

    def _detach_second(self) -> None:
        for strip in (self._second_right, self._second_left):
            self._drop(strip)
        self._second_parent = None

    def _attach(self) -> None:
        taskbar = self._taskbar()
        if not taskbar:
            return
        for strip in (self._right, self._left):
            strip.hwnd = self._child(taskbar)
            if not strip.hwnd:
                self._detach()
                return
        self._attach_second()
        self._anchor = None
        self._paint()
        self._attached.set()

    def _child(self, taskbar: int) -> int | None:
        hinst = api.kernel32.GetModuleHandleW(None)
        ex = api.WS_EX_LAYERED | api.WS_EX_TOOLWINDOW | api.WS_EX_NOACTIVATE
        hwnd: int | None = api.user32.CreateWindowExW(
            ex, _CLASS, "Juice-Mate panel", api.WS_POPUP, 0, 0, 1, 1, None, None, hinst, None
        )
        if not hwnd or not api.user32.SetParent(hwnd, taskbar):
            log.warning("could not attach to the taskbar (error %s)", ctypes.get_last_error())
            if hwnd:
                api.user32.DestroyWindow(hwnd)
            return None
        style = api.user32.GetWindowLongPtrW(hwnd, api.GWL_STYLE)
        api.user32.SetWindowLongPtrW(hwnd, api.GWL_STYLE, (style & ~api.WS_POPUP) | api.WS_CHILD | api.WS_CLIPSIBLINGS)
        return hwnd

    def _detach(self) -> None:
        for strip in (self._right, self._left):
            self._drop(strip)
        self._detach_second()

    def _drop(self, strip: _Strip) -> None:
        """A strip destroyed under the mouse never gets WM_MOUSELEAVE: forget the hover with it, or
        the next window would never ask for one and the card would stay up."""
        if strip.hwnd and api.user32.IsWindow(strip.hwnd):
            api.user32.DestroyWindow(strip.hwnd)
        if strip.tracking and self._hover is not None:
            self._hover.leave()
        strip.hwnd, strip.spans, strip.tracking = None, [], False
        strip.look, strip.visible, strip.moving, strip.motion = None, False, False, Motion(strip.right)

    def _geometry(self, taskbar: int) -> _Geometry:
        notify = api.user32.FindWindowExW(taskbar, None, "TrayNotifyWnd", None)
        tb = api.rect(taskbar)
        left_free = centred_taskbar()
        return _Geometry(
            taskbar=tb,
            notify_left=api.rect(notify)[0] if notify else tb[2],
            left_free=left_free,
            edges=self._edges.value,
            scale=(api.user32.GetDpiForWindow(taskbar) or 96) / 96,
            light=self._light,
            second=api.rect(self._second_parent) if self._second_parent else None,
        )

    def _paint(self) -> None:
        """Lay out the strips; one whose look did not change is not touched."""
        taskbar = self._taskbar()
        if not taskbar or not self._right.hwnd or not self._left.hwnd:
            return
        g = self._geometry(taskbar)
        margin = round(_MARGIN * g.scale)
        with self._lock:
            right_items, left_items = list(self._right_items), list(self._left_items)
            second_right, second_left = list(self._second_right_items), list(self._second_left_items)
        if g.second is None:  # no second monitor: its items stay on the main taskbar
            right_items, left_items = right_items + second_right, left_items + second_left
            second_right, second_left = [], []
        if not g.left_free:
            # Not known yet where the weather is, here on the right: a moment of nothing, not on top of it.
            right_items, left_items = (left_items + right_items if g.edges is not None else []), []
        elif g.edges is None:
            left_items = []  # the same, with the weather on the left
        theme = Theme.for_taskbar(self._light)
        room = free_room(g.edges or Edges(), g.taskbar, g.notify_left, margin)

        def width(items: list[Item]) -> int:
            return measure(items, g.scale)

        self._update(self._right, fit(right_items, room.right, width), room.right_edge, theme, g.taskbar, g.scale)
        self._update(self._left, fit(left_items, room.left, width), room.left_edge, theme, g.taskbar, g.scale)
        if g.second is not None and self._second_parent:
            self._paint_second(g.second, second_right, second_left, theme)
        self._anchor = g
        self._animate()
        if self._hover is not None:
            self._hover.refresh()

    def _paint_second(
        self, tb: tuple[int, int, int, int], right_items: list[Item], left_items: list[Item], theme: Theme
    ) -> None:
        """The second monitor's taskbar has no notification area: its right strip keeps clear of the
        clock Windows 11 shows there (an estimate — measured on no real second monitor yet)."""
        scale = (api.user32.GetDpiForWindow(self._second_parent) or 96) / 96
        margin = round(_MARGIN * scale)
        if not centred_taskbar():  # Start sits at the left end there too: one strip, on the right
            right_items, left_items = left_items + right_items, []
        edge = tb[2] - tb[0] - margin - round(_SECOND_CLOCK * scale)
        self._update(self._second_right, right_items, edge, theme, tb, scale)
        self._update(self._second_left, left_items, margin, theme, tb, scale)

    def _update(
        self,
        strip: _Strip,
        items: list[Item],
        edge: int,
        theme: Theme,
        taskbar: tuple[int, int, int, int],
        scale: float,
    ) -> None:
        """`edge`: the taskbar x the strip's fixed end stands at — its right end by the clock, its left
        end at the taskbar's left."""
        if not strip.hwnd:
            return
        strip.taskbar, strip.scale = taskbar, scale
        height = taskbar[3] - taskbar[1]
        look = (tuple(replace(it, tooltip="") for it in items), height, theme, scale, self._animated)
        changed = look != strip.look
        if changed:
            strip.look = look
            strip.spans = []
            if items:
                image, spans = render(items, height, theme, scale)
                breathes = self._animated and any(it.charging for it in items)
                dim = render(items, height, theme, scale, bolt=_BOLT_DIM)[0].convert("RGBa") if breathes else None
                strip.motion.show(image.convert("RGBa"), dim, height, time.monotonic(), self._animated)
                offset = strip.motion.offset(image.width)
                strip.spans = [replace(sp, left=sp.left + offset, right=sp.right + offset) for sp in spans]
            elif strip.visible:
                strip.motion.show(None, None, height, time.monotonic(), self._animated)
        x = edge - strip.motion.capacity if strip.right else edge
        if changed or x != strip.x:
            strip.x = x
            strip.moving = True
            self._frame(strip)

    def _frame(self, strip: _Strip) -> None:
        """Put the strip's picture of this moment on the screen: place, size and pixels in one call."""
        now = time.monotonic()
        strip.moving = strip.motion.fading(now)
        image = strip.motion.frame(now)
        if not strip.hwnd or image is None:
            return
        if not strip.spans and not strip.moving:
            # Nothing to show: hidden, not a transparent box, which could take clicks meant for others.
            api.user32.ShowWindow(strip.hwnd, api.SW_HIDE)
            strip.visible = False
            return
        blit(strip.hwnd, image.width, image.height, image.tobytes("raw", "BGRa"), at=(strip.x, 0))
        if not strip.visible:
            api.user32.ShowWindow(strip.hwnd, api.SW_SHOWNOACTIVATE)
            strip.visible = True
            self._raise(strip)

    def _strips(self) -> tuple[_Strip, ...]:
        return self._right, self._left, self._second_right, self._second_left

    def _animate(self) -> None:
        """Run the frame timer only as fast as something moves; still strips cost nothing."""
        strips = [s for s in self._strips() if s.hwnd and s.visible]
        if any(s.moving for s in strips):
            pace = _FADE_MS
        elif any(s.motion.breathing() for s in strips):
            pace = _BREATH_MS
        else:
            pace = 0
        if pace == self._pace:
            return
        self._pace = pace
        if pace:
            api.user32.SetTimer(self._control, _FRAME_TIMER, pace, None)
        else:
            api.user32.KillTimer(self._control, _FRAME_TIMER)

    def _step(self) -> None:
        for strip in self._strips():
            if strip.visible and (strip.moving or strip.motion.breathing()):
                self._frame(strip)
        self._animate()

    def _raise(self, strip: _Strip) -> None:
        """Back on top when Explorer put its own surface above the strip — only then: raising a strip
        that is already on top made Windows compose the taskbar anew for nothing."""
        if not strip.hwnd or not strip.visible:
            return
        ours = {s.hwnd for s in self._strips()}
        above = api.user32.GetWindow(strip.hwnd, api.GW_HWNDPREV)
        while above:
            if above not in ours and api.user32.IsWindowVisible(above):
                flags = api.SWP_NOMOVE | api.SWP_NOSIZE | api.SWP_NOACTIVATE
                api.user32.SetWindowPos(strip.hwnd, api.HWND_TOP, 0, 0, 0, 0, flags)
                return
            above = api.user32.GetWindow(above, api.GW_HWNDPREV)

    def _watchdog(self) -> None:
        """Explorer restarted, the taskbar moved or resized, the theme flipped, the Widgets button came,
        went or widened → re-attach or re-layout."""
        taskbar = self._taskbar()
        lost = any(
            not strip.hwnd or not api.user32.IsWindow(strip.hwnd) or api.user32.GetParent(strip.hwnd) != taskbar
            for strip in (self._right, self._left)
        )
        if lost:
            log.info("the strips lost their taskbar, attaching again")
            self._detach()
            if taskbar:
                self._attach()
            return
        if self._secondary() != self._second_parent:  # a monitor came or went
            self._attach_second()
            self._paint()
            return
        self._light = _light_theme()
        animated, self._animated = self._animated, api.animations_on()
        if taskbar and (self._anchor != self._geometry(taskbar) or animated != self._animated):
            self._paint()

    def _menu(self, strip: _Strip) -> None:
        """Juice-Mate's own menu (menu.py), above the cursor, kept between the ends of the taskbar
        that was clicked — the second monitor's too — and drawn at that monitor's scale."""
        for menu in list(self._menus.values()):
            if menu.parent is None:
                menu.close()
        point = w.POINT()
        api.user32.GetCursorPos(ctypes.byref(point))
        taskbar, scale = strip.taskbar, strip.scale
        if taskbar[2] <= taskbar[0]:  # not placed yet: around the cursor
            taskbar = (point.x - 1, point.y, point.x + 1, point.y)
        bounds = (taskbar[0], taskbar[1] - 32_000, taskbar[2], taskbar[1])  # anywhere above that taskbar
        if self._hover is not None:
            self._hover.leave()
        PopupMenu(_CLASS, self._menu_entries(), (point.x, point.y), scale, bounds, self._menus)

    def _strip_of(self, hwnd: int) -> _Strip | None:
        return next((s for s in self._strips() if s.hwnd == hwnd), None)

    @staticmethod
    def _span_at(strip: _Strip, lparam: int) -> Span | None:
        x = ctypes.c_short(lparam & 0xFFFF).value
        y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
        return next((s for s in strip.spans if s.left <= x < s.right and s.top <= y < s.bottom), None)

    def _click(self, strip: _Strip, lparam: int) -> None:
        span = self._span_at(strip, lparam)
        if span is not None:
            self._on_click(span.key)

    def _mouse(self, strip: _Strip, lparam: int) -> None:
        """Over a strip: ask for WM_MOUSELEAVE once, and tell the card which item is under the mouse."""
        if not strip.tracking and strip.hwnd:
            track = api.TRACKMOUSEEVENT(ctypes.sizeof(api.TRACKMOUSEEVENT), api.TME_LEAVE, strip.hwnd, 0)
            strip.tracking = bool(api.user32.TrackMouseEvent(ctypes.byref(track)))
        if self._hover is None or not strip.hwnd:
            return
        span = self._span_at(strip, lparam)
        left = api.rect(strip.hwnd)[0]
        centre = left + (span.left + span.right) // 2 if span else left
        self._hover.point(span.key if span else None, centre, strip.taskbar, strip.scale)

    def _wndproc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        try:
            menu = self._menus.get(hwnd)
            if menu is not None and menu.handle(msg, wparam, lparam):
                return 0
            if hwnd == self._control:
                if msg == _WM_UPDATE:
                    self._paint()
                    return 0
                if msg == api.WM_TIMER and wparam == _WATCHDOG_TIMER:
                    self._watchdog()
                    return 0
                if msg == api.WM_TIMER and wparam == _FRAME_TIMER:
                    self._step()
                    return 0
                if msg == api.WM_TIMER and wparam == _RAISE_TIMER:
                    if self._edges.value != (self._anchor.edges if self._anchor else None):
                        self._paint()  # an app opened or the weather changed: give way at once
                    for one in self._strips():
                        self._raise(one)
                    return 0
                if msg == api.WM_TIMER and self._hover is not None and self._hover.timer(wparam):
                    return 0
                if msg == self._taskbar_created:  # Explorer restarted: the old taskbar and our children are gone
                    self._detach()
                    self._attach()
                    return 0
                if msg == api.WM_CLOSE:
                    for open_menu in list(self._menus.values()):
                        if open_menu.parent is None:
                            open_menu.close()
                    if self._hover is not None:
                        self._hover.destroy()
                    self._detach()
                    api.user32.DestroyWindow(hwnd)
                    return 0
                if msg == api.WM_DESTROY:
                    api.user32.PostQuitMessage(0)
                    return 0
            elif hwnd and (strip := self._strip_of(hwnd)) is not None:
                if msg == api.WM_RBUTTONUP:
                    self._menu(strip)
                    return 0
                if msg == api.WM_LBUTTONUP:
                    self._click(strip, lparam)
                    return 0
                if msg == api.WM_MOUSEMOVE:
                    self._mouse(strip, lparam)
                    return 0
                if msg == api.WM_MOUSELEAVE:
                    strip.tracking = False
                    if self._hover is not None:
                        self._hover.leave()
                    return 0
                if msg == api.WM_DESTROY:
                    strip.hwnd = None
                    return 0
        except Exception:  # an exception must not cross back into Windows' message dispatch
            log.exception("panel message %#x", msg)
        result: int = api.user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        return result
