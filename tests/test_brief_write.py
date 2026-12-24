"""#11 #12 #13 #14 — write fixes found on a real issue brief (made-up text here)."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from lxml import etree

from _pictures import tiny_png
from hwp_agent.ops import build_report, extract_markdown, fill_from_markdown
from hwp_agent.ops.author import Block, TableBlock, parse_markdown
from hwp_agent.ops.figures import FigureBlock

ROOT = Path(__file__).resolve().parents[1]
DEFAULT = ROOT / "src" / "hwp_agent" / "assets" / "default-template.hwpx"
BRIEF = ROOT / "examples" / "정책이슈브리프-template.hwpx"
NO_NOTE_ROW = ROOT / "examples" / "정책과제-template.hwpx"
HP = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"
HH = "{http://www.hancom.co.kr/hwpml/2011/head}"

GRID = "| 구분 | 값 |\n|---|---|\n| 가상 항목 | 1 |\n"


def _write(tmp_path: Path, md: str, template: Path = DEFAULT):
    out = tmp_path / "o.hwpx"
    return fill_from_markdown(template, md, output=out, base_dir=tmp_path), out


def _root(path: Path):
    """All sections under one element."""
    root = etree.Element("doc")
    with zipfile.ZipFile(path) as z:
        for n in sorted(z.namelist()):
            if n.startswith("Contents/section"):
                root.append(etree.fromstring(z.read(n)))
    return root


def _text(el) -> str:
    return "".join(t.text or "" for t in el.iter(f"{HP}t"))


def _own_text(p) -> str:
    return "".join(t.text or "" for r in p.findall(f"{HP}run") for t in r.findall(f"{HP}t"))


def _para(root, text: str):
    return next(p for p in root.iter(f"{HP}p") if _own_text(p) == text)


def _shape(path: Path, p) -> tuple[str, int]:
    """(alignment, letter height) of a paragraph."""
    with zipfile.ZipFile(path) as z:
        h = etree.fromstring(z.read("Contents/header.xml"))
    pp = h.find(f".//{HH}paraPr[@id='{p.get('paraPrIDRef')}']")
    ch = h.find(f".//{HH}charPr[@id='{p.find(f'{HP}run').get('charPrIDRef')}']")
    return pp.find(f"{HH}align").get("horizontal"), int(ch.get("height"))


def _table(root, text: str):
    return next(t for t in root.iter(f"{HP}tbl") if text in _text(t))


# --- #11 -------------------------------------------------------------------- #
def test_repeated_footnote_is_warned_about(tmp_path: Path) -> None:
    md = "본문[^a] 다시[^a] 다른[^b]\n\n[^a]: 가상 각주\n[^b]: 한 번만\n"
    res, _ = _write(tmp_path, md)
    hits = [w for w in res.warnings if "more than once" in w]
    assert len(hits) == 1 and "[^a] ×2" in hits[0] and "[^b]" not in hits[0]


@pytest.mark.skipif(not BRIEF.is_file(), reason="brief template absent")
def test_repeated_footnote_across_brief_chapters_is_warned_once(tmp_path: Path) -> None:
    import json

    (tmp_path / "b.md").write_text(
        "# Ⅰ. 하나\n\n- 가[^a]\n\n# Ⅱ. 둘\n\n- 나[^a]\n\n[^a]: 가상 각주\n", encoding="utf-8"
    )
    man = tmp_path / "m.json"
    man.write_text(json.dumps({
        "template": str(BRIEF), "parts": {"body": "b.md"},
        "output": str(tmp_path / "o.hwpx"),
    }), encoding="utf-8")
    res = build_report(man)
    assert [w for w in res.warnings if "more than once" in w and "[^a] ×2" in w]
    assert sum("more than once" in w for w in res.warnings) == 1


# --- #12 -------------------------------------------------------------------- #
def test_br_in_a_cell_starts_a_paragraph(tmp_path: Path) -> None:
    md = (
        "제목\n\n| 구분 | 내용 |\n|---|---|\n"
        "| 가상 | **첫 줄<br>둘째 줄**<BR/>셋째[^n] |\n| 짧음 | \\<br> |\n\n[^n]: 각주\n"
    )
    _, out = _write(tmp_path, md)
    tbl = _table(_root(out), "첫 줄")
    rows = tbl.findall(f"{HP}tr")
    paras = rows[1].findall(f"{HP}tc")[1].findall(f"{HP}subList/{HP}p")
    assert [_own_text(p) for p in paras] == ["첫 줄", "둘째 줄", "셋째"]
    assert len({(p.get("styleIDRef"), p.get("paraPrIDRef")) for p in paras}) == 1
    assert paras[2].find(f".//{HP}footNote") is not None
    assert "<br>" in _text(rows[2])  # escaped: literal
    heights = [int(r.find(f"{HP}tc/{HP}cellSz").get("height")) for r in rows]
    assert heights[1] == heights[2] + 2 * (900 * 130 // 100)  # 9pt lines at 130%
    assert "첫 줄<br>둘째 줄<br>셋째" in extract_markdown(out)


@pytest.mark.parametrize(
    ("cell", "lines"),
    [
        ("*첫 줄<br>둘째 줄*", ["첫 줄", "둘째 줄"]),
        ("**굵게<br>계속** 뒤<br>*기울임*", ["굵게", "계속 뒤", "기울임"]),
        ("* 항목 하나<br>* 항목 둘", ["* 항목 하나", "* 항목 둘"]),
    ],
)
def test_emphasis_across_a_br_leaves_no_asterisks(
    tmp_path: Path, cell: str, lines: list[str]
) -> None:
    _, out = _write(tmp_path, f"| 구분 | 내용 |\n|---|---|\n| 가상 | {cell} |\n")
    tc = _table(_root(out), "가상").findall(f"{HP}tr")[1].findall(f"{HP}tc")[1]
    assert [_own_text(p) for p in tc.iter(f"{HP}p")] == lines


def test_br_between_formulas_keeps_their_asterisks() -> None:
    (table,) = parse_markdown("| 식 |\n|---|\n| $a*b$<br>$c*d$ |\n")
    assert table.rows[1] == ["$a*b$\n$c*d$"]


def test_br_in_the_summary_box(tmp_path: Path) -> None:
    _, out = _write(tmp_path, "| 가상 요약<br>둘째 줄 |\n|---|\n")
    tc = _table(_root(out), "가상 요약").find(f".//{HP}tc")
    assert [_own_text(p) for p in tc.iter(f"{HP}p")] == ["가상 요약", "둘째 줄"]


# --- #13 -------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("alt", "caption", "width"),
    [
        ("가상 그림|50%", "가상 그림", 20000), ("가상 그림 | 100px", "가상 그림", 7500),
        ("가상 그림|400%", "가상 그림", 40000), ("가상 그림|9999px", "가상 그림", 40000),
        ("가상 그림|0%", "가상 그림", 40000), ("가|나", "가|나", 40000),
        ("비율 88%", "비율 88%", 40000),
    ],
)
def test_figure_size_in_alt(alt: str, caption: str, width: int) -> None:
    (fig,) = parse_markdown(f"![{alt}](a.png)\n")
    assert isinstance(fig, FigureBlock)
    assert (fig.alt, fig.fit_width(40000)) == (caption, width)


def test_figure_sizes_add_up_only_when_every_image_has_one() -> None:
    (fig,) = parse_markdown("![좌|30%](a.png) ![우|40%](b.png)\n")
    assert (fig.alt, fig.fit_width(10000)) == ("좌", 7000)
    (fig,) = parse_markdown("![좌|30%](a.png)\n![우](b.png)\n")
    assert fig.fit_width(10000) == 10000


def test_figure_is_drawn_at_the_size_asked_for(tmp_path: Path) -> None:
    (tmp_path / "a.png").write_bytes(tiny_png(400, 100))
    widths = []
    for alt in ("가상 그림", "가상 그림|50%"):
        _, out = _write(tmp_path, f"![{alt}](a.png)\n")
        root = _root(out)
        tbl = next(t for t in root.iter(f"{HP}tbl") if t.find(f".//{HP}pic") is not None)
        assert _text(tbl.find(f"{HP}caption")).endswith("가상 그림")
        widths.append(int(tbl.find(f".//{HP}pic/{HP}sz").get("width")))
    assert widths[1] == pytest.approx(widths[0] / 2, rel=0.01)


# --- #14 -------------------------------------------------------------------- #
@pytest.mark.parametrize("gap", ["", "\n"])
def test_note_lines_after_a_blank_line_stay_with_the_table(gap: str) -> None:
    notes = f"{gap}주: 가상 주석\n{gap}자료: 가상 기관\n"
    table, after = parse_markdown(f"제목\n\n{GRID}{notes}\n이어지는 본문\n")
    assert isinstance(table, TableBlock)
    assert table.note == "주: 가상 주석\n자료: 가상 기관"
    assert isinstance(after, Block) and after.text == "이어지는 본문"
    fig, _ = parse_markdown(f"![그림](a.png)\n{notes}\n본문\n")
    assert fig.note == "주: 가상 주석\n자료: 가상 기관"


def test_two_blank_lines_end_the_notes() -> None:
    table, para = parse_markdown(f"{GRID}\n\n자료: 본문 문단\n")
    assert table.note is None and para.text == "자료: 본문 문단"


@pytest.mark.parametrize(
    "head",
    [
        "(단위: 명)\n\n가상 제목\n\n", "가상 제목\n\n(단위: 명)\n\n",
        "가상 제목\n(단위: 명)\n", "(단위: 명)\n가상 제목\n",
    ],
)
def test_unit_line_is_not_the_caption(head: str) -> None:
    lead, table = parse_markdown(f"앞 문단임.\n\n{head}{GRID}")
    assert (table.caption, table.unit) == ("가상 제목", "(단위: 명)")
    assert lead.text == "앞 문단임."


def test_unit_line_without_a_table_stays_a_paragraph() -> None:
    assert [b.text for b in parse_markdown("(단위: 명)\n\n- 항목\n")] == ["(단위: 명)", "항목"]


@pytest.mark.skipif(not BRIEF.is_file(), reason="brief template absent")
def test_brief_unit_notes_and_second_level_bullet(tmp_path: Path) -> None:
    md = (
        "- 첫 단계\n  - 둘째 단계\n\n(단위: 명)\n\n가상 제목\n\n"
        f"{GRID}\n주: 가상 주석\n자료: 가상 기관\n"
    )
    out = tmp_path / "o.hwpx"
    fill_from_markdown(BRIEF, md, output=out, marker_token="{{ch1}}")
    root = _root(out)
    assert _shape(out, _para(root, "(단위: 명)")) == ("RIGHT", 900)
    note_row = _table(root, "가상 항목").findall(f"{HP}tr")[-1]
    tc = note_row.find(f"{HP}tc")  # clear of the table's bottom rule
    assert tc.get("hasMargin") == "1" and int(tc.find(f"{HP}cellMargin").get("top")) > 0
    paras = list(note_row.iter(f"{HP}p"))
    assert [_own_text(p) for p in paras] == ["주: 가상 주석", "자료: 가상 기관"]
    assert [_shape(out, p) for p in paras] == [("LEFT", 800)] * 2
    # one 8pt line more than the template's one-line note row (1300), plus the gap
    assert 1300 + 1120 <= int(tc.find(f"{HP}cellSz").get("height")) <= 1300 + 1120 + 500
    assert _para(root, "- 둘째 단계") is not None and _para(root, "첫 단계") is not None


@pytest.mark.skipif(not NO_NOTE_ROW.is_file(), reason="template absent")
def test_notes_survive_a_template_without_a_note_row(tmp_path: Path) -> None:
    md = f"가상 제목\n\n{GRID}주: 가상 주석\n자료: 가상 기관\n"
    _, out = _write(tmp_path, md, NO_NOTE_ROW)
    root = _root(out)
    for line in ("주: 가상 주석", "자료: 가상 기관"):
        assert _shape(out, _para(root, line)) == ("LEFT", 900)
