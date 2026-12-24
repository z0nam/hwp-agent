"""Convert an HWPX document to body-focused Markdown.

The inverse of :func:`hwp_agent.ops.author.fill_from_markdown`: walk the document
in order and emit a Markdown projection of its structure — headings (`#`/`##`/…),
bullet / ordered lists, body paragraphs, and **rectangular tables**. Complex
(merged) tables are flattened by **unmerging cells**: every cell covered by a
``<hp:cellSpan>`` gets the same value duplicated into its slot, so the table fits
Markdown's strict ``| … |`` rectangular shape. Data is preserved exactly; merge
intent is lost (the visible doubled-value pattern signals where merges existed).

This is M6 v1 — the "messy HWP → MD → re-write into a clean template" path. The
v1 scope is deliberately small:

* role detection: try the role map's ``style_id → role`` (HEADING_n / BULLET_n /
  ORDERED_n / BODY) first; fall back to the paragraph property's ``<hh:heading>``
  ``type`` + ``level`` (OUTLINE / BULLET) when the style has no AI role.
* inline emphasis (run-level **bold** / *italic*) is **not** detected — runs come
  out as plain text. Worth doing once an extracted draft actually needs it.
* images: a ``<hp:pic>`` is emitted as the paragraph's caption text only; the
  image bytes aren't extracted (use ``hwp-agent image list`` for that). A figure
  table built by ``write`` (issue #31) comes back as ``![title](path){#fig_X}`` —
  the source path and anchor ``write`` recorded in the picture's alt text — with its
  출처/주 lines under it.
* body-only mode (``body_only=True``) skips the front matter (cover, TOC, …) by
  dropping everything before the first level-1 heading.
* footnotes: each ``<hp:footNote>`` becomes a ``[^n]`` reference at its position and
  a ``[^n]: text`` definition at the end — the inverse of ``write`` (issue #23).
* hyperlinks: a URL ``HYPERLINK`` field becomes ``[text](url)`` (bare ``url`` when the
  text is the URL itself) — the inverse of ``write`` (issue #27). In-document links
  (목차 → 본문) keep their text only.
* equations: an ``<hp:equation>`` becomes ``$\\hwp{script}$`` — its Hangul script
  verbatim, which ``write`` passes straight back (issue #5). A paragraph holding
  only an equation comes out as a ``$$…$$`` display block.
* table captions: the ``<hp:autoNum>`` reads the number Hangul shows
  (``<표 1-2> 제목``), and a ``write`` table's trailing note row is not a data row —
  dropped when empty, the 주)/출처) lines under the table when filled (issue #143).
"""

from __future__ import annotations

import re
from pathlib import Path

from hwpx.document import HwpxDocument

from .equation import math_pieces
from .figures import FIGURE_FRAMING_RE, figure_caption_el, figure_parts, figure_source
from .links import hyperlink_url
from .styles import role_map
from .toc import _autonum_values

_HP = "http://www.hancom.co.kr/hwpml/2011/paragraph"
_HC = "http://www.hancom.co.kr/hwpml/2011/core"
_HH = "http://www.hancom.co.kr/hwpml/2011/head"


def extract_markdown(path: str | Path, *, body_only: bool = False) -> str:
    """Render *path*'s contents as Markdown. Returns a single ``str``."""
    doc = HwpxDocument.open(str(path))
    role_of = {str(sid): role for role, sid in role_map(path).items()}

    lines: list[str] = []
    notes: list[str] = []  # footnote texts, in reference order → [^1], [^2], …
    started = not body_only  # if body_only, skip until first H1
    # caption numbers as Hangul shows them: the saved ``num`` is only a cache, and
    # ``write`` clones one caption per table so every table would read 1 (#143)
    autonum = _autonum_values(section.element for section in doc.sections)
    for section in doc.sections:
        for paragraph in section.paragraphs:
            tbl = paragraph.element.find(f".//{{{_HP}}}tbl")
            if tbl is not None:
                if started:
                    if (fig := figure_parts(tbl)) is not None:
                        _emit_figure(lines, tbl, fig[0], notes)
                    else:
                        _emit_table(lines, tbl, notes, autonum=autonum)
                continue
            role, level = _classify(paragraph, doc, role_of)
            if body_only and not started:
                if role == "HEADING" and level == 1:
                    started = True
                else:
                    continue
            text = _paragraph_text(paragraph, notes)
            _emit_paragraph(lines, role, level, text)
    if notes:
        lines.append("")
        lines.extend(_note_definitions(notes))
    return _tidy("\n".join(lines))


