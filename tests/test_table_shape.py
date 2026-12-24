"""#16 #18 #19 — column widths, row heights, title boxes (made-up text)."""

from __future__ import annotations

import json
import time
import zipfile
from pathlib import Path

import pytest
from lxml import etree

from _pictures import tiny_png
from hwp_agent.ops import build_report, extract_markdown, fill_from_markdown
from hwp_agent.ops.tablewidth import fit_columns, wrapped_lines

ROOT = Path(__file__).resolve().parents[1]
DEFAULT = ROOT / "src" / "hwp_agent" / "assets" / "default-template.hwpx"
BRIEF = ROOT / "examples" / "정책이슈브리프-template.hwpx"
HP = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"
HH = "{http://www.hancom.co.kr/hwpml/2011/head}"
needs_brief = pytest.mark.skipif(not BRIEF.is_file(), reason="brief template absent")


def _xml(path: Path, prefix: str):
    root = etree.Element("doc")
    with zipfile.ZipFile(path) as z:
        for n in sorted(n for n in z.namelist() if n.startswith(prefix)):
            root.append(etree.fromstring(z.read(n)))
    return root


def _text(el) -> str:
    return "".join(t.text or "" for t in el.iter(f"{HP}t"))


def _heights(tbl) -> list[int]:
    return [int(tr.find(f"{HP}tc/{HP}cellSz").get("height")) for tr in tbl.findall(f"{HP}tr")]


def _build(tmp_path: Path, body: str) -> Path:
    (tmp_path / "b.md").write_text(body, encoding="utf-8")
    (tmp_path / "a.png").write_bytes(tiny_png(400, 100))
    out = tmp_path / "o.hwpx"
    (tmp_path / "m.json").write_text(json.dumps(
        {"template": str(BRIEF), "parts": {"body": "b.md"}, "output": str(out)}
    ), encoding="utf-8")
    build_report(tmp_path / "m.json")
    return out


def _boxes(root) -> dict[str, dict[str, int]]:
    """Title boxes by their first line: width, left and right edge."""
    out = {}
    for rect in root.iter(f"{HP}rect"):
        pos, sz = rect.find(f"{HP}pos"), rect.find(f"{HP}sz")
        if pos is None or sz is None:
            continue
        left, width = int(pos.get("horzOffset")), int(sz.get("width"))
        out[_text(rect)] = {"width": width, "left": left, "right": left + width}
    return out


def _box_breaks(path: Path) -> set[str]:
    """breakNonLatinWord of the section boxes' paragraphs."""
    head, root = _xml(path, "Contents/header"), _xml(path, "Contents/section")
    return {
        head.find(f".//{HH}paraPr[@id='{p.get('paraPrIDRef')}']")
        .find(f"{HH}breakSetting").get("breakNonLatinWord")
        for rect in root.iter(f"{HP}rect") if _text(rect).startswith("01")
        for p in rect.iter(f"{HP}p")
    }


# --- measuring --------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("words", "width", "lines"),
    [
        ([], 100, 1), ([40, 40], 100, 1), ([40, 60], 100, 2), ([250], 100, 3),
        ([50, 250, 40], 100, 4),
    ],
)
def test_wrapped_lines_breaks_between_words(words, width: int, lines: int) -> None:
    assert wrapped_lines(words, 10, width) == lines


def test_fit_columns_takes_room_from_short_columns() -> None:
    """A column of numbers gives way so the long labels stay on one line."""
    label, number = [[4000, 4000]], [[1500]]
    widths = fit_columns([[label, number, number]] * 3, 18000, space=500, floor=3000)
    assert sum(widths) == 18000
    assert widths[0] >= 8500 and min(widths[1:]) >= 3000


def test_fit_columns_keeps_the_total_when_words_do_not_fit() -> None:
    widths = fit_columns([[[[9000]], [[9000]]]], 10000, space=500)
    assert sum(widths) == 10000 and min(widths) > 0
    assert fit_columns([], 10000, space=500) == []


def test_fit_columns_stays_quick_with_very_long_cells() -> None:
    long = [[700 + 100 * (i % 7) for i in range(2000)]]
    start = time.perf_counter()
    widths = fit_columns([[[[900]], long, long]] * 2, 42000, space=300)
    assert sum(widths) == 42000
    assert time.perf_counter() - start < 5  # was cubic in the words of a cell


