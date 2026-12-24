"""#9 #10 #21 — a section and wing per chapter, the Contents rows, page numbers
(made-up text)."""

from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from lxml import etree

from hwp_agent.ops import build_report, fill_toc_pages
from hwp_agent.ops.brief import TOC_PAGE_MARK, _toc_rows

ROOT = Path(__file__).resolve().parents[1]
BRIEF = ROOT / "examples" / "정책이슈브리프-template.hwpx"
HP = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"
pytestmark = pytest.mark.skipif(not BRIEF.is_file(), reason="brief template absent")

TITLES = ["Ⅰ. 하나", "Ⅱ. 둘", "Ⅲ. 셋", "Ⅳ. 넷", "Ⅴ. 다섯", "부록. 가상 조사표"]


def _build(tmp_path: Path, titles: list[str], refs: str | None = "가상 기관, 가상 보고서.\n"):
    body = "".join(f"# {t}\n\n- 본문 {i}\n\n" for i, t in enumerate(titles, 1))
    (tmp_path / "b.md").write_text(body, encoding="utf-8")
    parts = {"body": "b.md"}
    if refs is not None:
        (tmp_path / "r.md").write_text(refs, encoding="utf-8")
        parts["references"] = "r.md"
    out = tmp_path / "o.hwpx"
    (tmp_path / "m.json").write_text(json.dumps(
        {"template": str(BRIEF), "parts": parts, "output": str(out)}
    ), encoding="utf-8")
    return out, build_report(tmp_path / "m.json")


def _root(z: zipfile.ZipFile, name: str):
    return etree.fromstring(z.read(name))


def _text(el) -> str:
    return "".join(t.text or "" for t in el.iter(f"{HP}t"))


def test_every_chapter_has_its_own_section_and_wing(tmp_path: Path) -> None:
    before = BRIEF.read_bytes()
    out, _ = _build(tmp_path, TITLES)
    assert BRIEF.read_bytes() == before
    with zipfile.ZipFile(out) as z:
        names = z.namelist()
        hpf = z.read("Contents/content.hpf").decode()
        rdf = z.read("META-INF/container.rdf").decode()
        spine = re.findall(r'<opf:itemref idref="(section\d+)"', hpf)
        assert spine == [f"section{i}" for i in range(8)]  # 6 chapters, 참고문헌, back cover
        assert 'secCnt="8"' in z.read("Contents/header.xml").decode()
        for i in range(8):
            assert rdf.count(f'hasPart xmlns:ns0="http://www.hancom.co.kr/hwpml/2016/meta/pkg#" '
                             f'rdf:resource="Contents/section{i}.xml"') == 1
        for href in re.findall(r'href="([^"]+)"', hpf):
            assert href in names, href
        assert len(set(re.findall(r'<opf:item id="([^"]+)"', hpf))) == hpf.count("<opf:item ")
        for i, title in enumerate([*TITLES, "참고문헌"]):
            root = _root(z, f"Contents/section{i}.xml")
            wing = root.findall(f".//{HP}masterPage")[-1].get("idRef")
            page = _root(z, f"Contents/{wing}.xml")
            assert page.get("id") == wing and _text(page).strip() == title


def test_contents_lists_every_chapter_and_the_references(tmp_path: Path) -> None:
    out, _ = _build(tmp_path, TITLES)
    with zipfile.ZipFile(out) as z:
        root = _root(z, "Contents/section0.xml")
    rows = _toc_rows(root)
    assert [t for t, _ in rows] == [
        "하나", "둘", "셋", "넷", "다섯", "부록. 가상 조사표", "참고문헌",
    ]
    tops = [int(box.find(f"{HP}pos").get("vertOffset")) for _, box in rows]
    gaps = {b - a for a, b in zip(tops, tops[1:], strict=False)}
    assert len(gaps) == 1 and tops[-1] < 75000  # evenly spaced, still on the page
    labels = [_text(r).strip() for r in root.iter(f"{HP}rect")]
    assert [x for x in labels if re.fullmatch(r"[Ⅰ-Ⅻ]\.", x)] == ["Ⅰ.", "Ⅱ.", "Ⅲ.", "Ⅳ.", "Ⅴ."]
    ids = [e.get("id") for e in root.iter() if e.get("zOrder") is not None]
    assert len(ids) == len(set(ids))


