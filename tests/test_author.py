"""Tests for hwp_agent.ops.author (Markdown -> styled fill)."""

from __future__ import annotations

from pathlib import Path

import pytest

from hwp_agent.ops import (
    TableBlock,
    fill_from_markdown,
    inline_segments,
    parse_markdown,
    plain_text,
    role_map,
)
from hwp_agent.ops import _hwpx_compat as _hc
from hwp_agent.ops.author import _add_paragraph

REPO_ROOT = Path(__file__).resolve().parents[1]
TYPE1 = REPO_ROOT / "tests" / "fixtures" / "sample_hwpx.hwpx"
DEFAULT_TPL = REPO_ROOT / "src" / "hwp_agent" / "assets" / "default-template.hwpx"


def test_parse_markdown_blocks() -> None:
    md = "# 제목\n\n본문 한 줄.\n이어지는 줄.\n\n- 항목 하나\n- 항목 둘\n\n## 소제목\n"
    blocks = parse_markdown(md)
    kinds = [(b.kind, b.level) for b in blocks]
    assert kinds == [
        ("heading", 1),
        ("paragraph", 0),  # the two consecutive lines merge into one paragraph
        ("bullet", 1),
        ("bullet", 1),
        ("heading", 2),
    ]
    assert blocks[1].text == "본문 한 줄. 이어지는 줄."


def test_parse_markdown_keeps_inline_markers() -> None:
    (block,) = parse_markdown("**굵게** 그리고 *기울임*")
    assert block.text == "**굵게** 그리고 *기울임*"  # markers kept for run-building
    assert plain_text(block.text) == "굵게 그리고 기울임"


def test_inline_segments_splits_emphasis() -> None:
    segs = inline_segments("앞 **굵게** 중간 *기울임* 끝")
    assert [(s.text, s.bold, s.italic) for s in segs] == [
        ("앞 ", False, False),
        ("굵게", True, False),
        (" 중간 ", False, False),
        ("기울임", False, True),
        (" 끝", False, False),
    ]
    # no emphasis -> single plain segment
    assert [(s.text, s.bold, s.italic) for s in inline_segments("그냥")] == [
        ("그냥", False, False)
    ]


def test_parse_markdown_detects_pipe_table() -> None:
    md = "본문\n\n| 항목 | 값 |\n|------|:--:|\n| 인구 | 67만 |\n\n다음 a | b 아님\n"
    blocks = parse_markdown(md)
    tables = [b for b in blocks if isinstance(b, TableBlock)]
    assert len(tables) == 1
    t = tables[0]
    assert t.n_rows == 2 and t.n_cols == 2
    assert t.rows == [["항목", "값"], ["인구", "67만"]]
    assert t.aligns == ["left", "center"]
    # the trailing "a | b" line (no delimiter) is NOT a table
    assert any(b.__class__.__name__ == "Block" and "아님" in b.text for b in blocks)


def test_parse_thematic_break() -> None:
    """`---` / `***` / `___` on their own line are horizontal-rule blocks."""
    blocks = parse_markdown("위\n\n---\n\n***\n\n___\n\n- - -\n\n아래\n")
    assert [(b.kind, b.text) for b in blocks] == [
        ("paragraph", "위"),
        ("rule", ""),
        ("rule", ""),
        ("rule", ""),
        ("rule", ""),
        ("paragraph", "아래"),
    ]
    # `--` (only two) is not a rule; a pipe delimiter is still a table, not a rule
    assert [b.kind for b in parse_markdown("--\n")] == ["paragraph"]


def test_strip_manual_heading_numbering() -> None:
    """Manual section numbers in headings are dropped (template auto-numbers)."""
    md = (
        "## 부록 A: 프로젝트\n\n### A-1 세부\n\n## 1.1 배경\n\n"
        "## 제2장 총론\n\n# 부록\n\n## 2024 결산\n\n## A형 조사\n"
    )
    headings = [(b.level, b.text) for b in parse_markdown(md) if b.kind == "heading"]
    assert headings == [
        (2, "프로젝트"),  # "부록 A:" stripped
        (3, "세부"),  # "A-1" stripped
        (2, "배경"),  # "1.1" stripped
        (2, "총론"),  # "제2장" stripped
        (1, "부록"),  # bare "부록" would empty the heading -> kept
        (2, "2024 결산"),  # a year (no delimiter) is not numbering -> kept
        (2, "A형 조사"),  # a single letter without a sub-number -> kept
    ]


def test_heading_raw_text_keeps_literal_number() -> None:
    """raw_text keeps the typed title so non-outline (normalized flat) ladders
    can render their literal numbers (see _heading_render_text)."""
    from hwp_agent.ops.author import _heading_render_text
    from hwp_agent.ops.styles import StyleInfo

    (block,) = parse_markdown("## 1.1 배경\n")
    assert block.text == "배경" and block.raw_text == "1.1 배경"

    def style(heading_type: str) -> StyleInfo:
        return StyleInfo(
            style_id="1", name="x", eng_name="", para_pr_id=None,
            heading_type=heading_type, outline_level=0,
        )

    # OUTLINE style auto-numbers → stripped title (today's behavior)
    assert _heading_render_text(block, style("OUTLINE")) == "배경"
    # plain heading style: the number is literal text → keep the typed title
    assert _heading_render_text(block, style("NONE")) == "1.1 배경"
    # unknown style (unmapped → BODY fallback) keeps the typed title too
    assert _heading_render_text(block, None) == "1.1 배경"


def test_bullet_marker_resupplied_on_glyph_named_plain_style() -> None:
    """A bullet mapped onto a glyph-named plain style (JI manual bullet head)
    gets its literal marker back; BULLET-defined styles render their own."""
    from hwp_agent.ops.author import _bullet_render_text
    from hwp_agent.ops.styles import StyleInfo

    (block,) = parse_markdown("- 항목\n")
    assert block.text == "항목"

    def style(name: str, heading_type: str) -> StyleInfo:
        return StyleInfo(
            style_id="13", name=name, eng_name="", para_pr_id=None,
            heading_type=heading_type, outline_level=None,
        )

    # plain glyph-named style → marker re-supplied as literal text
    assert _bullet_render_text(block, "BULLET_4", style("-", "NONE")) == "- 항목"
    # BULLET-defined style renders the glyph itself → text unchanged
    assert _bullet_render_text(block, "BULLET_1", style("￭ ", "BULLET")) == "항목"
    # unmapped bullet that fell back to BODY → untouched
    assert _bullet_render_text(block, "BODY", style("-", "NONE")) == "항목"


def test_cli_missing_input_file_is_friendly(capsys) -> None:
    """A missing input path is a clear message + exit 2, not a Python traceback."""
    from hwp_agent.cli.main import main

    rc = main(["write", "/no/such/file.md", "--template", str(TYPE1)])
    assert rc == 2
    err = capsys.readouterr().err
    assert "file.md" in err and "Traceback" not in err


# --------------------------------------------------------------------------- #
# cross-references — {label:id} on a table, {ref:id} anywhere
# --------------------------------------------------------------------------- #
def test_cross_ref_resolves_to_table_autonum() -> None:
    """`{label:id}` on a table caption + `{ref:id}` in prose resolves to 표 ch-N."""
    from hwp_agent.ops.author import _resolve_cross_refs

    blocks = parse_markdown(
        "신뢰도 등급 {label:csv_grade}\n"
        "| 등급 | 정의 |\n|------|------|\n| A | 실측 |\n\n"
        "본문에서 {ref:csv_grade}를 참고.\n\n"
        "사업 일람 {label:csv_list}\n"
        "| 코드 | 명 |\n|------|----|\n| P09 | 새연교 |\n\n"
        "또 {ref:csv_list} 참고.\n"
    )
    warnings: list[str] = []
    _resolve_cross_refs(blocks, "부록", warnings)

    tables = [b for b in blocks if isinstance(b, TableBlock)]
    paras = [b.text for b in blocks if not isinstance(b, TableBlock)]
    # label tokens stripped from rendered captions
    assert tables[0].caption == "신뢰도 등급"
    assert tables[1].caption == "사업 일람"
    # refs in prose resolved to autonum text
    assert "표 부록-1" in paras[0] and "{ref:" not in paras[0]
    assert "표 부록-2" in paras[1] and "{ref:" not in paras[1]
    assert warnings == []


def test_cross_ref_unresolved_keeps_token_and_warns() -> None:
    """An unknown `{ref:id}` stays as-is so the issue is visible, plus a warning."""
    from hwp_agent.ops.author import _resolve_cross_refs

    blocks = parse_markdown("본문에서 {ref:없는것}와 {ref:다른것}를 참조.\n")
    warnings: list[str] = []
    _resolve_cross_refs(blocks, "부록", warnings)

    assert "{ref:없는것}" in blocks[0].text and "{ref:다른것}" in blocks[0].text
    assert any("unresolved" in w for w in warnings)
    assert "없는것" in warnings[0] and "다른것" in warnings[0]


def test_cross_ref_in_table_cell_resolves() -> None:
    """`{ref:id}` inside a table cell is resolved too (the matching table use case)."""
    from hwp_agent.ops.author import _resolve_cross_refs

    blocks = parse_markdown(
        "등급표 {label:grade}\n| 등급 | 정의 |\n|---|---|\n| A | 실측 |\n\n"
        "매칭표\n| 이름 | 참조 |\n|---|---|\n| 등급 | {ref:grade} |\n"
    )
    warnings: list[str] = []
    _resolve_cross_refs(blocks, "부록", warnings)
    tables = [b for b in blocks if isinstance(b, TableBlock)]
    # the matching table's second row, second cell now reads "표 부록-1"
    assert tables[1].rows[1][1] == "표 부록-1"


def test_cross_ref_without_chapter_falls_back_to_bare_number() -> None:
    """No chapter set → "표 N" (no chapter prefix), still works."""
    from hwp_agent.ops.author import _resolve_cross_refs

    blocks = parse_markdown(
        "표제 {label:x}\n| a | b |\n|---|---|\n| 1 | 2 |\n\n{ref:x} 참조.\n"
    )
    warnings: list[str] = []
    _resolve_cross_refs(blocks, None, warnings)
    paras = [b.text for b in blocks if not isinstance(b, TableBlock)]
    assert "표 1" in paras[0]


def test_html_comments_are_stripped() -> None:
    """`<!-- … -->` is dropped before parsing — inline, end-of-line, and multi-line."""
    md = (
        "위 문단\n\n"
        "<!-- 한 줄 주석 -->\n"
        "남는 본문 <!-- 줄 안의 주석 --> 계속\n\n"
        "<!-- ## 가려진 헤딩\n* 가려진 bullet\n* 더 가려짐 -->\n\n"
        "아래 문단\n"
    )
    blocks = parse_markdown(md)
    kinds_text = [(b.kind, b.text) for b in blocks if not isinstance(b, TableBlock)]
    # only the visible paragraphs remain
    assert kinds_text == [
        ("paragraph", "위 문단"),
        ("paragraph", "남는 본문  계속"),  # inline comment removed from the line
        ("paragraph", "아래 문단"),
    ]
    # nothing from the multi-line comment leaked
    all_text = " ".join(b.text for b in blocks if not isinstance(b, TableBlock))
    assert "가려진" not in all_text


def test_caption_framing_stripped_from_author_typed_title() -> None:
    """Author may type `<표 N>` / `[그림 N]` framing — strip it to avoid doubling.

    The template's autonum supplies `<표 {chapter}-{seq}>`, so a manually-typed
    framing produces a doubled `<표 N><표 N>` prefix. The strip is defensive — it
    keeps a real title that simply contains `>` later in the line untouched.
    """
    from hwp_agent.ops.author import _CAPTION_FRAMING_RE

    def strip(s: str) -> str:
        return _CAPTION_FRAMING_RE.sub("", s, count=1).lstrip()
    assert strip("<표 부록-1> 참여자 효과 자료 신뢰도 등급") == "참여자 효과 자료 신뢰도 등급"
    assert strip("〈표 Ⅰ-3〉 사업별 매출") == "사업별 매출"
    assert strip("[그림 Ⅱ-2] 추세") == "추세"
    assert strip("<표 부록-1>제목") == "제목"  # no space between framing and title
    # un-framed titles are untouched (no false positives)
    assert strip("참여자 효과") == "참여자 효과"
    assert strip("a > b 비교 결과") == "a > b 비교 결과"  # `>` is mid-line, not framing


def test_table_caption_allows_blank_line_above_table() -> None:
    """A caption separated from its table by one blank line is still its caption.

    Common academic-Markdown style puts a blank line between caption and table —
    `parse_markdown` should still attach the caption (and any `{label:id}` on it)
    to the table, not lose it as a standalone paragraph.
    """
    from hwp_agent.ops.author import _resolve_cross_refs

    blocks = parse_markdown(
        "* 도입 블록 한 줄\n\n"
        "신뢰도 등급 {label:g}\n\n"
        "| 등급 | 정의 |\n|---|---|\n| A | 실측 |\n\n"
        "본문에서 {ref:g} 참고.\n"
    )
    tables = [b for b in blocks if isinstance(b, TableBlock)]
    assert len(tables) == 1
    assert tables[0].caption is not None and "신뢰도 등급" in tables[0].caption
    # the caption is not also present as a standalone paragraph
    paras = [b for b in blocks if not isinstance(b, TableBlock) and b.kind == "paragraph"]
    assert not any("신뢰도 등급" in p.text for p in paras)
    # cross-ref still resolves
    warnings: list[str] = []
    _resolve_cross_refs(blocks, "부록", warnings)
    assert warnings == []
    text_paras = [b.text for b in blocks if not isinstance(b, TableBlock) and b.kind == "paragraph"]
    assert any("표 부록-1" in t for t in text_paras)


def test_cross_ref_duplicate_label_warns_first_wins() -> None:
    """Same id declared on two tables → warning; first declaration wins."""
    from hwp_agent.ops.author import _resolve_cross_refs

    blocks = parse_markdown(
        "첫 표 {label:dup}\n| a | b |\n|---|---|\n| 1 | 2 |\n\n"
        "둘째 표 {label:dup}\n| c | d |\n|---|---|\n| 3 | 4 |\n\n"
        "{ref:dup} 본다.\n"
    )
    warnings: list[str] = []
    _resolve_cross_refs(blocks, "부록", warnings)
    paras = [b.text for b in blocks if not isinstance(b, TableBlock)]
    assert "표 부록-1" in paras[0]  # first declaration wins (not -2)
    assert any("duplicate" in w and "dup" in w for w in warnings)


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_thematic_break_becomes_horizontal_line(tmp_path: Path) -> None:
    """A `---` renders as a real <hp:line> shape, not literal '---' text."""
    from hwpx.document import HwpxDocument

    HP = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"

    def n_lines(doc) -> int:
        return sum(1 for s in doc.sections for _ in s.element.iter(f"{HP}line"))

    before = n_lines(HwpxDocument.open(str(TYPE1)))
    out = tmp_path / "out.hwpx"
    result = fill_from_markdown(TYPE1, "위 문단\n\n---\n\n아래 문단\n", output=out)
    assert result.placed == 3

    doc = HwpxDocument.open(str(out))  # round-trips
    assert "---" not in "".join(p.text or "" for p in doc.paragraphs)  # not literal text
    assert n_lines(doc) == before + 1  # exactly one horizontal line added
    # the added line spans a real width and has a non-zero box height
    added = [
        ln
        for s in doc.sections
        for ln in s.element.iter(f"{HP}line")
        if (sz := ln.find(f"{HP}sz")) is not None and int(sz.get("width", "0")) > 14400
    ]
    assert added and int(added[0].find(f"{HP}sz").get("height")) >= 1


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_fill_table_copies_template_format(tmp_path: Path) -> None:
    import zipfile

    from hwpx.document import HwpxDocument

    out = tmp_path / "out.hwpx"
    md = "| 항목 | 값 |\n|------|----|\n| 인구 | **67만** |\n"
    result = fill_from_markdown(TYPE1, md, output=out)
    assert result.placed == 1

    HP = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"
    doc = HwpxDocument.open(str(out))
    tbls = [t for s in doc.sections for t in s.element.iter(f"{HP}tbl")]
    ref_bf = tbls[0].get("borderFillIDRef")  # reference = first table
    gen = tbls[-1]  # our generated table is appended last
    # generated table reuses the reference table's border-fill (house style)
    assert gen.get("borderFillIDRef") == ref_bf
    assert gen.get("rowCnt") == "2" and gen.get("colCnt") == "2"
    cells = ["".join(t.text or "" for t in tc.iter(f"{HP}t")) for tc in gen.iter(f"{HP}tc")]
    assert cells == ["항목", "값", "인구", "67만"]  # **67만** -> run, plain text "67만"

    # no replacement chars introduced
    with zipfile.ZipFile(out) as zf:
        body = b"".join(
            zf.read(n) for n in zf.namelist() if n.startswith("Contents/section")
        )
    assert b"\xef\xbf\xbd" not in body