# --- tables ------------------------------------------------------------------ #
def test_rows_of_equal_line_count_are_equally_tall(tmp_path: Path) -> None:
    long = "가상 설명 문장임 " * 12
    md = (
        "| 구분 | 값 | 설명 |\n|---|---|---|\n| 가상 항목 | 1 | 짧음 |\n"
        f"| 나 | 2 | {long} |\n| 다 | 3 | 짧음 |\n| 라 | 4 | {long} |\n"
        "| 마 | 5 | 한 줄<br>두 줄 |\n"
    )
    out = tmp_path / "o.hwpx"
    fill_from_markdown(DEFAULT, md, output=out)
    root = _xml(out, "Contents/section")
    tbl = next(t for t in root.iter(f"{HP}tbl") if "가상 항목" in _text(t))
    _, one, many, one2, many2, two = _heights(tbl)[:6]
    assert one == one2 < two < many == many2
    assert (many - one) % (two - one) == 0


def test_cells_break_between_words(tmp_path: Path) -> None:
    out = tmp_path / "o.hwpx"
    fill_from_markdown(DEFAULT, "| 구분 | 값 |\n|---|---|\n| 가상 항목 | 1 |\n", output=out)
    head = _xml(out, "Contents/header")
    root = _xml(out, "Contents/section")
    tbl = next(t for t in root.iter(f"{HP}tbl") if "가상 항목" in _text(t))
    for tr in tbl.findall(f"{HP}tr")[:2]:
        for p in tr.iter(f"{HP}p"):
            pp = head.find(f".//{HH}paraPr[@id='{p.get('paraPrIDRef')}']")
            # Hangul's BREAK_WORD = between words (어절), KEEP_WORD = between letters
            assert pp.find(f"{HH}breakSetting").get("breakNonLatinWord") == "BREAK_WORD"


# --- title boxes ------------------------------------------------------------- #
@needs_brief
def test_section_boxes_widen_to_the_longest_word_together(tmp_path: Path) -> None:
    body = "# Ⅰ. 하나\n\n## 짧은 제목\n\n- 가\n"
    plain = _boxes(_xml(_build(tmp_path, body), "Contents/section"))
    body = "# Ⅰ. 하나\n\n## 짧은 제목\n\n- 가\n\n# Ⅱ. 둘\n\n## 가상생산효과 분석\n\n- 나\n"
    wide = _boxes(_xml(_build(tmp_path, body), "Contents/section"))
    before = plain["01짧은 제목"]
    assert "KEEP_WORD" not in _box_breaks(tmp_path / "o.hwpx")
    short, long = wide["01짧은 제목"], wide["01가상생산효과 분석"]
    assert short == long  # one width across the document's parts
    assert long["width"] > before["width"] and long["width"] >= 6 * 1800
    assert long["right"] == before["right"] and long["left"] >= 2835


@needs_brief
def test_figures_share_the_tables_numbering_and_title_box(tmp_path: Path) -> None:
    fig = "![{} 그림](a.png){{#fig_{}}}\n주: 가상 주석\n\n"
    body = (
        "# Ⅰ. 하나\n\n" + fig.format("첫", "a")
        + "# Ⅱ. 둘\n\n- {ref:fig_b} 참고\n\n" + fig.format("둘째", "b")
        + "# Ⅲ. 셋\n\n" + fig.format("셋째", "c") + "# Ⅳ. 넷\n\n" + fig.format("넷째", "d")
    )
    out = _build(tmp_path, body)
    root = _xml(out, "Contents/section")
    titles = [t for t in _boxes(root) if t.startswith("[그림")]
    assert titles == [
        "[그림 1]첫 그림", "[그림 2]둘째 그림", "[그림 3]셋째 그림", "[그림 4]넷째 그림",
    ]
    for tbl in root.iter(f"{HP}tbl"):
        if tbl.get("numberingType") == "PICTURE":
            assert tbl.find(f"{HP}caption") is None
    assert "그림 2 참고" in _text(root)
    assert "![둘째 그림](a.png){#fig_b}\n주: 가상 주석" in extract_markdown(out)


@needs_brief
def test_figure_without_its_image_keeps_its_title_on_extract(tmp_path: Path) -> None:
    md = extract_markdown(_build(tmp_path, "# Ⅰ. 하나\n\n![없는 그림](none.png)\n\n- 가\n"))
    assert "[그림 1] 없는 그림" in md