def test_short_brief_has_no_dangling_contents_rows(tmp_path: Path) -> None:
    out, _ = _build(tmp_path, TITLES[:3], refs=None)
    with zipfile.ZipFile(out) as z:
        root = _root(z, "Contents/section0.xml")
        assert len([n for n in z.namelist() if re.search(r"/section\d+\.xml$", n)]) == 5
    assert [t for t, _ in _toc_rows(root)] == ["하나", "둘", "셋"]
    assert "Ⅳ." not in _text(root)


def test_cover_and_contents_pages_hide_the_wing(tmp_path: Path) -> None:
    out, _ = _build(tmp_path, TITLES)
    with zipfile.ZipFile(out) as z:
        paras = _root(z, "Contents/section0.xml").findall(f"{HP}p")
    contents = next(p for p in paras if TOC_PAGE_MARK in "".join(p.itertext()))
    for p in (paras[0], contents):
        hide = p.find(f"{HP}run/{HP}ctrl/{HP}pageHiding")
        assert hide.get("hideMasterPage") == "1" and hide.get("hideFill") == "0"
    first = next(p for p in paras if _text(p) == "Ⅰ. 하나")
    assert first.find(f".//{HP}pageHiding") is None


def _fake_render(pages: list[list[tuple[str, float]]]):
    """A renderer writing a PDF whose pages carry the given (text, size) lines."""
    pymupdf = pytest.importorskip("pymupdf")

    def render(_src, out, **_kw):
        with pymupdf.open() as doc:
            for lines in pages:
                page = doc.new_page()
                for i, (text, size) in enumerate(lines):
                    page.insert_text((50, 80 + 40 * i), text, fontsize=size, fontname="korea")
            doc.save(str(out))
        return SimpleNamespace(ok=True, backend="hwp2pdf", stderr="")

    return render


def _numbers(out: Path) -> list[str]:
    with zipfile.ZipFile(out) as z:
        return [_text(box) for _, box in _toc_rows(_root(z, "Contents/section0.xml"))]


def test_page_numbers_come_from_the_headings_in_the_render(tmp_path: Path) -> None:
    out, _ = _build(tmp_path, ["1. 하나", "2. 둘", "3. 셋"])
    assert _numbers(out) == ["", "", "", ""]
    render = _fake_render([
        [("하나", 11), ("둘", 11), ("셋", 11), ("참고문헌", 11)],  # the Contents page
        [("1. 하나", 20), ("참고문헌", 10)],
        [("본문", 10)],
        [("2. 둘", 20)],
        [("참고문헌", 20)],  # chapter 3's heading is missing
    ])
    res = fill_toc_pages(out, render=render)
    assert _numbers(out) == ["2", "4", "", "5"]
    assert [w for w in res.warnings if "셋" in w] and len(res.warnings) == 1
    fill_toc_pages(out, render=_fake_render([[], [("1. 하나", 20)]]))  # run again
    assert _numbers(out)[0] == "2"


def test_page_numbers_skip_a_cover_that_names_a_chapter(tmp_path: Path) -> None:
    out, _ = _build(tmp_path, ["1. 하나", "2. 둘", "3. 셋"], refs=None)
    fill_toc_pages(out, render=_fake_render([
        [("1. 하나 둘 분석", 27)],  # the cover
        [("하나", 11), ("둘", 11), ("셋", 11)],
        [("1. 하나", 22)],
        [("둘 가운데 하나", 22), ("2. 둘", 22)],
        [("3. 셋", 22)],
    ]))
    assert _numbers(out) == ["3", "4", "5"]