# --------------------------------------------------------------------------- #
# paragraph classification
# --------------------------------------------------------------------------- #
def _classify(paragraph, doc, role_of: dict[str, str]) -> tuple[str, int]:
    """Return ``(role, level)`` where role ∈ {HEADING, BULLET, ORDERED, BODY}.

    Prefer the AI role map (`AI:<ROLE>` naming + outline-style detection) so a
    template's named style wins. Fall back to the paragraph property's heading
    type/level for documents with no role assignments.
    """
    role = role_of.get(str(paragraph.style_id_ref), "")
    if role.startswith("HEADING_"):
        return "HEADING", int(role.split("_")[1])
    if role.startswith("BULLET_"):
        return "BULLET", int(role.split("_")[1])
    if role.startswith("ORDERED_"):
        return "ORDERED", int(role.split("_")[1])
    if role == "BODY":
        return "BODY", 0
    # fallback: read the paragraph property directly
    pp = doc.styles.paragraph_property(paragraph.para_pr_id_ref)
    h = getattr(pp, "heading", None) if pp else None
    if h is None or not h.type:
        return "BODY", 0
    if h.type == "OUTLINE":
        return "HEADING", int(h.level) + 1
    if h.type == "BULLET":
        return "BULLET", int(h.level) + 1
    return "BODY", 0


def _t_text(t_el) -> str:
    """Full text of an ``<hp:t>``, inline children included.

    A bare ``t_el.text`` read drops everything after the first inline child —
    e.g. ``<hp:t>제목<hp:lineBreak/>뒷부분</hp:t>`` silently loses ``뒷부분``
    (issue #14). Walk the element instead: keep the leading text, convert
    ``<hp:lineBreak/>`` to a newline and ``<hp:tab/>`` to a tab, and — the part
    that was being lost — keep each child's *tail* text.
    """
    out: list[str] = [t_el.text or ""]
    for child in t_el:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "lineBreak":
            out.append("\n")
        elif tag == "tab":
            out.append("\t")
        out.append(child.tail or "")
    return "".join(out)


def _p_text(p_el, notes: list[str], *, deep: bool = False) -> str:
    """Text of one ``<hp:p>`` in run order, footnotes as ``[^n]`` references.

    A ``<hp:ctrl><hp:footNote>`` is replaced by ``[^n]`` (n = its 1-based position in
    *notes*) and its note text is appended to *notes* — so the note body isn't glued
    into the surrounding text. ``deep`` (table cells) also reads text inside every
    *other* object under a run — nested tables, pictures/captions, other controls —
    as the old ``p.iter(hp:t)`` traversal did, while still turning any footnote met
    on the way into a reference. Body paragraphs read direct runs only.
    """
    parts: list[str] = []
    links: list[tuple[int, str | None]] = []  # open hyperlink fields: (parts idx, url)
    for run in p_el.findall(f"{{{_HP}}}run"):
        for child in run:
            if _local(child) == "t":
                parts.append(_t_text(child))
            elif _local(child) == "equation":
                parts.append(_equation_md(child))
            elif deep:
                _walk_deep(child, parts, notes, links)
            elif _local(child) == "ctrl":
                for c in child:
                    if _local(c) == "footNote":
                        notes.append(_note_text(c))
                        parts.append(f"[^{len(notes)}]")
                    elif _local(c) in ("fieldBegin", "fieldEnd"):
                        _link_field(c, parts, links)
    return "".join(parts)


