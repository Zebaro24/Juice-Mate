"""Which items a strip shows when the taskbar is short of room (docs/architecture.md §4b). Pure.

Order of giving way (owner, 2026-12-22): first the quiet reset times, then sensors, the last in the
owner's order first, then devices; Claude's limits and anything red go last.
"""

from collections.abc import Callable, Sequence
from dataclasses import replace

from juice_mate.core.display import Item, Tone


def _weight(item: Item) -> int:
    if item.group == "usage" or (item.tone is Tone.CRITICAL and item.group != "system"):
        return 2
    return 0 if item.group == "system" else 1


def fit(items: Sequence[Item], room: int | None, width: Callable[[list[Item]], int]) -> list[Item]:
    """The items that go into `room` pixels; `width` measures a list. `None`: the room is not known,
    so nothing is hidden."""
    shown = list(items)
    if room is None or not shown or width(shown) <= room:
        return shown
    shown = [replace(it, suffix="") for it in shown]
    while shown and width(shown) > room:
        victim = min(range(len(shown)), key=lambda i: (_weight(shown[i]), -i))
        del shown[victim]
    return shown
