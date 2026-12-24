"""Author content into a type-1 template by mapping Markdown to its styles.

The AI writes Markdown; we map each block to the template's own styles via
:func:`hwp_agent.ops.styles.role_map` and add paragraphs that reuse those style
ids — so outline numbering and fonts come from the template (we never synthesize
numbering). Heading `#`→`HEADING_1`, `##`→`HEADING_2`, …; bullets →
`BULLET_n`; plain text → `BODY`.

Headings get **contextual spacing**: one blank paragraph sized to the heading's
own level is inserted above it, except when it hugs its parent (a heading directly
under a shallower one, with no author blank line). A single fixed style margin
can't express this, so the gap is a real per-heading paragraph; an author blank
line forces a gap, and tightly-packed Markdown is filled by the structural rule.

Content is inserted at a ``{{body}}`` / ``{{appendix}}`` marker paragraph when
present (the marker is consumed on fill), else appended to the last section —
and in that case a warning names the section it landed in, because house
templates often reserve one section per part (front matter, body, references)
with its own running heads.
``AI:INSTRUCTION``-styled paragraphs are read by
:func:`read_instructions` and stripped on fill. Inline ``**bold**``/``*italic*`` is
currently flattened to text (run-level styling is a later refinement).
"""

from __future__ import annotations

import copy
import re
import shutil
from collections import Counter
from dataclasses import dataclass, field
from math import ceil
from pathlib import Path

from hwpx.document import HwpxDocument
from lxml import etree as ET

from . import _hwpx_compat as _hc
from . import determinism as _det
from .docsave import save_document
from .equation import equation_run_xml, latex_to_hwp, math_pieces, unescape_dollars
from .figures import (
    FIGURE_FRAMING_RE,
    FigureBlock,
    add_bin_image,
    aligned_para_pr,
    body_height,
    borderless_fill,
    box_fill,
    centered_para_pr,
    is_figure_table,
    load_image,
    parse_figure_line,
    picture_xml,
    rebase_figure_paths,
)
from .form import extract_placeholders
from .links import (
    _escape_xml,
    link_inner_xml,
    link_pieces,
    link_run_xml,
    mask_escapes,
    rendered_text,
    should_left_align,
    unmask_escapes,
)
from .report_parts import (
    fill_summary_form,
    find_summary_form,
    format_references,
    pop_summary_table,
    reference_headers,
)
from .styles import INSTRUCTION, bullet_glyph_name, read_style_system, role_map
from .tablewidth import CHAR_W, fit_columns, wrapped_lines
from .template import (
    FIGURE_TOKEN_RE,
    INSERTION_MARKERS,
    RESIDUAL_TOKEN_RE,
    TABLE_TOKEN_RE,
)

#: tokens marking where authored content is inserted (each on a paragraph of its
#: own); the marker paragraph is consumed (removed) on fill. A full report has
#: several parts, each in its own section with its own running heads: ``{{summary}}``
#: (요약), ``{{intro}}`` (들어가며), ``{{body}}`` (main body), ``{{references}}``
#: (참고문헌), ``{{appendix}}`` (부록). Ordered as they appear front-to-back.
SUMMARY_MARKER = "{{summary}}"
INTRO_MARKER = "{{intro}}"
BODY_MARKER = "{{body}}"
REFERENCES_MARKER = "{{references}}"
APPENDIX_MARKER = "{{appendix}}"

#: a table whose caption carries a ``{{table…}}`` token (e.g. ``{{table}}``,
#: ``{{table_template}}``) is the format reference for generated tables.
_TABLE_TOKEN_RE = TABLE_TOKEN_RE
_FIGURE_TOKEN_RE = FIGURE_TOKEN_RE
_RESIDUAL_TOKEN_RE = RESIDUAL_TOKEN_RE

#: Minimal 1x1 white PNG bytes to replace Preview/PrvImage.png (69 bytes)
_MINIMAL_WHITE_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xff\xff?"
    b"\x00\x05\xfe\x02\xfe\r\xefF\xb8\x00\x00\x00\x00IEND\xaeB`\x82"
)
#: a table designated with an explicit sample modifier (e.g. ``{{table_template:sample}}``)
#: is a dummy format placeholder and is dropped after fill completes.
_TABLE_SAMPLE_RE = re.compile(
    r"\{\{\s*table[\w:-]*:(?:sample|drop|placeholder)\s*\}\}", re.IGNORECASE
)
_HP = "http://www.hancom.co.kr/hwpml/2011/paragraph"
_HH = "http://www.hancom.co.kr/hwpml/2011/head"
_HC = "http://www.hancom.co.kr/hwpml/2011/core"
_HS = "http://www.hancom.co.kr/hwpml/2011/section"
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET_RE = re.compile(r"^(\s*)[-*]\s+(.*)$")
_BULLET_CHARS = r"[-*+■□▣◼￭▪◾●○⦁•◦–—―−·ㆍ]"
_LITERAL_BULLET_RE = re.compile(rf"^(\s*)({_BULLET_CHARS})\s+(.*)$")
# a thematic break / horizontal rule: 3+ of -, *, or _ (optionally spaced), alone
# on a line. No pipes, so it never clashes with a `|---|` table delimiter.
_RULE_RE = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")
# manual section numbering at the START of a heading — stripped so the template's
# outline auto-numbering supplies it (we never synthesize numbers). Conservative:
# a bare integer is only numbering with a delimiter ("1." yes, "2024 결산" no), and
# a bare letter needs a sub-number ("A-1" yes, "A형" no), so real titles survive.
_HEADING_NUM_RE = re.compile(
    r"""^\s*(?:
        부록\s*[0-9A-Za-z가-힣]+            # 부록 A / 부록 1 / 부록 가
      | 제?\s*\d+\s*[편장절관항]              # 제1장 / 1장 / 2절
      | [0-9]+(?:\s*[.\-]\s*[0-9]+)+         # 1.1 / 1-2 / 1.1.1  (multi-level)
      | [0-9]+\s*[.)]                        # 1. / 1)            (delimited single)
      | [A-Za-z](?:\s*[.\-]\s*[0-9]+)+       # A-1 / A.1 / B-2
      | [IVXⅠ-Ⅻ]+\s*[.)]                     # Ⅱ. / III)          (roman, delimited)
    )\s*[.)\]:：\-]*\s+(?=\S)""",
    re.VERBOSE,
)
_INLINE_RE = re.compile(r"\*\*(.+?)\*\*|(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)")
_ORDERED_RE = re.compile(r"^(\s*)\d+[.)]\s+(.*)$")
# a table note/source line: 주) / 주: / <주> / 출처) / 자료: …
_NOTE_RE = re.compile(r"^\s*<?\s*(주|출처|자료)\s*[>)\].:]")
# a unit line above a table: (단위: 명) — not its caption (#14)
_UNIT_RE = re.compile(r"^\s*[(（]\s*단위\s*[:：].*[)）]\s*$")
# a line break inside a table cell (#12); an escaped `\<br>` is masked before this runs
_BR_RE = re.compile(r"\s*<br\s*/?>\s*", re.IGNORECASE)
# HTML comments are stripped from the source before parsing. Authors use
# `<!-- … -->` to comment-out drafts / TODOs / earlier sections; they shouldn't
# leak into the rendered output. Supports inline and block (multi-line) forms.
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
# caption placeholder for the chapter number (cross-refs don't work in captions).
# Optional inline value forces it: {{chapter_number=3}} / {{chapter = 가}} → group 1.
_CHAPTER_TOKEN_RE = re.compile(
    r"\{\{\s*chapter\w*\s*(?:=\s*([^}]*?))?\s*\}\}", re.IGNORECASE
)
# a leading caption framing the author may have typed into the Markdown
# (`<표 부록-1> 신뢰도 등급` / `[그림 Ⅰ-3] 추세`). The template's autonum supplies
# the framing on its own — typing it produces a doubled "<표 N> <표 N>" prefix,
# so we strip it. Both ASCII (< >) and fullwidth (〈 〉) angle brackets covered.
_CAPTION_FRAMING_RE = re.compile(
    r"^\s*(?:[<〈]\s*표\s*[^>〉]*[>〉]|\[\s*그림\s*[^\]]*\])\s*"
)
#: sentence-final full stops: a paragraph ending in one is prose, not a caption (#150)
_SENTENCE_END = (".", "。", "．")


def _is_caption_line(text: str) -> bool:
    """Whether a paragraph directly above a table may be its caption: a title, not
    a sentence. Typed ``<표 …>`` framing marks a caption whatever its ending."""
    text = text.strip()
    return bool(text) and (
        not text.endswith(_SENTENCE_END) or bool(_CAPTION_FRAMING_RE.match(text))
    )


# LaTeX-style cross-references: {label:id} declares an id on the table whose
# caption it sits in (the token is stripped from the rendered caption); {ref:id}
# anywhere resolves to that table's autonum text (e.g. "표 부록-3"). Single-brace
# so they never clash with the template's double-brace tokens. v1 is static
# substitution at fill time — Hangul's own autonum still renders the caption, so
# the substitution assumes the "표 {chapter}-{N}" convention. See
# skills/hwp-agent/references/write.md.
# chapter label read from a numbered chapter title (`Ⅲ. …` → "Ⅲ", `3장 …`/`3. …`
# → "3", `부록 A` → "부록A", bare `부록` → "부록") for per-chapter caption numbers (#92).
_CHAPTER_LABEL_RE = re.compile(
    r"""^\s*(?:
        (?P<app>부록)(?:\s*(?P<appid>[0-9A-Za-z가-힣]+))?(?=\s|$|[.)\]:：-])
      | 제?\s*(?P<ko>\d+)\s*장
      | (?P<num>[IVXⅠ-Ⅻ]+|\d+)\s*[.)]
    )""",
    re.VERBOSE,
)


def chapter_label_of(title: str) -> str | None:
    """The chapter label a H1 title's literal number spells, else None."""
    m = _CHAPTER_LABEL_RE.match(title or "")
    if not m:
        return None
    if m.group("app"):
        return "부록" + (m.group("appid") or "")
    return m.group("ko") or m.group("num")


_LABEL_RE = re.compile(r"\{label:([^{}\s]+)\}")
_REF_RE = re.compile(r"\{ref:([^{}\s]+)\}")


@dataclass
class Block:
    kind: str  # "heading" | "paragraph" | "bullet" | "ordered" | "rule"
    level: int  # heading level 1-6, list nesting 1+, 0 for paragraph/rule
    text: str  # raw inline text (** / * markers kept; segmented at fill time)
    blank_before: int = 0  # blank lines that preceded this block in the Markdown
    raw_text: str = ""  # headings: title before number stripping (see Q: literal ladders)
    # paragraphs: the physical lines joined into ``text``
    src_lines: list[str] = field(default_factory=list, repr=False, compare=False)


@dataclass
class Segment:
    text: str
    bold: bool = False
    italic: bool = False


@dataclass
class TableBlock:
    """A simple (rectangular) Markdown pipe table."""

    # rows[0] is the header when has_header is True; a ``<br>`` in a cell is a "\n"
    rows: list[list[str]]
    aligns: list[str]  # "left" | "center" | "right" per column
    has_header: bool = True
    caption: str | None = None  # title line directly above the table
    note: str | None = None  # 주)/출처) line(s) below the table
    unit: str | None = None  # "(단위: …)" line above the table
    blank_before: int = 0  # blank lines that preceded this block in the Markdown
    # per-chapter numbering (#92): when ``number`` is set the caption gets a literal
    # "<표 {chapter}-{number}>" (Hangul's autoNum never resets per chapter)
    chapter: str | None = None
    number: int | None = None
    caption_label: str | None = None  # "표 Ⅱ-1" — literal label when the format has no caption

    @property
    def n_rows(self) -> int:
        return len(self.rows)

    @property
    def n_cols(self) -> int:
        return max((len(r) for r in self.rows), default=0)


@dataclass
class AuthorResult:
    placed: int = 0
    unmapped_roles: list[str] = field(default_factory=list)
    instructions_removed: int = 0
    inserted_at_marker: bool = False  # False = appended (no {{body}} marker found)
    target_section: int = -1  # index of the section the content went into
    links: int = 0  # hyperlink fields created ([text](url) / bare URLs)
    equations: int = 0  # equation objects created ($…$ / $$…$$)
    figures: int = 0  # figure tables created (![alt](path))
    warnings: list[str] = field(default_factory=list)
    #: references per footnote ``(id, text)`` — a build adds them up over its parts
    footnote_uses: Counter = field(default_factory=Counter)
    meta: dict | None = None  # cover/colophon fill summary (report_meta.MetaResult)
    toc: dict | None = None  # 목차 fill summary (build / write, toc.TocResult.summary)
    toc_page_slots: bool = False  # a brief whose 차례 page numbers are still blank

    def as_dict(self) -> dict:
        return {
            "placed": self.placed,
            "unmapped_roles": self.unmapped_roles,
            "instructions_removed": self.instructions_removed,
            "inserted_at_marker": self.inserted_at_marker,
            "target_section": self.target_section,
            "links": self.links,
            "equations": self.equations,
            "figures": self.figures,
            "warnings": self.warnings,
            "meta": self.meta,
            "toc": self.toc,
        }


def _mask_math(text: str) -> tuple[str, list[str]]:
    """Replace ``$…$`` / ``$$…$$`` spans with private-use placeholders so ``*`` /
    ``**`` inside math aren't read as emphasis (issue #5)."""
    spans: list[str] = []
    out: list[str] = []
    for t, kind in math_pieces(text):
        if kind is None:
            out.append(t)
        else:
            out.append(f"\ue000{len(spans)}\ue001")
            spans.append(f"$${t}$$" if kind == "display" else f"${t}$")
    return "".join(out), spans


def _unmask_math(text: str, spans: list[str]) -> str:
    if not spans:
        return text
    return re.sub("\ue000(\\d+)\ue001", lambda m: spans[int(m.group(1))], text)


def inline_segments(text: str) -> list[Segment]:
    """Split inline ``**bold**`` / ``*italic*`` runs from plain text.

    Math spans (``$…$``) are opaque here — they stay verbatim inside a segment and
    become equation objects at emit time."""
    text = mask_escapes(text)
    text, spans = _mask_math(text)
    segments: list[Segment] = []
    pos = 0
    for m in _INLINE_RE.finditer(text):
        if m.start() > pos:
            segments.append(Segment(text[pos : m.start()]))
        if m.group(1) is not None:
            segments.append(Segment(m.group(1), bold=True))
        else:
            segments.append(Segment(m.group(2), italic=True))
        pos = m.end()
    if pos < len(text):
        segments.append(Segment(text[pos:]))
    segments = segments or [Segment(text)]
    for seg in segments:
        seg.text = _unmask_math(seg.text, spans)
    return segments


def plain_text(text: str) -> str:
    """Inline text with emphasis markers removed."""
    return "".join(s.text for s in inline_segments(text))


#: a Markdown footnote reference ``[^id]`` (id = no whitespace/``]``) and its
#: definition line ``[^id]: text`` (pandoc/GFM). The reference is replaced in place
#: by a Hangul footnote control; the definition line is removed from the body.
_FOOTNOTE_REF_RE = re.compile(r"\[\^([^\]\s]+)\]")
_FOOTNOTE_DEF_RE = re.compile(r"^\[\^([^\]\s]+)\]:[ \t]?(.*)$")


def extract_footnote_defs(
    markdown: str, *, math: bool = True
) -> tuple[str, dict[str, str]]:
    """Split ``[^id]: text`` definition lines out of *markdown*.

    Returns ``(body_markdown_without_definitions, {id: text})``. A definition's
    continuation lines (indented, non-blank) are folded into one note text, matching
    pandoc. The ``[^id]`` references stay in the body text — they are turned into
    footnote controls at run-emit time, each looked up in the returned map."""
    markdown = mask_escapes(markdown, math=math)
    defs: dict[str, str] = {}
    out: list[str] = []
    lines = markdown.split("\n")
    i = 0
    while i < len(lines):
        m = _FOOTNOTE_DEF_RE.match(lines[i])
        if not m:
            out.append(lines[i])
            i += 1
            continue
        fid, text = m.group(1), m.group(2).strip()
        i += 1
        while i < len(lines) and lines[i].strip() and lines[i][:1] in (" ", "\t"):
            text = f"{text} {lines[i].strip()}".strip()
            i += 1
        defs[fid] = text  # a later redefinition wins (last-one, like pandoc warns)
    return "\n".join(out), defs


def _repeated_footnotes_warning(uses: Counter) -> list[str]:
    """One warning naming the footnotes referenced more than once (#11): each
    reference makes its own note, so the text repeats and later numbers shift."""
    repeated = [f"[^{fid}] ×{n}" for (fid, _), n in uses.items() if n > 1]
    if not repeated:
        return []
    return [
        "footnote(s) referenced more than once — each reference made its own note with "
        "the same text: " + ", ".join(repeated)
    ]


def _xml_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _count_footnotes(doc: HwpxDocument) -> int:
    """How many footnote controls already exist in the document (any section)."""
    return sum(
        len(s.element.findall(f".//{{{_HP}}}footNote")) for s in doc.sections
    )


def _section_has_footnote_pr(section) -> bool:
    return section.element.find(f".//{{{_HP}}}footNotePr") is not None


def _footnote_style(
    doc: HwpxDocument, infos: dict, body_style: str | None, body_para
) -> tuple[str | None, object, object]:
    """Resolve (styleIDRef, paraPrIDRef, charPrIDRef) for footnote-note paragraphs.

    Prefer a template style named like 「각주」/footnote (JRI_각주, 각주1, …); fall back
    to the BODY style when the template has none (issue #23). The char is read off the
    chosen style so the note text matches the template's footnote font."""
    fn_sid = body_style
    for i in infos.values():
        name = (i.name or "").lower()
        if "각주" in (i.name or "") or "footnote" in name:
            fn_sid = i.style_id
            break
    fn_para = body_para
    fn_char = None
    if fn_sid is not None:
        info = infos.get(fn_sid)
        if info is not None and info.para_pr_id is not None:
            fn_para = info.para_pr_id
        try:
            fn_char = doc.styles.get(fn_sid).char_pr_id_ref
        except Exception:
            fn_char = None
    return fn_sid, fn_para, fn_char


#: Hangul's default footnote number format (used when the section has no footNotePr)
_DEFAULT_FN_FORMAT = {
    "type": "DIGIT", "userChar": "", "prefixChar": "", "suffixChar": ")", "supscript": "0",
}


def _section_footnote_format(section) -> dict[str, str]:
    """The section's ``<hp:footNotePr><hp:autoNumFormat>`` attributes (numbering
    type, user char, decorations, superscript), else Hangul's default ``1)``."""
    fmt = section.element.find(f".//{{{_HP}}}footNotePr/{{{_HP}}}autoNumFormat")
    return dict(fmt.attrib) if fmt is not None else dict(_DEFAULT_FN_FORMAT)


def _build_footnote_run(
    number: int, inst_id: int, text: str,
    fn_sid: str | None, fn_para, fn_char, body_char,
    num_format: dict[str, str] | None = None,
    *,
    links: bool = False,
    link_char=None,
):
    """Build a body ``<hp:run>`` carrying a footnote control with *text* as its note.

    The reference mark is a ``<hp:ctrl><hp:footNote>`` whose ``<hp:subList>`` holds one
    note paragraph (footnote style + autoNum); Hangul renumbers continuously on open,
    so the stored *number* is just a seed. No ``<hp:linesegarray>`` is emitted — Hangul
    (and rhwp) lay the note out from the text.

    *num_format* is the section's footnote ``autoNumFormat`` (Roman, circled, user
    char, decorations, superscript …), copied so the note number matches the
    template's own footnote settings instead of a hard-coded ``1)``.

    With *links*, ``[표시](url)`` / bare URLs in the note become hyperlink fields
    (issue #27), each in its own run (in *link_char*, else the note char); text
    without links yields the same single run as before."""
    from lxml import etree

    def attr(v):
        return "" if v is None else str(v)

    fmt = num_format or _DEFAULT_FN_FORMAT
    fmt_attrs = "".join(f' {k}="{_xml_escape(attr(v))}"' for k, v in fmt.items())
    suffix = fmt.get("suffixChar") or ""
    # footNote@suffixChar is the decoration's code point (")" → 41), as Hangul writes it
    fn_suffix = f' suffixChar="{ord(suffix[0])}"' if suffix else ""
    run_char = f' charPrIDRef="{attr(body_char)}"' if body_char is not None else ""
    p_char = f' charPrIDRef="{attr(fn_char)}"' if fn_char is not None else ""
    pieces = link_pieces(text) if links else [(text, None)]
    first = ""
    if pieces and pieces[0][1] is None:
        first, pieces = pieces[0][0], pieces[1:]
    l_char = link_char if link_char is not None else fn_char
    l_attr = f' charPrIDRef="{attr(l_char)}"' if l_char is not None else ""
    rest = "".join(
        f"<hp:run{l_attr}>{link_inner_xml(unmask_escapes(t), u)}</hp:run>" if u is not None
        else f"<hp:run{p_char}><hp:t>{_xml_escape(unmask_escapes(t))}</hp:t></hp:run>"
        for t, u in pieces
    )
    xml = (
        f'<hp:run xmlns:hp="{_HP}"{run_char}>'
        f'<hp:ctrl><hp:footNote number="{number}"{fn_suffix} instId="{inst_id}">'
        f'<hp:subList id="" textDirection="HORIZONTAL" lineWrap="BREAK" vertAlign="TOP" '
        f'linkListIDRef="0" linkListNextIDRef="0" textWidth="0" textHeight="0" '
        f'hasTextRef="0" hasNumRef="0">'
        f'<hp:p id="0" paraPrIDRef="{attr(fn_para)}" styleIDRef="{attr(fn_sid)}" '
        f'pageBreak="0" columnBreak="0" merged="0">'
        f'<hp:run{p_char}>'
        f'<hp:ctrl><hp:autoNum num="{number}" numType="FOOTNOTE">'
        f"<hp:autoNumFormat{fmt_attrs}/></hp:autoNum></hp:ctrl>"
        f"<hp:t>{_xml_escape(unmask_escapes(first))}</hp:t></hp:run>{rest}"
        f"</hp:p></hp:subList></hp:footNote></hp:ctrl></hp:run>"
    )
    return etree.fromstring(xml)