_TABLE_TEMPLATE = REPO_ROOT / "tests" / "fixtures" / "authored_table_template.hwpx"


@pytest.mark.skipif(
    not _TABLE_TEMPLATE.is_file(), reason="caption-marked table template not present"
)
def test_table_format_uses_caption_designated_reference(tmp_path: Path) -> None:
    """A table whose caption holds a {{table…}} token is the format reference."""
    from hwpx.document import HwpxDocument

    from hwp_agent.ops.author import _find_reference_table

    HP = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"
    src = HwpxDocument.open(str(_TABLE_TEMPLATE))
    ref_el, _section, designated = _find_reference_table(src)
    assert designated is True  # picked the marked table, not the first decorative one
    ref_bf = ref_el.get("borderFillIDRef")

    out = tmp_path / "out.hwpx"
    md = "| 코드 | 사업명 |\n|------|--------|\n| P99 | 테스트 |\n"
    fill_from_markdown(_TABLE_TEMPLATE, md, output=out)

    doc = HwpxDocument.open(str(out))
    tbls = [t for s in doc.sections for t in s.element.iter(f"{HP}tbl")]
    assert tbls[-1].get("borderFillIDRef") == ref_bf  # generated copies marked format
    # the designation token is cleaned from the caption
    texts = "".join(t.text or "" for s in doc.sections for t in s.element.iter(f"{HP}t"))
    assert "{{table" not in texts


_HP = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"
_HH = "{http://www.hancom.co.kr/hwpml/2011/head}"


def _find_authored_table(doc, marker: str):
    for sec in doc.sections:
        for tbl in sec.element.iter(f"{_HP}tbl"):
            if marker in "".join(t.text or "" for t in tbl.iter(f"{_HP}t")):
                return tbl, sec
    return None, None


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 fixture not present")
def test_table_width_fits_text_column(tmp_path: Path) -> None:
    """Generated table rows are scaled to the section's text-column width (item E)."""
    from hwpx.document import HwpxDocument

    from hwp_agent.ops.author import _text_width

    out = tmp_path / "out.hwpx"
    md = "표 제목\n| 콜에이 | 콜비 | 콜시 |\n|---|---|---|\n| 엑스 | 와이 | 제트 |\n"
    fill_from_markdown(TYPE1, md, output=out)
    doc = HwpxDocument.open(str(out))
    tbl, sec = _find_authored_table(doc, "콜에이")
    assert tbl is not None
    tw = _text_width(sec)
    assert tw and tw > 0
    for tr in tbl.findall(f"{_HP}tr"):
        widths = [
            int(tc.find(f"{_HP}cellSz").get("width"))
            for tc in tr.findall(f"{_HP}tc")
            if tc.find(f"{_HP}cellSz") is not None
        ]
        if widths:
            assert sum(widths) == tw  # each row fills the text column exactly


def test_tight_row_height_picks_minimum_positive() -> None:
    """The body-row seed is the smallest positive row height, ignoring 0/blank."""
    from hwp_agent.ops.author import Zone, _tight_row_height

    zones = [Zone(height="1382"), Zone(height="9935"), Zone(height="0"), Zone(height=None)]
    assert _tight_row_height(zones) == "1382"
    assert _tight_row_height([Zone(height=None), Zone(height="0")]) is None
    # sub-glyph spacer rows (form-style reference tables) are not text rows
    spacers = [Zone(height="382"), Zone(height="665"), Zone(height="2131")]
    assert _tight_row_height(spacers) == "2131"


def test_body_row_seed_respects_body_font() -> None:
    """PR #24 review: the header may seed body rows only if it holds a body line."""
    from hwp_agent.ops.author import Zone, _body_row_seed

    body_1line = [Zone(height="2183")]
    # template body row is ~one line of the body font → used as-is
    assert _body_row_seed(Zone(height="1950"), body_1line, 2440) == "2183"
    tall = [Zone(height="9935"), Zone(height="9935")]
    # tall (multi-line) sample rows: header fits a body line → header height
    assert _body_row_seed(Zone(height="2600"), tall, 2440) == "2600"
    # header too short for a body line → the line estimate, never the header
    assert _body_row_seed(Zone(height="1382"), tall, 2440) == "2440"
    # no font info → previous rule (tightest of header + body)
    assert _body_row_seed(Zone(height="1382"), tall, None) == "1382"


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 fixture not present")
def test_table_cell_height_is_tight_and_grows(tmp_path: Path) -> None:
    """Short rows get the single-line seed; a multi-line cell grows (issue #21).

    Regression guard: previously every data row inherited the reference's saved body
    height, so a template with one tall sample row bloated every generated row. Now a
    short row is tight and a long-content row grows by whole lines (#19), and the
    table box = sum of the row heights (not add_table's loose default)."""
    from hwpx.document import HwpxDocument

    out = tmp_path / "out.hwpx"
    long_cell = "아주 " * 40  # wraps to several lines in any reasonable column width
    md = (
        "표 높이\n"
        "| 구분 | 설명 |\n|---|---|\n"
        "| 짧음 | 한 줄 |\n"
        f"| 긺 | {long_cell} |\n"
    )
    fill_from_markdown(_FN_TPL, md, output=out)
    doc = HwpxDocument.open(str(out))
    tbl, _sec = _find_authored_table(doc, "짧음")
    assert tbl is not None

    def row_h(tr):
        return max(
            (int(c.get("height")) for tc in tr.findall(f"{_HP}tc")
             if (c := tc.find(f"{_HP}cellSz")) is not None),
            default=0,
        )

    rows = tbl.findall(f"{_HP}tr")
    heights = [row_h(tr) for tr in rows]
    short, long_ = heights[1], heights[2]  # header, short, long
    assert long_ > short  # the multi-line row grew off the single-line seed
    assert (long_ - short) % (900 * 130 // 100) == 0  # whole lines: 9pt at 130%

    # table box = summed rows + the top caption's extent (Hangul counts the caption
    # inside the tbl height), not add_table's loose default (rowCnt × 3600). The
    # caption's layout cache is dropped on save, so bound the extent, don't recompute.
    tbl_h = int(tbl.find(f"{_HP}sz").get("height"))
    assert sum(heights) < tbl_h <= sum(heights) + 4000


@pytest.mark.skipif(not DEFAULT_TPL.is_file(), reason="bundled default template missing")
def test_table_note_row_and_bold_sizing(tmp_path: Path) -> None:
    """PR #24 review: a populated 출처 row gets real height (the reference's empty note
    row stores 0), bold delimiters don't add a phantom line, and a captioned table's
    box includes the caption extent."""
    from hwpx.document import HwpxDocument

    from hwp_agent.ops.author import _caption_extent

    out = tmp_path / "out.hwpx"
    md = (
        "<표 1-1> 캡션\n"
        "| 구분 | 설명 |\n|---|---|\n"
        "| **굵음** | 한 줄 |\n"
        "| 보통 | 한 줄 |\n"
        "출처: 연구진 작성\n"
    )
    fill_from_markdown(DEFAULT_TPL, md, output=out)
    doc = HwpxDocument.open(str(out))
    tbl, _sec = _find_authored_table(doc, "굵음")
    assert tbl is not None
    rows = tbl.findall(f"{_HP}tr")
    hs = [
        max(int(tc.find(f"{_HP}cellSz").get("height")) for tc in tr.findall(f"{_HP}tc"))
        for tr in rows
    ]
    assert hs[1] == hs[2]  # "**굵음**" is one line like "보통" — delimiters not counted
    assert hs[-1] > 0  # populated note row is not left at zero height
    assert _caption_extent(tbl) > 0  # the cloned caption is TOP → adds height
    tbl_h = int(tbl.find(f"{_HP}sz").get("height"))
    assert sum(hs) < tbl_h <= sum(hs) + 4000  # rows + caption, not the loose default


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 fixture not present")
def test_missing_table_token_warns(tmp_path: Path) -> None:
    """Authoring tables without a {{table…}} token (or pattern) warns (item A)."""
    md = "표\n| 에이 | 비 |\n|---|---|\n| 1 | 2 |\n"
    res = fill_from_markdown(TYPE1, md, output=tmp_path / "o.hwpx")
    assert any("{{table" in w for w in res.warnings)
    if _TABLE_TEMPLATE.is_file():  # a token-marked template should not warn
        res2 = fill_from_markdown(_TABLE_TEMPLATE, md, output=tmp_path / "o2.hwpx")
        # scoped to the table token: an unrelated {{body}} notice may also be present
        assert not any("{{table" in w for w in res2.warnings), res2.warnings


def _hwpx_strips_layout_caches() -> bool:
    """python-hwpx >= 2.11 removes ALL linesegarray from dirty sections at save
    (deliberate policy: let Hangul recalculate layout for modified sections), so
    the item-C clone can no longer survive a save. In-production since 2.11 with
    no heading-demotion reports — a fully cleared section recalculates fine."""
    import importlib.metadata as _im

    major, minor, *_ = (int(x) for x in _im.version("python-hwpx").split(".")[:2])
    return (major, minor) >= (2, 11)


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 fixture not present")
@pytest.mark.skipif(
    _hwpx_strips_layout_caches(),
    reason="python-hwpx>=2.11 strips layout caches from dirty sections at save",
)
def test_authored_heading_has_linesegarray(tmp_path: Path) -> None:
    """Authored headings carry a linesegarray so Hangul keeps them as headings (item C)."""
    from hwpx.document import HwpxDocument

    from hwp_agent.ops.author import _lineseg_index

    src = HwpxDocument.open(str(TYPE1))
    h1_style = role_map(str(TYPE1)).get("HEADING_1")
    if h1_style is None or str(h1_style) not in _lineseg_index(src):
        pytest.skip("template has no same-style heading linesegarray to clone")

    out = tmp_path / "out.hwpx"
    fill_from_markdown(TYPE1, "# 단일 헤딩 줄\n\n본문\n", output=out)
    doc = HwpxDocument.open(str(out))
    heading = next(p for p in doc.paragraphs if (p.text or "").strip() == "단일 헤딩 줄")
    lsa = heading.element.find(f"{_HP}linesegarray")
    assert lsa is not None and lsa.find(f"{_HP}lineseg") is not None


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 fixture not present")
def test_inline_bold_preserves_base_size(tmp_path: Path) -> None:
    """Inline **bold** keeps the base font size, not a 20pt charPr (item F)."""
    from hwpx.document import HwpxDocument

    out = tmp_path / "out.hwpx"
    fill_from_markdown(TYPE1, "여기 **굵은말** 있음\n", output=out)
    doc = HwpxDocument.open(str(out))
    cps = _hc.char_properties(_hc.first_header(doc))

    def height(cid):
        el = cps.find(f"{_HH}charPr[@id='{cid}']")
        return el.get("height") if el is not None else None

    base_char = doc.styles.get(role_map(str(TYPE1))["BODY"]).char_pr_id_ref
    bold_run = None
    for p in doc.paragraphs:
        if "굵은말" in (p.text or ""):
            for run in p.element.iter(f"{_HP}run"):
                if "굵은말" in "".join(t.text or "" for t in run.iter(f"{_HP}t")):
                    bold_run = run
    assert bold_run is not None
    cid = bold_run.get("charPrIDRef")
    assert cps.find(f"{_HH}charPr[@id='{cid}']").find(f"{_HH}bold") is not None
    assert height(cid) == height(str(base_char))  # size preserved (no 20pt jump)


def test_strip_table_token_keeps_caption_frame() -> None:
    import xml.etree.ElementTree as ET

    from hwp_agent.ops.author import _caption_text, _strip_table_token

    HP = "http://www.hancom.co.kr/hwpml/2011/paragraph"
    # caption "<표 II-" + (autonum) + "> {{table_template}}" — the closing ">"
    # shares a text node with the token and must survive stripping.
    tbl = ET.fromstring(
        f'<hp:tbl xmlns:hp="{HP}"><hp:caption><hp:subList><hp:p><hp:run>'
        f"<hp:t>&lt;표 II-</hp:t></hp:run><hp:run>"
        f"<hp:t>&gt; {{{{table_template}}}}</hp:t></hp:run></hp:p></hp:subList>"
        f"</hp:caption></hp:tbl>"
    )
    _strip_table_token(tbl)
    assert _caption_text(tbl) == "<표 II->"  # token gone, closing ">" kept


@pytest.mark.skipif(
    not _TABLE_TEMPLATE.is_file(), reason="caption-marked table template not present"
)
def test_generated_header_row_is_marked_and_repeats(tmp_path: Path) -> None:
    from hwpx.document import HwpxDocument

    HP = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"
    out = tmp_path / "out.hwpx"
    md = "| 코드 | 사업명 |\n|--|--|\n| P01 | 가 |\n| P02 | 나 |\n"
    fill_from_markdown(_TABLE_TEMPLATE, md, output=out)

    doc = HwpxDocument.open(str(out))
    gen = [t for s in doc.sections for t in s.element.iter(f"{HP}tbl")][-1]
    rows = gen.findall(f"{HP}tr")
    # header row cells carry header="1" (so the header repeats on page breaks);
    # body rows are header="0".
    assert all(tc.get("header") == "1" for tc in rows[0].findall(f"{HP}tc"))
    assert all(tc.get("header") == "0" for tc in rows[1].findall(f"{HP}tc"))
    assert gen.get("repeatHeader") == "1"


def test_parse_table_caption_and_note() -> None:
    md = (
        "표 제목입니다\n"
        "| 코드 | 값 |\n|--|--|\n| P01 | 1 |\n"
        "출처) 제주연구원\n"
        "주) 단위 백만원\n"
    )
    (table,) = [b for b in parse_markdown(md) if isinstance(b, TableBlock)]
    assert table.caption == "표 제목입니다"
    assert table.note == "출처) 제주연구원\n주) 단위 백만원"


@pytest.mark.skipif(
    not _TABLE_TEMPLATE.is_file(), reason="caption-marked table template not present"
)
def test_generated_table_caption_and_note(tmp_path: Path) -> None:
    from hwpx.document import HwpxDocument

    HP = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"
    out = tmp_path / "out.hwpx"
    md = "축제사업 현황\n| 코드 | 값 |\n|--|--|\n| P01 | 1 |\n출처) 제주연구원, 2025.\n"
    fill_from_markdown(_TABLE_TEMPLATE, md, output=out)

    doc = HwpxDocument.open(str(out))
    gen = [t for s in doc.sections for t in s.element.iter(f"{HP}tbl")][-1]
    cap = gen.find(f"{HP}caption")
    assert cap is not None
    cap_text = "".join(t.text or "" for t in cap.iter(f"{HP}t"))
    assert "축제사업 현황" in cap_text and "{{table" not in cap_text
    # caption uses the table-title style copied from the reference
    assert cap.find(f"{HP}subList").find(f"{HP}p").get("styleIDRef") is not None
    # the note row carries the 출처 line
    note_text = "".join(t.text or "" for t in gen.findall(f"{HP}tr")[-1].iter(f"{HP}t"))
    assert "제주연구원" in note_text


@pytest.mark.skipif(
    not _TABLE_TEMPLATE.is_file(), reason="caption-marked table template not present"
)
def test_caption_chapter_number_and_merged_note(tmp_path: Path) -> None:
    from hwpx.document import HwpxDocument

    HP = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"
    out = tmp_path / "out.hwpx"
    # an authored chapter heading bumps the chapter count used in the caption
    md = "# 새 장\n\n현황표\n| 코드 | 값 |\n|--|--|\n| P01 | 1 |\n출처) 제주연구원\n"
    fill_from_markdown(_TABLE_TEMPLATE, md, output=out)

    doc = HwpxDocument.open(str(out))
    gen = [t for s in doc.sections for t in s.element.iter(f"{HP}tbl")][-1]
    cap_text = "".join(t.text or "" for t in gen.find(f"{HP}caption").iter(f"{HP}t"))
    assert "{{chapter" not in cap_text  # placeholder substituted with a number
    assert "현황표" in cap_text

    note_row = gen.findall(f"{HP}tr")[-1]
    assert len(note_row.findall(f"{HP}tc")) == 1  # note row merged into one cell
    span = note_row.find(f"{HP}tc").find(f"{HP}cellSpan")
    assert span is not None and int(span.get("colSpan")) >= 2
    assert "제주연구원" in "".join(t.text or "" for t in note_row.iter(f"{HP}t"))


@pytest.mark.skipif(
    not _TABLE_TEMPLATE.is_file(), reason="caption-marked table template not present"
)
def test_explicit_chapter_label_in_caption(tmp_path: Path) -> None:
    from hwpx.document import HwpxDocument

    HP = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"

    def caption(path) -> str:
        doc = HwpxDocument.open(str(path))
        gen = [t for s in doc.sections for t in s.element.iter(f"{HP}tbl")][-1]
        return "".join(t.text or "" for t in gen.find(f"{HP}caption").iter(f"{HP}t"))

    md = "현황표\n| 코드 | 값 |\n|--|--|\n| P01 | 1 |\n"
    out = tmp_path / "out.hwpx"
    # explicit chapter wins (number or alpha label, e.g. an appendix "가")
    fill_from_markdown(_TABLE_TEMPLATE, md, output=out, chapter="가")
    assert "가-" in caption(out)
    fill_from_markdown(_TABLE_TEMPLATE, md, output=out, chapter=7)
    assert "7-" in caption(out)


@pytest.mark.skipif(not TYPE1.exists(), reason="sample fixture not present")
def test_instructions_cli_emits_directions_and_slots(capsys) -> None:
    import json

    from hwp_agent.cli.main import build_parser

    args = build_parser().parse_args(["instructions", str(TYPE1), "--json"])
    assert args.func(args) == 0
    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"instructions", "slots"}
    assert isinstance(data["instructions"], list)
    assert isinstance(data["slots"], list)