def _link_field(el, parts: list[str], links: list[tuple[int, str | None]]) -> None:
    """Open/close a hyperlink field: on its end, the text collected since its begin
    is rewritten as ``[text](url)`` (or the bare URL when the text is the URL)."""
    if _local(el) == "fieldBegin":
        if el.get("type") == "HYPERLINK":
            links.append((len(parts), hyperlink_url(el)))
        return
    if not links:
        return
    start, url = links.pop()
    if url is None:  # in-document target (목차 링크): keep the text
        return
    text = "".join(parts[start:])
    del parts[start:]
    if not text.strip() or text.strip() == url:
        parts.append(url if not text.strip() else text)
    else:
        parts.append(f"[{text}]({url})")


def _equation_md(eq_el) -> str:
    """An equation as inline math carrying its Hangul script (``$\\hwp{…}$``)."""
    script = (eq_el.findtext(f"{{{_HP}}}script") or "").strip()
    return f"$\\hwp{{{script}}}$" if script else ""


def _local(el) -> str:
    return el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""


def _walk_deep(
    el, parts: list[str], notes: list[str], links: list | None = None
) -> None:
    """Collect ``<hp:t>`` text under *el* in document order; a footnote becomes a
    ``[^n]`` reference (its body goes to *notes*, not into the text), a hyperlink
    field ``[text](url)``."""
    if links is None:
        links = []
    tag = _local(el)
    if tag in ("fieldBegin", "fieldEnd"):
        _link_field(el, parts, links)
        return
    if tag == "footNote":
        notes.append(_note_text(el))
        parts.append(f"[^{len(notes)}]")
        return
    if tag == "t":
        parts.append(_t_text(el))
        return
    if tag == "equation":
        parts.append(_equation_md(el))
        return
    for child in el:
        _walk_deep(child, parts, notes, links)


def _note_definitions(notes: list[str]) -> list[str]:
    """``[^n]: text`` lines for *notes*; a note's line breaks become indented
    continuation lines so a later ``write`` folds them back into the same definition
    (an unindented remainder would turn into body text and truncate the note)."""
    out: list[str] = []
    for i, note in enumerate(notes, 1):
        first, *rest = note.split("\n")
        out.append(f"[^{i}]: {first}")
        out.extend(f"    {ln.strip()}" for ln in rest if ln.strip())
    return out


def _note_text(footnote_el) -> str:
    """A footnote's note text (its subList paragraphs, auto-number excluded)."""
    sub = footnote_el.find(f"{{{_HP}}}subList")
    if sub is None:
        return ""
    paras = [_p_text(p, []).strip() for p in sub.findall(f"{{{_HP}}}p")]
    return " ".join(t for t in paras if t)


def _paragraph_text(paragraph, notes: list[str] | None = None) -> str:
    """All text content of *paragraph*, runs concatenated. v1 = no emphasis."""
    text = _p_text(paragraph.element, notes if notes is not None else []).strip()
    if text.startswith("$\\hwp{") and text.endswith("}$") and text.count("$\\hwp{") == 1:
        return f"${text}$"  # a paragraph that is only an equation → display block
    return text


# --------------------------------------------------------------------------- #
# emitters
# --------------------------------------------------------------------------- #
def _emit_paragraph(lines: list[str], role: str, level: int, text: str) -> None:
    if not text:
        return
    if role == "HEADING":
        lines.append(f"{'#' * max(1, min(level, 6))} {text}")
    elif role == "BULLET":
        lines.append(f"{'  ' * (max(1, level) - 1)}* {text}")
    elif role == "ORDERED":
        lines.append(f"{'  ' * (max(1, level) - 1)}1. {text}")
    else:
        lines.append(text)
    lines.append("")  # blank between blocks


#: a 주)/출처)/자료) note line — the same test ``write`` uses to lift note lines
#: below a table into the table's merged note row
_NOTE_RE = re.compile(r"^\s*<?\s*(주|출처|자료)\s*[>)\].:]")
#: ``write`` joins several note lines into one cell paragraph with two spaces
_NOTE_SPLIT_RE = re.compile(r"\s{2,}(?=<?\s*(?:주|출처|자료)\s*[>)\].:])")