def _split_table_row(line: str) -> list[str]:
    """Split a pipe-table row into trimmed cells (outer pipes optional).

    A ``|`` inside ``$…$`` math (``\\left| x \\right|``) is part of the formula,
    not a column break."""
    line = mask_escapes(line)
    s, spans = _mask_math(line.strip())
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [_unmask_math(c.strip(), spans) for c in s.split("|")]


def _cell_breaks(cell: str) -> str:
    """*cell* with each ``<br>`` as a newline: one paragraph per line (#12).

    A ``**bold**`` / ``*italic*`` span across a break is closed and reopened, so the
    per-line emphasis parser doesn't leave its asterisks in the text. Math is opaque,
    and ``* 항목<br>* 항목`` is a list typed in the cell, not emphasis."""
    if not _BR_RE.search(cell):
        return cell
    cell, spans = _mask_math(cell)

    def reopen(m: re.Match) -> str:
        mark, inner = ("**", m.group(1)) if m.group(1) is not None else ("*", m.group(2))
        if inner != inner.strip():
            return m.group(0)
        return "<br>".join(f"{mark}{t}{mark}" if t else "" for t in _BR_RE.split(inner))

    return _unmask_math(_BR_RE.sub("\n", _INLINE_RE.sub(reopen, cell)), spans)


def _take_note_lines(lines: list[str], i: int) -> tuple[str | None, int]:
    """The 주)/출처)/자료) lines from ``lines[i]`` on, one blank line allowed before
    each (#14), and the index after the last one."""
    notes: list[str] = []
    while True:
        j = i + 1 if i < len(lines) and not lines[i].strip() else i
        if j >= len(lines) or not _NOTE_RE.match(lines[j]):
            return "\n".join(notes) or None, i
        notes.append(lines[j].strip())
        i = j + 1


def _delimiter_aligns(line: str) -> list[str] | None:
    """Return per-column alignments if *line* is a GFM table delimiter, else None."""
    cells = _split_table_row(line)
    aligns = []
    for c in cells:
        if not re.fullmatch(r":?-+:?", c):
            return None
        aligns.append(
            "center" if c.startswith(":") and c.endswith(":")
            else "right" if c.endswith(":")
            else "left"
        )
    return aligns or None


def _resolve_cross_refs(
    blocks: list, chapter: str | None, warnings: list[str], *, figure_start: int = 0,
    per_chapter: bool = False,
    lead_chapter: str | None = None,
    table_serial: bool = False,
    table_start: int = 0,
    figure_serial: bool = False,
) -> None:
    """Resolve `{label:id}` / `{ref:id}` cross-references across the block list.

    Figures (:class:`FigureBlock`) have their **own** sequence, separate from tables
    (issue #31): the 1×2 table a figure is built as never takes a table number. Each
    gets ``display = "그림 {chapter}-{N}"`` (``"그림 N"`` without a chapter), counted
    after *figure_start* figures already in the document, and a ``{#fig_X}`` anchor
    registers that text so ``{ref:fig_X}`` resolves to it. The caption is built from
    the same ``display``, so caption and reference always agree.

    Every :class:`TableBlock` is numbered in document order (1-based). A
    ``{label:id}`` in a table's caption registers that table's autonum text
    (``"표 {chapter}-{N}"``, or ``"표 N"`` if no chapter is set) under *id* and
    is stripped from the rendered caption; ``{ref:id}`` anywhere (prose, cells,
    captions, notes) is substituted with the looked-up text. This is **static**
    substitution at fill time — Hangul still autonumbers the caption itself, so
    we assume the standard "표 {chapter}-{N}" format. Duplicate labels and
    unresolved refs are surfaced as warnings; unresolved refs keep the token so
    the issue is visible in the output.
    """
    labels: dict[str, str] = {}
    table_seq = table_start if table_serial else 0
    figure_seq = figure_start
    if per_chapter and lead_chapter:
        chapter = lead_chapter  # content before the first H1 (brief chapter parts)
    fmt = (
        (lambda n: f"표 {chapter}-{n}") if chapter and not table_serial else (lambda n: f"표 {n}")
    )
    fig_fmt = (
        (lambda n: f"그림 {chapter}-{n}") if chapter and not figure_serial
        else (lambda n: f"그림 {n}")
    )
    for b in blocks:
        if per_chapter and isinstance(b, Block) and b.kind == "heading" and b.level == 1:
            # a new H1 restarts both sequences; a numberless one (요약·참고문헌) has
            # no chapter, so its captions read "표 N" / "그림 N" and don't count as 장
            chapter = chapter_label_of(b.raw_text or b.text)
            if not figure_serial:
                figure_seq = 0
                fig_fmt = (
                    (lambda n, c=chapter: f"그림 {c}-{n}") if chapter
                    else (lambda n: f"그림 {n}")
                )
            if not table_serial:
                table_seq = 0
                fmt = (lambda n, c=chapter: f"표 {c}-{n}") if chapter else (lambda n: f"표 {n}")
        if isinstance(b, TableBlock) and _is_summary_box(b):
            continue  # unnumbered (numberingType NONE): takes no table number
        if isinstance(b, TableBlock) and table_serial:
            b.chapter = None  # "<표 N>": one sequence through the document
            b.number = table_seq + 1
        elif isinstance(b, TableBlock) and per_chapter:
            b.chapter = chapter
            b.number = table_seq + 1
        if isinstance(b, FigureBlock):
            figure_seq += 1
            b.display = fig_fmt(figure_seq)
            if b.label:
                if b.label in labels:
                    warnings.append(f"duplicate {{#{b.label}}}; first wins")
                else:
                    labels[b.label] = b.display
        elif isinstance(b, TableBlock) and b.caption:
            table_seq += 1
            b.caption_label = fmt(table_seq)
            for lid in _LABEL_RE.findall(b.caption):
                if lid in labels:
                    warnings.append(f"duplicate {{label:{lid}}}; first wins")
                else:
                    labels[lid] = fmt(table_seq)
            b.caption = _LABEL_RE.sub("", b.caption).strip()
        elif isinstance(b, TableBlock) and not table_serial:
            # still numbered even without caption (Hangul's autoNum counts it); a
            # literal serial counts titled tables only, as the published brief does
            table_seq += 1

    unresolved: list[str] = []

    def resolve(text: str | None) -> str | None:
        if not text or "{ref:" not in text:
            return text

        def sub(m: re.Match) -> str:
            lid = m.group(1)
            if lid in labels:
                return labels[lid]
            if lid not in unresolved:
                unresolved.append(lid)
            return m.group(0)

        return _REF_RE.sub(sub, text)

    for b in blocks:
        if isinstance(b, FigureBlock):
            b.alt = resolve(b.alt) or b.alt
            b.caption = resolve(b.caption) if b.caption is not None else None
            b.note = resolve(b.note)
        elif isinstance(b, TableBlock):
            b.caption = resolve(b.caption)
            b.note = resolve(b.note)
            b.unit = resolve(b.unit)
            b.rows = [[resolve(c) or "" for c in r] for r in b.rows]
        else:
            b.text = resolve(b.text) or b.text
            if b.raw_text:
                b.raw_text = resolve(b.raw_text) or b.raw_text
    if unresolved:
        warnings.append(f"unresolved {{ref:…}}: {', '.join(unresolved)}")


def _strip_heading_number(text: str) -> str:
    """Drop manual section numbering from the front of a heading title.

    The template's heading styles auto-number (outline numbering), so a number
    typed into the Markdown ("## 부록 A: …", "### A-1 …", "## 1.1 …") would double
    up. We strip it, but never empty the heading — if nothing remains, keep the
    original (e.g. a bare "부록" or "1 서론" with no delimiter is left untouched).
    """
    stripped = _HEADING_NUM_RE.sub("", text, count=1).strip()
    return stripped or text


def _heading_render_text(block: Block, info) -> str:
    """Heading text to render when *block* lands on the style described by *info*.

    Outline styles auto-number, so the number-stripped title is used. A plain
    (non-OUTLINE) heading style — a normalized flat template's literal ladder,
    where Ⅰ./1./1) are typed text — has nothing to re-supply a stripped number,
    so the author's literal title is kept.
    """
    if block.kind != "heading" or not block.raw_text:
        return block.text
    if info is not None and info.heading_type == "OUTLINE":
        return block.text
    return block.raw_text


def _bullet_render_text(block: Block, role: str, info) -> str:
    """Bullet text to render when *block* lands on the style described by *info*.

    A BULLET-defined style renders its glyph itself. A plain style laddered as
    ``AI:BULLET_n`` (glyph-named manual bullet head — JI 관행) carries its marker
    as literal text, so the glyph from the style name is re-supplied here. A plain
    style with no glyph in its name gets "-" from level 2 down (#14): house briefs
    type it by hand, and without it the item reads as a paragraph of level 1.
    """
    if block.kind != "bullet" or not role.startswith("BULLET_"):
        return block.text
    if info is None or info.heading_type != "NONE":
        return block.text
    glyph = bullet_glyph_name(info.name)
    if glyph is None and int(role.rsplit("_", 1)[1]) >= 2:
        glyph = "-"
    if not glyph or block.text.startswith(f"{glyph} "):  # typed by hand / extracted
        return block.text
    return f"{glyph} {block.text}"


def parse_markdown(
    markdown: str, *, math: bool = True, literal_bullets: bool = False
) -> list[Block | TableBlock | FigureBlock]:
    """Parse Markdown into headings, paragraphs, bullets, ordered lists, and tables.

    With *math*, a ``$$ … $$`` block standing alone (one line or spread over
    several) becomes a ``"math"`` block holding the LaTeX source (issue #5).

    Inline ``**bold**`` / ``*italic*`` markers are kept in ``Block.text`` and
    resolved into runs at fill time via :func:`inline_segments`. Pipe tables
    (header row + ``|---|`` delimiter + body rows) become :class:`TableBlock`.

    An image on a line of its own (``![alt](path){#fig_X}``) becomes a
    :class:`FigureBlock`; the 주)/출처)/자료) lines under it are its note (they go in
    the figure's lower cell, like a table's note row).
    """
    markdown = mask_escapes(markdown, math=math)
    markdown = _HTML_COMMENT_RE.sub("", markdown)
    blocks: list[Block | TableBlock | FigureBlock] = []
    para: list[str] = []
    pending_blanks = 0  # blank lines seen since the last emitted block

    def emit(block: Block | TableBlock | FigureBlock) -> None:
        # stamp the run of blank lines that preceded this block, then consume it —
        # so a blank line before a heading attaches to that heading (see fill_from_
        # markdown's contextual spacing rule).
        nonlocal pending_blanks
        block.blank_before = pending_blanks
        pending_blanks = 0
        blocks.append(block)

    def flush() -> None:
        if para:
            emit(Block("paragraph", 0, " ".join(para), src_lines=list(para)))
            para.clear()

    def pop_line_above(accept) -> str | None:
        """Take the physical line right above (one blank line allowed) if *accept*
        likes it; prose lines above it in the same paragraph stay a paragraph."""
        nonlocal pending_blanks
        if para:
            return para.pop().strip() if accept(para[-1]) else None
        prev = blocks[-1] if blocks else None
        if (
            not isinstance(prev, Block) or prev.kind != "paragraph"
            or pending_blanks > 1 or not accept(prev.src_lines[-1])
        ):
            return None
        line = prev.src_lines.pop().strip()
        if prev.src_lines:
            prev.text = " ".join(prev.src_lines)
            pending_blanks = 0
        else:
            blocks.pop()
            pending_blanks = prev.blank_before  # inherit the spacing above
        return line

    bullet_re = _LITERAL_BULLET_RE if literal_bullets else _BULLET_RE
    lines = markdown.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].rstrip()
        # GFM pipe table: a header line with '|', then a delimiter row
        if (
            "|" in line
            and i + 1 < len(lines)
            and (aligns := _delimiter_aligns(lines[i + 1]))
        ):
            # caption = the line directly above the table; allow at most one blank
            # line between caption and table (common academic-Markdown style).
            # A line ending in a full stop is a body sentence, not a title (#150):
            # it stays prose and the table goes captionless. 음슴체 body lines are
            # `*` bullets, never paragraph blocks, so they are not candidates at all.
            # A "(단위: …)" line on either side of the caption is the table's unit (#14).
            unit = pop_line_above(_UNIT_RE.match)
            caption = pop_line_above(_is_caption_line)
            if unit is None:
                unit = pop_line_above(_UNIT_RE.match)
            flush()
            header = [_cell_breaks(c) for c in _split_table_row(line)]
            rows = [header]
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                rows.append([_cell_breaks(c) for c in _split_table_row(lines[i])])
                i += 1
            note, i = _take_note_lines(lines, i)
            aligns += ["left"] * (len(header) - len(aligns))
            emit(
                TableBlock(
                    rows=rows,
                    aligns=aligns[: len(header)],
                    caption=caption,
                    note=note,
                    unit=unit,
                )
            )
            continue
        if math and line.strip().startswith("$$"):
            latex = _display_math(lines, i)
            if latex is not None:
                flush()
                src, i = latex
                emit(Block("math", 0, src))
                continue
        if (fig := parse_figure_line(line)) is not None:
            i += 1
            # a "[그림 …] 제목" *physical line* directly above the image (one blank
            # line allowed) is its caption, not a body paragraph (#110) — like a
            # table's caption line. Looked at before the paragraph buffer is joined,
            # so prose around the caption line is never swallowed or missed.
            cap_line = pop_line_above(FIGURE_FRAMING_RE.match)
            flush()  # whatever prose came before the caption line
            if cap_line is not None:
                fig.caption = FIGURE_FRAMING_RE.sub("", cap_line, count=1).strip()
            # consecutive image lines (no blank between) are one figure (#96)
            while i < len(lines) and (nxt := parse_figure_line(lines[i])) is not None:
                fig.absorb(nxt)
                i += 1
            fig.note, i = _take_note_lines(lines, i)
            emit(fig)
            continue
        if not line.strip():
            flush()
            pending_blanks += 1
        elif _RULE_RE.match(line):
            flush()
            emit(Block("rule", 0, ""))
        elif m := _HEADING_RE.match(line):
            flush()
            title = m.group(2).strip()
            emit(
                Block(
                    "heading",
                    len(m.group(1)),
                    _strip_heading_number(title),
                    raw_text=title,
                )
            )
        elif m := _ORDERED_RE.match(line):
            flush()
            level = len(m.group(1).expandtabs(2)) // 2 + 1
            emit(Block("ordered", level, m.group(2).strip()))
        elif m := bullet_re.match(line):
            flush()
            level = len(m.group(1).expandtabs(2)) // 2 + 1
            if literal_bullets:
                item_text = m.group(3).strip()
                raw_text = f"{m.group(2)} {item_text}"
                emit(Block("bullet", level, item_text, raw_text=raw_text))
            else:
                emit(Block("bullet", level, m.group(2).strip()))
        else:
            para.append(line.strip())
        i += 1
    flush()
    return blocks


def _display_math(lines: list[str], i: int) -> tuple[str, int] | None:
    """A ``$$`` display block starting at line *i*: ``(latex, next_line_index)``, or
    None when the line is not a standalone display block (e.g. ``$$a$$ and text``)."""
    first = lines[i].strip()[2:]
    if "$$" in first:  # one line: $$ … $$ with nothing after
        body, _, tail = first.partition("$$")
        if tail.strip() or not body.strip():
            return None
        return body.strip(), i + 1
    buf = [first]
    j = i + 1
    while j < len(lines):
        ln = lines[j].rstrip()
        if "$$" in ln:
            body, _, tail = ln.partition("$$")
            if tail.strip():
                return None
            buf.append(body)
            return "\n".join(buf).strip(), j + 1
        if not ln.strip():  # a blank line ends the paragraph — unclosed $$
            return None
        buf.append(ln)
        j += 1
    return None


@dataclass
class Zone:
    """Per-row-band cell format: edge-aware border fills + the cell content style."""

    left_bf: str | None = None  # first-column cell border fill
    mid_bf: str | None = None  # interior cell border fill
    right_bf: str | None = None  # last-column cell border fill
    style: str | None = None  # cell paragraph styleIDRef (e.g. JRI_표내용)
    para: str | None = None  # cell paragraph paraPrIDRef
    char: str | None = None  # cell run charPrIDRef
    height: str | None = None  # cellSz height (tight, like the template)
    vert_align: str | None = None  # subList vertAlign (e.g. TOP, so text hugs the top)
    margin: dict | None = None  # cellMargin attrs

    def border(self, col: int, ncols: int) -> str | None:
        if col == 0:
            return self.left_bf
        if col == ncols - 1:
            return self.right_bf
        return self.mid_bf


@dataclass
class TableFormat:
    """Format borrowed from a template table, applied to generated tables.

    Border fills are position-aware (left/interior/right columns) per row band —
    header, interior body, and the last body row (which carries the thick bottom).
    Content styles (styleIDRef / para / char) come from the reference's cells so a
    generated table reuses e.g. the JRI_표내용 style instead of falling back to Normal.
    """

    table_border_fill: str | None = None
    header: Zone = field(default_factory=Zone)
    first_body: Zone = field(default_factory=Zone)  # row under header (pairs its double rule)
    body: Zone = field(default_factory=Zone)  # interior body rows (thin top/bottom)
    last: Zone = field(default_factory=Zone)  # last body row (thick bottom)
    note: Zone | None = None  # trailing note/source row (hidden borders)


def _cell_attrs(tc):
    sub = tc.find(f"{{{_HP}}}subList")
    p = sub.find(f"{{{_HP}}}p") if sub is not None else None
    run = p.find(f"{{{_HP}}}run") if p is not None else None
    return (
        tc.get("borderFillIDRef"),
        p.get("styleIDRef") if p is not None else None,
        p.get("paraPrIDRef") if p is not None else None,
        run.get("charPrIDRef") if run is not None else None,
    )


def _zone(tr) -> Zone:
    """Read a Zone from a row: edge border fills, content style, and geometry."""
    cells = tr.findall(f"{{{_HP}}}tc")
    if not cells:
        return Zone()
    left_bf, style, para, char = _cell_attrs(cells[0])
    mid_bf = _cell_attrs(cells[1])[0] if len(cells) > 2 else left_bf
    right_bf = _cell_attrs(cells[-1])[0]
    # geometry (tight height + alignment + margins) from the representative cell
    sz = cells[0].find(f"{{{_HP}}}cellSz")
    sub = cells[0].find(f"{{{_HP}}}subList")
    mg = cells[0].find(f"{{{_HP}}}cellMargin")
    return Zone(
        left_bf, mid_bf, right_bf, style, para, char,
        height=sz.get("height") if sz is not None else None,
        vert_align=sub.get("vertAlign") if sub is not None else None,
        margin=dict(mg.attrib) if mg is not None else None,
    )


def _is_header_row(tr) -> bool:
    """A header row = its first cell carries header="1" (handles complex headers)."""
    cells = tr.findall(f"{{{_HP}}}tc")
    return bool(cells) and cells[0].get("header") == "1"


def _char_height_lookup(doc: HwpxDocument):
    """Return ``charPrIDRef -> height`` (1/100 pt) from the document header."""
    try:
        cps = _hc.char_properties(_hc.first_header(doc))
    except Exception:
        cps = None

    def height(char_id) -> int | None:
        if cps is None or char_id is None:
            return None
        el = cps.find(f"{{{_HH}}}charPr[@id='{char_id}']")
        v = el.get("height") if el is not None else None
        return int(v) if v and v.isdigit() else None

    return height