def test_clone_caption_inline_forced_chapter_wins() -> None:
    import xml.etree.ElementTree as ET

    from hwp_agent.ops.author import _clone_caption

    HP = "http://www.hancom.co.kr/hwpml/2011/paragraph"
    tbl = ET.fromstring(
        f'<hp:tbl xmlns:hp="{HP}"><hp:caption><hp:subList><hp:p><hp:run>'
        f"<hp:t>&lt;표 </hp:t><hp:ctrl><hp:autoNum num='1' numType='TABLE'/></hp:ctrl>"
        f"<hp:t>{{{{chapter_number=3}}}}&gt; </hp:t></hp:run></hp:p></hp:subList>"
        f"</hp:caption></hp:tbl>"
    )
    # inline {{chapter_number=3}} forces "3" even when an explicit chapter is given
    clone = _clone_caption(tbl, "제목", "9")
    text = "".join(t.text or "" for t in clone.iter(f"{{{HP}}}t"))
    assert text == "<표 3> 제목"


def test_clone_caption_replaces_chapter_token_and_title() -> None:
    import xml.etree.ElementTree as ET

    from hwp_agent.ops.author import _clone_caption

    HP = "http://www.hancom.co.kr/hwpml/2011/paragraph"
    # caption "[표 I-" + autoNum + "] 참여 전문가 개요" wrapped in a table element;
    # literal "I" (no {{chapter_number}}) and an existing sample title.
    tbl = ET.fromstring(
        f'<hp:tbl xmlns:hp="{HP}"><hp:caption><hp:subList><hp:p><hp:run>'
        f"<hp:t>[표 I-</hp:t><hp:ctrl><hp:autoNum num='1' numType='TABLE'/></hp:ctrl>"
        f"<hp:t>] 참여 전문가 개요</hp:t></hp:run></hp:p></hp:subList></hp:caption></hp:tbl>"
    )
    clone = _clone_caption(tbl, "제주 우주산업 여건 분석", "Ⅲ")
    text = "".join(t.text or "" for t in clone.iter(f"{{{HP}}}t"))
    assert text == "[표 Ⅲ-] 제주 우주산업 여건 분석"  # chapter replaced, title replaced
    assert clone.find(f".//{{{HP}}}autoNum") is not None  # table auto-number kept


def test_parse_markdown_ordered_vs_bullet() -> None:
    blocks = parse_markdown("1. 첫째\n2. 둘째\n\n- 불릿\n")
    assert [(b.kind, b.level) for b in blocks] == [
        ("ordered", 1),
        ("ordered", 1),
        ("bullet", 1),
    ]


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_fill_ordered_list_uses_numbered_outline_style(tmp_path: Path) -> None:
    from hwpx.document import HwpxDocument

    from hwp_agent.ops import role_map

    out = tmp_path / "out.hwpx"
    result = fill_from_markdown(TYPE1, "1. 첫 단계\n2. 둘째 단계\n", output=out)
    assert result.unmapped_roles == []  # ordered mapped to a numbered style

    doc = HwpxDocument.open(str(out))
    item = next(p for p in doc.paragraphs if p.text == "첫 단계")
    # the ordered item resolves to an OUTLINE (auto-numbered) style, not Body
    heading = doc.styles.paragraph_property(item.para_pr_id_ref).heading
    assert heading.type == "OUTLINE"
    assert str(item.style_id_ref) != role_map(TYPE1)["BODY"]


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_fill_from_markdown_applies_outline_styles(tmp_path: Path) -> None:
    md = "# 새 장\n\n본문 문단.\n\n## 새 절\n\n- 불릿 항목\n"
    out = tmp_path / "authored.hwpx"
    result = fill_from_markdown(TYPE1, md, output=out)
    assert result.placed == 4
    assert result.unmapped_roles == []

    from hwpx.document import HwpxDocument

    roles = role_map(TYPE1)
    doc = HwpxDocument.open(str(out))
    # look up by text (a contextual spacer paragraph now sits before "새 절", so the
    # authored headings aren't simply the last N paragraphs)
    by_text = {(p.text or "").strip(): p for p in doc.paragraphs if (p.text or "").strip()}
    # the appended heading paragraphs must carry the template's outline styles
    assert str(by_text["새 장"].style_id_ref) == roles["HEADING_1"]
    assert str(by_text["새 절"].style_id_ref) == roles["HEADING_2"]

    # heading paragraphs resolve to OUTLINE headings (auto-numbered by Hangul)
    h1 = by_text["새 장"]
    heading = doc.styles.paragraph_property(h1.para_pr_id_ref).heading
    assert heading.type == "OUTLINE" and heading.level == 0

    # output reopens with no replacement chars (non-BMP guard)
    import zipfile

    with zipfile.ZipFile(out) as zf:
        body = b"".join(
            zf.read(n) for n in zf.namelist() if n.startswith("Contents/section")
        )
    assert b"\xef\xbf\xbd" not in body


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_fill_inserts_at_body_marker(tmp_path: Path) -> None:
    from hwpx.document import HwpxDocument

    # build a template with a {{body}} marker as the 4th paragraph of section 0
    tmpl = tmp_path / "tmpl.hwpx"
    doc = HwpxDocument.open(str(TYPE1))
    sec = doc.sections[0]
    marker = _add_paragraph(sec, "{{body}}", style_id_ref=0, para_pr_id_ref=0)
    el = marker.element
    el.getparent().remove(el)
    sec.paragraphs[3].element.addprevious(el)
    doc.save(str(tmpl))

    out = tmp_path / "out.hwpx"
    result = fill_from_markdown(tmpl, "# 삽입장\n\n본문.\n", output=out)
    assert result.inserted_at_marker is True

    filled = HwpxDocument.open(str(out))
    texts = [p.text for p in filled.sections[0].paragraphs]
    assert "{{body}}" not in "".join(texts)  # marker consumed
    # authored heading sits at the marker position (index 3), not appended at the end
    assert "삽입장" in texts[3]


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_fill_without_marker_reports_where_it_landed(tmp_path: Path) -> None:
    """A multi-section template without {{body}} gets a warning naming the target.

    House templates reserve a section per part (front matter, body, references),
    each with its own running heads. Appending to the last section then puts the
    whole document under the wrong furniture, so the fallback must not be silent.
    """
    out = tmp_path / "out.hwpx"
    result = fill_from_markdown(TYPE1, "# 장 제목\n\n본문.\n", output=out)

    assert result.inserted_at_marker is False
    assert result.target_section == 5  # the sample template has 6 sections
    assert any("{{body}}" in w for w in result.warnings), result.warnings
    assert result.as_dict()["target_section"] == 5


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_fill_at_marker_is_not_warned(tmp_path: Path) -> None:
    """Placing the marker resolves the ambiguity, so no warning is raised."""
    from hwpx.document import HwpxDocument

    tmpl = tmp_path / "tmpl.hwpx"
    doc = HwpxDocument.open(str(TYPE1))
    sec = doc.sections[0]
    marker = _add_paragraph(sec, "{{body}}", style_id_ref=0, para_pr_id_ref=0)
    el = marker.element
    el.getparent().remove(el)
    sec.paragraphs[3].element.addprevious(el)
    doc.save(str(tmpl))

    out = tmp_path / "out.hwpx"
    result = fill_from_markdown(tmpl, "# 장 제목\n\n본문.\n", output=out)

    assert result.inserted_at_marker is True
    assert result.target_section == 0
    assert not any("{{body}}" in w for w in result.warnings), result.warnings


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_fill_sections_places_each_part(tmp_path: Path) -> None:
    """fill_sections fills each named marker from its own part, in its own section."""
    from hwpx.document import HwpxDocument

    from hwp_agent.ops.author import fill_sections

    tmpl = tmp_path / "t.hwpx"
    doc = HwpxDocument.open(str(TYPE1))
    _add_paragraph(doc.sections[0], "{{summary}}", style_id_ref=0, para_pr_id_ref=0)
    _add_paragraph(doc.sections[-1], "{{body}}", style_id_ref=0, para_pr_id_ref=0)
    doc.save(str(tmpl))

    out = tmp_path / "o.hwpx"
    res = fill_sections(
        tmpl,
        [
            ("{{summary}}", "# 요약장\n\n요약내용 AAA\n"),
            ("{{body}}", "# 본문장\n\n본문내용 BBB\n"),
        ],
        output=out,
    )
    assert res is not None

    d2 = HwpxDocument.open(str(out))
    s0 = " ".join(p.text or "" for p in d2.sections[0].paragraphs)
    slast = " ".join(p.text or "" for p in d2.sections[-1].paragraphs)
    assert "AAA" in s0 and "요약장" in s0
    assert "BBB" in slast and "본문장" in slast
    # markers consumed
    assert "{{summary}}" not in s0 and "{{body}}" not in slast


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_write_default_prefers_body_over_earlier_intro(tmp_path: Path) -> None:
    """No marker_token (single-part write) targets {{body}} even when {{intro}}
    comes first in document order (PR #16 / Codex P1)."""
    from hwpx.document import HwpxDocument

    tmpl = tmp_path / "t.hwpx"
    doc = HwpxDocument.open(str(TYPE1))
    # intro marker sits BEFORE body in document order
    _add_paragraph(doc.sections[0], "{{intro}}", style_id_ref=0, para_pr_id_ref=0)
    _add_paragraph(doc.sections[0], "{{body}}", style_id_ref=0, para_pr_id_ref=0)
    doc.save(str(tmpl))

    out = tmp_path / "o.hwpx"
    # no marker_token, no strip — assert routing only
    result = fill_from_markdown(tmpl, "# 본문장\n\n본문 CCC\n", output=out)
    assert result.inserted_at_marker is True

    d2 = HwpxDocument.open(str(out))
    joined = " ".join(p.text or "" for s in d2.sections for p in s.paragraphs)
    assert "본문 CCC" in joined
    assert "{{body}}" not in joined  # body marker consumed (content landed here)
    assert "{{intro}}" in joined  # intro left for a later build, not hijacked


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_write_strip_other_markers_removes_leftovers(tmp_path: Path) -> None:
    """strip_other_markers=True (the write CLI default) leaves no literal marker."""
    from hwpx.document import HwpxDocument

    tmpl = tmp_path / "t.hwpx"
    doc = HwpxDocument.open(str(TYPE1))
    _add_paragraph(doc.sections[0], "{{intro}}", style_id_ref=0, para_pr_id_ref=0)
    _add_paragraph(doc.sections[0], "{{body}}", style_id_ref=0, para_pr_id_ref=0)
    _add_paragraph(doc.sections[0], "{{references}}", style_id_ref=0, para_pr_id_ref=0)
    doc.save(str(tmpl))

    out = tmp_path / "o.hwpx"
    result = fill_from_markdown(
        tmpl, "# 본문장\n\n본문 DDD\n", output=out, strip_other_markers=True
    )
    d2 = HwpxDocument.open(str(out))
    joined = " ".join(p.text or "" for s in d2.sections for p in s.paragraphs)
    assert "본문 DDD" in joined
    for m in ("{{intro}}", "{{body}}", "{{references}}"):
        assert m not in joined
    assert any("stripped" in w for w in result.warnings)


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_fill_sections_strips_unsupplied_markers(tmp_path: Path) -> None:
    """A build that supplies only some parts leaves no literal marker for the
    others (PR #16 / Codex P2)."""
    from hwpx.document import HwpxDocument

    from hwp_agent.ops.author import fill_sections

    tmpl = tmp_path / "t.hwpx"
    doc = HwpxDocument.open(str(TYPE1))
    _add_paragraph(doc.sections[0], "{{intro}}", style_id_ref=0, para_pr_id_ref=0)
    _add_paragraph(doc.sections[-1], "{{body}}", style_id_ref=0, para_pr_id_ref=0)
    _add_paragraph(doc.sections[-1], "{{references}}", style_id_ref=0, para_pr_id_ref=0)
    doc.save(str(tmpl))

    out = tmp_path / "o.hwpx"
    # supply body only — intro and references markers must not survive
    res = fill_sections(tmpl, [("{{body}}", "# 본문장\n\n본문 EEE\n")], output=out)

    d2 = HwpxDocument.open(str(out))
    joined = " ".join(p.text or "" for s in d2.sections for p in s.paragraphs)
    assert "본문 EEE" in joined
    for m in ("{{intro}}", "{{body}}", "{{references}}"):
        assert m not in joined
    assert any("stripped" in w for w in res.warnings)


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_fill_inserts_at_appendix_marker(tmp_path: Path) -> None:
    """{{appendix}} is an insertion marker too, and is consumed on fill."""
    from hwpx.document import HwpxDocument

    tmpl = tmp_path / "tmpl.hwpx"
    doc = HwpxDocument.open(str(TYPE1))
    sec = doc.sections[0]
    marker = _add_paragraph(sec, "{{appendix}}", style_id_ref=0, para_pr_id_ref=0)
    el = marker.element
    el.getparent().remove(el)
    sec.paragraphs[3].element.addprevious(el)
    doc.save(str(tmpl))

    out = tmp_path / "out.hwpx"
    result = fill_from_markdown(tmpl, "# 부록 A\n\n부록 본문.\n", output=out)
    assert result.inserted_at_marker is True

    filled = HwpxDocument.open(str(out))
    texts = [p.text for p in filled.sections[0].paragraphs]
    assert "{{appendix}}" not in "".join(texts)  # marker consumed
    assert "부록 A" in texts[3]  # authored content sits at the marker position


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_fill_preserves_section_opener_secpr(tmp_path: Path) -> None:
    """A marker on a section-opening paragraph keeps the 구역 boundary intact.

    A dedicated empty appendix section is a single paragraph that both opens the
    section (carries ``<hp:secPr>``) and holds ``{{appendix}}``. Deleting the marker
    outright would drop the secPr and collapse the section into the previous one;
    the secPr-run must be transplanted onto the first authored paragraph.
    """
    from hwpx.document import HwpxDocument

    HP = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"

    def count_secpr(doc) -> int:
        return sum(
            1
            for s in doc.sections
            for p in s.paragraphs
            if p.element.find(f"{HP}run/{HP}secPr") is not None
        )

    doc = HwpxDocument.open(str(TYPE1))
    opener = next(
        (
            p
            for s in doc.sections
            for p in s.paragraphs
            if p.element.find(f"{HP}run/{HP}secPr") is not None
        ),
        None,
    )
    if opener is None:
        pytest.skip("fixture has no secPr-bearing section opener")
    opener.add_run("{{appendix}}")  # turn the section opener into the marker
    tmpl = tmp_path / "tmpl.hwpx"
    doc.save(str(tmpl))
    before = count_secpr(HwpxDocument.open(str(tmpl)))

    out = tmp_path / "out.hwpx"
    result = fill_from_markdown(tmpl, "# 부록 A\n\n부록 본문.\n", output=out)
    assert result.inserted_at_marker is True

    filled = HwpxDocument.open(str(out))
    all_text = "".join(p.text or "" for p in filled.paragraphs)
    assert "{{appendix}}" not in all_text  # marker consumed
    assert "부록 A" in all_text
    # secPr survived the marker deletion (old bug dropped it -> before - 1)
    assert count_secpr(filled) == before


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_inline_bold_becomes_distinct_run(tmp_path: Path) -> None:
    from hwpx.document import HwpxDocument

    out = tmp_path / "out.hwpx"
    fill_from_markdown(TYPE1, "보통 **굵게** 보통\n", output=out)

    doc = HwpxDocument.open(str(out))
    para = next(p for p in doc.paragraphs if "굵게" in (p.text or ""))
    runs = para.runs
    assert len(runs) == 3  # "보통 " | "굵게" | " 보통"
    bold_run = next(r for r in runs if r.text == "굵게")
    plain_run = next(r for r in runs if r.text.strip() == "보통")
    # the bold span resolves to a different char style than the plain spans
    assert bold_run.char_pr_id_ref != plain_run.char_pr_id_ref
    assert plain_text("보통 **굵게** 보통") == "보통 굵게 보통"