def test_failed_render_leaves_the_file_alone(tmp_path: Path) -> None:
    pytest.importorskip("pymupdf")
    out, _ = _build(tmp_path, TITLES[:3])
    before = out.read_bytes()
    res = fill_toc_pages(
        out, render=lambda *a, **k: SimpleNamespace(ok=False, backend="", stderr="한글 없음")
    )
    assert not res.pages and "한글 없음" in res.warnings[0] and out.read_bytes() == before


def test_summary_box_is_set_in_the_table_letters(tmp_path: Path) -> None:
    """#17: not in the template's untouched 바탕글 (함초롬바탕)."""
    (tmp_path / "b.md").write_text(
        "# Ⅰ. 하나\n\n| 가상 요약 문장임<br>둘째 문단임 |\n|---|\n\n- 본문\n", encoding="utf-8"
    )
    out = tmp_path / "o.hwpx"
    (tmp_path / "m.json").write_text(json.dumps(
        {"template": str(BRIEF), "parts": {"body": "b.md"}, "output": str(out)}
    ), encoding="utf-8")
    build_report(tmp_path / "m.json")
    hh = "{http://www.hancom.co.kr/hwpml/2011/head}"
    with zipfile.ZipFile(out) as z:
        header = _root(z, "Contents/header.xml")
        box = next(_root(z, "Contents/section0.xml").iter(f"{HP}tbl"))
    fonts = {
        f.get("id"): f.get("face")
        for face in header.iter(f"{hh}fontface") if face.get("lang") == "HANGUL" for f in face
    }
    paras = [p for p in box.iter(f"{HP}p") if _text(p).strip()]
    assert len(paras) == 2
    for p in paras:
        char = header.find(f".//{hh}charPr[@id='{p.find(f'{HP}run').get('charPrIDRef')}']")
        para = header.find(f".//{hh}paraPr[@id='{p.get('paraPrIDRef')}']")
        assert fonts[char.find(f"{hh}fontRef").get("hangul")].startswith("Noto Sans KR")
        assert char.get("height") == "900"
        assert para.find(f"{hh}align").get("horizontal") == "JUSTIFY"


def test_tables_beside_a_title_box_leave_room_on_the_line(tmp_path: Path) -> None:
    """#15: Hangul fits the box's anchor and the table on one line only when the table is
    a little narrower than the column; else the table alone moves to the next page."""
    (tmp_path / "b.md").write_text(
        "# Ⅰ. 하나\n\n가상 표\n\n| 가 | 나 |\n|---|---|\n| 1 | 2 |\n\n주: 가상\n\n"
        "![가상 그림](none.png)\n\n- 본문\n", encoding="utf-8",
    )
    out = tmp_path / "o.hwpx"
    for equal in (False, True):
        (tmp_path / "m.json").write_text(json.dumps({
            "template": str(BRIEF), "parts": {"body": "b.md"}, "output": str(out),
            "equal_columns": equal,
        }), encoding="utf-8")
        build_report(tmp_path / "m.json")
        with zipfile.ZipFile(out) as z:
            root = _root(z, "Contents/section0.xml")
        page = root.find(f".//{HP}pagePr")
        margin = page.find(f"{HP}margin")
        column = int(page.get("width")) - int(margin.get("left")) - int(margin.get("right"))
        boxed = [
            t for t in root.iter(f"{HP}tbl")
            if (b := t.getprevious()) is not None and b.tag == f"{HP}rect"
        ]
        assert len(boxed) == 2  # the table and the figure
        for t in boxed:
            width = int(t.find(f"{HP}sz").get("width"))
            assert column - 40 <= width <= column - 4
            for tr in t.findall(f"{HP}tr"):
                cells = [int(c.get("width")) for c in tr.iterfind(f"{HP}tc/{HP}cellSz")]
                assert sum(cells) == width