def _glyph_width_lookup(doc: HwpxDocument):
    """Return ``charPrIDRef -> width of one CJK glyph`` (HWPUNIT): the letter height
    narrowed by its 장평 (ratio) and 자간 (spacing), both percentages of it."""
    height = _char_height_lookup(doc)
    try:
        cps = _hc.char_properties(_hc.first_header(doc))
    except Exception:
        cps = None

    def width(char_id) -> int:
        h = height(char_id)
        if not h:
            return CHAR_W
        el = cps.find(f"{{{_HH}}}charPr[@id='{char_id}']")
        pct = 0
        for tag, default in (("ratio", 100), ("spacing", 0)):
            node = el.find(f"{{{_HH}}}{tag}")
            pct += int(node.get("hangul", default)) if node is not None else default
        return max(1, h * pct // 100)

    return width


def _line_pitch(doc: HwpxDocument, para_id, letter: int) -> int:
    """Height of one more line in a paragraph of *para_id* set in *letter*-high type."""
    try:
        pps = _hc.para_properties(_hc.first_header(doc))
        el = pps.find(f"{{{_HH}}}paraPr[@id='{para_id}']")
        sp = next(e for e in el.iter(f"{{{_HH}}}lineSpacing") if e.get("type") == "PERCENT")
        return letter * int(sp.get("value")) // 100
    except Exception:
        return int(letter * 1.4)


def _table_format(tbl, char_height=None) -> TableFormat:
    """Read header / body / last-row zones from a reference table.

    *char_height* (``charPrIDRef -> height`` in 1/100 pt, optional) lets the body-row
    seed be checked against one line of the body font — see :func:`_body_row_seed`.
    """
    rows = tbl.findall(f"{{{_HP}}}tr")
    fmt = TableFormat(table_border_fill=tbl.get("borderFillIDRef"))
    if not rows:
        return fmt

    # header band = leading rows whose cells are marked header="1" (more explicit
    # than "row 0"; headers are sometimes multi-row). Only the band's *bottom* rule
    # matters for the separator, so use the last header row's zone.
    h = 0
    while h < len(rows) and _is_header_row(rows[h]):
        h += 1
    h = h or 1  # fall back to one header row if none are marked
    fmt.header = _zone(rows[h - 1])
    # body rows = every non-header row. A trailing note/source row (e.g. a JRI_각주
    # row) is the *trailing* row whose content style differs from the body style —
    # compared against the body style, NOT the header, because a template's header
    # and body cells frequently use different styles (e.g. 표제목 14 vs 표내용 8); the
    # old header-relative test misread every body row as a note row and collapsed the
    # whole table to the header look.
    body_rows = [_zone(tr) for tr in rows[h:]]
    note_rows = []
    body_style = next((z.style for z in body_rows if z.style), None)
    while len(body_rows) > 1 and body_style and body_rows[-1].style not in (body_style, None):
        note_rows.insert(0, body_rows.pop())
    if body_rows:
        fmt.first_body = body_rows[0]  # top double rule pairs the header's bottom
        fmt.last = body_rows[-1]  # thick bottom
        # an interior row (neither first nor last) has thin top/bottom; fall back to
        # the first body row when the reference has too few rows to have an interior.
        fmt.body = body_rows[1] if len(body_rows) >= 3 else body_rows[0]
        # Height for every generated body row = a *single-line* seed, NOT this
        # template's saved body-row height. A template whose sample table has a
        # multi-line data row stores a tall cellSz on it (issue #21: 9935 ≈ 35mm);
        # copying that onto every generated row bloats short rows. Hangul treats
        # cellSz height as a minimum and grows a cell to fit on open, so a tight seed
        # is safe (a tall one is not — it can't shrink). See _body_row_seed.
        line = _line_height_estimate(fmt.body, char_height)
        tight = _body_row_seed(fmt.header, body_rows, line)
        if tight is not None:
            fmt.first_body.height = fmt.last.height = fmt.body.height = tight
    else:
        fmt.first_body = fmt.body = fmt.last = fmt.header
    if note_rows:
        fmt.note = note_rows[-1]
    return fmt


def _line_height_estimate(zone: Zone, char_height) -> int | None:
    """One text line of *zone*'s content style, as a cellSz height (HWPUNIT).

    Font height (charPr ``height``, 1/100 pt ≈ HWPUNIT) × 1.6 (Hangul's default 160%
    line spacing) + the cell's top/bottom margins. Coarse, but enough to tell a
    one-line row from a saved multi-line one. ``None`` when the font size is unknown.
    """
    if char_height is None or zone.char is None:
        return None
    h = char_height(zone.char)
    if not h:
        return None
    margin = zone.margin or {}
    pad = sum(int(margin.get(k, "0") or 0) for k in ("top", "bottom"))
    return int(h * 1.6) + pad


def _body_row_seed(header: Zone, body_rows: list[Zone], line: int | None) -> str | None:
    """Single-line height seed for generated body rows.

    * The template's tightest body row is used as-is when it's about one line of the
      body font (≤ 1.5 lines) — the designer's own row height (bundled: 2183).
    * When every body row is clearly multi-line (issue #21: 9935), fall back to the
      header row **only if it can hold a body line**, else to the line estimate — a
      header with a smaller font/shorter row would clip body text in rhwp (which,
      unlike Hangul, doesn't grow cells), so it must not seed the body by itself.
    * Without a font size, the previous rule (tightest of header + body) applies.
    """
    body_min = _tight_row_height(body_rows)
    if line is None:
        return _tight_row_height([header, *body_rows])
    if body_min is not None and int(body_min) <= line * 1.5:
        return body_min
    head = _tight_row_height([header])
    if head is not None and line <= int(head) and (body_min is None or int(head) < int(body_min)):
        return head
    return str(max(line, CHAR_W))


def _tight_row_height(zones: list[Zone]) -> str | None:
    """Smallest text-capable ``cellSz`` height among *zones* — a single-line proxy.

    Rows shorter than one CJK glyph (``CHAR_W``) can't hold a line of text — they are
    layout spacers (form-style reference tables carry 382/665 rows between content
    rows). Seeding from one would clip even a single line in rhwp, so they're skipped.
    """
    heights = []
    for z in zones:
        if z.height and z.height.isdigit() and int(z.height) >= CHAR_W:
            heights.append(int(z.height))
    return str(min(heights)) if heights else None


def _caption_text(tbl_element) -> str:
    cap = tbl_element.find(f"{{{_HP}}}caption")
    return "".join(t.text or "" for t in cap.iter(f"{{{_HP}}}t")) if cap is not None else ""


def _find_reference_table(doc: HwpxDocument, caption_pattern: re.Pattern | None = None):
    """Find the *live* table element whose format generated tables copy.

    A table whose **caption** carries a ``{{table…}}`` token is the designated
    reference (templates often have many decorative tables, so the author marks
    the standard one); a ``caption_pattern`` (from ``--table-template``) matches a
    caption by text instead, so the reference survives a prior ``author`` run that
    consumed the token. Otherwise the first table in the document is used. Returns
    ``(tbl_element, section, designated)`` — a live element from the section tree
    so edits (token stripping) persist on save.
    """
    first = first_section = None
    for section in doc.sections:
        for tbl in section.element.iter(f"{{{_HP}}}tbl"):
            caption = _caption_text(tbl)
            # a 1×1 captionless box (정책이슈브리프 summary box) is a callout, not a
            # data-table format: never the fallback reference for generated tables
            if first is None and not (
                not caption
                and len(tbl.findall(f"{{{_HP}}}tr")) == 1
                and len(tbl.find(f"{{{_HP}}}tr").findall(f"{{{_HP}}}tc")) == 1
            ):
                first, first_section = tbl, section
            if _TABLE_TOKEN_RE.search(caption) or (
                caption_pattern is not None and caption_pattern.search(caption)
            ):
                return tbl, section, True
    return first, first_section, False


def _strip_table_token(tbl_element) -> None:
    """Remove the ``{{table…}}`` designation token from a table's caption text."""
    cap = tbl_element.find(f"{{{_HP}}}caption")
    if cap is None:
        return
    for t in cap.iter(f"{{{_HP}}}t"):
        if t.text and _TABLE_TOKEN_RE.search(t.text):
            # remove only the token; keep caption framing like a closing ">"
            t.text = _TABLE_TOKEN_RE.sub("", t.text).rstrip()


def _is_neutralized_reference_table(tbl_element) -> bool:
    """Return True if *tbl_element* is a neutralized format reference table.

    Such a table was created solely to preserve house styles in stripped templates:
      - Header row cells are either blank or standard placeholders ('구분', '항목', '내용').
      - All non-header (data and note) cells are completely empty.
    """
    trs = tbl_element.findall(f"{{{_HP}}}tr")
    if not trs:
        return False
    generic_headers = {"", "구분", "항목", "내용"}
    for ri, tr in enumerate(trs):
        for tc in tr.findall(f"{{{_HP}}}tc"):
            text = "".join(t.text or "" for t in tc.iter(f"{{{_HP}}}t")).strip()
            is_header = tc.get("header") == "1" or ri == 0
            if is_header:
                if text not in generic_headers:
                    return False
            else:
                if text:
                    return False
    return True


def _is_sample_reference_table(tbl_element) -> bool:
    """Return True if *tbl_element* is a dummy format-reference table marked for dropping.

    To protect user-defined reference tables (e.g. empty form tables with {{table_template}}),
    a table is dropped on fill completion only when BOTH:
      1. Its caption carries an explicit sample modifier (e.g. ``{{table_template:sample}}``).
      2. Its cells contain only generic placeholders ('구분', '항목', '내용') and blank body cells.
    """
    if not _TABLE_SAMPLE_RE.search(_caption_text(tbl_element)):
        return False
    return _is_neutralized_reference_table(tbl_element)


def _find_top_sec_paragraph(el):
    """Find the top-level section paragraph enclosing *el*, or *el* itself if it is one."""
    cur = el
    while cur is not None:
        parent = cur.getparent()
        if parent is not None and parent.tag == f"{{{_HS}}}sec":
            return cur if cur.tag == f"{{{_HP}}}p" else None
        cur = parent
    return None


def _remove_top_paragraph_safely(p, section) -> None:
    """Remove *p* from *section*, preserving any <hp:secPr> if present."""
    if p.find(f".//{{{_HP}}}secPr") is not None:
        # Paragraph carries section property: keep the secPr run, strip other children
        for child in list(p):
            if child.tag != f"{{{_HP}}}run" or child.find(f"{{{_HP}}}secPr") is None:
                p.remove(child)
    else:
        parent = p.getparent()
        if parent is not None:
            parent.remove(p)
    section.mark_dirty()


def _drop_reference_tables(doc: HwpxDocument) -> int:
    """Drop format-reference and dummy template tables from the document.

    Any table designated with {{table_template}} (with or without a modifier like :sample)
    was used solely as a styling reference and must not survive in the final output.
    """
    dropped = 0
    top_ps_to_drop = []
    for section in doc.sections:
        for tbl in list(section.element.iter(f"{{{_HP}}}tbl")):
            cap_txt = _caption_text(tbl)
            if _TABLE_TOKEN_RE.search(cap_txt) or _is_sample_reference_table(tbl):
                tp = _find_top_sec_paragraph(tbl)
                if tp is not None and tp not in [item[1] for item in top_ps_to_drop]:
                    top_ps_to_drop.append((section, tp))

    for section, p in top_ps_to_drop:
        _remove_top_paragraph_safely(p, section)
        dropped += 1
    return dropped


def _drop_sample_tables(doc: HwpxDocument) -> int:
    """Drop any dummy format reference tables from the document (kept for backwards compatibility).
    """
    return _drop_reference_tables(doc)


def _drop_figure_template_paragraphs(doc: HwpxDocument) -> int:
    """Remove {{figure_template}} reference paragraphs and unreferenced BinData."""
    dropped = 0
    top_ps_to_drop = []
    for section in doc.sections:
        for p in list(section.element.iter(f"{{{_HP}}}p")):
            text = "".join(p.itertext())
            if _FIGURE_TOKEN_RE.search(text):
                tp = _find_top_sec_paragraph(p)
                if tp is not None and tp not in [item[1] for item in top_ps_to_drop]:
                    top_ps_to_drop.append((section, tp))

    if not top_ps_to_drop:
        return 0

    dropped_refs: set[str] = set()
    for section, p in top_ps_to_drop:
        for img in p.iter(f"{{{_HC}}}img"):
            bid = img.get("binaryItemIDRef")
            if bid:
                dropped_refs.add(bid)
        _remove_top_paragraph_safely(p, section)
        dropped += 1

    remaining_refs: set[str] = set()
    for section in doc.sections:
        for el in section.element.iter():
            bid = el.get("binaryItemIDRef")
            if bid:
                remaining_refs.add(bid)

    try:
        for h in doc.oxml.headers:
            el = h.element
            if el is not None:
                for sub in el.iter():
                    bid = sub.get("binaryItemIDRef")
                    if bid:
                        remaining_refs.add(bid)
    except Exception:
        pass

    try:
        for mp in doc.oxml.master_pages:
            el = mp.element
            if el is not None:
                for sub in el.iter():
                    bid = sub.get("binaryItemIDRef")
                    if bid:
                        remaining_refs.add(bid)
    except Exception:
        pass

    unreferenced = dropped_refs - remaining_refs
    if unreferenced:
        manifest_el = _hc.manifest_element(doc.package)
        if manifest_el is not None:
            for item in list(manifest_el):
                item_id = item.get("id")
                if item_id in unreferenced:
                    href = item.get("href")
                    doc.package.remove_manifest_item(item_id)
                    if href and doc.package.has_part(href):
                        doc.package.delete(href)

    return dropped


def _update_preview_parts(doc: HwpxDocument) -> None:
    """Rebuild the Preview parts from the output and drop the template's document info.

    Preview/PrvText.txt ← output body text, PrvImage.png ← a minimal PNG, and
    content.hpf's inherited fields are blanked (:func:`~.metadata.reset_package_metadata`).
    """
    lines = []
    total_len = 0
    max_chars = 2000
    for sec in doc.sections:
        for p in sec.paragraphs:
            txt = (p.text or "").strip()
            if txt:
                lines.append(txt)
                total_len += len(txt)
                if total_len >= max_chars:
                    break
        if total_len >= max_chars:
            break

    prv_text = "\r\n".join(lines)
    doc.package.set_part("Preview/PrvText.txt", prv_text.encode("utf-8"))
    doc.package.set_part("Preview/PrvImage.png", _MINIMAL_WHITE_PNG)
    # the template's own document info (author, subject, DRM trace, save dates)
    # describes the template file, not this document; report_meta sets title/creator
    # afterwards from meta.json / the first heading / --author (#120)
    from .metadata import reset_package_metadata

    reset_package_metadata(doc.package)


def _find_residual_tokens(doc: HwpxDocument) -> list[str]:
    """Find leftover {{...}} markers across document paragraphs and captions."""
    tokens = []
    for sec in doc.sections:
        for p in sec.element.iter(f"{{{_HP}}}p"):
            text = "".join(p.itertext())
            for match in _RESIDUAL_TOKEN_RE.findall(text):
                tokens.append(f"{{{{{match.strip()}}}}}")
    return tokens


class _CaptionParaAdapter:
    """Minimal paragraph adapter so :func:`add_runs` can append to a caption paragraph."""

    def __init__(self, p_el) -> None:
        self.element = p_el

    def add_run(self, text: str = "", *, char_pr_id_ref: str | None = None, **kwargs):
        from lxml import etree

        c_attr = f' charPrIDRef="{char_pr_id_ref}"' if char_pr_id_ref is not None else ""
        esc = _escape_xml(unmask_escapes(text))
        run = etree.fromstring(f'<hp:run xmlns:hp="{_HP}"{c_attr}><hp:t>{esc}</hp:t></hp:run>')
        self.element.append(run)
        return run


def _fill_caption_runs(
    cap_el,
    title: str,
    *,
    run_writer=None,
) -> None:
    """Populate *cap_el* with *title*, resolving Markdown links and inline styles.

    Keeps the caption framing (e.g. ``>`` or ``]``) on the last text node of the
    auto-number run, and appends runs for *title* via *run_writer* (an adapter to
    ``add_runs``). Shared between table captions and future figure captions (#31).
    When *run_writer* is None, falls back to setting plain text on the last text node.
    """
    texts = cap_el.findall(f".//{{{_HP}}}t")
    if not texts:
        return

    last = texts[-1].text or ""
    m = re.match(r"^([^\]>]*[>\]])", last)
    framing = m.group(1) if m else _TABLE_TOKEN_RE.sub("", last).rstrip()

    if not title:
        texts[-1].text = framing.strip()
        return

    if run_writer is None:
        texts[-1].text = unmask_escapes(f"{framing} {title}".strip())
        return

    texts[-1].text = f"{framing} " if framing else ""
    base_run = texts[-1].getparent()
    base_char = base_run.get("charPrIDRef") if base_run is not None else None
    p_el = base_run.getparent() if base_run is not None else cap_el.find(f".//{{{_HP}}}p")
    if p_el is None:
        texts[-1].text = unmask_escapes(f"{framing} {title}".strip())
        return

    lsa = p_el.find(f"{{{_HP}}}linesegarray")
    if lsa is not None:
        p_el.remove(lsa)
    adapter = _CaptionParaAdapter(p_el)
    run_writer(adapter, title, base_char)
    if lsa is not None:
        p_el.append(lsa)


def _clone_caption(
    ref_el, title: str, chapter: str | None, *, run_writer=None, number: int | None = None
):
    """Clone the reference table's caption (auto-number + 표제목 style) with *title*.

    The caption text is like "<표 {{chapter_number}}-" + autoNum + "> {title}". We
    substitute the chapter placeholder with *chapter* (the table auto-number stays an
    autoNum field), keep the framing, and set the title. Returns a detached caption
    element, or None when the reference has no caption.

    If the author typed the framing into the Markdown title (`<표 부록-1> 신뢰도
    등급`), the cloned framing would double it — so a leading `<표 …>` / `[그림 …]`
    on the title is stripped before substitution.
    """
    if title:
        title = _CAPTION_FRAMING_RE.sub("", title, count=1).lstrip()
    cap = ref_el.find(f"{{{_HP}}}caption")
    if cap is None:
        return None
    clone = copy.deepcopy(cap)
    texts = clone.findall(f".//{{{_HP}}}t")

    # chapter, in precedence order:
    #   {{chapter_number=3}} inline value (forced) > --chapter > "" ;
    # if no {{chapter…}} token but an explicit chapter is given, replace the chapter
    # token in a "표 X-" framing (X precedes the table auto-number): "[표 I-" -> "[표 Ⅲ-".
    has_token = any(t.text and _CHAPTER_TOKEN_RE.search(t.text) for t in texts)
    if has_token:
        def _chapter_sub(m: re.Match[str]) -> str:
            inline = m.group(1)
            return inline.strip() if inline is not None else (chapter or "")

        for t in texts:
            if t.text:
                t.text = _CHAPTER_TOKEN_RE.sub(_chapter_sub, t.text)
    elif chapter:
        for t in texts:
            if t.text and re.search(r"표\s*\S+\s*-\s*$", t.text):
                t.text = re.sub(r"(표\s*)\S+(\s*-\s*)$", rf"\g<1>{chapter}\g<2>", t.text)
                break

    if number is not None:
        _literalize_autonum(clone, number, chapter)

    _fill_caption_runs(clone, title, run_writer=run_writer)
    return clone


def _literalize_autonum(cap, number: int, chapter: str | None) -> None:
    """Replace the caption's table autoNum field with the literal *number* (#92).

    The number is appended to the text node before the field ("<표 Ⅲ-" → "<표 Ⅲ-2");
    without a chapter the dangling "-" is dropped ("<표 -" → "<표 2"), and a caption
    format with no chapter prefix gains one ("<표 " → "<표 Ⅲ-2").
    """
    for ctrl in list(cap.iter(f"{{{_HP}}}ctrl")):
        if ctrl.find(f"{{{_HP}}}autoNum") is None:
            continue
        prev = ctrl.getprevious()
        while prev is not None and prev.tag != f"{{{_HP}}}t":
            prev = prev.getprevious()
        if prev is None:
            prev = ET.Element(f"{{{_HP}}}t")
            prev.text = ""
            ctrl.addprevious(prev)
        txt = prev.text or ""
        if not chapter:
            txt = re.sub(r"(표\s*)[^\s<〈]*-\s*$", r"\1", txt)
        elif not re.search(r"-\s*$", txt):
            # the reference caption is "<표 " + autoNum with no chapter prefix
            txt = re.sub(r"(표\s*)$", rf"\g<1>{chapter}-", txt)
        prev.text = f"{txt}{number}"
        ctrl.getparent().remove(ctrl)
        break


#: a text box (``<hp:rect>``) whose text carries this token is the template's
#: table-title prototype (#82): the 정책이슈브리프 sets each table's "<표 n>" and title
#: in a side box in the left column instead of a caption. Inside the box
#: ``{{label}}`` takes "<표 Ⅱ-1>" and ``{{title}}`` the title.
TITLE_BOX_TOKEN = "{{table_title_box}}"
#: the label field written this way declares document-wide serial table numbers
#: ("<표 1>", "<표 2>" … across chapters, titled tables only) instead of "<표 Ⅱ-1>"
SERIAL_LABEL_TOKEN = "{{label:serial}}"
#: the same for a section (``##``) title (#82): the brief's left-column "01 / title"
#: box. ``{{num}}`` takes the two-digit section number (restarting each chapter).
H2_BOX_TOKEN = "{{h2_box}}"
_BOX_TOKENS = (TITLE_BOX_TOKEN, H2_BOX_TOKEN)
_TITLE_BOX_FIELDS = (SERIAL_LABEL_TOKEN, "{{label}}", "{{num}}", "{{title}}")



def _count_titled_tables(doc: HwpxDocument) -> int:
    """Tables already titled in *doc* (a filled title box or a caption), so a later
    part's serial table numbers continue from them."""
    n = 0
    for section in doc.sections:
        for tbl in section.element.iter(f"{{{_HP}}}tbl"):
            if tbl.get("numberingType") != "TABLE":
                continue
            prev = tbl.getprevious()
            if prev is not None and prev.tag == f"{{{_HP}}}rect":
                text = _rect_text(prev)
                if text.lstrip().startswith("<표") and "{{" not in text:
                    n += 1
                    continue
            cap = _caption_text(tbl)
            if cap.strip() and not _TABLE_TOKEN_RE.search(cap):
                n += 1
    return n


def _rect_text(rect) -> str:
    return "".join(t.text or "" for t in rect.iter(f"{{{_HP}}}t"))


def _find_title_box(doc: HwpxDocument, token: str = TITLE_BOX_TOKEN):
    """The template's text-box prototype marked with *token*
    (:data:`TITLE_BOX_TOKEN` or :data:`H2_BOX_TOKEN`), or None."""
    for section in doc.sections:
        for rect in section.element.iter(f"{{{_HP}}}rect"):
            if token in _rect_text(rect):
                return rect
    return None


def _drop_title_box_prototypes(doc: HwpxDocument) -> int:
    """Remove every table-title box prototype left in the document.

    The brief's prototype rides in the sample table's paragraph and usually goes with
    it (:func:`_drop_reference_tables`); one placed elsewhere is removed on its own,
    with its paragraph when the box was all that paragraph held.
    """
    dropped = 0
    for section in doc.sections:
        for rect in list(section.element.iter(f"{{{_HP}}}rect")):
            if not any(tok in _rect_text(rect) for tok in _BOX_TOKENS):
                continue
            run = rect.getparent()
            run.remove(rect)
            top = _find_top_sec_paragraph(run)
            if (
                top is not None
                and not "".join(t.text or "" for t in top.iter(f"{{{_HP}}}t")).strip()
                and not any(
                    c.tag not in (f"{{{_HP}}}t", f"{{{_HP}}}linesegarray")
                    for r in top.findall(f"{{{_HP}}}run") for c in r
                )
            ):
                _remove_top_paragraph_safely(top, section)
            section.mark_dirty()
            dropped += 1
    return dropped


def _box_line_metrics(p_el, char_height=None) -> tuple[int, int]:
    """(line pitch, glyph height) of a box paragraph, from its layout cache, else from
    its largest run font (*char_height*: charPr id → height) at 160%."""
    seg = p_el.find(f".//{{{_HP}}}lineseg")
    if seg is not None:
        size = int(seg.get("vertsize", "0") or 0)
        if size:
            return size + int(seg.get("spacing", "0") or 0), size
    if char_height is not None:
        sizes = [
            h for r in p_el.findall(f"{{{_HP}}}run")
            if (h := char_height(r.get("charPrIDRef")))
        ]
        if sizes:
            return int(max(sizes) * 1.6), max(sizes)
    return int(CHAR_W * 1.6), CHAR_W


#: closest a title box may come to the paper's left edge when it is widened (1 cm)
_BOX_MIN_LEFT = 2835


def _widen_box(rect, titles: list[str], glyph_width) -> None:
    """Widen the box prototype *rect* until no word of *titles* is cut (#16).

    The box grows to the left — its right edge faces the body text — and only when it
    is placed from the paper's left edge, at most to :data:`_BOX_MIN_LEFT`. All copies
    share the prototype's width, so the titles stay on one line down the page.
    """
    pos, sz = rect.find(f"{{{_HP}}}pos"), rect.find(f"{{{_HP}}}sz")
    host = next(
        (r for r in rect.iter(f"{{{_HP}}}run") if "{{title}}" in "".join(r.itertext())), None
    )
    if (
        host is None or pos is None or sz is None
        or pos.get("horzRelTo") != "PAPER" or pos.get("horzAlign") != "LEFT"
    ):
        return
    glyph = glyph_width(host.get("charPrIDRef"))
    need = max(
        (w for t in titles for line in _word_widths(t, glyph) for w in line), default=0
    )
    old, left = int(sz.get("width", "0")), int(pos.get("horzOffset", "0"))
    extra = min(need - old, left - _BOX_MIN_LEFT)
    if extra <= 0 or not old:
        return
    new = old + extra
    pos.set("horzOffset", str(left - extra))
    for el in (sz, rect.find(f"{{{_HP}}}curSz")):
        if el is not None:
            el.set("width", str(new))
    draw = rect.find(f"{{{_HP}}}drawText")
    if draw is not None and draw.get("lastWidth"):
        draw.set("lastWidth", str(new))
    rot = rect.find(f"{{{_HP}}}rotationInfo")
    if rot is not None:
        rot.set("centerX", str(new // 2))
    sca = rect.find(f".//{{{_HC}}}scaMatrix")
    if sca is not None:
        sca.set("e1", f"{float(sca.get('e1', '1')) * new / old:.6g}")


def _box_titles(blocks: list) -> tuple[list[str], list[str]]:
    """(section titles, table/figure titles) of *blocks*: what goes into the boxes."""
    heads = [
        b.text for b in blocks
        if isinstance(b, Block) and b.kind == "heading" and b.level == 2
    ]
    caps = [b.caption for b in blocks if isinstance(b, TableBlock) and b.caption]
    caps += [
        b.caption if b.caption is not None else b.alt
        for b in blocks if isinstance(b, FigureBlock)
    ]
    return heads, [_CAPTION_FRAMING_RE.sub("", c, count=1) for c in caps]


def _grow_box(rect, height: int) -> None:
    """Raise *rect*'s height to *height*, keeping its drawing matrix consistent."""
    sz, cur = rect.find(f"{{{_HP}}}sz"), rect.find(f"{{{_HP}}}curSz")
    if sz is None:
        return
    old = int((cur if cur is not None else sz).get("height", "0") or 0)
    if height <= old:
        return
    for el in (sz, cur):
        if el is not None:
            el.set("height", str(height))
    rot = rect.find(f"{{{_HP}}}rotationInfo")
    if rot is not None:
        rot.set("centerY", str(height // 2))
    sca = rect.find(f".//{{{_HC}}}scaMatrix")
    if sca is not None and old:
        sca.set("e5", f"{float(sca.get('e5', '1')) * height / old:.6g}")


def _title_box(proto, label: str, title: str, **kwargs):
    """:func:`_title_box_sized` without the text height."""
    return _title_box_sized(proto, label, title, **kwargs)[0]


def _title_box_sized(
    proto, label: str, title: str, *, shape_id: int, run_writer=None,
    label_token: str = "{{label}}", char_height=None,
):
    """A copy of the title-box *proto* filled with *label* and *title*.

    *label_token* is the field the label goes into: ``{{label}}`` /
    :data:`SERIAL_LABEL_TOKEN` (table title box) or ``{{num}}`` (section title box).

    Fresh ``id``/``instid``; every inner paragraph loses its ``linesegarray`` (Hangul
    lays the new text out on open); the box grows when the title needs more lines than
    the prototype holds (a fixed-height box clips its text).
    """
    box = copy.deepcopy(proto)
    box.set("id", str(shape_id))
    box.set("instid", str(shape_id ^ 0x5A5A5A5))
    if title:
        title = _CAPTION_FRAMING_RE.sub("", title, count=1).lstrip()
    paras = box.findall(f"{{{_HP}}}drawText/{{{_HP}}}subList/{{{_HP}}}p")
    width = int(
        (box.find(f"{{{_HP}}}drawText").get("lastWidth") if box.find(f"{{{_HP}}}drawText")
         is not None else None)
        or box.find(f"{{{_HP}}}sz").get("width", "0")
    )
    need = 0
    for p in paras:
        pitch, glyph = _box_line_metrics(p, char_height)
        lsa = p.find(f"{{{_HP}}}linesegarray")
        if lsa is not None:
            p.remove(lsa)
        texts = list(p.iter(f"{{{_HP}}}t"))
        whole = "".join(t.text or "" for t in texts)
        if "{{" in whole and any(
            tok in whole and not any(tok in (t.text or "") for t in texts)
            for tok in (*_BOX_TOKENS, *_TITLE_BOX_FIELDS)
        ):
            # a token split across text nodes (Hangul re-saving the prototype splits
            # runs): gather the paragraph's text into its first node
            texts[0].text = whole
            for t in texts[1:]:
                t.text = ""
        for t in texts:
            if t.text:
                for tok in _BOX_TOKENS:
                    t.text = t.text.replace(tok, "")
        content = ""
        if label_token in whole:
            for t in texts:
                if t.text and label_token in t.text:
                    t.text = t.text.replace(label_token, label)
            content += label
        if "{{title}}" in whole:
            host = next(t for t in texts if t.text and "{{title}}" in t.text)
            if run_writer is not None and title:
                # the title runs go where {{title}} was: text and nodes after it in
                # its run move to a run of the same char shape after the title
                before, after = host.text.split("{{title}}", 1)
                host.text = before
                run = host.getparent()
                tail = ET.Element(run.tag, dict(run.attrib))
                trailing = list(host.itersiblings())
                if after:
                    ET.SubElement(tail, f"{{{_HP}}}t").text = after
                for node in trailing:
                    tail.append(node)
                n_before = len(p)
                run_writer(_CaptionParaAdapter(p), title, run.get("charPrIDRef"))
                new_runs = list(p)[n_before:]
                anchor = run
                for r in [*new_runs, tail] if len(tail) else new_runs:
                    anchor.addnext(r)
                    anchor = r
            else:
                host.text = host.text.replace("{{title}}", unmask_escapes(title or ""))
            content += plain_text(title or "")
        if content or whole:
            lines = sum(
                wrapped_lines(words, ceil(_text_em(" ") * glyph), width)
                for words in _word_widths(content, glyph)
            ) if glyph else 1
            need += pitch * max(1, lines)
    _grow_box(box, need)
    return box, need


def _add_title_box(table_el, proto, label: str, title: str, *, run_writer=None) -> None:
    """Put a filled copy of the title box *proto* beside a table (or figure table).

    The box sits in the table's paragraph, anchored to it (vertRelTo PARA), so it
    starts level with the table whatever page the table lands on."""
    box = _title_box(
        proto, label, title, shape_id=int(table_el.get("id") or 0) + 1, run_writer=run_writer,
        label_token=(
            SERIAL_LABEL_TOKEN if SERIAL_LABEL_TOKEN in _rect_text(proto) else "{{label}}"
        ),
    )
    pos = box.find(f"{{{_HP}}}pos")
    if pos is not None:
        pos.set("vertRelTo", "PARA")
        pos.set("vertOffset", "0")
    table_el.addprevious(box)


def _write_lines(first_p, lines: list[str], char, text_writer=None) -> None:
    """Write *lines* into a cell, one paragraph each: the (emptied) first paragraph,
    then bare copies of it, so every line keeps its style and paragraph shape."""
    paras = [first_p]
    for _ in lines[1:]:
        extra = copy.deepcopy(first_p.element)
        for child in list(extra):
            extra.remove(child)
        extra.set("id", "0")
        paras[-1].element.addnext(extra)
        paras.append(_CaptionParaAdapter(extra))
    for para, line in zip(paras, lines, strict=True):
        if text_writer is not None:  # resolves [^id] footnote references
            text_writer(para, plain_text(line), char, char)
        else:
            para.add_run(unmask_escapes(plain_text(line)), char_pr_id_ref=char)


def _style_cell(
    cell, zone: Zone, col: int, ncols: int, text: str, text_writer=None,
    *, para_resolver=None,
) -> None:
    tc = cell.element
    if (bf := zone.border(col, ncols)) is not None:
        tc.set("borderFillIDRef", bf)
    # tight geometry from the template: short cell height + top alignment + margins
    # (add_table defaults are loose — height ~3600, vertAlign CENTER, margins 0).
    if zone.height is not None and (sz := tc.find(f"{{{_HP}}}cellSz")) is not None:
        sz.set("height", zone.height)
    sub = tc.find(f"{{{_HP}}}subList")
    if sub is not None and zone.vert_align is not None:
        sub.set("vertAlign", zone.vert_align)
    if zone.margin is not None and (mg := tc.find(f"{{{_HP}}}cellMargin")) is not None:
        for k, v in zone.margin.items():
            mg.set(k, v)
    cp = cell.paragraphs[0]
    if zone.style is not None:
        cp.style_id_ref = zone.style
    chosen_para = zone.para if zone.para is not None else cp.para_pr_id_ref
    if para_resolver is not None:
        chosen_para = para_resolver(chosen_para, text)
    if chosen_para is not None:
        cp.para_pr_id_ref = chosen_para
    cp.clear_text()
    # cell text is plain (no inline-bold variant): ensure_run_style ignores the cell
    # base size and would blow up the font, so cells keep their content char style.
    _write_lines(cp, text.split("\n"), zone.char, text_writer)


#: cell padding of every table write/build makes: python-hwpx 2.11's add_table wrote
#: 0 on all four sides, and the layouts (figure tables, data-table column fit, the
#: brief box which sets its own) were measured on that. python-hwpx 6.12+ writes
#: Hancom's 510/510/141/141 instead, so the value is spelled out here rather than
#: inherited from the library default.
TABLE_CELL_MARGIN = {"left": "0", "right": "0", "top": "0", "bottom": "0"}


def _add_paragraph(section, text: str = "", *, style_id_ref=None, **kwargs):
    """``section.add_paragraph`` that tags the paragraph with *style_id_ref* only.

    python-hwpx 7 dropped ``style_id_ref=``; its ``style=`` also applies the
    style's paragraph/character shapes, which would override the explicit
    ``para_pr_id_ref`` the writer chose. Set the style id on the result instead,
    as 2.11 did (#137).
    """
    p = section.add_paragraph(text, **kwargs)
    if style_id_ref is not None:
        p.style_id_ref = style_id_ref
    return p


def _add_table(doc, rows: int, cols: int, *, style_id_ref=None, **kwargs):
    """``doc.add_table`` with the cell padding pinned to :data:`TABLE_CELL_MARGIN`
    (the table's ``inMargin`` and each cell's ``cellMargin``) — not the library's
    default, which changed between python-hwpx versions.

    The margins also go in at creation (``in_margins``) so python-hwpx 7's minimum
    new-column width is computed from them, not from its 510 default (#138).
    *style_id_ref* tags the paragraph wrapping the table, as python-hwpx 2.11's
    argument of that name did (7's ``style=`` would also apply the style's shapes).
    """
    from hwpx.objects import CellMargins

    m = {k: int(v) for k, v in TABLE_CELL_MARGIN.items()}
    table = doc.add_table(rows, cols, in_margins=CellMargins(**m), **kwargs)
    tel = table.element
    if style_id_ref is not None:
        host = tel.getparent()
        while host is not None and host.tag != f"{{{_HP}}}p":
            host = host.getparent()
        if host is not None:
            host.set("styleIDRef", str(style_id_ref))
    for el in (tel.find(f"{{{_HP}}}inMargin"), *tel.iter(f"{{{_HP}}}cellMargin")):
        if el is not None:
            for k, v in TABLE_CELL_MARGIN.items():
                el.set(k, v)
    return table


def _text_width(section) -> int | None:
    """Text-column width = page width − left/right margins (HWPUNIT), from secPr."""
    page = section.element.find(f".//{{{_HP}}}pagePr")
    if page is None or not page.get("width"):
        return None
    margin = page.find(f"{{{_HP}}}margin")
    left = int(margin.get("left", "0")) if margin is not None else 0
    right = int(margin.get("right", "0")) if margin is not None else 0
    width = int(page.get("width")) - left - right
    return width if width > 0 else None


#: how much narrower than the text column a table beside a title box is (0.07 mm)
_BOX_TABLE_SLACK = 20


def _beside_box_width(text_width: int) -> int:
    """Width of a table sharing its paragraph with a title box (#15).

    The box is anchored in front of the table, which is set as a character. Hangul
    rounds the line down (34017 → 34016), so a table of the full column width did not
    fit behind the anchor and went to a second line: a blank line above every table,
    and at a page end the table moved on alone while its title and unit stayed."""
    return text_width - _BOX_TABLE_SLACK


def _fit_table_width(table_el, text_width: int) -> None:
    """Scale every cell width so each row fills *text_width*, preserving column ratios.

    ``add_table`` gives tables arbitrary absolute widths — a wide table overflows the
    text column, a narrow one falls short. Scale each ``<hp:cellSz width>`` by
    ``text_width / row_total`` and set the table's own ``<hp:sz width>``; rounding
    drift is absorbed into the last cell of each row so the row sums exactly.
    """
    sz = table_el.find(f"{{{_HP}}}sz")
    if sz is not None:
        sz.set("width", str(text_width))
    for tr in table_el.findall(f"{{{_HP}}}tr"):
        cell_szs = [tc.find(f"{{{_HP}}}cellSz") for tc in tr.findall(f"{{{_HP}}}tc")]
        cell_szs = [c for c in cell_szs if c is not None]
        if not cell_szs:
            continue
        total = sum(int(c.get("width", "0")) for c in cell_szs)
        if total <= 0:
            continue
        running = 0
        for c in cell_szs[:-1]:
            scaled = round(int(c.get("width", "0")) * text_width / total)
            c.set("width", str(scaled))
            running += scaled
        cell_szs[-1].set("width", str(text_width - running))  # drift → last cell


def _word_widths(text: str, glyph: int) -> list[list[int]]:
    """*text* as drawn, as word widths (HWPUNIT) per line."""
    text = _FOOTNOTE_REF_RE.sub("¹", rendered_text(plain_text(text)))
    return [[ceil(_text_em(w) * glyph) for w in ln.split()] for ln in text.split("\n")]


def _fit_table_width_by_content(
    table_el, block: TableBlock, text_width: int, glyphs: list[int], inset: int
) -> None:
    """Size columns so as few cells as possible fold (default), summing to *text_width*.

    Measured in each row's own letters (*glyphs*) with the cells' left+right *inset*
    (see :func:`~.tablewidth.fit_columns`, #18). Every row is still ``n_cols`` cells
    at this point (the note row is merged later), so one per-column width applies to
    all rows.
    """
    ncols = block.n_cols
    widths = fit_columns(
        [
            [_word_widths(row[c] if c < len(row) else "", g) for c in range(ncols)]
            for row, g in zip(block.rows, glyphs, strict=True)
        ],
        text_width, space=ceil(_text_em(" ") * max(glyphs)), inset=inset,
    )
    sz = table_el.find(f"{{{_HP}}}sz")
    if sz is not None:
        sz.set("width", str(text_width))
    for tr in table_el.findall(f"{{{_HP}}}tr"):
        for c, tc in enumerate(tr.findall(f"{{{_HP}}}tc")):
            csz = tc.find(f"{{{_HP}}}cellSz")
            if csz is not None:
                csz.set("width", str(widths[c]))


_CELL_LINE_SPACING_MAX = 140  # % — body spacing above this is too airy for table cells
_CELL_LINE_SPACING = 130  # % — what a cell paragraph is tightened to (#93)


def _tight_cell_para_pr(doc: HwpxDocument, base_para_pr_id, cache: dict[str, str]):
    """Variant of *base_para_pr_id* with percent line spacing tightened to 130% (#93).

    A generated table whose template has no table-only paragraph shape would inherit
    the body's 160-180% spacing in every cell and come out far taller than a house
    table. A paraPr at or below :data:`_CELL_LINE_SPACING_MAX` is returned unchanged.
    """
    if base_para_pr_id is None:
        return None
    key = str(base_para_pr_id)
    if key in cache:
        return cache[key]
    cache[key] = key
    try:
        header = _hc.first_header(doc)
        pps = _hc.para_properties(header)
        base_el = pps.find(f"{{{_HH}}}paraPr[@id='{key}']") if pps is not None else None
        if base_el is None:
            return key
        spacings = [
            e for e in base_el.iter(f"{{{_HH}}}lineSpacing")
            if e.get("type") == "PERCENT" and int(e.get("value", "0") or 0) > _CELL_LINE_SPACING_MAX
        ]
        if not spacings:
            return key
        next_id = str(max(
            (int(p.get("id")) for p in pps.findall(f"{{{_HH}}}paraPr") if (p.get("id") or "").isdigit()),
            default=-1,
        ) + 1)
        new_el = copy.deepcopy(base_el)
        new_el.set("id", next_id)
        for e in new_el.iter(f"{{{_HH}}}lineSpacing"):
            if e.get("type") == "PERCENT" and int(e.get("value", "0") or 0) > _CELL_LINE_SPACING_MAX:
                e.set("value", str(_CELL_LINE_SPACING))
        pps.append(new_el)
        pps.set("itemCnt", str(len(pps.findall(f"{{{_HH}}}paraPr"))))
        header.mark_dirty()
        cache[key] = next_id
        return next_id
    except Exception:
        return key


def _word_break_para_pr(doc: HwpxDocument, base_para_pr_id, cache: dict[str, str]):
    """Variant of *base_para_pr_id* that breaks lines between words only (#16).

    The value reads backwards: Hangul breaks a ``BREAK_WORD`` paragraph between words
    (어절) and a ``KEEP_WORD`` one between any two letters (글자) — checked in
    Hancom's own render, where the KEEP_WORD section box was the one cutting words."""
    if base_para_pr_id is None:
        return None
    key = str(base_para_pr_id)
    if key in cache:
        return cache[key]
    cache[key] = key
    header = _hc.first_header(doc)
    pps = _hc.para_properties(header)
    base = pps.find(f"{{{_HH}}}paraPr[@id='{key}']") if pps is not None else None
    if base is None:
        return key
    brk = base.find(f"{{{_HH}}}breakSetting")
    if brk is None or brk.get("breakNonLatinWord") == "BREAK_WORD":
        return key
    new = copy.deepcopy(base)
    all_pr = pps.findall(f"{{{_HH}}}paraPr")
    new_id = str(max(int(p.get("id")) for p in all_pr if (p.get("id") or "").isdigit()) + 1)
    new.set("id", new_id)
    new.find(f"{{{_HH}}}breakSetting").set("breakNonLatinWord", "BREAK_WORD")
    pps.append(new)
    pps.set("itemCnt", str(len(all_pr) + 1))
    header.mark_dirty()
    cache[key] = new_id
    return new_id


def _text_em(seg: str) -> float:
    """Rendered width of *seg* in ems: CJK/fullwidth = 1, ASCII/Latin ≈ 0.55 (#93)."""
    return sum(1.0 if ord(ch) >= 0x1100 else 0.55 for ch in seg)


def _wrapped_lines(seg: str, em_per_line: float) -> int:
    """Lines *seg* needs when glyphs are placed greedily (unused line-end space is
    lost, so 19 CJK glyphs in a 9.5-em line take 3 lines, not 2) (#93)."""
    lines, used = 1, 0.0
    for ch in seg:
        w = 1.0 if ord(ch) >= 0x1100 else 0.55
        if used + w > em_per_line + 1e-9 and used > 0:
            lines += 1
            used = 0.0
        used += w
    return lines


def _cell_inset(margin) -> int:
    """Left + right of a cell's margins. A cell without its own (hasMargin=0) stores
    -1 as 4294967295; that is "use the table's", not a 4-billion-unit inset."""
    if margin is None:
        return 0
    return sum(v for k in ("left", "right") if 0 <= (v := int(margin.get(k, "0"))) < 2**31)


def _grow_rows_for_content(
    table_el, row_texts: list[list[str]], glyphs: list[int] | None = None,
    pitches: list[int] | None = None,
) -> None:
    """Grow each row from its one-line height to the lines its content needs.

    A row is its one-line height plus one line *pitch* per further line, so rows of
    equal line count are equally tall and the space above and below the text is the
    same in all of them (#19). rhwp — unlike Hangul — does **not** grow a cell to fit
    its text, so a multi-line row left at one line would be clipped there; Hangul takes
    the height as a minimum, so an over-estimate would stay as blank space. Lines are
    therefore counted in the row's own letters (*glyphs*, CJK glyph width in HWPUNIT),
    broken between words as the cell paragraphs are.

    *row_texts* is aligned with the table's ``<hp:tr>`` data rows; the merged note
    row after them has its own measure (:func:`_grow_note_row`).
    """
    rows = table_el.findall(f"{{{_HP}}}tr")
    glyphs = glyphs or [CHAR_W] * len(row_texts)
    pitches = pitches or [int(g * 1.4) for g in glyphs]
    for tr, texts, glyph, pitch in zip(rows, row_texts, glyphs, pitches, strict=False):
        cells = tr.findall(f"{{{_HP}}}tc")
        max_lines = 1
        for tc, text in zip(cells, texts, strict=False):
            sz = tc.find(f"{{{_HP}}}cellSz")
            if sz is None:
                continue
            inset = _cell_inset(tc.find(f"{{{_HP}}}cellMargin"))
            usable = max(int(sz.get("width", "0")) - inset, glyph)
            space = ceil(_text_em(" ") * glyph)
            max_lines = max(max_lines, sum(
                wrapped_lines(words, space, usable) for words in _word_widths(text, glyph)
            ))
        if max_lines > 1:
            for tc in cells:
                sz = tc.find(f"{{{_HP}}}cellSz")
                if sz is not None and sz.get("height", "0").isdigit():
                    sz.set("height", str(int(sz.get("height")) + (max_lines - 1) * pitch))


def _grow_note_row(tc, note: str, glyph: int) -> None:
    """Grow a table's (or figure's) note row past its one-line height for *note*'s further lines,
    and clear it of the table's bottom rule.

    Measured in the note's own letters (*glyph*, HWPUNIT), which are smaller than the
    body's: Hangul takes the stored height as a minimum, so an over-estimate shows as
    a blank band under the note. Cell paragraphs are set at 140% line spacing at most.
    """
    sz = tc.find(f"{{{_HP}}}cellSz")
    if sz is None:
        return
    em_per_line = max(1.0, int(sz.get("width", "0")) / glyph)
    text = _FOOTNOTE_REF_RE.sub("¹", rendered_text(plain_text(note)))
    lines = sum(_wrapped_lines(seg, em_per_line) for seg in text.split("\n"))
    height = int(sz.get("height", "0") or 0) + (lines - 1) * int(glyph * 1.4) + _note_gap(tc)
    sz.set("height", str(height))


def _caption_extent(table_el) -> int:
    """Vertical space a TOP/BOTTOM caption adds to the table object's box.

    Hangul counts a top/bottom ``<hp:caption>`` inside the ``<hp:tbl>`` height: the
    caption ``gap`` plus its text lines (the bundled template: rows 10682 + gap 850 +
    one 950 line ≈ the stored 12543). LEFT/RIGHT captions sit beside the table and add
    width, not height.

    The line **count** is estimated from the caption's *current* text and width — a
    caption cloned from the reference keeps the reference's layout cache, which still
    describes the old (usually one-line) title, so a longer authored title that wraps
    would be undercounted. Only the per-line **height** is taken from that cache (it
    reflects the caption style's font/spacing), else a CJK line at 160%.
    """
    cap = table_el.find(f"{{{_HP}}}caption")
    if cap is None or (cap.get("side") or "TOP").upper() not in ("TOP", "BOTTOM"):
        return 0
    gap = int(cap.get("gap", "0") or 0)
    tbl_sz = table_el.find(f"{{{_HP}}}sz")
    width = int(cap.get("lastWidth") or (tbl_sz.get("width") if tbl_sz is not None else 0)
                or 0)
    cpl = max(1, width // CHAR_W) if width else None
    total = 0
    for p in cap.iter(f"{{{_HP}}}p"):
        seg = p.find(f".//{{{_HP}}}lineseg")
        line_h = (
            int(seg.get("vertsize", "0") or 0) + int(seg.get("spacing", "0") or 0)
            if seg is not None else 0
        ) or int(CHAR_W * 1.6)
        # +2 for the auto-number digits, which live in a control, not in <hp:t>
        n_chars = len("".join(t.text or "" for t in p.iter(f"{{{_HP}}}t"))) + 2
        lines = max(1, -(-n_chars // cpl)) if cpl else 1
        total += line_h * lines
    return gap + total


def _fit_table_height(table_el) -> None:
    """Set the table's own ``<hp:sz height>`` to its rows plus any top/bottom caption.

    ``add_table`` leaves the table box at a loose default (rowCnt × ~3600), unrelated
    to the tight per-cell heights we style in (issue #21: a 10-row table stayed at
    36000 while its rows summed to far less). Sum the tallest cell in each row, and add
    the caption's extent (:func:`_caption_extent`) — call this **after** the caption is
    attached, or rhwp gets an undersized box and overlaps the caption/table with the
    following content. Hangul recomputes it on open; the seed keeps rhwp honest.
    """
    sz = table_el.find(f"{{{_HP}}}sz")
    if sz is None:
        return
    total = 0
    for tr in table_el.findall(f"{{{_HP}}}tr"):
        row_h = [
            int(c.get("height", "0"))
            for tc in tr.findall(f"{{{_HP}}}tc")
            if (c := tc.find(f"{{{_HP}}}cellSz")) is not None
        ]
        total += max(row_h, default=0)
    if total > 0:
        sz.set("height", str(total + _caption_extent(table_el)))


def _is_summary_box(block) -> bool:
    """A 1×1 Markdown table with no caption and no 주)/출처) note is the 정책이슈브리프
    요약 상자 (#91). A captioned or sourced one-cell table is a real table and keeps
    its caption and note, so it goes through the normal table path."""
    return (
        isinstance(block, TableBlock)
        and block.n_rows == 1 and block.n_cols == 1
        and not block.caption and not block.note and not block.unit
    )


def _build_summary_box(
    doc, section, block: TableBlock, *, body_style, body_para, body_char,
    cell_para=None, text_writer=None,
):
    """A one-cell box for the first chunk of an issue brief (#91).

    Format values come from a published brief: a thin (0.12 mm) black frame, the table
    as wide as the text column and anchored as a character (``treatAsChar``), 283
    outer margins, cell margins 510 left/right and 141 top/bottom, the text centred
    vertically in the BODY style, or in *cell_para* / *body_char*. It has no caption, so it is numbered ``NONE`` and
    stays out of 표 차례 (#101). Its height is estimated from the wrapped line count;
    Hangul re-flows on open.
    """
    tw = _text_width(section) or 33451
    table = _add_table(
        doc, 1, 1, section=section, border_fill_id_ref=box_fill(doc),
        style_id_ref=body_style, para_pr_id_ref=body_para,
    )
    tel = table.element
    tel.set("numberingType", "NONE")
    pos = tel.find(f"{{{_HP}}}pos")
    if pos is not None:
        pos.set("treatAsChar", "1")
        pos.set("flowWithText", "1")
        pos.set("vertRelTo", "PARA")
        pos.set("horzRelTo", "COLUMN")
    for tag, vals in (
        ("outMargin", {"left": "283", "right": "283", "top": "283", "bottom": "283"}),
        ("inMargin", {"left": "510", "right": "510", "top": "141", "bottom": "141"}),
    ):
        el = tel.find(f"{{{_HP}}}{tag}")
        if el is not None:
            for k, v in vals.items():
                el.set(k, v)
    cell = table.cell(0, 0)
    tc = cell.element
    box = box_fill(doc)
    if box is not None:
        tc.set("borderFillIDRef", box)
    mg = tc.find(f"{{{_HP}}}cellMargin")
    if mg is not None:
        for k, v in {"left": "510", "right": "510", "top": "141", "bottom": "141"}.items():
            mg.set(k, v)
    sub = tc.find(f"{{{_HP}}}subList")
    if sub is not None:
        sub.set("vertAlign", "CENTER")
    text = block.rows[0][0]
    cp = cell.paragraphs[0]
    if body_style is not None:
        cp.style_id_ref = body_style
    if cell_para is not None:
        cp.para_pr_id_ref = cell_para
    cp.clear_text()
    _write_lines(cp, text.split("\n"), body_char, text_writer)
    # width = text column; height = wrapped lines at the paragraph's pitch + cell margins
    letter = _char_height_lookup(doc)(body_char) or 1000
    glyph = _glyph_width_lookup(doc)(body_char)
    inner = tw - 2 * 510
    lines = sum(
        max(1, wrapped_lines(words, ceil(_text_em(" ") * glyph), inner))
        for words in _word_widths(text, glyph)
    )
    h = lines * _line_pitch(doc, cp.element.get("paraPrIDRef"), letter) + 2 * 141
    sz = tel.find(f"{{{_HP}}}sz")
    if sz is not None:
        sz.set("width", str(tw))
        sz.set("height", str(h))
    csz = tc.find(f"{{{_HP}}}cellSz")
    if csz is not None:
        csz.set("width", str(tw))
        csz.set("height", str(h))
    return table


def _build_table(
    doc, section, block: TableBlock, fmt, body_style, body_para, ref_el, chapter=None,
    *, equal_columns: bool = False, text_writer=None, para_resolver=None,
    run_writer=None, title_box=None, cell_para_resolver=None,
):
    """Create a table sized to *block*, styled by *fmt*'s zones, and fill its cells.

    With *title_box* (the template's table-title box prototype, #82) a captioned table
    gets a filled copy of that box beside it, in the table's own paragraph, instead of
    an ``<hp:caption>``.

    Each row band picks a zone (header / interior body / last body row), and within a
    row the border fill is chosen by column position (first / interior / last) so the
    template's edge rules (no outer left/right line, thick bottom) survive a resize.
    A trailing note/source row (merged, hidden borders) is appended when the reference
    has one. The wrapping paragraph uses the BODY style and the table copies the
    reference's position (so it isn't anchored as a heading character).
    """
    ncols = block.n_cols
    data_rows = block.rows
    has_note = fmt is not None and fmt.note is not None
    total_rows = len(data_rows) + (1 if has_note else 0)
    table = _add_table(
        doc,
        total_rows,
        ncols,
        section=section,
        border_fill_id_ref=(fmt.table_border_fill if fmt else None),
        style_id_ref=body_style,  # wrapping paragraph = body, not the inherited heading
        para_pr_id_ref=body_para,
    )
    # match the reference table's anchoring (floating, repeats header across pages)
    if ref_el is not None:
        gen_pos = table.element.find(f"{{{_HP}}}pos")
        ref_pos = ref_el.find(f"{{{_HP}}}pos")
        if gen_pos is not None and ref_pos is not None:
            for k, v in ref_pos.attrib.items():
                gen_pos.set(k, v)
        if ref_el.get("repeatHeader"):
            table.element.set("repeatHeader", ref_el.get("repeatHeader"))

    # fit the table to the text column (expand small tables, clamp wide ones) before
    # styling, so a later note-row merge sums the already-fitted cell widths
    def row_char(r: int):
        if fmt is None:
            return None
        return (fmt.header if block.has_header and r == 0 else fmt.body).char

    glyph_of = _glyph_width_lookup(doc)
    glyphs = [glyph_of(row_char(r)) for r in range(len(data_rows))]
    tw = _text_width(section)
    if tw and title_box is not None and block.caption:
        tw = _beside_box_width(tw)
    if tw:
        if equal_columns:
            _fit_table_width(table.element, tw)
        else:
            _fit_table_width_by_content(
                table.element, block, tw, glyphs, _cell_inset(fmt.body.margin if fmt else None)
            )

    last_data = len(data_rows) - 1
    for r, row in enumerate(data_rows):
        is_header = block.has_header and r == 0
        if fmt is None:
            zone = Zone()
        elif is_header:
            zone = fmt.header
        elif r == last_data:
            zone = fmt.last  # last body row carries the thick bottom border
        elif r == 1 and block.has_header:
            zone = fmt.first_body  # pairs the header's double separator (no doubling)
        else:
            zone = fmt.body  # interior body row (thin top/bottom)
        for c in range(ncols):
            cell = table.cell(r, c)
            if is_header:
                cell.element.set("header", "1")  # repeat across page breaks
            _style_cell(
                cell, zone, c, ncols, row[c] if c < len(row) else "", text_writer,
                para_resolver=cell_para_resolver or para_resolver,
            )

    if has_note:  # note/source row: one merged, hidden-bordered cell (kept if empty)
        note_r = total_rows - 1
        note_tr = table.element.findall(f"{{{_HP}}}tr")[note_r]
        tcs = note_tr.findall(f"{{{_HP}}}tc")
        if len(tcs) > 1:  # merge across all columns (merge_cells leaves covered cells)
            span = tcs[0].find(f"{{{_HP}}}cellSpan")
            if span is not None:
                span.set("colSpan", str(ncols))
            sz = tcs[0].find(f"{{{_HP}}}cellSz")
            widths = [tc.find(f"{{{_HP}}}cellSz") for tc in tcs]
            total_w = sum(int(s.get("width", "0")) for s in widths if s is not None)
            if sz is not None and total_w:
                sz.set("width", str(total_w))
            for extra in tcs[1:]:
                note_tr.remove(extra)
        note_text = block.note or ""  # one paragraph per line (#14)
        _style_cell(
            table.cell(note_r, 0), fmt.note, 0, 1, note_text, text_writer,
            para_resolver=para_resolver,
        )
        # a populated note row needs real height: the reference's (empty) note row
        # often stores height 0, which rhwp would draw as a clipped zero-height row
        note_sz = table.cell(note_r, 0).element.find(f"{{{_HP}}}cellSz")
        seed = fmt.body.height
        if (
            note_text and note_sz is not None and seed
            and int(note_sz.get("height", "0") or 0) <= 0
        ):
            note_sz.set("height", seed)

    # caption "<표 N-M> {title}" cloned from the reference (auto-number + 표제목 style)
    if block.caption and title_box is not None:
        _add_title_box(
            table.element, title_box, f"<{block.caption_label or '표'}>", block.caption,
            run_writer=run_writer,
        )
    elif block.caption and (ref_el is None or ref_el.find(f"{{{_HP}}}caption") is None):
        # the template has no captioned reference table (정책이슈브리프): a literal
        # "<표 Ⅱ-1> title" body-style caption instead of silently dropping it
        cap = _figure_caption(
            None, block.caption_label or "표", block.caption, 8504,
            body_style=body_style, body_para=body_para,
            body_char=doc.styles.get(body_style).char_pr_id_ref if body_style else None,
            run_writer=run_writer,
        )
        for t in cap.iter(f"{{{_HP}}}t"):
            if t.text and t.text.startswith("[") and t.text.rstrip().endswith("]"):
                body = t.text.rstrip()
                t.text = "<" + body[1:-1] + ">" + t.text[len(body):]
                break
        first_tr = table.element.find(f"{{{_HP}}}tr")
        if first_tr is not None:
            first_tr.addprevious(cap)
    elif block.caption and ref_el is not None:
        if block.number is not None:
            chapter = block.chapter  # per-chapter mode: this table's own chapter
        clone = _clone_caption(
            ref_el, block.caption, chapter, run_writer=run_writer, number=block.number
        )
        if clone is not None:
            first_tr = table.element.find(f"{{{_HP}}}tr")
            if first_tr is not None:
                first_tr.addprevious(clone)
            else:
                table.element.append(clone)

    # grow multi-line rows off the tight seed (rhwp doesn't auto-grow), then set the
    # table box to rows + caption — after the caption is attached, so it's counted
    row_texts = [list(r) for r in data_rows]
    letter = _char_height_lookup(doc)
    pitches = [
        _line_pitch(doc, table.cell(r, 0).paragraphs[0].para_pr_id_ref, letter(row_char(r)) or CHAR_W)
        for r in range(len(data_rows))
    ]
    _grow_rows_for_content(table.element, row_texts, glyphs, pitches)
    if has_note and block.note:
        _grow_note_row(
            table.cell(total_rows - 1, 0).element, block.note, letter(fmt.note.char) or CHAR_W
        )
    _fit_table_height(table.element)
    return table


def _find_figure_caption(doc: HwpxDocument):
    """A detached copy of the ``{{figure_template}}`` picture's caption, if any.

    The figure-template paragraph is the format reference for figure captions
    (style, paragraph/char properties, side, gap). It is copied **before** fill —
    the paragraph itself, and the template picture's BinData, are dropped at the
    end (:func:`_drop_figure_template_paragraphs`), so nothing of the template
    figure survives into the output.
    """
    for section in doc.sections:
        for p in section.element.iter(f"{{{_HP}}}p"):
            if not _FIGURE_TOKEN_RE.search("".join(p.itertext())):
                continue
            cap = p.find(f".//{{{_HP}}}caption")
            if cap is not None:
                return copy.deepcopy(cap)
    return None


def _count_figures(doc: HwpxDocument) -> int:
    """Figure tables already in the document (earlier ``build`` parts), so the
    figure sequence continues past them."""
    return sum(
        1
        for s in doc.sections
        for tbl in s.element.iter(f"{{{_HP}}}tbl")
        if is_figure_table(tbl)
    )


def _figure_caption(
    cap_src, display: str, title: str, width: int, *,
    body_style, body_para, body_char, run_writer=None,
):
    """Build the ``[그림 Ⅳ-2] title`` caption for a figure table.

    *cap_src* is the caption to take the format from — the figure template's, else
    the reference table's (house forms without a figure template caption figures in
    the table-caption style). Its runs are replaced by one ``[그림 …]`` framing run
    in the source's char, so a table auto-number in the source never ends up here
    (a figure must not advance Hangul's table count). The title then goes through
    :func:`_fill_caption_runs` like a table caption, so links and **bold** in it are
    handled the same way (#54). Without any source, a plain BODY caption is built.
    """
    from lxml import etree

    if title:
        title = _CAPTION_FRAMING_RE.sub("", title, count=1).lstrip()
    if cap_src is not None:
        cap = copy.deepcopy(cap_src)
        paras = cap.findall(f".//{{{_HP}}}p")
        if not paras:
            cap_src = None
    if cap_src is None:
        c_attr = f' charPrIDRef="{body_char}"' if body_char is not None else ""
        cap = etree.fromstring(
            f'<hp:caption xmlns:hp="{_HP}" side="TOP" fullSz="0" width="8504" gap="850" '
            f'lastWidth="{width}"><hp:subList id="" textDirection="HORIZONTAL" '
            f'lineWrap="BREAK" vertAlign="TOP" linkListIDRef="0" linkListNextIDRef="0" '
            f'textWidth="0" textHeight="0" hasTextRef="0" hasNumRef="0">'
            f'<hp:p id="2147483648" paraPrIDRef="{body_para or 0}" '
            f'styleIDRef="{body_style or 0}" pageBreak="0" columnBreak="0" merged="0">'
            f"<hp:run{c_attr}><hp:t/></hp:run></hp:p></hp:subList></hp:caption>"
        )
        paras = cap.findall(f".//{{{_HP}}}p")
    p = paras[0]
    for extra in paras[1:]:
        extra.getparent().remove(extra)
    runs = p.findall(f"{{{_HP}}}run")
    char = next(
        (r.get("charPrIDRef") for r in runs if r.find(f"{{{_HP}}}t") is not None),
        runs[0].get("charPrIDRef") if runs else body_char,
    )
    for r in runs:
        p.remove(r)
    c_attr = f' charPrIDRef="{char}"' if char is not None else ""
    p.insert(0, etree.fromstring(
        f'<hp:run xmlns:hp="{_HP}"{c_attr}><hp:t>[{_escape_xml(display)}]</hp:t></hp:run>'
    ))
    cap.set("lastWidth", str(width))
    _fill_caption_runs(cap, title, run_writer=run_writer)
    return cap


_NOTE_GAP = 500  # HWPUNIT (5pt) between the picture and a top-aligned note


def _note_gap(tc) -> int:
    """Give a top-aligned note cell a real top margin; return it (#130).

    For a figure's note and a table's note row alike (#14): in the latter the glyph
    tops ran into the table's bottom rule.

    The note row borrows the reference table's note zone. In the bundled template
    that zone is ``vertAlign="TOP"`` with ``cellMargin`` 500 — but its cells are
    ``hasMargin="0"``, so Hangul ignores that margin and uses the table's inner
    margin, which the figure table sets to 0. The note line then starts flush with
    the row top, i.e. right at the picture's bottom edge, and Hancom draws the
    glyph tops under the picture. A ``CENTER`` zone (the golden template) leaves
    slack above the line inside the seeded row, so it is left untouched.

    The cell gets ``hasMargin="1"`` with only a top margin — left/right/bottom stay
    0 like the table's, so the note keeps its horizontal position. The template's
    own top margin is used when it is a real value, else :data:`_NOTE_GAP`.
    """
    sub = tc.find(f"{{{_HP}}}subList")
    if sub is None or sub.get("vertAlign") != "TOP":
        return 0
    mg = tc.find(f"{{{_HP}}}cellMargin")
    if mg is None:
        return 0
    try:
        top = int(mg.get("top", ""))
    except ValueError:
        top = -1
    gap = top if 0 < top < 2**31 else _NOTE_GAP
    for k in ("left", "right", "bottom"):
        mg.set(k, "0")
    mg.set("top", str(gap))
    tc.set("hasMargin", "1")
    return gap


#: room left under a figure table on its page (HWPUNIT, 5pt): the anchoring
#: paragraph's own spacing and the layout-cache slack of the estimated heights
_FIGURE_PAGE_SLACK = 500


def _figure_max_height(page_h: int | None, tel) -> int | None:
    """Tallest picture a figure table may hold so the **whole** table fits a page (#136).

    A figure table is anchored as a character, so Hangul cannot split it: if the
    picture plus its caption and 출처/주 rows is taller than the text area, it runs
    off the page bottom. The picture gets at most 80% of the text height (the
    long-standing cap) and never more than what the caption and the note rows leave
    free. Call this after the caption and the note row are in place.
    """
    if not page_h:
        return None
    rows = tel.findall(f"{{{_HP}}}tr")
    others = 0
    for tr in rows[1:]:
        others += max(
            (int(c.get("height", "0") or 0)
             for tc in tr.findall(f"{{{_HP}}}tc")
             if (c := tc.find(f"{{{_HP}}}cellSz")) is not None),
            default=0,
        )
    room = page_h - others - _caption_extent(tel) - _FIGURE_PAGE_SLACK
    return max(min(int(page_h * 0.8), room), CHAR_W)


def _build_figure(
    doc, section, fig: FigureBlock, *, base_dir: Path, cap_src, note_zone,
    body_style, body_para, body_char, ref_el, para_cache: dict,
    text_writer=None, run_writer=None, warnings: list[str], title_box=None,
):
    """Build *fig* as a 1-column, 2-row borderless table (issue #31).

    Top cell: the picture, scaled to the text width with its aspect kept (capped by
    :func:`_figure_max_height`, so the whole figure still fits on one page), in a
    centred margin-free paragraph. Bottom cell: the note lines, one paragraph each,
    in the reference table's note style. The image goes in as a **new** BinData
    part (:func:`add_bin_image`); the table takes the reference table's position but
    is always anchored as a character (#136), and takes a ``[그림 …]`` caption on top.

    A missing or unreadable image keeps the figure (number, caption, note) with a
    ``[그림 없음: path]`` placeholder in the top cell and a warning, so later figure
    numbers and ``{ref:…}`` texts don't shift.
    """
    from lxml import etree

    tw = _text_width(section) or 42520
    if title_box is not None:
        tw = _beside_box_width(tw)
    nofill = borderless_fill(doc)
    table = _add_table(
        doc, 2, 1, section=section, border_fill_id_ref=nofill,
        style_id_ref=body_style, para_pr_id_ref=body_para,
    )
    tel = table.element
    # Hangul advances its table count for every object numbered as TABLE, caption or
    # not — so a figure table left at the add_table default pushed the next real
    # table to <표 Ⅳ-2> while {ref:…} said 표 Ⅳ-1 (hwp2pdf render). Number it as a
    # picture; the picture inside is NONE so one figure is one figure.
    tel.set("numberingType", "PICTURE")
    if ref_el is not None:
        gen_pos = tel.find(f"{{{_HP}}}pos")
        ref_pos = ref_el.find(f"{{{_HP}}}pos")
        if gen_pos is not None and ref_pos is not None:
            for k, v in ref_pos.attrib.items():
                gen_pos.set(k, v)
    # A figure is anchored as a character (글자처럼 취급) whatever the reference
    # table does (#136). The bundled template's reference table is treatAsChar=0 —
    # copied onto a figure, a figure at the page end jumped alone to the next page
    # (the following paragraph stayed behind), and a tall one was drawn past its
    # cell over the content above. The golden template and the house's own reports
    # anchor figure tables as characters.
    fig_pos = tel.find(f"{{{_HP}}}pos")
    if fig_pos is not None:
        fig_pos.set("treatAsChar", "1")
    _fit_table_width(tel, tw)

    # bottom cell and caption first: their height is what the picture must leave
    # free on a page (#136), so they are measured before the picture is sized
    zone = copy.copy(note_zone) if note_zone is not None else Zone()
    zone.left_bf = zone.mid_bf = zone.right_bf = nofill
    if zone.style is None:
        zone.style, zone.para, zone.char = body_style, body_para, body_char
    note_cell = table.cell(1, 0)
    _style_cell(note_cell, zone, 0, 1, fig.note or "", text_writer)
    note_sz = note_cell.element.find(f"{{{_HP}}}cellSz")
    seed = zone.height if zone.height and int(zone.height or 0) > 0 else None
    seed_h = int(seed) if seed else int(CHAR_W * 1.6)
    if note_sz is not None:
        note_sz.set("height", str(seed_h))
    for tc in tel.iter(f"{{{_HP}}}tc"):
        tc.set("borderFillIDRef", nofill)

    title = fig.caption if fig.caption is not None else fig.alt
    if title_box is not None:  # titled like the template's tables (#16)
        _add_title_box(tel, title_box, f"[{fig.display}]", title, run_writer=run_writer)
    else:
        cap = _figure_caption(
            cap_src, fig.display, title, tw, body_style=body_style, body_para=body_para,
            body_char=body_char, run_writer=run_writer,
        )
        tel.find(f"{{{_HP}}}tr").addprevious(cap)
    _grow_note_row(
        note_cell.element, fig.note or "", _char_height_lookup(doc)(zone.char) or CHAR_W
    )

    # top cell: the picture
    pic_cell = table.cell(0, 0)
    cp = pic_cell.paragraphs[0]
    if body_style is not None:
        cp.style_id_ref = body_style
    centered = centered_para_pr(doc, body_para, para_cache)
    if centered is not None:
        cp.para_pr_id_ref = centered
    cp.clear_text()
    # parse_markdown masked backslash escapes (#52); a path is used, not emitted,
    # so restore them here — `assets/a\_b.png` names the file a_b.png
    # one picture per path, side by side in the same paragraph (#96): all pictures
    # share one height so they line up, scaled down together to fit the text width
    loaded: list[tuple[str, Path, object]] = []
    pic_h = None
    for raw in fig.paths:
        fig_path = unmask_escapes(raw)
        src = Path(fig_path).expanduser()
        if not src.is_absolute():
            src = base_dir / src
        try:
            loaded.append((fig_path, src, load_image(src)))
        except ValueError as exc:
            warnings.append(f"{fig.display}: {exc} — placeholder left in the figure")
            cp.add_run(f"[그림 없음: {fig_path}]", char_pr_id_ref=body_char)
    if loaded:
        page_h = body_height(section)
        max_h = _figure_max_height(page_h, tel)
        gap = 400 if len(loaded) > 1 else 0  # HWPUNIT between neighbours
        avail = min(tw - gap * (len(loaded) - 1), fig.fit_width(tw))
        # common height h: sum(px_w_i * h / px_h_i) <= avail
        inv = sum(img.px_w / img.px_h for _, _, img in loaded)
        pic_h = int(avail / inv)
        if max_h:
            pic_h = min(pic_h, max_h)
        lsa = cp.element.find(f"{{{_HP}}}linesegarray")
        for n, (fig_path, src, img) in enumerate(loaded):
            item_id = add_bin_image(doc, img.data, img.ext)
            w = round(pic_h * img.px_w / img.px_h)
            try:
                name = str(src.resolve().relative_to(base_dir.resolve()))
            except ValueError:
                name = fig_path
            run = etree.fromstring(picture_xml(
                item_id, img, w, pic_h, char_pr=body_char, source_name=name,
                label=fig.label if n == 0 else None,
            ))
            if n:  # a small gap before every picture after the first
                c_attr = f' charPrIDRef="{body_char}"' if body_char is not None else ""
                spacer = etree.fromstring(
                    f'<hp:run xmlns:hp="{_HP}"{c_attr}><hp:t> </hp:t></hp:run>'
                )
                if lsa is not None:
                    lsa.addprevious(spacer)
                else:
                    cp.element.append(spacer)
            if lsa is not None:
                lsa.addprevious(run)
            else:
                cp.element.append(run)
    pic_sz = pic_cell.element.find(f"{{{_HP}}}cellSz")
    if pic_sz is not None and pic_h:
        pic_sz.set("height", str(pic_h))

    _fit_table_height(tel)
    return table


def _lineseg_index(doc: HwpxDocument) -> dict[str, object]:
    """Map styleIDRef → a deep-copied ``<hp:linesegarray>`` from a real paragraph.

    Hangul demotes an outline heading to body when its paragraph lacks the
    ``<hp:linesegarray>`` (line-layout cache with the outline flags) that genuine
    headings carry — so authored headings need one cloned from a same-style heading.
    """
    index: dict[str, object] = {}
    for p in doc.paragraphs:
        sid = p.style_id_ref
        if sid is None or str(sid) in index:
            continue
        lsa = p.element.find(f"{{{_HP}}}linesegarray")
        if lsa is not None:
            index[str(sid)] = copy.deepcopy(lsa)
    return index


def _emphasis_char(doc: HwpxDocument, base_char: str | None, *, bold: bool, italic: bool):
    """A bold/italic charPr that **preserves the base char's size**.

    ``doc.ensure_run_style`` matches any existing charPr with the right flags,
    ignoring size — so inline ``**bold**`` in 9pt body text can pick up a 20pt
    chapter-title charPr. Match on the base size too, cloning from the base when no
    same-size variant exists. Falls back safely to the base char on any problem.
    """
    if base_char is None:
        return doc.ensure_run_style(bold=bold, italic=italic)
    try:
        header = _hc.first_header(doc)
        cps = _hc.char_properties(header)
        base_el = cps.find(f"{{{_HH}}}charPr[@id='{base_char}']")
        base_height = base_el.get("height") if base_el is not None else None
        target = (bold, italic)

        def predicate(el) -> bool:
            flags = (el.find(f"{{{_HH}}}bold") is not None, el.find(f"{{{_HH}}}italic") is not None)
            return flags == target and el.get("height") == base_height

        def modifier(el) -> None:
            for tag in ("bold", "italic"):
                for c in el.findall(f"{{{_HH}}}{tag}"):
                    el.remove(c)
            if bold:
                el.append(el.makeelement(f"{{{_HH}}}bold", {}))
            if italic:
                el.append(el.makeelement(f"{{{_HH}}}italic", {}))

        el = header.ensure_char_property(
            predicate=predicate, modifier=modifier, base_char_pr_id=base_char
        )
        return el.get("id") or base_char
    except Exception:
        return base_char  # never inflate the font; worst case the run stays plain-styled


#: link look forced by ``--blue-links`` (Hangul's own hyperlink colour)
_LINK_COLOR = "#0000FF"


def _blue_link_char(doc: HwpxDocument, base_char):
    """A blue, underlined variant of *base_char* for hyperlink text (``--blue-links``).

    Same font/size/emphasis as the surrounding text — only ``textColor`` and the
    ``<hh:underline>`` differ — so an existing identical variant is reused. Falls back
    to the base char on any problem (the link still works, it just isn't coloured)."""
    from lxml import etree

    def norm(el) -> bytes:
        c = copy.deepcopy(el)
        c.attrib.pop("id", None)
        c.set("textColor", _LINK_COLOR)
        for u in c.findall(f"{{{_HH}}}underline"):
            c.remove(u)
        return etree.tostring(c)

    try:
        header = _hc.first_header(doc)
        cps = _hc.char_properties(header)
        base_el = cps.find(f"{{{_HH}}}charPr[@id='{base_char}']") if base_char is not None else None
        if base_el is None:
            base_el = cps.find(f"{{{_HH}}}charPr")
        base_norm = norm(base_el)

        def predicate(el) -> bool:
            u = el.find(f"{{{_HH}}}underline")
            return (
                el.get("textColor") == _LINK_COLOR
                and u is not None and u.get("type") == "BOTTOM"
                and norm(el) == base_norm
            )

        def modifier(el) -> None:
            el.set("textColor", _LINK_COLOR)
            for u in el.findall(f"{{{_HH}}}underline"):
                el.remove(u)
            u = el.makeelement(
                f"{{{_HH}}}underline",
                {"type": "BOTTOM", "shape": "SOLID", "color": _LINK_COLOR},
            )
            # schema order: … italic, bold, underline, strikeout, …
            strike = el.find(f"{{{_HH}}}strikeout")
            if strike is not None:
                strike.addprevious(u)
            else:
                el.append(u)

        el = header.ensure_char_property(
            predicate=predicate, modifier=modifier,
            base_char_pr_id=base_el.get("id"),
        )
        return el.get("id") or base_char
    except Exception:
        return base_char


def _left_para_pr(
    doc: HwpxDocument,
    base_para_pr_id: str | int | None,
    cache: dict[str, str],
) -> str | None:
    """Return a LEFT-aligned variant of *base_para_pr_id*, reusing variants when possible.

    Issue #35:
    - If base_para_pr_id is None, returns None.
    - If already cached, returns the cached id.
    - If the base paraPr already has horizontal="LEFT" or is not JUSTIFY (e.g. CENTER, RIGHT),
      returns the base id without duplicating.
    - Otherwise clones the base paraPr, sets <hh:align horizontal="LEFT">,
      appends it to the end of <hh:paraProperties> with max(existing_id)+1,
      updates itemCnt, marks the header dirty, and caches the new id.
    """
    if base_para_pr_id is None:
        return None
    key = str(base_para_pr_id)
    if key in cache:
        return cache[key]

    try:
        header = _hc.first_header(doc)
        pps = _hc.para_properties(header)
        if pps is None:
            cache[key] = key
            return key
        base_el = pps.find(f"{{{_HH}}}paraPr[@id='{key}']")
        if base_el is None:
            cache[key] = key
            return key

        align_el = base_el.find(f"{{{_HH}}}align")
        # Rule (4): only JUSTIFY is modified. Existing LEFT or CENTER/RIGHT are untouched.
        if align_el is not None and align_el.get("horizontal") != "JUSTIFY":
            cache[key] = key
            return key

        existing_ids = [
            int(p.get("id"))
            for p in pps.findall(f"{{{_HH}}}paraPr")
            if p.get("id") and p.get("id").isdigit()
        ]
        next_id = str(max(existing_ids, default=-1) + 1)

        new_el = copy.deepcopy(base_el)
        new_el.set("id", next_id)
        new_align = new_el.find(f"{{{_HH}}}align")
        if new_align is not None:
            new_align.set("horizontal", "LEFT")
        else:
            new_align = new_el.makeelement(
                f"{{{_HH}}}align",
                {"horizontal": "LEFT", "vertical": "BASELINE"},
            )
            new_el.insert(0, new_align)

        pps.append(new_el)
        pps.set("itemCnt", str(len(pps.findall(f"{{{_HH}}}paraPr"))))
        header.mark_dirty()

        cache[key] = next_id
        return next_id
    except Exception:
        cache[key] = key
        return key


def _ensure_blank_outline_numbering(doc: HwpxDocument, section) -> str | None:
    """Add (once) an outline numbering definition whose number formats are all
    empty and point the section's ``outlineShapeIDRef`` at it (#97).

    Literal-numbering templates type "Ⅰ."/"1."/"1)" into the title text, so the
    outline definition must not print a second number — yet Hangul only collects
    titles for 차례 만들기 from paragraphs with an OUTLINE heading level.  A blank
    definition gives both.  Returns the numbering id, or None when the header has
    no numberings element to extend.
    """
    try:
        # a section that already holds auto-numbered outline headings keeps its
        # outline definition — swapping it would blank their numbers too
        for p in section.paragraphs:
            pp = doc.styles.paragraph_property(p.para_pr_id_ref)
            if pp and pp.heading and pp.heading.type == "OUTLINE":
                return None
        header = _hc.first_header(doc)
        root = header.element
        nums = root.find(f".//{{{_HH}}}numberings")
        if nums is None:
            return None
        ids = [
            int(n.get("id"))
            for n in nums.findall(f"{{{_HH}}}numbering")
            if (n.get("id") or "").isdigit()
        ]
        new_id = str(max(ids, default=0) + 1)
        numbering = ET.SubElement(nums, f"{{{_HH}}}numbering", {"id": new_id, "start": "0"})
        for lv in range(1, 11):
            head = ET.SubElement(
                numbering,
                f"{{{_HH}}}paraHead",
                {
                    "start": "1", "level": str(lv), "align": "LEFT",
                    "useInstWidth": "1", "autoIndent": "1", "widthAdjust": "0",
                    "textOffsetType": "PERCENT", "textOffset": "50",
                    "numFormat": "DIGIT", "charPrIDRef": "4294967295",
                    "checkable": "0",
                },
            )
            head.text = ""
        nums.set("itemCnt", str(len(nums.findall(f"{{{_HH}}}numbering"))))
        header.mark_dirty()
        for el in section.element.iter(f"{{{_HP}}}secPr"):
            el.set("outlineShapeIDRef", new_id)
        return new_id
    except Exception:
        return None


def _outline_heading_para_pr(
    doc: HwpxDocument,
    base_para_pr_id: str | int | None,
    level: int,
    numbering_id: str,
    cache: dict[tuple[str, int], str],
) -> str | None:
    """Variant of *base_para_pr_id* with ``heading type="OUTLINE"`` at *level*
    (0-based) bound to the blank numbering *numbering_id* (#97)."""
    if base_para_pr_id is None:
        return None
    key = (str(base_para_pr_id), level)
    if key in cache:
        return cache[key]
    try:
        header = _hc.first_header(doc)
        pps = _hc.para_properties(header)
        base_el = (
            pps.find(f"{{{_HH}}}paraPr[@id='{key[0]}']") if pps is not None else None
        )
        if base_el is None:
            cache[key] = key[0]
            return key[0]
        existing_ids = [
            int(p.get("id"))
            for p in pps.findall(f"{{{_HH}}}paraPr")
            if (p.get("id") or "").isdigit()
        ]
        next_id = str(max(existing_ids, default=-1) + 1)
        new_el = copy.deepcopy(base_el)
        new_el.set("id", next_id)
        h = new_el.find(f"{{{_HH}}}heading")
        if h is None:
            h = ET.Element(f"{{{_HH}}}heading")
            new_el.insert(0, h)
        h.set("type", "OUTLINE")
        h.set("idRef", numbering_id)
        h.set("level", str(level))
        pps.append(new_el)
        pps.set("itemCnt", str(len(pps.findall(f"{{{_HH}}}paraPr"))))
        header.mark_dirty()
        cache[key] = next_id
        return next_id
    except Exception:
        cache[key] = key[0]
        return key[0]


def _none_heading_para_pr(
    doc: HwpxDocument,
    base_para_pr_id: str | int | None,
    cache: dict[str, str],
) -> str | None:
    """Return a variant of *base_para_pr_id* with heading type="NONE".

    Issues #22, #35, #52:
    - If base_para_pr_id is None, returns None.
    - If already cached, returns the cached id.
    - If the base paraPr already has heading type="NONE" (or no <hh:heading>),
      returns the base id without duplicating.
    - Otherwise clones the base paraPr, sets <hh:heading type="NONE" idRef="0" level="0"/>,
      appends it to the end of <hh:paraProperties> with max(existing_id)+1,
      updates itemCnt, marks the header dirty, and caches the new id.
    """
    if base_para_pr_id is None:
        return None
    key = str(base_para_pr_id)
    if key in cache:
        return cache[key]

    try:
        header = _hc.first_header(doc)
        pps = _hc.para_properties(header)
        if pps is None:
            cache[key] = key
            return key
        base_el = pps.find(f"{{{_HH}}}paraPr[@id='{key}']")
        if base_el is None:
            cache[key] = key
            return key

        heading_el = base_el.find(f"{{{_HH}}}heading")
        if heading_el is None or heading_el.get("type") == "NONE":
            cache[key] = key
            return key

        existing_ids = [
            int(p.get("id"))
            for p in pps.findall(f"{{{_HH}}}paraPr")
            if p.get("id") and p.get("id").isdigit()
        ]
        next_id = str(max(existing_ids, default=-1) + 1)

        new_el = copy.deepcopy(base_el)
        new_el.set("id", next_id)
        new_heading = new_el.find(f"{{{_HH}}}heading")
        if new_heading is not None:
            new_heading.set("type", "NONE")
            new_heading.set("idRef", "0")
            new_heading.set("level", "0")

        pps.append(new_el)
        pps.set("itemCnt", str(len(pps.findall(f"{{{_HH}}}paraPr"))))
        header.mark_dirty()

        cache[key] = next_id
        return next_id
    except Exception:
        cache[key] = key
        return key


def _find_insertion_marker(doc: HwpxDocument, marker_token: str | None = None):
    """Locate the paragraph holding an insertion marker, if any.

    With *marker_token* given, only that exact token is matched (for filling one
    named part). With no token — a single-part ``write`` — the main body is the
    intended target, so ``{{body}}`` is preferred **wherever** it sits; only if
    the template has no ``{{body}}`` do we fall back to the first of
    :data:`INSERTION_MARKERS` in document order. This keeps main-body Markdown out
    of ``{{intro}}`` when a multi-marker template happens to place intro first
    (PR #16 / Codex P1). Whichever is found is consumed (its paragraph removed)
    once content is inserted before it.
    """
    if marker_token:
        markers: tuple[str, ...] = (marker_token,)
    elif any(
        BODY_MARKER in (p.text or "")
        for section in doc.sections
        for p in section.paragraphs
    ):
        markers = (BODY_MARKER,)
    else:
        markers = INSERTION_MARKERS
    for section in doc.sections:
        for paragraph in section.paragraphs:
            text = paragraph.text or ""
            if any(m in text for m in markers):
                return section, paragraph
    return None, None


def _strip_unfilled_markers(doc: HwpxDocument) -> int:
    """Remove any :data:`INSERTION_MARKERS` paragraphs left unfilled.

    A build that supplies only some parts (e.g. ``body`` only) leaves the other
    markers (``{{intro}}``, ``{{references}}``) sitting in the template; a literal
    ``{{references}}`` must never survive into the output (PR #16 / Codex P2). A
    marker that opens its 구역 keeps its (now blank) paragraph so the section
    boundary/secPr survives; otherwise the whole paragraph is dropped. Returns the
    number of markers stripped.
    """
    stripped = 0
    for section in doc.sections:
        changed = False
        for paragraph in list(section.paragraphs):
            if not any(m in (paragraph.text or "") for m in INSERTION_MARKERS):
                continue
            el = paragraph.element
            opener = _section_opener_run(el)
            if opener is not None:
                # keep the section opener paragraph; drop only the marker text runs
                for run in list(el.findall(f"{{{_HP}}}run")):
                    if run is not opener:
                        el.remove(run)
            else:
                el.getparent().remove(el)
            stripped += 1
            changed = True
        if changed:
            section.mark_dirty()
    return stripped


def _section_opener_run(para_el):
    """Return a paragraph's leading ``<hp:run>`` that carries an ``<hp:secPr>``, if any.

    A 구역's first paragraph opens the section via a (usually textless) run holding
    ``<hp:secPr>`` (+ a column ctrl). When an insertion marker sits *on* such a
    paragraph — e.g. a dedicated empty appendix section whose only paragraph is
    ``{{appendix}}`` — deleting the marker would drop the secPr and collapse the
    section into the previous one. The caller transplants this run onto the first
    authored paragraph instead, so the section boundary survives.
    """
    for run in para_el.findall(f"{{{_HP}}}run"):
        if run.find(f"{{{_HP}}}secPr") is not None:
            return run
    return None


def _hand_on_section_opener(para_el) -> bool:
    """Move a paragraph's section-opener run onto the next paragraph (#137).

    Hangul reads a 구역's page settings (``<hp:secPr>``) only from its first
    paragraph, so a template whose first paragraph is an AI:INSTRUCTION direction
    carries the secPr there. Deleting that direction must not take the secPr with
    it: the opener run moves to the front of the next paragraph in the same 구역
    (the next direction, or the insertion marker, whose own opener handling then
    carries it onto the first authored paragraph). Returns False when the
    paragraph opens its 구역 and has no next paragraph — it must then stay (its
    opener run already stripped of the direction's text).
    """
    opener = _section_opener_run(para_el)
    if opener is None:
        return True
    # the run may also hold the direction's own text: keep only the section-level
    # controls (secPr, column/header/footer/page-number ctrls), never the text
    for child in list(opener):
        if child.tag not in (f"{{{_HP}}}secPr", f"{{{_HP}}}ctrl"):
            opener.remove(child)
    nxt = para_el.getnext()
    while nxt is not None and nxt.tag != f"{{{_HP}}}p":
        nxt = nxt.getnext()
    if nxt is None:
        return False
    nxt.insert(0, opener)
    return True


def read_instructions(template: Path | str) -> dict:
    """Authoring directions a template carries: ``AI:INSTRUCTION`` text + slots."""
    roles = role_map(template)
    inst_style = roles.get(INSTRUCTION)
    doc = _det.open_document(str(template))
    instructions = []
    if inst_style is not None:
        instructions = [
            p.text.strip()
            for p in doc.paragraphs
            if str(p.style_id_ref) == inst_style and p.text.strip()
        ]
    slots = extract_placeholders(doc.text.plain())
    return {"instructions": instructions, "slots": slots}


def fill_from_markdown(
    template: Path | str,
    markdown: str,
    *,
    output: Path | str | None = None,
    chapter: str | int | None = None,
    table_template: str | None = None,
    marker_token: str | None = None,
    equal_columns: bool = False,
    strip_other_markers: bool = False,
    strip_table_token: bool = True,
    links: bool = True,
    blue_links: bool = False,
    math: bool = True,
    link_align: str = "auto",
    literal_numbering: bool = False,
    literal_bullets: bool = False,
    base_dir: Path | str | None = None,
    lead_chapter: str | None = None,
    caption_box: bool = True,
    table_numbering: str | None = None,
    warn_repeated_footnotes: bool = True,
    box_titles: tuple[list[str], list[str]] | None = None,
) -> AuthorResult:
    """Fill a template from Markdown, styled with its own outline styles.

    ``chapter`` sets the chapter label/number used in generated table captions
    (the ``{{chapter_number}}`` placeholder). Pass it explicitly — real documents
    use outline styles too inconsistently (and restart/relabel numbering per
    section, e.g. an appendix in A/B/C) to count chapters reliably. When omitted, a
    best-effort outline-level-0 count is used (fine for clean documents only).

    ``table_template`` is a caption substring/regex naming the table whose format
    generated tables copy — use it when the ``{{table…}}`` token was already
    consumed by a prior ``author`` run (the token is removed on fill). When neither
    a token nor this pattern matches and the Markdown has tables, a warning is added.

    ``links`` (default on) turns ``[표시](url)`` and bare ``http(s)://`` URLs — in
    body text, table cells and footnote notes — into Hangul hyperlink fields
    (issue #27); off keeps them as plain text. Link text takes the template's
    「하이퍼링크」 style char when it has one; ``blue_links`` forces a blue-underlined
    variant of the surrounding char instead.

    ``math`` (default on) turns ``$…$`` (inline) and standalone ``$$…$$`` (display)
    LaTeX into Hangul equation objects (issue #5); off keeps them as text.
    Display equations take the template's 「수식」 style when it has one, else BODY.

    A standalone image line ``![alt](path){#fig_X}`` becomes a figure (issue #31):
    a borderless 1×2 table with the picture on top and the 주/출처 lines under the
    image line in the lower cell, captioned ``[그림 {chapter}-N] alt`` and numbered
    apart from tables; ``{ref:fig_X}`` resolves to ``그림 {chapter}-N``. Relative
    image paths are read from *base_dir* (default: the current directory; the CLI
    passes the Markdown file's folder).
    """
    base_path = Path(base_dir) if base_dir is not None else Path.cwd()
    roles = role_map(template)
    infos = {i.style_id: i for i in read_style_system(template)}
    def _levels(prefix: str) -> list[int]:
        return sorted(int(r.split("_")[1]) for r in roles if r.startswith(prefix))

    max_heading = max(_levels("HEADING_"), default=0)
    bullet_levels, ordered_levels = _levels("BULLET_"), _levels("ORDERED_")

    def _ranked(prefix: str, levels: list[int], depth: int) -> str:
        # list styles may not start at level 1; map by rank (shallowest md depth
        # -> shallowest available level), clamped to the deepest defined.
        return f"{prefix}{levels[min(depth - 1, len(levels) - 1)]}"

    def resolve(block: Block) -> tuple[str | None, str]:
        if block.kind == "heading" and max_heading:
            role = f"HEADING_{min(block.level, max_heading)}"
        elif block.kind == "ordered" and ordered_levels:
            role = _ranked("ORDERED_", ordered_levels, block.level)
        elif block.kind == "bullet" and bullet_levels:
            role = _ranked("BULLET_", bullet_levels, block.level)
        else:
            role = "BODY"
        return roles.get(role), role

    doc = _det.open_document(str(template))
    result = AuthorResult()

    # 요약 form rows / 참고문헌 group headers (#94): the form table's cells are filled
    # after save, and the references part takes the template's reference styles
    summary_rows: list[tuple[str, str]] = []
    ref_headers: list[str] | None = None
    if marker_token == REFERENCES_MARKER:
        ref_headers = reference_headers(markdown)

    # pull Markdown footnote definitions ([^id]: …) out of the body; the [^id]
    # references stay in the text and become Hangul footnote controls at emit time.
    markdown, fn_defs = extract_footnote_defs(markdown, math=math)

    # strip AI:INSTRUCTION paragraphs (directions, not content)
    inst_style = roles.get(INSTRUCTION)
    if inst_style is not None:
        for p in [p for p in doc.paragraphs if str(p.style_id_ref) == inst_style]:
            if _hand_on_section_opener(p.element):
                p.remove()
            else:  # last paragraph of its 구역: keep only the opener run
                for child in list(p.element):
                    if child.tag != f"{{{_HP}}}run" or child.find(f"{{{_HP}}}secPr") is None:
                        p.element.remove(child)
            result.instructions_removed += 1

    # insert at a marker if present, else append to the last section
    marker_section, marker = _find_insertion_marker(doc, marker_token)
    target_section = marker_section or doc.sections[-1]
    # the 구분/주요내용 table fills the 요약 form only where the section has one;
    # elsewhere it stays an ordinary table
    if (
        marker_token == SUMMARY_MARKER
        and marker_section is not None
        and find_summary_form(marker_section.element) is not None
    ):
        summary_rows, markdown = pop_summary_table(markdown)
    result.inserted_at_marker = marker is not None
    try:
        result.target_section = doc.sections.index(target_section)
    except ValueError:  # pragma: no cover — sections list should contain the target
        result.target_section = -1
    if marker is None and len(doc.sections) > 1:
        # Appending to the last section is only right when that section is the body.
        # House templates often reserve sections per part (front matter, body,
        # references) with their own headers and page furniture, so silently landing
        # in the last one puts the whole document under the wrong running heads.
        result.warnings.append(
            f"no {BODY_MARKER} marker in the template; content was appended to the "
            f"last of {len(doc.sections)} sections (index {result.target_section}). "
            f"If that section is not the body, put a {BODY_MARKER} paragraph where "
            f"the content belongs."
        )

    # tables generated below copy a template table's format (house style)
    caption_pattern = re.compile(re.escape(table_template), re.I) if table_template else None
    ref_element, ref_section, designated = _find_reference_table(doc, caption_pattern)
    ref_element_copy = copy.deepcopy(ref_element) if ref_element is not None else None
    table_fmt = (
        _table_format(ref_element, _char_height_lookup(doc))
        if ref_element is not None else None
    )

    # figure captions copy the {{figure_template}} picture's caption, else the
    # reference table's caption style (copied now: both are dropped at the end)
    figure_cap_src = _find_figure_caption(doc)
    if figure_cap_src is None and ref_element_copy is not None:
        figure_cap_src = ref_element_copy.find(f"{{{_HP}}}caption")
    figure_para_cache: dict[str, str] = {}
    # 표 제목 글상자 원형 (#82): copied now, the prototype is dropped at the end
    title_box_src = _find_title_box(doc)
    title_box_proto = (
        copy.deepcopy(title_box_src) if title_box_src is not None and caption_box else None
    )
    # table numbers: "<표 Ⅱ-1>" per chapter, or one "<표 N>" sequence through the
    # document when the template's title box asks for it ({{label:serial}}) or the
    # caller does (table_numbering="serial"; "chapter" overrides the template)
    if table_numbering not in (None, "serial", "chapter"):
        raise ValueError(f"table_numbering must be 'serial' or 'chapter', not {table_numbering!r}")
    table_serial = table_numbering == "serial" or (
        table_numbering is None and title_box_src is not None
        and SERIAL_LABEL_TOKEN in _rect_text(title_box_src)
    )
    h2_box_src = _find_title_box(doc, H2_BOX_TOKEN)
    h2_box_proto = copy.deepcopy(h2_box_src) if h2_box_src is not None else None
    h2_seq = 0
    for proto in (title_box_proto, h2_box_proto):
        if proto is None:
            continue
        # a title wraps in the narrow box: justified, its short lines spread their words
        # across the box, so the box paragraphs are left-aligned
        box_para_cache: dict[str, str] = {}
        box_break_cache: dict[str, str] = {}
        for bp in proto.iter(f"{{{_HP}}}p"):
            left = _left_para_pr(doc, bp.get("paraPrIDRef"), box_para_cache)
            left = _word_break_para_pr(doc, left, box_break_cache)
            if left is not None:
                bp.set("paraPrIDRef", left)

    # headings need a linesegarray cloned from a real same-style heading, or Hangul
    # demotes the 2nd+ authored heading to body (see docs/author-backlog.md item C)
    lineseg_by_style = _lineseg_index(doc)

    first_placed = None

    def place(element) -> None:
        """Move a freshly-built element before the marker (else leave appended)."""
        nonlocal first_placed
        if marker is not None:
            element.getparent().remove(element)
            marker.element.addprevious(element)
            if first_placed is None:
                first_placed = element

    def add_runs(para, text: str, base_char: str | None) -> None:
        for seg in inline_segments(text):
            # size-preserving bold/italic (plain ensure_run_style can grab a 20pt
            # charPr); plain text keeps the paragraph style's base char
            char = (
                _emphasis_char(doc, base_char, bold=seg.bold, italic=seg.italic)
                if seg.bold or seg.italic
                else base_char
            )
            write_text(para, seg.text, char, base_char)

    fn_used: set[str] = set()
    fn_missing: list[str] = []

    # hyperlinks (issue #27): a template 「하이퍼링크」 character style, if any
    hl_char = None
    for i in infos.values():
        if "하이퍼링크" in (i.name or "") or "hyperlink" in (i.name or "").lower():
            try:
                hl_char = doc.styles.get(i.style_id).char_pr_id_ref
            except Exception:
                hl_char = None
            break
    blue_cache: dict = {}

    def link_char(char):
        if blue_links:
            if char not in blue_cache:
                blue_cache[char] = _blue_link_char(doc, char)
            return blue_cache[char]
        return hl_char if hl_char is not None else char

    left_para_cache: dict[str, str] = {}
    none_heading_cache: dict[str, str] = {}
    outline_cache: dict[tuple[str, int], str] = {}
    cell_para_cache: dict[str, str] = {}
    word_break_cache: dict[str, str] = {}
    box_align_cache: dict[str, str] = {}
    outline_numbering_id: str | None = None
    outline_tried = False

    def resolve_para(base_para, txt: str):
        if not links or link_align == "keep" or not txt:
            return base_para
        if should_left_align(txt, mode=link_align):
            return _left_para_pr(doc, base_para, left_para_cache)
        return base_para

    def emit_link(para, label: str, url: str, char) -> None:
        from lxml import etree

        xml = link_run_xml(unmask_escapes(label), unmask_escapes(url), link_char(char))
        para.element.append(etree.fromstring(xml))
        result.links += 1

    def emit_text(para, s: str, char) -> None:
        """Add *s* as a run, with each link in it as a hyperlink-field run."""
        pieces = link_pieces(s, unmask=False) if links else [(s, None)]
        if all(u is None for _, u in pieces):
            para.add_run(unmask_escapes(s), char_pr_id_ref=char)
            return

        for t, u in pieces:
            if u is None:
                if t:
                    para.add_run(unmask_escapes(t), char_pr_id_ref=char)
            else:
                emit_link(para, t, u, char)
        if pieces[-1][1] is not None:
            # Hangul draws the paragraph's bullet/number in the *last* run's char, so
            # a paragraph ending in a (blue) link would get a blue bullet — close it
            # with an empty run in the surrounding char
            para.add_run("", char_pr_id_ref=char)

    char_height = _char_height_lookup(doc)
    _eq_count = [sum(len(sec.element.findall(f".//{{{_HP}}}equation")) for sec in doc.sections)]

    def emit_equation(para, latex: str, char) -> None:
        """Append *latex* to *para* as a Hangul equation object (issue #5)."""
        from lxml import etree

        conv = latex_to_hwp(latex)
        for w in conv.warnings:
            msg = f"equation ${latex.strip()}$: {w}"
            if msg not in result.warnings:
                result.warnings.append(msg)
        _eq_count[0] += 1
        base = char_height(char) or 1000
        para.element.append(etree.fromstring(equation_run_xml(
            conv.script, 0x9E000000 + _eq_count[0], char,
            base_unit=base, z_order=_eq_count[0],
        )))
        result.equations += 1

    def write_text(para, text: str, char, ref_char) -> None:
        """Add *text* as runs; ``$…$`` math becomes equation objects (issue #5) and
        the rest goes through :func:`write_plain`."""
        if not math:
            write_plain(para, text, char, ref_char)
            return
        lp = link_pieces(text, unmask=False) if links else [(text, None)]
        if any(u is not None and "$" in t + u for t, u in lp):
            # a link holding a $: links first, so math never splits it apart — a link
            # is one field run, and math in its label stays text (an equation can't
            # sit inside it)
            for t, u in lp:
                if u is None:
                    if t:
                        write_text(para, t, char, ref_char)
                    continue
                if any(k is not None for _, k in math_pieces(t)):
                    msg = f"math in link label [{t}] kept as text"
                    if msg not in result.warnings:
                        result.warnings.append(msg)
                emit_link(para, unescape_dollars(t), u, char)
            if lp[-1][1] is not None:
                para.add_run("", char_pr_id_ref=char)
            return
        pieces = math_pieces(text)
        if len(pieces) == 1 and pieces[0][1] is None:
            write_plain(para, unescape_dollars(text), char, ref_char)
            return
        for t, kind in pieces:
            if kind is None:
                if t:
                    write_plain(para, unescape_dollars(t), char, ref_char)
            else:
                emit_equation(para, t, ref_char)
        if pieces[-1][1] is not None:
            # like links: keep the paragraph's last run a text run in the base char
            para.add_run("", char_pr_id_ref=char)

    def write_plain(para, text: str, char, ref_char) -> None:
        """Add *text* as runs, turning each ``[^id]`` into a footnote control in place.

        Text before/after a reference stays a normal run (in *char*); the reference
        run uses *ref_char* (the paragraph's base char, so the mark isn't bold just
        because it sits in a bold span). A reference with no definition is left as
        literal text and reported. Shared by body paragraphs and table cells."""
        last = 0
        for m in _FOOTNOTE_REF_RE.finditer(text):
            fid = m.group(1)
            if fid not in fn_defs:
                if fid not in fn_missing:
                    fn_missing.append(fid)
                continue  # leave the literal [^id]
            if m.start() > last:
                emit_text(para, text[last : m.start()], char)
            _emit_footnote(para, fn_defs[fid], ref_char)
            fn_used.add(fid)
            result.footnote_uses[(fid, fn_defs[fid])] += 1
            last = m.end()
        if last < len(text) or last == 0:
            emit_text(para, text[last:], char)

    body_style = roles.get("BODY")
    body_para = infos[body_style].para_pr_id if body_style in infos else None

    # footnote wiring (issue #23): the note paragraph's style/char, a continuous
    # number seed (so chained parts keep counting), and a unique instId generator.
    fn_sid, fn_para, fn_char = _footnote_style(doc, infos, body_style, body_para)
    _fn_count = [_count_footnotes(doc)]  # continue numbering past existing footnotes
    fn_format = _section_footnote_format(target_section)
    if fn_defs and not _section_has_footnote_pr(target_section):
        result.warnings.append(
            "template section has no <hp:footNotePr>; footnotes may not number/format "
            "as expected — add footnote settings to the section (한글: 입력>각주)."
        )

    def _emit_footnote(para, note_text: str, body_char) -> None:
        _fn_count[0] += 1
        # Hangul's own notes start with a space after the auto-number ("1) 기관별로…")
        note = " " + note_text.strip()
        if links:
            result.links += sum(1 for _, u in link_pieces(note) if u is not None)
        effective_fn_para = resolve_para(fn_para, note_text)
        run_el = _build_footnote_run(
            _fn_count[0], 0xA0000000 + _fn_count[0], note,
            fn_sid, effective_fn_para, fn_char, body_char, fn_format,
            links=links, link_char=link_char(fn_char) if links else None,
        )
        para.element.append(run_el)

    # chapter label for table captions ({{chapter_number}}). Prefer the explicit
    # value (the AI knows the chapter); else best-effort count of outline level-0
    # paragraphs before the insertion point, incremented per authored "# " heading.
    explicit_chapter = None if chapter is None else str(chapter)
    chapter_count = 0
    if explicit_chapter is None:
        for p in doc.paragraphs:
            if marker is not None and p.element is marker.element:
                break
            pp = doc.styles.paragraph_property(p.para_pr_id_ref)
            if pp and pp.heading and pp.heading.type == "OUTLINE" and pp.heading.level == 0:
                chapter_count += 1

    def chapter_label() -> str | None:
        if explicit_chapter is not None:
            return explicit_chapter
        return str(chapter_count) if chapter_count else None

    blocks = parse_markdown(
        markdown, math=math, literal_bullets=literal_bullets
    )
    # per-chapter caption numbers (#92): with no explicit --chapter, a document whose
    # H1 titles carry literal chapter numbers ("# Ⅲ. …") numbers captions per chapter
    # ``lead_chapter``: the label of the chapter whose heading is *not* in this text
    # (a slot, e.g. the brief's {{ch1_title}}); it numbers the captions before the first H1
    per_chapter = explicit_chapter is None and (
        bool(lead_chapter)
        or any(
            isinstance(b, Block) and b.kind == "heading" and b.level == 1
            and chapter_label_of(b.raw_text or b.text)
            for b in blocks
        )
    )
    _resolve_cross_refs(
        blocks, chapter_label(), result.warnings, figure_start=_count_figures(doc),
        per_chapter=per_chapter, lead_chapter=lead_chapter,
        table_serial=table_serial,
        table_start=_count_titled_tables(doc) if table_serial else 0,
        figure_serial=table_serial,  # figures follow the tables' numbering (#16)
    )
    heads, caps = _box_titles(blocks)
    if box_titles is not None:  # a build: the titles of all its parts
        heads, caps = box_titles
    for proto, titles in ((h2_box_proto, heads), (title_box_proto, caps)):
        if proto is not None:
            _widen_box(proto, titles, _glyph_width_lookup(doc))
    if any(isinstance(b, TableBlock) for b in blocks) and not designated:
        result.warnings.append(
            "no {{table…}} token found — generated tables use "
            + ("the first table's format" if ref_element is not None else "a generic default")
            + "; mark the reference table's caption with {{table_template}} or pass "
            "--table-template '<caption text>' to copy the house style."
        )

    # contextual heading spacing: a heading gets one blank paragraph above it, sized
    # to its own level (## gap taller than ### gap), UNLESS it hugs its parent — i.e.
    # it sits directly under a shallower heading and the author left no blank line.
    # A fixed style margin can't express this (same style is used both hugging and
    # after content), so the gap is a real paragraph inserted per-heading. Honors an
    # author's explicit blank line (forces a gap) and fills tightly-packed Markdown.
    prev_block: Block | TableBlock | None = None

    def _wants_gap(prev: Block | TableBlock | None, cur: Block) -> bool:
        if prev is None:  # the first authored block never gets a leading gap
            return False
        hugging = (
            isinstance(prev, Block)
            and prev.kind == "heading"
            and prev.level < cur.level
            and cur.blank_before == 0
        )
        return not hugging

    side_para_cache: dict[str, str] = {}

    def _emit_table_side_line(text: str, align: str, char, *, keep: bool = False) -> None:
        """A small line of its own above/below a table: its unit, or a note line."""
        para = _add_paragraph(
            target_section, "", style_id_ref=body_style, include_run=False,
            para_pr_id_ref=aligned_para_pr(
                doc, body_para, side_para_cache, align, keep_with_next=keep
            ),
        )
        write_text(para, plain_text(text), char, char)
        place(para.element)

    def _emit_heading_gap(cur: Block) -> None:
        h_style = resolve(cur)[0] or body_style  # the heading's own style id
        h_char = doc.styles.get(h_style).char_pr_id_ref if h_style is not None else None
        gap = _add_paragraph(
            target_section, "", style_id_ref=body_style, para_pr_id_ref=body_para, include_run=False
        )
        # an (empty) run carrying the heading's char so the blank line's height tracks
        # the heading size; the BODY paraPr keeps it out of the outline (no ghost number)
        gap.add_run("", char_pr_id_ref=h_char)
        place(gap.element)

    # section boxes hang in the left column with nothing to push the next one down:
    # a section shorter than its box title would let the next box overlap it, so the
    # content height since the last box is estimated and padded (#82)
    h2_need = 0  # text height of the last section box
    h2_used = 0.0  # estimated body height placed since it
    body_pitch, body_em = int(CHAR_W * 1.6), None
    if h2_box_proto is not None:
        b_char = doc.styles.get(body_style).char_pr_id_ref if body_style is not None else None
        b_h = _char_height_lookup(doc)(b_char) if b_char is not None else None
        tw_body = _text_width(target_section)
        if b_h:
            # from the font, not a template lineseg: a body paragraph holding a
            # picture or box has a line as tall as that object
            body_pitch = int(b_h * 1.6)
        if b_h and tw_body:
            body_em = tw_body / b_h

    for block in blocks:
        gap_needed = (
            isinstance(block, Block)
            and block.kind == "heading"
            and _wants_gap(prev_block, block)
        )
        prev_block = block  # remembered for the next block's hug check
        if gap_needed:
            _emit_heading_gap(block)

        if isinstance(block, Block) and block.kind == "heading" and block.level == 1:
            h2_seq = 0  # section numbers restart each chapter
            h2_need = 0
        elif h2_need and not (
            isinstance(block, Block) and block.kind == "heading" and block.level == 2
        ):
            if isinstance(block, Block) and block.kind != "math":
                h2_used += body_pitch * (
                    _wrapped_lines(plain_text(block.text), body_em) if body_em else 1
                )
            else:  # a table / figure / equation
                if isinstance(block, TableBlock) and block.unit:
                    h2_used += body_pitch
                if (
                    (isinstance(block, FigureBlock)
                     or isinstance(block, TableBlock) and block.caption)
                    and title_box_proto is not None and h2_used < h2_need
                ):
                    # its own title box hangs in the same column: start it below the
                    # section box's title so the two don't overlap
                    for _ in range(-(-int(h2_need - h2_used) // body_pitch)):
                        pad = _add_paragraph(
                            target_section, "", style_id_ref=body_style,
                            para_pr_id_ref=body_para,
                        )
                        place(pad.element)
                    h2_used = h2_need
                if isinstance(block, TableBlock):
                    # rows of one body line each (a floor: cells may wrap), + note row
                    notes = len(block.note.split("\n")) if block.note else 0
                    h2_used += body_pitch * (block.n_rows + notes)
                elif isinstance(block, FigureBlock):
                    h2_used = float("inf")  # a picture is taller than any section title
                else:  # a display equation: about two body lines
                    h2_used += body_pitch * 2
        if (
            h2_box_proto is not None
            and isinstance(block, Block) and block.kind == "heading" and block.level == 2
        ):
            # the template sets section titles in a left-column box (#82): an empty
            # body paragraph anchors a filled copy, in place of the heading paragraph
            h2_seq += 1
            if gap_needed:
                h2_used += body_pitch
            deficit = h2_need - h2_used
            for _ in range(-(-int(deficit) // body_pitch) if deficit > 0 else 0):
                pad = _add_paragraph(
                    target_section, "", style_id_ref=body_style, para_pr_id_ref=body_para,
                )
                place(pad.element)
            anchor = _add_paragraph(
                target_section, "", style_id_ref=body_style, para_pr_id_ref=body_para,
                include_run=False,
            )
            run = anchor.add_run(
                "", char_pr_id_ref=doc.styles.get(body_style).char_pr_id_ref
                if body_style is not None else None,
            )
            # the parser's number-stripped title ("1.1 배경" → "배경")
            title = block.text
            box, h2_need = _title_box_sized(
                h2_box_proto, f"{h2_seq:02d}", title, run_writer=add_runs,
                shape_id=_det.randint(1_000_000_000, 2_000_000_000), label_token="{{num}}",
                char_height=_char_height_lookup(doc),
            )
            h2_used = body_pitch  # the anchor line itself
            run.element.insert(0, box)
            place(anchor.element)
            result.placed += 1
            continue

        if isinstance(block, FigureBlock):
            table = _build_figure(
                doc, target_section, block, base_dir=base_path,
                cap_src=figure_cap_src,
                note_zone=table_fmt.note if table_fmt is not None else None,
                body_style=body_style, body_para=body_para,
                body_char=doc.styles.get(body_style).char_pr_id_ref if body_style else None,
                ref_el=ref_element_copy, para_cache=figure_para_cache,
                text_writer=write_text, run_writer=add_runs, warnings=result.warnings,
                title_box=title_box_proto,
            )
            place(table.paragraph.element)
            result.placed += 1
            result.figures += 1
            continue

        if _is_summary_box(block):
            box_para = None
            box_char = doc.styles.get(body_style).char_pr_id_ref if body_style else None
            if h2_box_proto is not None and table_fmt is not None and table_fmt.body.char:
                # the issue brief: its BODY style is the untouched 바탕글 (a serif), and
                # the published box is set like a table's cells, justified (#17)
                box_char = table_fmt.body.char
                box_para = _word_break_para_pr(
                    doc,
                    aligned_para_pr(doc, table_fmt.body.para, box_align_cache, "JUSTIFY"),
                    word_break_cache,
                )
            table = _build_summary_box(
                doc, target_section, block, body_style=body_style, body_para=body_para,
                body_char=box_char, cell_para=box_para, text_writer=write_text,
            )
            place(table.paragraph.element)
            result.placed += 1
            continue

        if isinstance(block, TableBlock):
            # the unit and (without a note row in the format) the notes are set in the
            # letters of the table's cells, smaller than the body's (#14)
            side_char = table_fmt.body.char if table_fmt is not None else None
            if side_char is None and body_style is not None:
                side_char = doc.styles.get(body_style).char_pr_id_ref
            if block.unit:
                _emit_table_side_line(block.unit, "RIGHT", side_char, keep=True)
            table = _build_table(
                doc, target_section, block, table_fmt, body_style, body_para,
                ref_element_copy, chapter_label(), equal_columns=equal_columns,
                text_writer=write_text,
                para_resolver=lambda base, txt: _tight_cell_para_pr(
                    doc, resolve_para(base, txt), cell_para_cache
                ),
                cell_para_resolver=lambda base, txt: _word_break_para_pr(
                    doc, _tight_cell_para_pr(doc, resolve_para(base, txt), cell_para_cache),
                    word_break_cache,
                ),
                run_writer=add_runs,
                title_box=title_box_proto,
            )
            place(table.paragraph.element)
            if block.note and (table_fmt is None or table_fmt.note is None):
                for line in block.note.split("\n"):
                    _emit_table_side_line(line, "LEFT", side_char)
            result.placed += 1
            continue

        if block.kind == "math":
            eq_sid = body_style
            for i in infos.values():
                if "수식" in (i.name or "") or "equation" in (i.name or "").lower():
                    eq_sid = i.style_id
                    break
            eq_para_pr = infos[eq_sid].para_pr_id if eq_sid in infos else body_para
            eq_char = doc.styles.get(eq_sid).char_pr_id_ref if eq_sid is not None else None
            eq_para = _add_paragraph(
                target_section, "", style_id_ref=eq_sid, para_pr_id_ref=eq_para_pr, include_run=False
            )
            emit_equation(eq_para, block.text, eq_char)
            eq_para.add_run("", char_pr_id_ref=eq_char)
            place(eq_para.element)
            result.placed += 1
            continue

        if block.kind == "rule":
            # a Markdown thematic break (`---`) → a full-width horizontal line, as its
            # own (BODY-styled) paragraph; spans the section's text column.
            width = _text_width(target_section) or 14400
            rule_para = _add_paragraph(
                target_section, "", style_id_ref=body_style, para_pr_id_ref=body_para, include_run=False
            )
            rule_para.add_line(0, 0, width, 0, treat_as_char=True)
            line_el = rule_para.element.find(f".//{{{_HP}}}line")
            if line_el is not None:
                # python-hwpx writes the line's points in the paragraph namespace
                # (<hp:startPt>/<hp:endPt>), but Hangul requires them in the core
                # namespace (<hc:startPt>/<hc:endPt>) and refuses the file otherwise.
                for tag in ("startPt", "endPt"):
                    pt = line_el.find(f"{{{_HP}}}{tag}")
                    if pt is not None:
                        fixed = line_el.makeelement(f"{{{_HC}}}{tag}", dict(pt.attrib))
                        pt.getparent().replace(pt, fixed)
                # a flat line has zero-height boxes; give them height 1 (consistent
                # with Hangul's own horizontal lines, whose curSz height is 1) so the
                # line always renders
                for tag in ("orgSz", "curSz", "sz"):
                    box = line_el.find(f"{{{_HP}}}{tag}")
                    if box is not None and (box.get("height") or "0") == "0":
                        box.set("height", "1")
            place(rule_para.element)
            result.placed += 1
            continue

        if literal_bullets and block.kind == "bullet":
            body_style_id = roles.get("BODY")
            style_id = body_style_id
            role = "BODY"
            base_char = doc.styles.get(style_id).char_pr_id_ref if style_id is not None else None
            text = block.raw_text or block.text
            if bullet_levels:
                target_bullet_role = _ranked("BULLET_", bullet_levels, block.level)
                target_style_id = roles.get(target_bullet_role)
                target_para_pr = (
                    infos[target_style_id].para_pr_id
                    if target_style_id in infos
                    else None
                )
                para_pr = _none_heading_para_pr(doc, target_para_pr, none_heading_cache)
            else:
                para_pr = infos[style_id].para_pr_id if style_id in infos else None
        else:
            style_id, role = resolve(block)
            if role == "HEADING_1" and explicit_chapter is None:
                chapter_count += 1
            if style_id is None:
                style_id = roles.get("BODY")
                if role not in result.unmapped_roles and role != "BODY":
                    result.unmapped_roles.append(role)
            para_pr = infos[style_id].para_pr_id if style_id in infos else None
            base_char = doc.styles.get(style_id).char_pr_id_ref if style_id is not None else None

            info = infos.get(style_id)
            if block.kind == "heading":
                text = (
                    (block.raw_text or block.text)
                    if literal_numbering
                    else _heading_render_text(block, info)
                )
            elif block.kind == "bullet":
                text = _bullet_render_text(block, role, info)
            else:
                text = block.text

            if literal_numbering and block.kind == "heading":
                if outline_numbering_id is None and not outline_tried:
                    outline_tried = True
                    outline_numbering_id = _ensure_blank_outline_numbering(
                        doc, target_section
                    )
                if outline_numbering_id is not None and block.level <= 3:
                    para_pr = _outline_heading_para_pr(
                        doc, para_pr, block.level - 1, outline_numbering_id,
                        outline_cache,
                    )
                else:
                    para_pr = _none_heading_para_pr(doc, para_pr, none_heading_cache)

        effective_para = resolve_para(para_pr, text)
        # build the paragraph empty, then add one run per inline segment so
        # **bold** / *italic* become real runs (bold uses the same font family's
        # bold weight via ensure_run_style); plain text is a single run.
        para = _add_paragraph(
            target_section, "", style_id_ref=style_id, para_pr_id_ref=effective_para, include_run=False
        )
        add_runs(para, text, base_char)
        # headings: clone a linesegarray from a real same-style heading so Hangul
        # keeps them as outline headings (item C) — only when one isn't already there
        if (
            block.kind == "heading"
            and not literal_numbering
            and str(style_id) in lineseg_by_style
            and para.element.find(f"{{{_HP}}}linesegarray") is None
        ):
            lsa = copy.deepcopy(lineseg_by_style[str(style_id)])
            # python-hwpx >= 2.11 drops a "stale" cache at save time when any
            # lineseg's textpos exceeds the paragraph's text length — the clone
            # came from a (usually longer) template heading, so collapse it to a
            # single lineseg at textpos 0, which is valid for any heading text
            # while keeping the outline flags Hangul looks for.
            segs = lsa.findall(f"{{{_HP}}}lineseg")
            for extra in segs[1:]:
                lsa.remove(extra)
            if segs:
                segs[0].set("textpos", "0")
            para.element.append(lsa)
        place(para.element)
        result.placed += 1

    # footnote bookkeeping: a [^id] without a definition stays literal text, and a
    # definition nothing references is dropped — both are almost always typos
    if fn_missing:
        result.warnings.append(
            "footnote reference(s) without a definition left as text: "
            + ", ".join(f"[^{f}]" for f in fn_missing)
        )
    unused = [f for f in fn_defs if f not in fn_used]
    if unused:
        result.warnings.append(
            "footnote definition(s) never referenced (dropped): "
            + ", ".join(f"[^{f}]" for f in unused)
        )

    if warn_repeated_footnotes:
        result.warnings += _repeated_footnotes_warning(result.footnote_uses)

    if marker is not None:
        # if the marker paragraph opens its 구역 (carries <hp:secPr>), move that
        # secPr-bearing run onto the first authored paragraph before deleting the
        # marker — otherwise the section loses its boundary and collapses into the
        # previous one (a dedicated empty appendix section is exactly this shape).
        opener = _section_opener_run(marker.element)
        if opener is not None and first_placed is not None:
            first_placed.insert(0, opener)
            marker.element.getparent().remove(marker.element)
        elif opener is not None:
            # nothing authored: keep the opener paragraph, just drop the marker text
            for run in list(marker.element.findall(f"{{{_HP}}}run")):
                if run is not opener:
                    marker.element.remove(run)
        else:
            marker.element.getparent().remove(marker.element)

    # single-part write into a multi-marker template: don't leave the other
    # markers ({{intro}}, {{references}}, …) sitting in the output as literal
    # text. fill_sections keeps this off and strips once, after all parts land.
    if strip_other_markers:
        n = _strip_unfilled_markers(doc)
        if n:
            result.warnings.append(
                f"stripped {n} unfilled marker(s) (no content supplied for them)"
            )

    # Clean template reference elements, update preview parts, and audit leftover tokens
    # once the final markers and content have settled.
    if strip_table_token:
        _drop_reference_tables(doc)
        _drop_title_box_prototypes(doc)
        _drop_figure_template_paragraphs(doc)
        if designated and ref_element is not None and ref_element.getparent() is not None:
            _strip_table_token(ref_element)
            ref_section.mark_dirty()
        _update_preview_parts(doc)
        leftovers = _find_residual_tokens(doc)
        if leftovers:
            toks = ", ".join(sorted(set(leftovers)))
            result.warnings.append(
                f"unconsumed template marker(s) left in document: {toks}"
            )

    part_name = target_section.part_name if result.inserted_at_marker else None
    save_document(doc, output or template)
    if part_name and summary_rows:
        result.warnings += fill_summary_form(output or template, part_name, summary_rows)
    if part_name and ref_headers is not None:
        format_references(output or template, part_name, ref_headers)
    return result


def fill_sections(
    template: Path | str,
    parts: list[tuple[str, str]],
    *,
    output: Path | str | None = None,
    chapter: str | int | None = None,
    table_template: str | None = None,
    equal_columns: bool = False,
    links: bool = True,
    blue_links: bool = False,
    math: bool = True,
    link_align: str = "auto",
    literal_numbering: bool = False,
    literal_bullets: bool = False,
    base_dir: Path | str | None = None,
    lead_chapters: dict[str, str] | None = None,
    caption_box: bool = True,
    table_numbering: str | None = None,
) -> AuthorResult:
    """Fill several named markers, each from its own Markdown part.

    *parts* is ``[(marker_token, markdown), …]`` — e.g. ``[("{{summary}}", …),
    ("{{body}}", …), ("{{references}}", …)]``. Each part is placed at its own
    marker (so 요약·들어가며·본문·참고문헌 land in their own sections with their own
    running heads), consuming that marker. Implemented by chaining
    :func:`fill_from_markdown` so its block/table/cross-ref logic is reused
    unchanged. The aggregate result sums the per-part counts and warnings.
    """
    import tempfile

    agg = AuthorResult()
    if not parts:
        return agg
    final_out = Path(output) if output else Path(template)
    tmp_dir = Path(tempfile.mkdtemp(prefix="fill-sections-"))
    try:
        src: Path | str = template
        last = len(parts) - 1
        # title boxes get one width through the whole document, not one per part
        titles = [
            _box_titles(parse_markdown(md, math=math, literal_bullets=literal_bullets))
            for _, md in parts
        ]
        box_titles = ([t for h, _ in titles for t in h], [t for _, c in titles for t in c])
        for i, (token, markdown) in enumerate(parts):
            dest = final_out if i == last else tmp_dir / f"step{i}.hwpx"
            res = fill_from_markdown(
                src,
                markdown,
                output=dest,
                chapter=chapter,
                table_template=table_template,
                marker_token=token,
                equal_columns=equal_columns,
                strip_table_token=(i == last),
                links=links,
                blue_links=blue_links,
                math=math,
                link_align=link_align,
                literal_numbering=literal_numbering,
                literal_bullets=literal_bullets,
                base_dir=base_dir,
                lead_chapter=(lead_chapters or {}).get(token),
                caption_box=caption_box,
                table_numbering=table_numbering,
                warn_repeated_footnotes=False,  # counted over all parts below
                box_titles=box_titles,
            )
            agg.footnote_uses += res.footnote_uses
            agg.placed += res.placed
            agg.figures += res.figures
            agg.links += res.links
            agg.equations += res.equations
            agg.instructions_removed += res.instructions_removed
            agg.unmapped_roles += [
                r for r in res.unmapped_roles if r not in agg.unmapped_roles
            ]
            agg.warnings += [f"[{token}] {w}" for w in res.warnings]
            src = dest
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    agg.warnings += _repeated_footnotes_warning(agg.footnote_uses)
    # consume markers for parts that weren't supplied, so no literal {{x}} survives
    doc = _det.open_document(str(final_out))
    n = _strip_unfilled_markers(doc)
    _drop_reference_tables(doc)
    _drop_title_box_prototypes(doc)
    _drop_figure_template_paragraphs(doc)
    _update_preview_parts(doc)
    leftovers = _find_residual_tokens(doc)
    if leftovers:
        toks = ", ".join(sorted(set(leftovers)))
        agg.warnings.append(
            f"unconsumed template marker(s) left in document: {toks}"
        )
    save_document(doc, final_out)
    if n:
        agg.warnings.append(f"stripped {n} unfilled marker(s) not supplied by this build")
    return agg


def build_report(
    manifest: Path | str,
    *,
    output: Path | str | None = None,
    links: bool | None = None,
    blue_links: bool | None = None,
    math: bool | None = None,
    link_align: str | None = None,
    literal_numbering: bool | None = None,
    literal_bullets: bool | None = None,
    meta: Path | str | dict | None = None,
    author: str | None = None,
    toc: bool | None = None,
) -> AuthorResult:
    """Assemble a multi-section report from a JSON manifest into one template.

    The manifest (paths relative to its own directory) names the template and the
    Markdown for each part; parts are placed at their markers via
    :func:`fill_sections` (front-to-back order), so 요약·들어가며·본문·참고문헌 land in
    their own sections. A part may be a single file or a list (concatenated)::

        {
          "template": "전략과제.normalized.hwpx",
          "output": "최종보고서.hwpx",
          "chapter": null,
          "parts": {
            "summary": "src/00_요약.md",
            "intro": "들어가며.md",
            "body": ["src/01_서론.md", "src/02_동향.md"],
            "references": "src/09_참고문헌.md"
          }
        }

    A part whose marker isn't in the template falls back (append to last section)
    with a warning — surfaced in the result, prefixed by the marker.

    Optional manifest keys ``"links"`` (default true) / ``"blue_links"`` mirror the
    ``write`` options, as does ``"math"`` (default true); the *links* /
    *blue_links* / *math* arguments override them.

    Cover/colophon metadata (#32): ``"meta"`` names a ``meta.json`` (or holds the
    object inline); a part file may instead open with a ``---`` front-matter block
    (stripped from the body). The *meta* argument (``--meta``) overrides the
    manifest's, and both override front matter. After the parts land, the
    ``{{title}}``·``{{report_number}}``… slots are filled through ``form fill`` and
    ``content.hpf``'s title/creator are set — see
    :func:`~hwp_agent.ops.report_meta.apply_report_meta` (*author* is the
    ``--author`` fallback for creator).

    목차 (#33): the template's sample 차례·표 차례·그림 차례 are rewritten from the
    built headings and captions (:func:`~hwp_agent.ops.toc.fill_toc`), the 차례
    wrapped in Hangul's 차례 field; page numbers are left for Hangul to fill.
    Manifest ``"toc": false`` (or *toc* False, ``--no-toc``) keeps the template's.
    """
    import json
    import tempfile

    from .report_meta import (
        finish_report_meta,
        first_heading,
        load_meta,
        meta_keys,
        split_front_matter,
    )

    mpath = Path(manifest)
    data = json.loads(mpath.read_text(encoding="utf-8"))
    base = mpath.parent

    def _resolve(p: str) -> str:
        return p if Path(p).is_absolute() else str(base / p)

    template = _resolve(data["template"])
    parts_cfg = data.get("parts", {})
    part_order = ("summary", "intro", "body", "references", "appendix")
    parts: list[tuple[str, str]] = []
    front: dict = {}  # merged front matter, earlier files win
    for name in part_order:
        if name not in parts_cfg:
            continue
        files = parts_cfg[name]
        if isinstance(files, str):
            files = [files]
        texts = []
        for f in files:
            fm, text = split_front_matter(Path(_resolve(f)).read_text(encoding="utf-8"))
            front = {**meta_keys(fm), **front}
            # each file names its images relative to its own folder; rebase before
            # joining (paths that don't exist there fall back to the manifest folder)
            texts.append(rebase_figure_paths(text, Path(_resolve(f)).parent))
        parts.append(("{{" + name + "}}", "\n\n".join(texts)))
    if not parts:
        raise ValueError("manifest has no 'parts' to assemble")
    fallback_title = next((t for _, md in parts if (t := first_heading(md))), None)

    # 정책이슈브리프 (#91): a template with {{ch1}}… takes the body chapter by chapter
    # — one chapter section each, later chapters in the last one — and the chapter
    # wings / Contents / opening titles are slots derived from the H1s
    from .brief import brief_parts, expand_template, is_brief_template

    brief_slots: dict[str, str] = {}
    brief_warnings: list[str] = []
    lead_chapters: dict[str, str] = {}
    fitted: Path | None = None  # the brief template with a section per chapter
    if is_brief_template(template):
        bi = next((i for i, (m, _) in enumerate(parts) if m == "{{body}}"), None)
        if bi is not None:
            bp = brief_parts(parts[bi][1])
            parts[bi : bi + 1] = [("{{" + k + "}}", v) for k, v in bp.parts.items()]
            brief_slots, brief_warnings = bp.slots, bp.warnings
            lead_chapters = {"{{" + k + "}}": v for k, v in bp.lead_chapters.items()}
            refs = any(m == "{{references}}" and md.strip() for m, md in parts)
            fitted_dir = tempfile.TemporaryDirectory(prefix="brief-")  # goes with this call
            fitted = Path(fitted_dir.name) / "template.hwpx"
            brief_warnings += expand_template(template, fitted, bp, references=refs)

    meta_src = meta if meta is not None else data.get("meta")
    if isinstance(meta_src, str):
        meta_src = _resolve(meta_src)
    meta_dict = None
    if meta_src is not None or front:
        meta_dict = {**front, **load_meta(meta_src)}
    if brief_slots:
        meta_dict = {**(meta_dict or {}), **brief_slots}

    out = output if output is not None else data.get("output")
    if out is not None and not Path(out).is_absolute():
        out = str(base / out)
    result = fill_sections(
        fitted or template,
        parts,
        output=out or template,
        chapter=data.get("chapter"),
        table_template=data.get("table_template"),
        equal_columns=data.get("equal_columns", False),
        caption_box=data.get("caption_box", True),
        table_numbering=data.get("table_numbering"),
        links=data.get("links", True) if links is None else links,
        blue_links=data.get("blue_links", False) if blue_links is None else blue_links,
        math=data.get("math", True) if math is None else math,
        link_align=data.get("link_align", "auto") if link_align is None else link_align,
        literal_numbering=(
            data.get("literal_numbering", False)
            if literal_numbering is None
            else literal_numbering
        ),
        literal_bullets=(
            data.get("literal_bullets", False)
            if literal_bullets is None
            else literal_bullets
        ),
        base_dir=base,
        lead_chapters=lead_chapters,
    )
    result.warnings += brief_warnings
    result.toc_page_slots = fitted is not None
    if (data.get("toc", True) if toc is None else toc):
        from .toc import fill_toc

        toc_res = fill_toc(out or template)
        if toc_res.filled:
            result.toc = toc_res.summary()
        result.warnings += [f"[목차] {w}" for w in toc_res.warnings]
    finish_report_meta(
        result, out or template, meta_dict, fallback_title=fallback_title, author=author
    )
    return result