def _caption_text(cap_el, autonum: dict | None) -> str:
    """A caption's visible text, its ``<hp:autoNum>`` as the number Hangul shows.

    Without the number the framing reads ``<표 1- >`` — the autonum used to vanish
    and the gap around it stayed (#143)."""
    paras: list[str] = []
    for p in cap_el.iter(f"{{{_HP}}}p"):
        parts: list[str] = []
        for run in p.findall(f"{{{_HP}}}run"):
            for child in run:
                if _local(child) == "t":
                    parts.append(_t_text(child))
                elif _local(child) == "ctrl":
                    for an in child.iter(f"{{{_HP}}}autoNum"):
                        value = autonum.get(an) if autonum else None
                        parts.append(str(value if value is not None else an.get("num", "")))
        if text := re.sub(r"\s+", " ", "".join(parts)).strip():
            paras.append(text)
    return " ".join(paras)


def _note_row(tbl, col_cnt: int, notes: list[str] | None = None) -> list[str] | None:
    """The table's trailing note row as note lines, or None when it has none.

    ``write`` closes a table with one merged, hidden-bordered note/source cell and
    keeps it even when empty (an empty one returns ``[]``). A merged last row whose
    every paragraph is a 주)/출처)/자료) line is that row too — it comes back as the
    note lines under the table, the Markdown ``write`` reads it from (#143)."""
    rows = tbl.findall(f"{{{_HP}}}tr")
    if len(rows) < 2:
        return None
    tcs = rows[-1].findall(f"{{{_HP}}}tc")
    if len(tcs) != 1:
        return None
    span = tcs[0].find(f"{{{_HP}}}cellSpan")
    if col_cnt > 1 and (span is None or int(span.get("colSpan") or 1) < col_cnt):
        return None
    sub = tcs[0].find(f"{{{_HP}}}subList")
    paras = sub.findall(f"{{{_HP}}}p") if sub is not None else []

    def read(sink: list[str]) -> list[str]:
        texts = [t for p in paras if (t := _p_text(p, sink, deep=True).strip())]
        return [part.strip() for t in texts for part in _NOTE_SPLIT_RE.split(t)]

    # detection reads into a scratch list; with *notes* (after the data rows are
    # read, so references stay in document order) a footnote in the row is counted
    note_lines = read([])
    if not note_lines:
        return []
    if not all(_NOTE_RE.match(t) for t in note_lines):
        return None
    return read(notes) if notes is not None else note_lines


def _emit_table(
    lines: list[str], tbl, notes: list[str] | None = None, *, autonum: dict | None = None
) -> None:
    """Render an HWPX table as a rectangular Markdown pipe table.

    Merged cells are flattened — every position covered by a ``<hp:cellSpan>`` is
    filled with the same value, so the resulting grid is strictly rectangular.
    The first row becomes the Markdown header (Markdown requires one). A trailing
    note row (see :func:`_note_row`) is not a data row: an empty one is dropped, a
    filled one comes out as note lines under the table.
    """
    notes = notes if notes is not None else []
    row_cnt = int(tbl.get("rowCnt") or 0)
    col_cnt = int(tbl.get("colCnt") or 0)
    if row_cnt == 0 or col_cnt == 0:
        return

    # caption (above the table)
    cap_el = tbl.find(f"{{{_HP}}}caption")
    if cap_el is None and tbl.get("numberingType") == "PICTURE":
        cap_el = figure_caption_el(tbl)  # a figure without its image, titled by a box
    if cap_el is not None:
        if cap_el.tag == f"{{{_HP}}}rect":
            paras = cap_el.iter(f"{{{_HP}}}p")
            cap_text = " ".join(t for p in paras if (t := _p_text(p, []).strip()))
        else:
            cap_text = _caption_text(cap_el, autonum)
        if cap_text:
            lines.append(cap_text)
            lines.append("")

    note_lines = _note_row(tbl, col_cnt)
    if note_lines is not None:
        row_cnt -= 1  # the note row isn't part of the grid

    grid: list[list[str]] = [[""] * col_cnt for _ in range(row_cnt)]
    for tr in tbl.findall(f"{{{_HP}}}tr"):
        for tc in tr.findall(f"{{{_HP}}}tc"):
            addr = tc.find(f"{{{_HP}}}cellAddr")
            span = tc.find(f"{{{_HP}}}cellSpan")
            row = int(addr.get("rowAddr") or 0) if addr is not None else 0
            if row >= row_cnt:  # the note row: read below, after the data rows
                continue
            col = int(addr.get("colAddr") or 0) if addr is not None else 0
            rs = int(span.get("rowSpan") or 1) if span is not None else 1
            cs = int(span.get("colSpan") or 1) if span is not None else 1
            sub = tc.find(f"{{{_HP}}}subList")
            text = ""
            if sub is not None:
                cell_paras: list[str] = []
                for p in sub.findall(f"{{{_HP}}}p"):
                    paragraph_text = _p_text(p, notes, deep=True).strip()
                    if paragraph_text:
                        cell_paras.append(paragraph_text)
                # Markdown pipe cells are single-line; preserve paragraph breaks
                # with a soft `<br>` so multi-paragraph cells stay readable
                text = "<br>".join(cell_paras)
            # pipe-table cells can't carry literal `|` or newlines; an inline
            # <hp:lineBreak/> within a cell also becomes a soft `<br>`
            # (`|` inside $…$ math stays: write reads math spans before splitting)
            text = "".join(
                t.replace("|", r"\|") if kind is None
                else (f"$${t}$$" if kind == "display" else f"${t}$")
                for t, kind in math_pieces(text)
            ).replace("\n", "<br>")
            for dr in range(rs):
                for dc in range(cs):
                    if row + dr < row_cnt and col + dc < col_cnt:
                        grid[row + dr][col + dc] = text

    def row_md(row: list[str]) -> str:
        return "| " + " | ".join(row) + " |"

    lines.append(row_md(grid[0]))
    lines.append("|" + "|".join(["---"] * col_cnt) + "|")
    for row in grid[1:]:
        lines.append(row_md(row))
    if note_lines:  # re-read with the real footnote list, after the data cells
        lines.extend(_note_row(tbl, col_cnt, notes) or [])
    lines.append("")


