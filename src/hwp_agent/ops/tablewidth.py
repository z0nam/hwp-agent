"""Content-based table column widths (shared by `form autofit` and `write`).

One pure function so the two callers stay consistent: a per-column **min clamp**
(so the longest word in a column isn't cut) plus **√(content) damping** of the
remaining width. Total is preserved exactly.
"""

from __future__ import annotations

from functools import cache
from math import sqrt

CHAR_W = 1000  # ~HWPUNIT per CJK glyph at 10pt (coarse)
MIN_FLOOR = 3000


def compute_column_widths(
    contents: list[float],
    longest: list[int],
    total: int,
    min_widths: dict[int, int] | None = None,
    *,
    char_w: int = CHAR_W,
    floor: int = MIN_FLOOR,
) -> list[int]:
    """Distribute *total* width over columns by content volume.

    ``contents[c]`` = amount of text in column c (chars); ``longest[c]`` = longest
    unbreakable word (chars) → its min width. ``min_widths`` pins specific columns.
    Returns integer widths summing exactly to *total*.
    """
    ncols = len(contents)
    if ncols == 0:
        return []
    pins = min_widths or {}
    col_min = [
        min(pins.get(c, max(floor, longest[c] * char_w)), total) for c in range(ncols)
    ]
    smin = sum(col_min)
    if smin > total:  # clamps don't fit — scale them down proportionally
        col_min = [int(m * total / smin) for m in col_min]
        smin = sum(col_min)
    remaining = total - smin
    weights = [sqrt(contents[c]) if contents[c] > 0 else 0.0 for c in range(ncols)]
    sw = sum(weights)
    new = [
        col_min[c] + (int(remaining * weights[c] / sw) if sw > 0 else remaining // ncols)
        for c in range(ncols)
    ]
    new[max(range(ncols), key=lambda c: new[c])] += total - sum(new)  # keep sum == total
    return new


def wrapped_lines(words: list[int], space: int, width: int) -> int:
    """Lines *words* (widths) take in *width*, broken between words only; a word
    wider than the line is cut across as many lines as it needs."""
    lines, used = 1, 0
    for w in words:
        if used and used + space + w > width:
            lines, used = lines + 1, 0
        if w > width > 0:
            lines += (w - 1) // width
            used = (w - 1) % width + 1
        else:
            used += (space if used else 0) + w
    return lines


#: candidate column widths are tried in steps this wide (HWPUNIT, about 0.35 mm):
#: bounds the search however long a cell's text is
_WIDTH_STEP = 100


def fit_columns(
    cells: list[list[list[list[int]]]], total: int, *, space: int, inset: int = 0,
    floor: int = MIN_FLOOR,
) -> list[int]:
    """Column widths, summing to *total*, that fold as few cells as they can (#18).

    ``cells[r][c]`` is the cell's lines, each a list of word widths. Every column
    starts at its longest word (or *floor*); then, while room is left, the widening
    that saves the most table lines — next, the most folded cells — per unit of width
    is taken. What remains goes to the columns by √(content), as before.
    """
    ncols = max((len(r) for r in cells), default=0)
    if ncols == 0:
        return []
    cols = [[r[c] if c < len(r) else [] for r in cells] for c in range(ncols)]

    def line_w(words: list[int]) -> int:
        return sum(words) + space * max(0, len(words) - 1)

    low = [
        max(floor, inset + max((w for cell in col for ln in cell for w in ln), default=0))
        for col in cols
    ]
    if sum(low) > total:  # the longest words don't fit side by side: cut some
        low = [w * total // sum(low) for w in low]

    @cache
    def lines_of(c: int, width: int) -> list[int]:
        return [
            sum(wrapped_lines(ln, space, width - inset) for ln in cell) or 1
            for cell in cols[c]
        ]

    # widths at which some line of the column folds one time less, up to the widest
    # the column can get
    steps = []
    for c, col in enumerate(cols):
        widest = total - (sum(low) - low[c])
        marks = set()
        for cell in col:
            for words in cell:
                for i, first in enumerate(words):
                    w = inset + first
                    for nxt in words[i + 1 :]:
                        w += space + nxt
                        if w > widest:
                            break
                        marks.add(min(widest, -(-w // _WIDTH_STEP) * _WIDTH_STEP))
        steps.append(sorted(marks))

    width = list(low)
    lines = [lines_of(c, width[c]) for c in range(ncols)]
    forced = [[len(cell) or 1 for cell in col] for col in cols]

    def cost(ls: list[list[int]]) -> tuple[int, int]:
        height = sum(max(col[r] for col in ls) for r in range(len(cells)))
        folds = sum(
            n > forced[c][r] for c, col in enumerate(ls) for r, n in enumerate(col)
        )
        return height, folds

    now = cost(lines)
    while True:
        room, best = total - sum(width), None
        for c in range(ncols):
            for w in steps[c]:
                if w <= width[c]:
                    continue
                if w - width[c] > room:
                    break
                trial = [*lines[:c], lines_of(c, w), *lines[c + 1 :]]
                new = cost(trial)
                if new[1] >= now[1] and new[0] >= now[0]:
                    continue
                extra = w - width[c]
                gain = ((now[0] - new[0]) / extra, (now[1] - new[1]) / extra)
                if best is None or gain > best[0]:
                    best = (gain, c, w, trial[c], new)
        if best is None:
            break
        _, c, w, col_lines, now = best
        width[c], lines[c] = w, col_lines

    room = total - sum(width)
    weight = [sqrt(sum(line_w(ln) for cell in col for ln in cell)) for col in cols]
    if room > 0:
        s = sum(weight)
        width = [
            w + (int(room * weight[c] / s) if s else room // ncols)
            for c, w in enumerate(width)
        ]
    width[max(range(ncols), key=lambda c: width[c])] += total - sum(width)
    return width