# --------------------------------------------------------------------------- #
# table format zones — header vs body style banding
# --------------------------------------------------------------------------- #
def _mk_tbl(rows: list[tuple[str, int, int]]):
    """Build a minimal 3-column <hp:tbl> from (header_flag, styleID, charID) rows."""
    from xml.etree import ElementTree as ET

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"
    trs = []
    for hdr, style, char in rows:
        tcs = "".join(
            f'<hp:tc borderFillIDRef="{c + 1}" header="{hdr}">'
            f'<hp:subList vertAlign="TOP"><hp:p styleIDRef="{style}" paraPrIDRef="3">'
            f'<hp:run charPrIDRef="{char}"/></hp:p></hp:subList>'
            f'<hp:cellSz width="1000" height="500"/>'
            f'<hp:cellMargin left="0" right="0" top="0" bottom="0"/></hp:tc>'
            for c in range(3)
        )
        trs.append(f"<hp:tr>{tcs}</hp:tr>")
    xml = f'<hp:tbl xmlns:hp="{hp}" borderFillIDRef="5">{"".join(trs)}</hp:tbl>'
    return ET.fromstring(xml)


def test_table_format_distinct_header_and_body_styles() -> None:
    """Body rows keep the body style when header style differs (regression).

    The real JRI template uses 표제목(14) for the header and 표내용(8) for the body.
    The old note-row test compared each body row to the *header* style, so every
    body row was misread as a note row, body_rows went empty, and the whole table
    collapsed to the header look. Body zones must carry the body style, not 14.
    """
    from hwp_agent.ops.author import _table_format

    fmt = _table_format(_mk_tbl([("1", 14, 34), ("0", 8, 41), ("0", 8, 41), ("0", 8, 41)]))
    assert fmt.header.style == "14" and fmt.header.char == "34"
    assert fmt.body.style == "8" and fmt.body.char == "41"
    assert fmt.first_body.style == "8" and fmt.last.style == "8"
    assert fmt.note is None  # every body row shares a style -> no note row


def test_table_format_detects_trailing_note_row() -> None:
    """A trailing row whose style differs from the body style is the note row."""
    from hwp_agent.ops.author import _table_format

    fmt = _table_format(_mk_tbl([("1", 14, 34), ("0", 8, 41), ("0", 8, 41), ("0", 15, 33)]))
    assert fmt.body.style == "8"  # body rows unaffected by the note row
    assert fmt.note is not None and fmt.note.style == "15"


# --------------------------------------------------------------------------- #
# contextual heading spacing — a blank paragraph above a heading unless it hugs
# its parent (a heading directly under a shallower one, with no author blank line)
# --------------------------------------------------------------------------- #
_SPACING_MD = (
    "# 장제목1\n## 절제목1\n### 소절제목1\n* 내용내용\n\n"
    "### 소절제목2\n* 내용내용\n\n## 절제목2\n### 소절제목2-1\n* 내용내용\n"
)


def test_parse_markdown_tracks_blank_before() -> None:
    """Blank lines preceding a block are counted (drives contextual heading spacing)."""
    bb = {b.text: b.blank_before for b in parse_markdown(_SPACING_MD) if b.kind == "heading"}
    assert bb["장제목1"] == 0
    assert bb["절제목1"] == 0 and bb["소절제목1"] == 0  # hug their parent (no blank)
    assert bb["소절제목2"] == 1 and bb["절제목2"] == 1  # an author blank precedes each
    assert bb["소절제목2-1"] == 0  # hugs 절제목2


def _para_before(paras, text):
    idx = next(i for i, p in enumerate(paras) if (p.text or "").strip() == text)
    return paras[idx - 1]


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_heading_spacing_inserts_contextual_gaps(tmp_path: Path) -> None:
    """A sized blank paragraph is inserted above non-hugging headings only."""
    from hwpx.document import HwpxDocument

    before_n = len(list(HwpxDocument.open(str(TYPE1)).paragraphs))
    out = tmp_path / "out.hwpx"
    result = fill_from_markdown(TYPE1, _SPACING_MD, output=out)
    assert result.placed == 9  # 6 headings + 3 bullets; spacer paragraphs not counted

    doc = HwpxDocument.open(str(out))
    paras = list(doc.paragraphs)
    # exactly two spacers added: none before the first heading, none before the three
    # hugging child headings (절제목1 / 소절제목1 / 소절제목2-1)
    assert len(paras) - before_n == result.placed + 2

    # a blank paragraph sits above the sibling / section-return headings…
    assert (_para_before(paras, "소절제목2").text or "").strip() == ""
    assert (_para_before(paras, "절제목2").text or "").strip() == ""
    # …and the hugging headings follow their parent directly, no blank between
    assert (_para_before(paras, "절제목1").text or "").strip() == "장제목1"
    assert (_para_before(paras, "소절제목1").text or "").strip() == "절제목1"
    assert (_para_before(paras, "소절제목2-1").text or "").strip() == "절제목2"

    # the gap is sized to the following heading: its run carries that heading's char,
    # so a ## gap is taller than a ### gap
    cps = _hc.char_properties(_hc.first_header(doc))

    def height(cid):
        return int(cps.find(f"{_HH}charPr[@id='{cid}']").get("height"))

    def run_char(p):
        return p.element.find(f"{_HP}run").get("charPrIDRef")

    gap2 = run_char(_para_before(paras, "절제목2"))  # before a ## heading
    gap3 = run_char(_para_before(paras, "소절제목2"))  # before a ### heading
    head2 = run_char(next(p for p in paras if (p.text or "").strip() == "절제목2"))
    head3 = run_char(next(p for p in paras if (p.text or "").strip() == "소절제목2"))
    assert gap2 == head2 and gap3 == head3  # gap height tracks the heading's font
    assert height(gap2) > height(gap3)  # ## gap taller than ### gap


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_heading_spacing_packed_tight_matches_spaced(tmp_path: Path) -> None:
    """Tightly-packed Markdown (no blank lines) yields the same gaps as the spaced form."""
    from hwpx.document import HwpxDocument

    tight = _SPACING_MD.replace("\n\n", "\n")  # drop the author blank lines
    out = tmp_path / "out.hwpx"
    result = fill_from_markdown(TYPE1, tight, output=out)
    assert result.placed == 9

    paras = list(HwpxDocument.open(str(out)).paragraphs)
    # the structural rule still gaps the sibling / section headings…
    assert (_para_before(paras, "소절제목2").text or "").strip() == ""
    assert (_para_before(paras, "절제목2").text or "").strip() == ""
    # …and still hugs the direct children
    assert (_para_before(paras, "소절제목1").text or "").strip() == "절제목1"
    assert (_para_before(paras, "소절제목2-1").text or "").strip() == "절제목2"


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_heading_spacing_author_blank_forces_gap(tmp_path: Path) -> None:
    """An author blank line before a would-be-hugging child heading forces a gap."""
    from hwpx.document import HwpxDocument

    def hugs(md: str) -> bool:
        out = tmp_path / "o.hwpx"
        fill_from_markdown(TYPE1, md, output=out)
        paras = list(HwpxDocument.open(str(out)).paragraphs)
        return (_para_before(paras, "자식").text or "").strip() == "부모"

    assert hugs("# 부모\n## 자식\n") is True  # direct child, tight → hugs (no gap)
    assert hugs("# 부모\n\n## 자식\n") is False  # author blank line → gap honored


_TEMPLATE = Path(__file__).resolve().parents[1] / "examples" / "정책과제-template.hwpx"


def _generated_table_widths(hwpx: Path) -> list[int]:
    """First-row cell widths of the generated (구분/설명) table, doc order."""
    import re
    import zipfile

    z = zipfile.ZipFile(str(hwpx))
    for n in sorted(x for x in z.namelist() if re.search(r"section\d+\.xml$", x)):
        x = z.read(n).decode("utf-8")
        for tm in re.finditer(r"<hp:tbl.*?</hp:tbl>", x, re.S):
            if "구분" in tm.group(0) and "설명" in tm.group(0):
                tr = re.search(r"<hp:tr>.*?</hp:tr>", tm.group(0), re.S).group(0)
                return [int(w) for w in re.findall(r'<hp:cellSz width="(\d+)"', tr)]
    return []


@pytest.mark.skipif(not _TEMPLATE.is_file(), reason="example template not present")
def test_write_sizes_table_columns_by_content(tmp_path: Path) -> None:
    """write sizes generated table columns by content by default (#16); the
    content-heavy column gets the most width, --equal-columns opts back to equal."""
    from hwp_agent.ops import fill_from_markdown

    md = "# Ⅰ. T\n\n| 구분 | 값 | 설명 |\n|---|---|---|\n| 가 | 1 | " + "가나다라 " * 40 + "|\n"
    c = tmp_path / "content.hwpx"
    fill_from_markdown(_TEMPLATE, md, output=c)
    e = tmp_path / "equal.hwpx"
    fill_from_markdown(_TEMPLATE, md, output=e, equal_columns=True)

    wc, we = _generated_table_widths(c), _generated_table_widths(e)
    assert len(wc) == 3 and len(we) == 3
    assert wc[2] == max(wc) and wc[2] > wc[0] and wc[2] > wc[1]  # 설명 widest
    assert max(we) - min(we) <= 1  # equal columns (rounding drift only)
    assert sum(wc) == sum(we)  # same total width


@pytest.mark.skipif(not TYPE1.is_file(), reason="type-1 sample not present")
def test_build_report_assembles_from_manifest(tmp_path: Path) -> None:
    """build_report places each manifest part at its marker; list parts concat (#A1)."""
    import json

    from hwpx.document import HwpxDocument

    from hwp_agent.ops import build_report

    tmpl = tmp_path / "t.hwpx"
    doc = HwpxDocument.open(str(TYPE1))
    _add_paragraph(doc.sections[0], "{{summary}}", style_id_ref=0, para_pr_id_ref=0)
    _add_paragraph(doc.sections[-1], "{{body}}", style_id_ref=0, para_pr_id_ref=0)
    doc.save(str(tmpl))

    (tmp_path / "s.md").write_text("# 요약장\n\n요약 AAA\n", encoding="utf-8")
    (tmp_path / "b1.md").write_text("# 본문1\n\n본문 BBB\n", encoding="utf-8")
    (tmp_path / "b2.md").write_text("# 본문2\n\n본문 CCC\n", encoding="utf-8")
    (tmp_path / "m.json").write_text(
        json.dumps({
            "template": "t.hwpx", "output": "out.hwpx",
            "parts": {"summary": "s.md", "body": ["b1.md", "b2.md"]},
        }),
        encoding="utf-8",
    )
    res = build_report(tmp_path / "m.json")
    out = tmp_path / "out.hwpx"
    assert out.is_file() and res.placed > 0

    d2 = HwpxDocument.open(str(out))
    s0 = " ".join(p.text or "" for p in d2.sections[0].paragraphs)
    slast = " ".join(p.text or "" for p in d2.sections[-1].paragraphs)
    assert "AAA" in s0 and "요약장" in s0
    assert "BBB" in slast and "CCC" in slast  # both body files concatenated


# --------------------------------------------------------------------------- #
# Markdown footnotes → Hangul <hp:footNote> (issue #23)
# --------------------------------------------------------------------------- #
_FN_TPL = REPO_ROOT / "src" / "hwp_agent" / "assets" / "default-template.hwpx"


def test_extract_footnote_defs_strips_definitions() -> None:
    from hwp_agent.ops.author import extract_footnote_defs

    md = (
        "본문[^a] 문장[^b]\n\n"
        "[^a]: 첫 각주\n"
        "[^b]: 둘째 각주\n"
        "    이어지는 줄\n"
        "다음 문단\n"
    )
    body, defs = extract_footnote_defs(md)
    assert defs == {"a": "첫 각주", "b": "둘째 각주 이어지는 줄"}
    assert "[^a]:" not in body and "이어지는 줄" not in body
    assert "본문[^a] 문장[^b]" in body and "다음 문단" in body  # refs stay in text


@pytest.mark.skipif(not _FN_TPL.is_file(), reason="bundled default template missing")
def test_write_footnotes_become_footnote_controls(tmp_path: Path) -> None:
    """[^id] → <hp:footNote> in place (body + table cell); definitions removed;
    re-reference adds a new note; missing/unused ids are reported."""
    from hwpx.document import HwpxDocument

    md = (
        "* 본문 문장[^a] 재참조[^a] 없는것[^zz]\n\n"
        "| 구분 | 출처 |\n|---|---|\n| 셀 | 인용[^b] |\n\n"
        "[^a]: 노컷뉴스 기사 <제목> & 부제\n"
        "[^b]: 표 셀 각주\n"
        "[^unused]: 안 씀\n"
    )
    out = tmp_path / "fn.hwpx"
    res = fill_from_markdown(_FN_TPL, md, output=out)
    assert any("[^zz]" in w for w in res.warnings)
    assert any("[^unused]" in w for w in res.warnings)

    from lxml import etree

    doc = HwpxDocument.open(str(out))
    root_xml = "".join(
        etree.tostring(s.element, encoding="unicode") for s in doc.sections
    )
    fns = [
        fn for s in doc.sections for fn in s.element.iter(f"{_HP}footNote")
    ]
    assert len(fns) == 3  # a, a again, b (in the table cell)
    notes = [
        "".join(t.text or "" for t in fn.iter(f"{_HP}t")).strip() for fn in fns
    ]
    assert notes == ["노컷뉴스 기사 <제목> & 부제"] * 2 + ["표 셀 각주"]
    # every note carries the FOOTNOTE auto-number; numbers are sequential
    assert [fn.get("number") for fn in fns] == ["1", "2", "3"]
    assert all(fn.find(f".//{_HP}autoNum").get("numType") == "FOOTNOTE" for fn in fns)
    assert "[^a]" not in root_xml and "[^b]" not in root_xml  # consumed
    assert "[^zz]" in root_xml  # undefined ref left literal
    assert "[^unused]" not in root_xml and "안 씀" not in root_xml  # def dropped
    # the table-cell footnote lives inside the generated table
    assert any(
        tbl.find(f".//{_HP}footNote") is not None
        for s in doc.sections for tbl in s.element.iter(f"{_HP}tbl")
    )