def _emit_figure(lines: list[str], tbl, pic, notes: list[str]) -> None:
    """A ``write`` figure table as ``![title](path){#id}`` + its note lines.

    The inverse of the figure path in ``write``: the caption minus its ``[그림 …]``
    framing is the alt text (links in it come back as ``[text](url)``), the path and
    ``{#id}`` come from the picture's alt text, and each paragraph of the lower cell
    is one 출처/주 line directly under the image line.
    """
    cap = figure_caption_el(tbl)
    title = " ".join(
        _p_text(p, notes, deep=True).strip() for p in cap.iter(f"{{{_HP}}}p")
    ).strip() if cap is not None else ""
    title = FIGURE_FRAMING_RE.sub("", title, count=1).strip()
    # every picture in the first cell, left to right (#96): the first carries the
    # title, the rest are `![](path)`, and the {#id} anchor closes the line
    first = tbl.find(f"{{{_HP}}}tr/{{{_HP}}}tc")
    pics = [
        q for q in (first.iter(f"{{{_HP}}}pic") if first is not None else [pic])
        if q.find(f"{{{_HC}}}img") is not None
    ] or [pic]
    label = None
    tokens = []
    for n, q in enumerate(pics):
        path, lab = figure_source(q)
        label = label or lab
        path = path or ""
        if any(c.isspace() for c in path) or ")" in path:
            path = f"<{path}>"
        tokens.append(f"![{title if n == 0 else ''}]({path})")
    anchor = f"{{#{label}}}" if label else ""
    lines.append(" ".join(tokens) + anchor)
    rows = tbl.findall(f"{{{_HP}}}tr")
    for tr in rows[1:]:
        for p in tr.iter(f"{{{_HP}}}p"):
            text = _p_text(p, notes, deep=True).strip()
            if text:
                lines.append(text)
    lines.append("")


# --------------------------------------------------------------------------- #
# whitespace tidy — at most one blank line between blocks
# --------------------------------------------------------------------------- #
def _tidy(text: str) -> str:
    out: list[str] = []
    blank = 0
    for line in text.splitlines():
        if line.strip():
            out.append(line)
            blank = 0
        else:
            blank += 1
            if blank == 1:
                out.append("")
    return "\n".join(out).strip() + "\n"
