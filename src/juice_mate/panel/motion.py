"""How a strip's picture changes: new numbers fade in over the old ones, a charging bolt breathes
(docs/architecture.md §6d). No Win32 here: images in, frames out; window.py puts them on the screen.

**The canvas only grows.** Resizing a layered child window lets Windows compose a frame with the window
moved and its new pixels not there yet — the panel blinked (measured 2026-12-22: empty frames on
resizing, none on a window that keeps its size). So the picture sits on a canvas with room to spare,
against the end that must not move, and the spare part is fully transparent: clicks go through it.
"""

import math

from PIL import Image

FADE = 0.18  # seconds
BREATH = 2.6  # seconds from bright to dim and back
STEP = 64  # the canvas grows in steps of this many pixels


class Motion:
    def __init__(self, right: bool) -> None:
        """`right`: the picture's right edge stays put (the strip by the clock), else its left one."""
        self._right = right
        self.capacity = 0
        self.height = 0
        self._from: Image.Image | None = None
        self._to: Image.Image | None = None
        self._dim: Image.Image | None = None  # the same picture with the bolt dimmed
        self._start = 0.0

    def offset(self, width: int) -> int:
        """Where a picture this wide starts on the canvas."""
        return self.capacity - width if self._right else 0

    def show(self, image: Image.Image | None, dim: Image.Image | None, height: int, now: float, animate: bool) -> None:
        """The next picture (premultiplied "RGBa"), or None to fade to nothing. `dim`: its other half
        of the breath, when something is charging."""
        before = self.frame(now) if animate and height == self.height else None
        old = self.capacity
        if height != self.height:  # another DPI or taskbar: start over
            self.capacity, self.height = 0, height
        if image is not None and image.width > self.capacity:
            self.capacity = math.ceil(image.width / STEP) * STEP
        self.capacity = max(self.capacity, 1)
        if before is not None and old != self.capacity:
            before = self._padded(before)
        self._from = before if before is not None else self._blank() if animate else None
        self._to = self._padded(image) if image is not None else self._blank()
        self._dim = self._padded(dim) if dim is not None and animate else None
        self._start = now

    def fading(self, now: float) -> bool:
        return self._from is not None and now - self._start < FADE

    def breathing(self) -> bool:
        return self._dim is not None

    def frame(self, now: float) -> Image.Image | None:
        """What is on the screen at `now`; None before the first picture."""
        if self._to is None:
            return None
        picture = self._to
        if self._dim is not None:
            # By the clock, not from the last change: numbers that change every tick would restart it.
            phase = (1 - math.cos(2 * math.pi * now / BREATH)) / 2
            picture = Image.blend(self._to, self._dim, phase)
        if self._from is None:
            return picture
        t = (now - self._start) / FADE
        if t >= 1:
            self._from = None
            return picture
        return Image.blend(self._from, picture, max(t, 0.0))

    def _blank(self) -> Image.Image:
        return Image.new("RGBa", (self.capacity, self.height), (0, 0, 0, 0))

    def _padded(self, image: Image.Image) -> Image.Image:
        canvas = self._blank()
        canvas.paste(image, (self.offset(image.width), 0))
        return canvas