@pytest.mark.skipif(not _FN_TPL.is_file(), reason="bundled default template missing")
def test_footnote_number_format_follows_section(tmp_path: Path) -> None:
    """PR #25 review: the note's autoNumFormat is copied from the section's
    footNotePr (here switched to circled numbers, superscript), not hard-coded."""
    from hwpx.document import HwpxDocument

    tpl = tmp_path / "tpl.hwpx"
    d = HwpxDocument.open(str(_FN_TPL))
    for s in d.sections:
        fmt = s.element.find(f".//{_HP}footNotePr/{_HP}autoNumFormat")
        if fmt is not None:
            fmt.set("type", "CIRCLED_DIGIT")
            fmt.set("suffixChar", "")
            fmt.set("supscript", "1")
            s.mark_dirty()
    d.save(str(tpl))

    out = tmp_path / "fn.hwpx"
    fill_from_markdown(tpl, "본문[^a]\n\n[^a]: 각주\n", output=out)
    doc = HwpxDocument.open(str(out))
    fn = next(f for s in doc.sections for f in s.element.iter(f"{_HP}footNote"))
    got = fn.find(f".//{_HP}autoNumFormat")
    assert got.get("type") == "CIRCLED_DIGIT" and got.get("supscript") == "1"
    assert fn.get("suffixChar") is None  # no decoration → no suffix code point


_HOUSE_POLICY = (
    REPO_ROOT / "examples" / "house-forms" / "정책과제_서식.normalized.hwpx"
)


@pytest.mark.skipif(not _HOUSE_POLICY.is_file(), reason="baked house form not present")
def test_fill_sections_preserves_table_template_across_parts(tmp_path: Path) -> None:
    """Earlier parts in fill_sections/build must not strip {{table_template}} before
    a later part (e.g. {{body}}) authors its tables (#30)."""
    from hwpx.document import HwpxDocument

    from hwp_agent.ops import fill_sections
    from hwp_agent.ops.author import _caption_text

    out = tmp_path / "built.hwpx"
    res = fill_sections(
        _HOUSE_POLICY,
        [
            ("{{intro}}", "# 들어가며\n\n- 서문 문단\n"),
            (
                "{{body}}",
                "# Ⅰ. 서론\n\n서식 비교표\n| 구분 | 값 | 설명 |\n|---|---|---|\n"
                "| 가 | 1 | 첫 행 |\n| 나 | 2 | 중간 행 |\n| 다 | 3 | 끝 행 |\n"
                "자료) 제주연구원(2026)\n",
            ),
            ("{{references}}", "- 참고문헌 항목\n"),
        ],
        output=out,
    )
    assert not any("{{table" in w for w in res.warnings), res.warnings

    doc = HwpxDocument.open(str(out))
    gen, _sec = _find_authored_table(doc, "첫 행")
    assert gen is not None
    rows = gen.findall(f"{_HP}tr")
    assert len(rows) == 5  # header + 3 body rows + merged note row
    # header row uses the house header borderFill (5/6/7), not section 2's form table
    hdr_bfs = [tc.get("borderFillIDRef") for tc in rows[0].findall(f"{_HP}tc")]
    assert hdr_bfs == ["5", "6", "7"]
    # body rows carry 표내용 style (id 8) and distinct top/mid/bottom borderFill bands
    assert [tc.get("borderFillIDRef") for tc in rows[1].findall(f"{_HP}tc")] == ["8", "9", "10"]
    assert [tc.get("borderFillIDRef") for tc in rows[2].findall(f"{_HP}tc")] == ["11", "12", "13"]
    assert [tc.get("borderFillIDRef") for tc in rows[3].findall(f"{_HP}tc")] == ["14", "15", "16"]
    for tr in rows[1:4]:
        for tc in tr.findall(f"{_HP}tc"):
            assert tc.find(f".//{_HP}p").get("styleIDRef") == "8"
    # caption cloned with 표제목 style (id 7) and title text
    assert "서식 비교표" in _caption_text(gen)
    assert gen.find(f"{_HP}caption//{_HP}p").get("styleIDRef") == "7"
    # trailing merged note row carries 자료 style (id 10) and borderless fill (17)
    note_tcs = rows[4].findall(f"{_HP}tc")
    assert len(note_tcs) == 1
    assert note_tcs[0].get("borderFillIDRef") == "17"
    assert note_tcs[0].find(f".//{_HP}p").get("styleIDRef") == "10"
    assert "제주연구원(2026)" in "".join(t.text or "" for t in note_tcs[0].iter(f"{_HP}t"))
    # {{table_template}} token was stripped after the final part completed
    all_text = "".join(t.text or "" for s in doc.sections for t in s.element.iter(f"{_HP}t"))
    assert "{{table_template}}" not in all_text
    # Section 4 contains only the authored table; the neutralized reference table was dropped
    s4_tbls = list(doc.sections[4].element.iter(f"{_HP}tbl"))
    assert len(s4_tbls) == 1


@pytest.mark.skipif(not _HOUSE_POLICY.is_file(), reason="baked house form not present")
def test_fill_sections_without_tables_drops_neutralized_reference_table(tmp_path: Path) -> None:
    """Building content with no tables must drop the neutralized reference table so no stray empty
    table remains (#30).
    """
    from hwpx.document import HwpxDocument

    from hwp_agent.ops import fill_sections

    out = tmp_path / "built_no_tables.hwpx"
    res = fill_sections(
        _HOUSE_POLICY,
        [
            ("{{intro}}", "# 들어가며\n\n- 서문 문단\n"),
            ("{{body}}", "# Ⅰ. 서론\n\n본문 문단만 있고 표는 없음.\n"),
            ("{{references}}", "- 참고문헌 항목\n"),
        ],
        output=out,
    )
    assert not any("{{table" in w for w in res.warnings), res.warnings

    doc = HwpxDocument.open(str(out))
    # Section 4 has no tables left at all
    s4_tbls = list(doc.sections[4].element.iter(f"{_HP}tbl"))
    assert len(s4_tbls) == 0



def test_refresh_strip_keeps_neutralized_table_template(tmp_path: Path) -> None:
    """insert_body_marker(strip=True, keep_table=True) preserves one neutralized
    {{table_template}} table with header/body/last bands, 표내용 style, and 자료 note row."""
    import importlib.util
    import shutil

    from hwpx.document import HwpxDocument

    from hwp_agent.ops.author import _caption_text, _table_format

    if not _HOUSE_POLICY.is_file():
        pytest.skip("baked house form not present")

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    work = tmp_path / "form.hwpx"
    shutil.copyfile(_HOUSE_POLICY, work)
    kept = mod.insert_body_marker(work, 4, strip=True, marker="body", keep_table=True)
    assert kept is True

    doc = HwpxDocument.open(str(work))
    tbls = list(doc.sections[4].element.iter(f"{_HP}tbl"))
    assert len(tbls) == 1
    assert "{{table_template:sample}}" in _caption_text(tbls[0])
    fmt = _table_format(tbls[0])
    assert fmt.header.left_bf == "5"
    assert fmt.first_body.left_bf == "8" and fmt.first_body.style == "8"
    assert fmt.body.left_bf == "11" and fmt.body.style == "8"
    assert fmt.last.left_bf == "14" and fmt.last.style == "8"
    assert fmt.note is not None and fmt.note.style == "10"


def test_neutralize_reference_table_handles_clean_grid() -> None:
    """_neutralize_reference_table neutralizes clean grid tables and generates a synthesized note
    row (#30).
    """
    import importlib.util

    from lxml import etree

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"
    # 4 rows, 3 logical columns, rectangular grid without merges
    xml = (
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="3">'
        f'<hp:sz width="3000" height="4000"/>'
        f'<hp:tr>'
        '<hp:tc><hp:cellAddr colAddr="0" rowAddr="0"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
        '<hp:cellSz width="1000" height="1000"/><hp:subList><hp:p/></hp:subList></hp:tc>'
        '<hp:tc><hp:cellAddr colAddr="1" rowAddr="0"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
        '<hp:cellSz width="1000" height="1000"/><hp:subList><hp:p/></hp:subList></hp:tc>'
        '<hp:tc><hp:cellAddr colAddr="2" rowAddr="0"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
        '<hp:cellSz width="1000" height="1000"/><hp:subList><hp:p/></hp:subList></hp:tc>'
        f'</hp:tr>'
        f'<hp:tr>'
        '<hp:tc><hp:cellAddr colAddr="0" rowAddr="1"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
        '<hp:cellSz width="1000" height="1000"/><hp:subList><hp:p/></hp:subList></hp:tc>'
        '<hp:tc><hp:cellAddr colAddr="1" rowAddr="1"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
        '<hp:cellSz width="1000" height="1000"/><hp:subList><hp:p/></hp:subList></hp:tc>'
        '<hp:tc><hp:cellAddr colAddr="2" rowAddr="1"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
        '<hp:cellSz width="1000" height="1000"/><hp:subList><hp:p/></hp:subList></hp:tc>'
        f'</hp:tr>'
        f'<hp:tr>'
        '<hp:tc><hp:cellAddr colAddr="0" rowAddr="2"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
        '<hp:cellSz width="1000" height="1000"/><hp:subList><hp:p/></hp:subList></hp:tc>'
        '<hp:tc><hp:cellAddr colAddr="1" rowAddr="2"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
        '<hp:cellSz width="1000" height="1000"/><hp:subList><hp:p/></hp:subList></hp:tc>'
        '<hp:tc><hp:cellAddr colAddr="2" rowAddr="2"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
        '<hp:cellSz width="1000" height="1000"/><hp:subList><hp:p/></hp:subList></hp:tc>'
        f'</hp:tr>'
        f'<hp:tr>'
        '<hp:tc><hp:cellAddr colAddr="0" rowAddr="3"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
        '<hp:cellSz width="1000" height="1000"/><hp:subList><hp:p/></hp:subList></hp:tc>'
        '<hp:tc><hp:cellAddr colAddr="1" rowAddr="3"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
        '<hp:cellSz width="1000" height="1000"/><hp:subList><hp:p/></hp:subList></hp:tc>'
        '<hp:tc><hp:cellAddr colAddr="2" rowAddr="3"/><hp:cellSpan colSpan="1" rowSpan="1"/>'
        '<hp:cellSz width="1000" height="1000"/><hp:subList><hp:p/></hp:subList></hp:tc>'
        f'</hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )
    para = etree.fromstring(xml.encode("utf-8"))
    tbl = para.find(f".//{{{hp}}}tbl")
    mod._neutralize_reference_table(para, tbl, sibling_note_style=("10", "22", "23"))

    trs = tbl.findall(f"{{{hp}}}tr")
    # Kept rows: header + 3 body rows + 1 note row = 5 rows
    assert len(trs) == 5

    # Synthesized note row (last tr) spans all 3 logical columns
    note_tr = trs[-1]
    assert len(note_tr.findall(f"{{{hp}}}tc")) == 1
    note_tc = note_tr.find(f"{{{hp}}}tc")
    note_span = note_tc.find(f"{{{hp}}}cellSpan")
    assert note_span is not None
    assert note_span.get("colSpan") == "3"
    assert note_span.get("rowSpan") == "1"
    note_addr = note_tc.find(f"{{{hp}}}cellAddr")
    assert note_addr is not None
    assert note_addr.get("colAddr") == "0"


def test_pick_reference_table_rejects_undersized() -> None:
    """_pick_reference_table rejects layout/form tables that have < 2 rows or < 2 logical cols
    (#30).
    """
    import importlib.util

    from lxml import etree

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"
    # p1: 1 row, 2 cols (undersized by row)
    # p2: 3 rows, 1 col (undersized by col)
    # p3: 2 rows, 2 cols (valid)
    p1 = etree.fromstring(
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2"><hp:tr><hp:tc/><hp:tc/></hp:tr>'
        '</hp:tbl></hp:run></hp:p>'
    )
    p2 = etree.fromstring(
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="1"><hp:tr><hp:tc/></hp:tr><hp:tr><hp:tc/>'
        '</hp:tr><hp:tr><hp:tc/></hp:tr></hp:tbl></hp:run></hp:p>'
    )
    p3 = etree.fromstring(
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2"><hp:tr><hp:tc/><hp:tc/></hp:tr><hp:tr>'
        '<hp:tc/><hp:tc/></hp:tr></hp:tbl></hp:run></hp:p>'
    )
    picked = mod._pick_reference_table([p1, p2, p3])
    assert picked is not None
    assert picked[0] is p3
    assert mod._pick_reference_table([p1, p2]) is None


def test_pick_reference_table_rejects_vertical_merges_even_if_designated() -> None:
    """_pick_reference_table rejects tables with rowSpan > 1 even if designated (#30)."""
    import importlib.util

    from lxml import etree

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"
    # p1: designated with {{table_template}}, but has vertical merge (rowSpan="2")
    p1 = etree.fromstring(
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2">'
        f'<hp:caption><hp:subList><hp:p><hp:run><hp:t>&lt;표 1&gt; {{{{table_template}}}}</hp:t>'
        '</hp:run></hp:p></hp:subList></hp:caption>'
        '<hp:tr><hp:tc header="1"><hp:cellSpan colSpan="1" rowSpan="2"/></hp:tc>'
        '<hp:tc header="1"/></hp:tr>'
        f'<hp:tr><hp:tc header="0"/></hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )
    # p2: clean 2x2 grid
    p2 = etree.fromstring(
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2">'
        f'<hp:tr><hp:tc header="1"/><hp:tc header="1"/></hp:tr>'
        f'<hp:tr><hp:tc header="0"/><hp:tc header="0"/></hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )
    assert mod._pick_reference_table([p1]) is None
    picked = mod._pick_reference_table([p1, p2])
    assert picked is not None and picked[0] is p2


def test_pick_reference_table_requires_body_row() -> None:
    """_pick_reference_table rejects tables that have only header rows and no body rows (#30)."""
    import importlib.util

    from lxml import etree

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"
    # p1: 2 rows, both header="1" (all header rows, no body row)
    p1 = etree.fromstring(
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2">'
        f'<hp:tr><hp:tc header="1"/><hp:tc header="1"/></hp:tr>'
        f'<hp:tr><hp:tc header="1"/><hp:tc header="1"/></hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )
    # p2: 2 rows, row 0 header="1", row 1 header="0" (valid header + body)
    p2 = etree.fromstring(
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2">'
        f'<hp:tr><hp:tc header="1"/><hp:tc header="1"/></hp:tr>'
        f'<hp:tr><hp:tc header="0"/><hp:tc header="0"/></hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )
    assert mod._pick_reference_table([p1]) is None
    picked = mod._pick_reference_table([p1, p2])
    assert picked is not None and picked[0] is p2


def test_pick_reference_table_rejects_horizontal_merges_even_if_designated() -> None:
    """_pick_reference_table rejects tables with colSpan > 1 in data rows even if designated (#30).
    """
    import importlib.util

    from lxml import etree

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"
    # p1: 2 rows, row 1 has a merged cell colSpan="2" -> auto-selection rejects
    p1 = etree.fromstring(
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2">'
        f'<hp:tr><hp:tc header="1"/><hp:tc header="1"/></hp:tr>'
        f'<hp:tr><hp:tc header="0"><hp:cellSpan colSpan="2" rowSpan="1"/></hp:tc></hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )
    # p2: designated with {{table_template}} caption but has colSpan="2" -> rejected
    p2 = etree.fromstring(
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2">'
        f'<hp:caption><hp:subList><hp:p><hp:run><hp:t>&lt;표 1&gt; {{{{table_template}}}}</hp:t>'
        '</hp:run></hp:p></hp:subList></hp:caption>'
        f'<hp:tr><hp:tc header="1"/><hp:tc header="1"/></hp:tr>'
        f'<hp:tr><hp:tc header="0"><hp:cellSpan colSpan="2" rowSpan="1"/></hp:tc></hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )
    # p3: 2 rows, clean 2x2 grid -> accepted
    p3 = etree.fromstring(
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2">'
        f'<hp:tr><hp:tc header="1"/><hp:tc header="1"/></hp:tr>'
        f'<hp:tr><hp:tc header="0"/><hp:tc header="0"/></hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )
    assert mod._pick_reference_table([p1]) is None
    assert mod._pick_reference_table([p2]) is None
    picked = mod._pick_reference_table([p1, p2, p3])
    assert picked is not None and picked[0] is p3


def test_neutralize_reference_table_rejects_merges() -> None:
    """_neutralize_reference_table raises ValueError if given tables with merges (#30)."""
    import importlib.util

    import pytest
    from lxml import etree

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"
    p_vmerge = etree.fromstring(
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2">'
        f'<hp:tr><hp:tc header="1"><hp:cellSpan rowSpan="2"/></hp:tc><hp:tc header="1"/></hp:tr>'
        f'<hp:tr><hp:tc header="0"/></hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )
    tbl_v = p_vmerge.find(f".//{{{hp}}}tbl")
    with pytest.raises(ValueError, match="Cannot neutralize reference table with vertical merges"):
        mod._neutralize_reference_table(p_vmerge, tbl_v)

    p_hmerge = etree.fromstring(
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2">'
        f'<hp:tr><hp:tc header="1"/><hp:tc header="1"/></hp:tr>'
        f'<hp:tr><hp:tc header="0"><hp:cellSpan colSpan="2"/></hp:tc></hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )
    tbl_h = p_hmerge.find(f".//{{{hp}}}tbl")
    with pytest.raises(
        ValueError, match="Cannot neutralize reference table with horizontal merges"
    ):
        mod._neutralize_reference_table(p_hmerge, tbl_h)


def test_is_table_note_row_distinguishes_notes_from_totals() -> None:
    """_is_table_note_row recognizes true note rows and rejects total/summary rows (#30)."""
    import importlib.util

    from lxml import etree

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"

    # 1. Note row with '주)' text
    tr_note1 = etree.fromstring(
        f'<hp:tr xmlns:hp="{hp}"><hp:tc><hp:subList><hp:p><hp:run>'
        '<hp:t>주) 2024년 기준 추정치</hp:t>'
        '</hp:run></hp:p></hp:subList></hp:tc></hp:tr>'
    )
    assert mod._is_table_note_row(tr_note1, logical_cols=3) is True

    # 2. Note row with '자료:' text
    tr_note2 = etree.fromstring(
        f'<hp:tr xmlns:hp="{hp}"><hp:tc><hp:subList><hp:p><hp:run>'
        '<hp:t>자료: 통계청</hp:t></hp:run>'
        '</hp:p></hp:subList></hp:tc></hp:tr>'
    )
    assert mod._is_table_note_row(tr_note2, logical_cols=3) is True

    # 3. Total row across multiple cells (not full-width merged, starts with '합계')
    tr_total = etree.fromstring(
        f'<hp:tr xmlns:hp="{hp}">'
        f'<hp:tc><hp:subList><hp:p><hp:run><hp:t>합계</hp:t></hp:run></hp:p></hp:subList></hp:tc>'
        f'<hp:tc><hp:subList><hp:p><hp:run><hp:t>100</hp:t></hp:run></hp:p></hp:subList></hp:tc>'
        f'<hp:tc><hp:subList><hp:p><hp:run><hp:t>200</hp:t></hp:run></hp:p></hp:subList></hp:tc>'
        f'</hp:tr>'
    )
    assert mod._is_table_note_row(tr_total, logical_cols=3) is False

    # 4. Total row merged across full width but containing '총계'
    tr_total_merged = etree.fromstring(
        f'<hp:tr xmlns:hp="{hp}">'
        '<hp:tc><hp:cellSpan colSpan="3"/><hp:subList><hp:p><hp:run>'
        '<hp:t>총계 300건</hp:t></hp:run>'
        '</hp:p></hp:subList></hp:tc>'
        f'</hp:tr>'
    )
    assert mod._is_table_note_row(tr_total_merged, logical_cols=3) is False


def test_pick_reference_table_does_not_treat_total_row_as_note() -> None:
    """_pick_reference_table does not classify a total row with distinct styling as a note (#30)."""
    import importlib.util

    from lxml import etree

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"

    # p1: Table ending with a total row (styleIDRef="99" differing from body "10")
    # Should NOT be ranked as note-bearing, and total row stays in data_rows
    p1 = etree.fromstring(
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2">'
        '<hp:tr><hp:tc header="1"><hp:subList><hp:p styleIDRef="5"><hp:run><hp:t>항목</hp:t>'
        '</hp:run></hp:p></hp:subList></hp:tc><hp:tc header="1"><hp:subList><hp:p styleIDRef="5">'
        '<hp:run><hp:t>값</hp:t></hp:run></hp:p></hp:subList></hp:tc></hp:tr>'
        '<hp:tr><hp:tc header="0"><hp:subList><hp:p styleIDRef="10"><hp:run><hp:t>A</hp:t>'
        '</hp:run></hp:p></hp:subList></hp:tc><hp:tc header="0"><hp:subList>'
        '<hp:p styleIDRef="10"><hp:run><hp:t>10</hp:t></hp:run></hp:p></hp:subList></hp:tc>'
        '</hp:tr>'
        '<hp:tr><hp:tc header="0"><hp:subList><hp:p styleIDRef="99"><hp:run><hp:t>합계</hp:t>'
        '</hp:run></hp:p></hp:subList></hp:tc><hp:tc header="0"><hp:subList>'
        '<hp:p styleIDRef="99"><hp:run><hp:t>10</hp:t></hp:run></hp:p></hp:subList></hp:tc>'
        '</hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )
    # p2: Table ending with a true note row
    p2 = etree.fromstring(
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2">'
        '<hp:tr><hp:tc header="1"><hp:subList><hp:p styleIDRef="5"><hp:run><hp:t>항목</hp:t>'
        '</hp:run></hp:p></hp:subList></hp:tc><hp:tc header="1"><hp:subList><hp:p styleIDRef="5">'
        '<hp:run><hp:t>값</hp:t></hp:run></hp:p></hp:subList></hp:tc></hp:tr>'
        '<hp:tr><hp:tc header="0"><hp:subList><hp:p styleIDRef="10"><hp:run><hp:t>A</hp:t>'
        '</hp:run></hp:p></hp:subList></hp:tc><hp:tc header="0"><hp:subList>'
        '<hp:p styleIDRef="10"><hp:run><hp:t>10</hp:t></hp:run></hp:p></hp:subList></hp:tc>'
        '</hp:tr>'
        '<hp:tr><hp:tc header="0"><hp:cellSpan colSpan="2"/><hp:subList><hp:p styleIDRef="99">'
        '<hp:run><hp:t>자료: 통계청</hp:t></hp:run></hp:p></hp:subList></hp:tc></hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )

    # p2 should outrank p1 because p2 has a verified note row
    picked = mod._pick_reference_table([p1, p2])
    assert picked is not None and picked[0] is p2


def test_neutralize_reference_table_preserves_note_styling_on_existing_note() -> None:
    """_neutralize_reference_table normalizes existing note rows to note_style so _table_format
    detects them (#30).
    """
    import importlib.util

    from lxml import etree

    from hwp_agent.ops.author import _table_format

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"

    # Table with header, body, and trailing note that currently shares body styleIDRef="10"
    xml = (
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2">'
        '<hp:tr><hp:tc header="1"><hp:subList><hp:p styleIDRef="5"><hp:run><hp:t>항목</hp:t>'
        '</hp:run></hp:p></hp:subList></hp:tc><hp:tc header="1"><hp:subList><hp:p styleIDRef="5">'
        '<hp:run><hp:t>값</hp:t></hp:run></hp:p></hp:subList></hp:tc></hp:tr>'
        '<hp:tr><hp:tc header="0"><hp:subList><hp:p styleIDRef="10"><hp:run><hp:t>A</hp:t>'
        '</hp:run></hp:p></hp:subList></hp:tc><hp:tc header="0"><hp:subList>'
        '<hp:p styleIDRef="10"><hp:run><hp:t>10</hp:t></hp:run></hp:p></hp:subList></hp:tc>'
        '</hp:tr>'
        '<hp:tr><hp:tc header="0"><hp:cellSpan colSpan="2"/><hp:subList><hp:p styleIDRef="10">'
        '<hp:run><hp:t>주) 2024년 기준</hp:t></hp:run></hp:p></hp:subList></hp:tc></hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )
    p = etree.fromstring(xml.encode("utf-8"))
    tbl = p.find(f".//{{{hp}}}tbl")

    # Neutralize with note_style = ("99", "88", "77")
    mod._neutralize_reference_table(p, tbl, sibling_note_style=("99", "88", "77"))

    # The existing note cell should now have styleIDRef="99" and blank text
    trs = tbl.findall(f"{{{hp}}}tr")
    note_tr = trs[-1]
    p_note = note_tr.find(f".//{{{hp}}}p")
    assert p_note is not None
    assert p_note.get("styleIDRef") == "99"

    # When _table_format reads this neutralized table, it successfully detects fmt.note!
    fmt = _table_format(tbl)
    assert fmt.note is not None
    assert fmt.note.style == "99"


def test_neutralize_reference_table_caption_multi_t_strips_title() -> None:
    """_neutralize_reference_table replaces title with {{table_template}} even when split across
    multiple <hp:t> (#30).
    """
    import importlib.util

    from lxml import etree

    from hwp_agent.ops.author import _caption_text

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"

    xml = (
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2">'
        f'<hp:caption><hp:subList><hp:p>'
        f'<hp:run><hp:t>&lt;표 1</hp:t></hp:run>'
        f'<hp:run><hp:t>&gt; 제주 인구</hp:t></hp:run>'
        f'<hp:run><hp:t> 추이 및 전망</hp:t></hp:run>'
        f'</hp:p></hp:subList></hp:caption>'
        f'<hp:tr><hp:tc header="1"/><hp:tc header="1"/></hp:tr>'
        f'<hp:tr><hp:tc header="0"/><hp:tc header="0"/></hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )
    p = etree.fromstring(xml.encode("utf-8"))
    tbl = p.find(f".//{{{hp}}}tbl")
    mod._neutralize_reference_table(p, tbl)

    cap_txt = _caption_text(tbl)
    assert "<표 1> {{table_template:sample}}" == cap_txt
    assert "제주 인구" not in cap_txt
    assert "추이" not in cap_txt


def test_neutralize_reference_table_isolates_table_run() -> None:
    """_neutralize_reference_table strips all sibling runs and non-tbl children from the table
    paragraph (#30).
    """
    import importlib.util

    from lxml import etree

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"

    xml = (
        f'<hp:p xmlns:hp="{hp}">'
        f'<hp:run><hp:t>앞선 예시 텍스트</hp:t></hp:run>'
        f'<hp:run><hp:t>표 앞 텍스트</hp:t><hp:tbl colCnt="2">'
        f'<hp:tr><hp:tc header="1"/><hp:tc header="1"/></hp:tr>'
        f'<hp:tr><hp:tc header="0"/><hp:tc header="0"/></hp:tr>'
        f'</hp:tbl></hp:run>'
        f'<hp:run><hp:t>뒤따르는 예시 텍스트</hp:t></hp:run>'
        f'</hp:p>'
    )
    p = etree.fromstring(xml.encode("utf-8"))
    tbl = p.find(f".//{{{hp}}}tbl")
    mod._neutralize_reference_table(p, tbl)

    runs = p.findall(f"{{{hp}}}run")
    assert len(runs) == 1
    # The single run contains only the tbl, no residual <hp:t>
    assert len(runs[0]) == 1
    assert runs[0][0].tag == f"{{{hp}}}tbl"
    assert "예시 텍스트" not in "".join(t.text or "" for t in p.iter(f"{{{hp}}}t"))


def test_neutralize_reference_table_synthesizes_cellspan_if_missing() -> None:
    """_neutralize_reference_table inserts <hp:cellSpan> when synthesizing a note row from a cell
    without cellSpan (#30).
    """
    import importlib.util

    from lxml import etree

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"

    # A table where tc elements do not have any <hp:cellSpan> child element
    xml = (
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="3">'
        f'<hp:tr><hp:tc header="1"/><hp:tc header="1"/><hp:tc header="1"/></hp:tr>'
        f'<hp:tr><hp:tc header="0"/><hp:tc header="0"/><hp:tc header="0"/></hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )
    p = etree.fromstring(xml.encode("utf-8"))
    tbl = p.find(f".//{{{hp}}}tbl")
    mod._neutralize_reference_table(p, tbl, sibling_note_style=("10", "20", "30"))

    trs = tbl.findall(f"{{{hp}}}tr")
    note_tr = trs[-1]
    tc0 = note_tr.find(f"{{{hp}}}tc")
    span = tc0.find(f"{{{hp}}}cellSpan")
    assert span is not None
    assert span.get("colSpan") == "3"
    assert span.get("rowSpan") == "1"


def test_insert_body_marker_preserves_secpr_when_table_in_opener(tmp_path: Path) -> None:
    """insert_body_marker preserves secPr in opener and isolates the table cleanly when the table is
    in the opener paragraph (#30).
    """
    import importlib.util
    import zipfile

    from lxml import etree

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"
    hh = "http://www.hancom.co.kr/hwpml/2011/head"

    section_xml = (
        f'<hp:sec xmlns:hp="{hp}">'
        f'<hp:p id="1" paraPrIDRef="10">'
        f'<hp:run charPrIDRef="5">'
        f'<hp:secPr id="999"/>'
        f'<hp:tbl colCnt="2">'
        '<hp:caption><hp:subList><hp:p><hp:run><hp:t>&lt;표 1&gt;</hp:t></hp:run></hp:p>'
        '</hp:subList></hp:caption>'
        f'<hp:tr><hp:tc header="1"/><hp:tc header="1"/></hp:tr>'
        f'<hp:tr><hp:tc header="0"/><hp:tc header="0"/></hp:tr>'
        f'</hp:tbl>'
        f'</hp:run>'
        f'</hp:p>'
        f'</hp:sec>'
    )
    header_xml = f'<hh:head xmlns:hh="{hh}"></hh:head>'

    fake_hwpx = tmp_path / "test.hwpx"
    with zipfile.ZipFile(fake_hwpx, "w") as z:
        z.writestr("Contents/section0.xml", section_xml)
        z.writestr("Contents/header.xml", header_xml)

    kept = mod.insert_body_marker(fake_hwpx, 0, strip=True, marker="body", keep_table=True)
    assert kept is True

    with zipfile.ZipFile(fake_hwpx, "r") as z:
        res_xml = z.read("Contents/section0.xml")
    res_root = etree.fromstring(res_xml)
    paras = res_root.findall(f"{{{hp}}}p")

    # Paras: opener (with secPr), marker paragraph ({{body}}), and table_p (with tbl)
    assert len(paras) == 3

    # 1. Opener preserves secPr and paraPrIDRef
    assert paras[0].find(f".//{{{hp}}}secPr") is not None
    assert paras[0].find(f".//{{{hp}}}tbl") is None  # table was removed from opener

    # 2. Marker paragraph has the {{body}} marker
    assert "{{body}}" in "".join(t.text or "" for t in paras[1].iter(f"{{{hp}}}t"))

    # 3. Table paragraph has the neutralized table and carries valid paraPrIDRef
    assert paras[2].find(f".//{{{hp}}}tbl") is not None
    assert paras[2].get("paraPrIDRef") == "10"
    assert paras[2].find(f".//{{{hp}}}secPr") is None  # no duplicated secPr


def test_is_neutralized_reference_table() -> None:
    """_is_neutralized_reference_table recognizes neutralized house format tables and distinguishes
    them from user tables (#30).
    """
    from lxml import etree

    from hwp_agent.ops.author import _is_neutralized_reference_table

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"

    # Neutralized house format table: header with 구분/항목/내용 and empty body
    xml_neutral = (
        f'<hp:tbl xmlns:hp="{hp}">'
        '<hp:tr><hp:tc header="1"><hp:subList><hp:p><hp:run><hp:t>구분</hp:t></hp:run></hp:p>'
        '</hp:subList></hp:tc>'
        '<hp:tc header="1"><hp:subList><hp:p><hp:run><hp:t>항목</hp:t></hp:run></hp:p></hp:subList>'
        '</hp:tc>'
        '<hp:tc header="1"><hp:subList><hp:p><hp:run><hp:t>내용</hp:t></hp:run></hp:p></hp:subList>'
        '</hp:tc></hp:tr>'
        '<hp:tr><hp:tc header="0"><hp:subList><hp:p><hp:run><hp:t></hp:t></hp:run></hp:p>'
        '</hp:subList></hp:tc>'
        '<hp:tc header="0"><hp:subList><hp:p><hp:run><hp:t></hp:t></hp:run></hp:p></hp:subList>'
        '</hp:tc>'
        '<hp:tc header="0"><hp:subList><hp:p><hp:run><hp:t></hp:t></hp:run></hp:p></hp:subList>'
        '</hp:tc></hp:tr>'
        f'</hp:tbl>'
    )
    tbl_neutral = etree.fromstring(xml_neutral.encode("utf-8"))
    assert _is_neutralized_reference_table(tbl_neutral) is True

    # User table with real content in data row: not neutralized
    xml_user_data = (
        f'<hp:tbl xmlns:hp="{hp}">'
        '<hp:tr><hp:tc header="1"><hp:subList><hp:p><hp:run><hp:t>구분</hp:t></hp:run></hp:p>'
        '</hp:subList></hp:tc></hp:tr>'
        '<hp:tr><hp:tc header="0"><hp:subList><hp:p><hp:run><hp:t>실제데이터</hp:t></hp:run></hp:p>'
        '</hp:subList></hp:tc></hp:tr>'
        f'</hp:tbl>'
    )
    tbl_user_data = etree.fromstring(xml_user_data.encode("utf-8"))
    assert _is_neutralized_reference_table(tbl_user_data) is False

    # User table with custom headers: not neutralized
    xml_user_header = (
        f'<hp:tbl xmlns:hp="{hp}">'
        '<hp:tr><hp:tc header="1"><hp:subList><hp:p><hp:run><hp:t>연도</hp:t></hp:run></hp:p>'
        '</hp:subList></hp:tc></hp:tr>'
        '<hp:tr><hp:tc header="0"><hp:subList><hp:p><hp:run><hp:t></hp:t></hp:run></hp:p>'
        '</hp:subList></hp:tc></hp:tr>'
        f'</hp:tbl>'
    )
    tbl_user_header = etree.fromstring(xml_user_header.encode("utf-8"))
    assert _is_neutralized_reference_table(tbl_user_header) is False


def test_is_sample_reference_table() -> None:
    """_is_sample_reference_table requires both :sample modifier and neutralized structure to drop
    (#30).
    """
    from lxml import etree

    from hwp_agent.ops.author import _is_sample_reference_table

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"

    # 1. Neutralized table with explicit :sample modifier -> True (drop on completion)
    xml_sample = (
        f'<hp:tbl xmlns:hp="{hp}">'
        '<hp:caption><hp:subList><hp:p><hp:run>'
        f'<hp:t>&lt;표 1&gt; {{{{table_template:sample}}}}</hp:t></hp:run></hp:p></hp:subList>'
        '</hp:caption>'
        '<hp:tr><hp:tc header="1"><hp:subList><hp:p><hp:run><hp:t>구분</hp:t></hp:run></hp:p>'
        '</hp:subList></hp:tc></hp:tr>'
        '<hp:tr><hp:tc header="0"><hp:subList><hp:p><hp:run><hp:t></hp:t></hp:run></hp:p>'
        '</hp:subList></hp:tc></hp:tr>'
        f'</hp:tbl>'
    )
    tbl_sample = etree.fromstring(xml_sample.encode("utf-8"))
    assert _is_sample_reference_table(tbl_sample) is True

    # 2. Neutralized table with plain {{table_template}} (no modifier) -> False (keep table, protect
    # user forms)
    xml_user_plain = (
        f'<hp:tbl xmlns:hp="{hp}">'
        f'<hp:caption><hp:subList><hp:p><hp:run><hp:t>&lt;표 1&gt; {{{{table_template}}}}</hp:t>'
        '</hp:run></hp:p></hp:subList></hp:caption>'
        '<hp:tr><hp:tc header="1"><hp:subList><hp:p><hp:run><hp:t>구분</hp:t></hp:run></hp:p>'
        '</hp:subList></hp:tc></hp:tr>'
        '<hp:tr><hp:tc header="0"><hp:subList><hp:p><hp:run><hp:t></hp:t></hp:run></hp:p>'
        '</hp:subList></hp:tc></hp:tr>'
        f'</hp:tbl>'
    )
    tbl_user_plain = etree.fromstring(xml_user_plain.encode("utf-8"))
    assert _is_sample_reference_table(tbl_user_plain) is False

    # 3. Table with real content even if tagged with :sample -> False (protect user data)
    xml_sample_with_data = (
        f'<hp:tbl xmlns:hp="{hp}">'
        '<hp:caption><hp:subList><hp:p><hp:run>'
        f'<hp:t>&lt;표 1&gt; {{{{table_template:sample}}}}</hp:t></hp:run></hp:p></hp:subList>'
        '</hp:caption>'
        '<hp:tr><hp:tc header="1"><hp:subList><hp:p><hp:run><hp:t>구분</hp:t></hp:run></hp:p>'
        '</hp:subList></hp:tc></hp:tr>'
        '<hp:tr><hp:tc header="0"><hp:subList><hp:p><hp:run><hp:t>실제내용</hp:t></hp:run></hp:p>'
        '</hp:subList></hp:tc></hp:tr>'
        f'</hp:tbl>'
    )
    tbl_sample_with_data = etree.fromstring(xml_sample_with_data.encode("utf-8"))
    assert _is_sample_reference_table(tbl_sample_with_data) is False


def test_neutralize_reference_table_caption_and_span_schema_order() -> None:
    """_neutralize_reference_table places new caption before inMargin/tr and cellSpan before cellSz
    (#30).
    """
    import importlib.util

    from lxml import etree

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"

    # Table with sz, pos, inMargin, tr — but NO caption initially
    xml = (
        f'<hp:p xmlns:hp="{hp}">'
        f'<hp:run>'
        f'<hp:tbl colCnt="2">'
        f'<hp:sz width="30000" height="10000"/>'
        f'<hp:pos/>'
        f'<hp:inMargin left="100" right="100" top="100" bottom="100"/>'
        f'<hp:tr><hp:tc header="1"/><hp:tc header="1"/></hp:tr>'
        f'<hp:tr><hp:tc header="0"/><hp:tc header="0"/></hp:tr>'
        f'</hp:tbl>'
        f'</hp:run>'
        f'</hp:p>'
    )
    p = etree.fromstring(xml.encode("utf-8"))
    tbl = p.find(f".//{{{hp}}}tbl")
    mod._neutralize_reference_table(p, tbl, sibling_note_style=("10", "20", "30"))

    # Verify caption is placed BEFORE inMargin and tr (HWPX schema order)
    tags = [c.tag.split("}")[-1] for c in tbl]
    assert "caption" in tags
    cap_idx = tags.index("caption")
    in_margin_idx = tags.index("inMargin")
    tr_idx = tags.index("tr")
    assert cap_idx < in_margin_idx < tr_idx

    # Verify synthesized note row's cellSpan is placed BEFORE cellSz
    note_tr = tbl.findall(f"{{{hp}}}tr")[-1]
    tc0 = note_tr.find(f"{{{hp}}}tc")
    tc_tags = [c.tag.split("}")[-1] for c in tc0]
    assert "cellSpan" in tc_tags
    if "cellSz" in tc_tags:
        assert tc_tags.index("cellSpan") < tc_tags.index("cellSz")


def test_neutralize_reference_table_upgrades_existing_token_to_sample() -> None:
    """_neutralize_reference_table upgrades an existing {{table_template}} token to :sample so it
    drops on build (#30).
    """
    import importlib.util

    from lxml import etree

    from hwp_agent.ops.author import _caption_text

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"

    # Table whose caption already carries a plain {{table_template}} token
    xml = (
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2">'
        f'<hp:caption><hp:subList><hp:p>'
        f'<hp:run><hp:t>&lt;표 1&gt; {{{{table_template}}}}</hp:t></hp:run>'
        f'</hp:p></hp:subList></hp:caption>'
        f'<hp:tr><hp:tc header="1"/><hp:tc header="1"/></hp:tr>'
        f'<hp:tr><hp:tc header="0"/><hp:tc header="0"/></hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )
    p = etree.fromstring(xml.encode("utf-8"))
    tbl = p.find(f".//{{{hp}}}tbl")
    mod._neutralize_reference_table(p, tbl)

    cap_txt = _caption_text(tbl)
    assert "<표 1> {{table_template:sample}}" == cap_txt


@pytest.mark.skipif(not _HOUSE_POLICY.is_file(), reason="baked house form not present")
def test_fill_sections_with_explicit_table_template_still_drops_sample_table(
    tmp_path: Path,
) -> None:
    """When the user explicitly designates another reference table via table_template,
    the neutralized :sample table is still dropped on fill completion (#30)."""
    from hwpx.document import HwpxDocument

    from hwp_agent.ops import fill_sections

    out = tmp_path / "built_custom_ref.hwpx"
    fill_sections(
        _HOUSE_POLICY,
        [
            ("{{intro}}", "# 들어가며\n\n- 서문 문단\n"),
            ("{{body}}", "# Ⅰ. 서론\n\n| 가 | 나 |\n|---|---|\n| 1 | 2 |\n"),
            ("{{references}}", "- 참고문헌 항목\n"),
        ],
        table_template="custom_table_specifier",
        output=out,
    )
    doc = HwpxDocument.open(str(out))
    # Section 4 must contain ONLY the newly authored table; the :sample dummy table was dropped
    s4_tbls = list(doc.sections[4].element.iter(f"{_HP}tbl"))
    assert len(s4_tbls) == 1
    all_text = "".join(t.text or "" for s in doc.sections for t in s.element.iter(f"{_HP}t"))
    assert "{{table_template:sample}}" not in all_text
    assert "{{table_template}}" not in all_text


def test_neutralize_reference_table_caption_token_split_across_multiple_t() -> None:
    """_neutralize_reference_table upgrades caption token even when split across runs like {{table
    and _template}} (#30).
    """
    import importlib.util

    from lxml import etree

    from hwp_agent.ops.author import _caption_text

    spec = importlib.util.spec_from_file_location(
        "refresh_house_forms", REPO_ROOT / "scripts" / "refresh-house-forms.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"

    # Caption where {{table_template}} is split across two <hp:t> elements
    xml = (
        f'<hp:p xmlns:hp="{hp}"><hp:run><hp:tbl colCnt="2">'
        f'<hp:caption><hp:subList><hp:p>'
        f'<hp:run><hp:t>&lt;표 1&gt; {{{{table</hp:t></hp:run>'
        f'<hp:run><hp:t>_template}}}}</hp:t></hp:run>'
        f'</hp:p></hp:subList></hp:caption>'
        f'<hp:tr><hp:tc header="1"/><hp:tc header="1"/></hp:tr>'
        f'<hp:tr><hp:tc header="0"/><hp:tc header="0"/></hp:tr>'
        f'</hp:tbl></hp:run></hp:p>'
    )
    p = etree.fromstring(xml.encode("utf-8"))
    tbl = p.find(f".//{{{hp}}}tbl")
    mod._neutralize_reference_table(p, tbl)

    cap_txt = _caption_text(tbl)
    assert "<표 1> {{table_template:sample}}" == cap_txt


# --------------------------------------------------------------------------- #
# backslash escapes (issue #52)
# --------------------------------------------------------------------------- #
def test_parse_markdown_escaped_blocks() -> None:
    from hwp_agent.ops.author import Block

    md = (
        "\\- 하이픈 문단\n\n"
        "\\* 별표 문단\n\n"
        "\\# 샵 문단\n\n"
        "1\\. 숫자 문단\n\n"
        "- 일반 불릿\n\n"
        "# 일반 제목\n\n"
        "| 열1 | 열2 |\n"
        "|---|---|\n"
        "| a \\| b | c |\n"
    )
    blocks = parse_markdown(md)
    kinds = [b.kind for b in blocks if isinstance(b, Block)]
    assert kinds == [
        "paragraph",
        "paragraph",
        "paragraph",
        "paragraph",
        "bullet",
        "heading",
    ]

    tbl = [b for b in blocks if isinstance(b, TableBlock)][0]
    assert len(tbl.rows[1]) == 2
    from hwp_agent.ops.links import unmask_escapes
    assert unmask_escapes(tbl.rows[1][0]) == "a | b"
    assert unmask_escapes(tbl.rows[1][1]) == "c"


def test_inline_segments_escaped_emphasis() -> None:
    segs = inline_segments(r"본문 \*굵게 아님\* 과 **굵게**")
    from hwp_agent.ops.links import unmask_escapes
    plain_parts = [unmask_escapes(s.text) for s in segs if not s.bold and not s.italic]
    bold_parts = [unmask_escapes(s.text) for s in segs if s.bold]
    assert "*굵게 아님*" in "".join(plain_parts)
    assert bold_parts == ["굵게"]


def test_fill_from_markdown_escapes(tmp_path: Path) -> None:
    out = tmp_path / "escapes.hwpx"
    md = (
        r"\- 하이픈 문단" + "\n\n"
        r"\* 별표 문단" + "\n\n"
        r"\# 샵 문단" + "\n\n"
        r"1\. 숫자 문단" + "\n\n"
        r"본문 \*굵게 아님\* 과 **굵게**[^1]" + "\n\n"
        r"경로 C:\Users\x 는 그대로" + "\n\n"
        r"코드 `\-` 는 그대로" + "\n\n\n"
        r"| 열1 | 열2 |" + "\n"
        r"|---|---|" + "\n"
        r"| a \| b | c |" + "\n\n"
        r"[^1]: 각주 안 \-" + "\n"
    )
    tpl = REPO_ROOT / "src" / "hwp_agent" / "assets" / "default-template.hwpx"
    fill_from_markdown(tpl, md, output=out)
    from hwpx.document import HwpxDocument
    doc = HwpxDocument.open(str(out))
    all_texts = []
    for p in doc.paragraphs:
        ts = [t.text for t in p.element.findall(f".//{_HP}t") if t.text]
        if ts:
            all_texts.append("".join(ts))

    assert any(t == "- 하이픈 문단" for t in all_texts)
    assert any(t == "* 별표 문단" for t in all_texts)
    assert any(t == "# 샵 문단" for t in all_texts)
    assert any(t == "1. 숫자 문단" for t in all_texts)
    assert any("본문 *굵게 아님* 과" in t for t in all_texts)
    assert any(t == r"경로 C:\Users\x 는 그대로" for t in all_texts)
    assert any("코드 `\\-` 는 그대로" in t for t in all_texts)
    assert any("a | b" in t for t in all_texts)
    assert any("각주 안 -" in t for t in all_texts)


def test_fill_from_markdown_math_preserves_latex_escapes(tmp_path: Path) -> None:
    out = tmp_path / "math_esc.hwpx"
    md = (
        r"$$\begin{matrix} a \\ b \end{matrix}$$" + "\n\n"
        r"$x \, y \_ z$" + "\n"
    )
    tpl = REPO_ROOT / "src" / "hwp_agent" / "assets" / "default-template.hwpx"
    res = fill_from_markdown(tpl, md, output=out)
    assert res.equations == 2


def test_literal_numbering_and_bullets_default_template(tmp_path: Path) -> None:
    """Issue #52: --literal-numbering and --literal-bullets keep literal text and strip autonum."""
    import zipfile

    from lxml import etree

    from hwp_agent.ops.integrity import audit_package

    md = "# 1. 장\n## 1) 글로벌 동향\n- 하이픈 항목\n\\- 이스케이프 항목\n"

    # 1. 옵션 OFF: 기존 동작 검증
    out_off = tmp_path / "default_off.hwpx"
    res_off = fill_from_markdown(DEFAULT_TPL, md, output=out_off, chapter="3-2")
    assert res_off.placed == 4

    with zipfile.ZipFile(out_off) as zf:
        header = etree.fromstring(zf.read("Contents/header.xml"))
        sec = etree.fromstring(zf.read("Contents/section0.xml"))

    items_off = []
    for p in sec.findall(f".//{_HP}p"):
        txt = "".join(p.itertext()).strip()
        if not txt:
            continue
        pr_id = p.get("paraPrIDRef")
        style_id = p.get("styleIDRef")
        pp = header.find(f".//{_HH}paraPr[@id='{pr_id}']")
        h = pp.find(f"{_HH}heading") if pp is not None else None
        htype = h.get("type") if h is not None else "NONE"
        st = header.find(f".//{_HH}style[@id='{style_id}']")
        st_name = st.get("name") if st is not None else ""
        items_off.append((txt, st_name, htype))

    assert any(txt == "장" and htype == "OUTLINE" for txt, _, htype in items_off)
    assert any(txt == "글로벌 동향" and htype == "OUTLINE" for txt, _, htype in items_off)
    assert any(txt == "하이픈 항목" and htype == "BULLET" for txt, _, htype in items_off)
    assert any(txt == "- 이스케이프 항목" and htype == "NONE" for txt, _, htype in items_off)

    # 2. 옵션 ON: 리터럴 번호/기호 보존 및 자동번호/글머리표 NONE 검증
    out_on = tmp_path / "default_on.hwpx"
    res_on = fill_from_markdown(
        DEFAULT_TPL,
        md,
        output=out_on,
        chapter="3-2",
        literal_numbering=True,
        literal_bullets=True,
    )
    assert res_on.placed == 4
    assert not [i for i in audit_package(out_on) if i.kind in ("order", "count", "dangling")]

    with zipfile.ZipFile(out_on) as zf:
        header_on = etree.fromstring(zf.read("Contents/header.xml"))
        sec_on = etree.fromstring(zf.read("Contents/section0.xml"))

    items_on = []
    for p in sec_on.findall(f".//{_HP}p"):
        txt = "".join(p.itertext()).strip()
        if not txt:
            continue
        pr_id = p.get("paraPrIDRef")
        style_id = p.get("styleIDRef")
        pp = header_on.find(f".//{_HH}paraPr[@id='{pr_id}']")
        h = pp.find(f"{_HH}heading") if pp is not None else None
        htype = h.get("type") if h is not None else "NONE"
        st = header_on.find(f".//{_HH}style[@id='{style_id}']")
        st_name = st.get("name") if st is not None else ""
        items_on.append((txt, st_name, htype, style_id))

    # 제목 1: '1. 장' 텍스트 그대로, 제목 스타일 charPr 유지, heading type=OUTLINE(빈 번호 서식, #97)
    h1 = next((item for item in items_on if item[0] == "1. 장"), None)
    assert h1 is not None
    assert h1[1] == "로마자"
    assert h1[2] == "OUTLINE"  # #97: 차례용 개요 수준, 번호 서식은 빈 정의

    # 제목 2: '1) 글로벌 동향' 텍스트 그대로, 제목 스타일 charPr 유지, heading type=OUTLINE(빈 번호 서식, #97)
    h2 = next((item for item in items_on if item[0] == "1) 글로벌 동향"), None)
    assert h2 is not None
    assert h2[1] == "1."
    assert h2[2] == "OUTLINE"

    # 불릿 항목: '- 하이픈 항목' 텍스트 그대로, 본문 스타일(Normal), heading type=NONE
    b1 = next((item for item in items_on if item[0] == "- 하이픈 항목"), None)
    assert b1 is not None
    assert b1[1] == "Normal"
    assert b1[2] == "NONE"

    # 이스케이프 항목: '- 이스케이프 항목' 텍스트 그대로, Normal, heading type=NONE
    esc = next((item for item in items_on if item[0] == "- 이스케이프 항목"), None)
    assert esc is not None
    assert esc[1] == "Normal"
    assert esc[2] == "NONE"


def test_literal_numbering_and_bullets_house_form(tmp_path: Path) -> None:
    """Issue #52: institutional house-form with --literal-numbering and --literal-bullets."""
    import zipfile

    from lxml import etree

    from hwp_agent.ops.integrity import audit_package

    house_tpl = REPO_ROOT / "examples" / "house-forms" / "정책과제_서식.normalized.hwpx"
    md = "# 1. 장\n## 1) 글로벌 동향\n- 하이픈 항목\n\\- 이스케이프 항목\n"

    out_on = tmp_path / "house_on.hwpx"
    res_on = fill_from_markdown(
        house_tpl,
        md,
        output=out_on,
        literal_numbering=True,
        literal_bullets=True,
    )
    assert res_on.placed == 4
    assert not [i for i in audit_package(out_on) if i.kind in ("order", "count", "dangling")]

    with zipfile.ZipFile(out_on) as zf:
        header = etree.fromstring(zf.read("Contents/header.xml"))
        all_paras = []
        for name in zf.namelist():
            if name.startswith("Contents/section") and name.endswith(".xml"):
                sec = etree.fromstring(zf.read(name))
                for p in sec.findall(f".//{_HP}p"):
                    txt = "".join(p.itertext()).strip()
                    if not txt:
                        continue
                    pr_id = p.get("paraPrIDRef")
                    style_id = p.get("styleIDRef")
                    pp = header.find(f".//{_HH}paraPr[@id='{pr_id}']")
                    h = pp.find(f"{_HH}heading") if pp is not None else None
                    htype = h.get("type") if h is not None else "NONE"
                    st = header.find(f".//{_HH}style[@id='{style_id}']")
                    st_name = st.get("name") if st is not None else ""
                    all_paras.append((txt, st_name, htype))

    assert any(txt == "1. 장" and htype == "OUTLINE" for txt, _, htype in all_paras)
    assert any(txt == "1) 글로벌 동향" and htype == "OUTLINE" for txt, _, htype in all_paras)
    assert any(txt == "- 하이픈 항목" and htype == "NONE" for txt, _, htype in all_paras)
    assert any(txt == "- 이스케이프 항목" and htype == "NONE" for txt, _, htype in all_paras)


def test_literal_bullets_preserves_indent_ladder(tmp_path: Path) -> None:
    """Issue #52: nested literal bullets keep their respective indentation levels."""
    import zipfile

    from lxml import etree

    _HC = "{http://www.hancom.co.kr/hwpml/2011/core}"

    md = (
        "- 1단계 하이픈\n"
        "  - 2단계 하이픈\n"
        "□ 1단계 네모\n"
        "  ◦ 2단계 동그라미\n"
    )
    out = tmp_path / "nested.hwpx"
    fill_from_markdown(
        DEFAULT_TPL,
        md,
        output=out,
        literal_bullets=True,
    )

    with zipfile.ZipFile(out) as zf:
        header = etree.fromstring(zf.read("Contents/header.xml"))
        sec = etree.fromstring(zf.read("Contents/section0.xml"))

    def get_left_margin(p_el) -> int:
        pr_id = p_el.get("paraPrIDRef")
        pp = header.find(f".//{_HH}paraPr[@id='{pr_id}']")
        assert pp is not None
        h = pp.find(f"{_HH}heading")
        assert h is None or h.get("type") == "NONE"
        for l_el in pp.findall(f".//{_HC}left"):
            return int(l_el.get("value", 0))
        return 0

    paras = [p for p in sec.findall(f".//{_HP}p") if "".join(p.itertext()).strip()]
    lvl1_hyphen = next(p for p in paras if "1단계 하이픈" in "".join(p.itertext()))
    lvl2_hyphen = next(p for p in paras if "2단계 하이픈" in "".join(p.itertext()))
    lvl1_box = next(p for p in paras if "1단계 네모" in "".join(p.itertext()))
    lvl2_circle = next(p for p in paras if "2단계 동그라미" in "".join(p.itertext()))

    m1_h = get_left_margin(lvl1_hyphen)
    m2_h = get_left_margin(lvl2_hyphen)
    m1_b = get_left_margin(lvl1_box)
    m2_c = get_left_margin(lvl2_circle)

    assert m1_h > 0
    assert m2_h > m1_h
    assert m1_b == m1_h
    assert m2_c == m2_h


def test_literal_options_off_byte_exact_match(tmp_path: Path) -> None:
    """Issue #52: when options are False or omitted, output matches byte-for-byte (regression)."""
    import zipfile

    from lxml import etree

    md = "# 1. 장\n## 1) 동향\n- 항목\n"
    out_default = tmp_path / "out_default.hwpx"
    out_explicit = tmp_path / "out_explicit.hwpx"

    fill_from_markdown(DEFAULT_TPL, md, output=out_default)
    fill_from_markdown(
        DEFAULT_TPL,
        md,
        output=out_explicit,
        literal_numbering=False,
        literal_bullets=False,
    )

    with zipfile.ZipFile(out_default) as z1, zipfile.ZipFile(out_explicit) as z2:
        # header.xml is strictly byte-for-byte identical (no extra/modified paraPr)
        assert z1.read("Contents/header.xml") == z2.read("Contents/header.xml")
        # section structure and content (style, paraPr, text) match exactly
        sec1 = etree.fromstring(z1.read("Contents/section0.xml"))
        sec2 = etree.fromstring(z2.read("Contents/section0.xml"))
        p1 = [
            (p.get("styleIDRef"), p.get("paraPrIDRef"), "".join(p.itertext()).strip())
            for p in sec1.findall(f".//{_HP}p")
            if "".join(p.itertext()).strip()
        ]
        p2 = [
            (p.get("styleIDRef"), p.get("paraPrIDRef"), "".join(p.itertext()).strip())
            for p in sec2.findall(f".//{_HP}p")
            if "".join(p.itertext()).strip()
        ]
        assert p1 == p2


def test_parse_markdown_literal_bullets_flag() -> None:
    """Issue #52: raw_text on bullets is only set when literal_bullets=True."""
    md = "- 첫째\n  - 둘째\n"
    blocks_off = parse_markdown(md, literal_bullets=False)
    assert all(b.raw_text == "" for b in blocks_off if b.kind == "bullet")
    assert [b.text for b in blocks_off if b.kind == "bullet"] == ["첫째", "둘째"]

    blocks_on = parse_markdown(md, literal_bullets=True)
    assert [b.raw_text for b in blocks_on if b.kind == "bullet"] == ["- 첫째", "- 둘째"]
    assert [b.text for b in blocks_on if b.kind == "bullet"] == ["첫째", "둘째"]


def test_cli_literal_flags(tmp_path: Path) -> None:
    """Issue #52: CLI write and build correctly handle literal numbering and bullets flags."""
    import json

    from hwp_agent.cli.main import main

    md_path = tmp_path / "doc.md"
    md_path.write_text("# 1. 제목\n- 불릿\n", encoding="utf-8")
    out_write = tmp_path / "cli_write.hwpx"

    rc = main([
        "write",
        str(md_path),
        "--template",
        str(DEFAULT_TPL),
        "--literal-numbering",
        "--literal-bullets",
        "-o",
        str(out_write),
    ])
    assert rc == 0
    assert out_write.is_file()

    # build with manifest
    manifest_path = tmp_path / "manifest.json"
    manifest_data = {
        "template": str(DEFAULT_TPL),
        "output": str(tmp_path / "cli_build.hwpx"),
        "literal_numbering": True,
        "literal_bullets": True,
        "parts": {"body": str(md_path)},
    }
    manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")
    rc_build = main(["build", str(manifest_path)])
    assert rc_build == 0
    assert (tmp_path / "cli_build.hwpx").is_file()




















# --------------------------------------------------------------------------- #
# #150 — a sentence ending in a full stop above a table is prose, not a caption
# --------------------------------------------------------------------------- #
_T150 = "| 가 | 나 |\n|---|---|\n| 1 | 2 |\n"


def _shape(md: str) -> list[tuple[str, str | None]]:
    return [
        ("table", b.caption) if isinstance(b, TableBlock) else (b.kind, b.text)
        for b in parse_markdown(md)
    ]


@pytest.mark.parametrize(
    "above", ["본문 한 줄.\n\n", "본문 한 줄.\n", "본문 한 줄。\n\n"]
)
def test_sentence_above_table_stays_prose(above: str) -> None:
    """A plain paragraph ending in . / 。 stays a body paragraph and the table goes
    captionless, with or without a blank line between them (#150)."""
    assert _shape("# 시험\n\n" + above + _T150) == [
        ("heading", "시험"),
        ("paragraph", above.strip()),
        ("table", None),
    ]


def test_title_above_table_still_its_caption() -> None:
    """A title line (no full stop) is still the caption; typed <표 …> framing marks
    a caption even when it ends in a period (#150)."""
    assert _shape("사업 일람\n\n" + _T150) == [("table", "사업 일람")]
    assert _shape("<표 1> 사업 일람.\n\n" + _T150)[-1][0] == "table"
    assert len(_shape("<표 1> 사업 일람.\n\n" + _T150)) == 1


def test_sentence_line_before_title_line_kept_apart() -> None:
    """Only the last physical line is the caption candidate: a sentence above a
    title line stays prose, the title line titles the table (#150)."""
    assert _shape("앞 문장이다.\n사업 일람\n" + _T150) == [
        ("paragraph", "앞 문장이다."),
        ("table", "사업 일람"),
    ]


@pytest.mark.parametrize(
    "above",
    [
        "* 수요가 증가함\n\n",
        "* 수요가 증가함\n",
        "* 수요가 증가함\n  * 세부 내용임\n\n",
        "* 수요가 증가함.\n\n",
    ],
)
def test_eumseum_bullet_above_table_never_caption(above: str) -> None:
    """음슴체 report body is `*` bullets without a full stop — a bullet is never a
    caption candidate, so the table stays captionless and the bullet text stays
    (#150; user concern: 음슴체 has no period to tell it apart)."""
    shape = _shape("# 시험\n\n" + above + _T150)
    assert shape[-1] == ("table", None)
    assert all(kind == "bullet" for kind, _ in shape[1:-1]) and len(shape) > 2


@pytest.mark.parametrize("cap", ["사업 일람", "<표 1> 사업 일람."])
def test_blank_separated_caption_is_last_line_of_paragraph(cap: str) -> None:
    """With one blank line before the table the caption candidate is still the
    paragraph's last physical line: a framed caption after a prose line is found,
    and the prose line stays body text (#151 review)."""
    shape = _shape("앞 문장이다.\n" + cap + "\n\n" + _T150)
    assert shape[0] == ("paragraph", "앞 문장이다.")
    assert shape[1][0] == "table" and shape[1][1] is not None
    assert len(shape) == 2
