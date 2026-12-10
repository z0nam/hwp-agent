"""#91 2단계 — 발간본 구조의 정책이슈브리프 템플릿과 장별 채우기 (가상 원고)."""

from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path

import pytest

from hwp_agent.ops import build_report
from hwp_agent.ops.brief import brief_parts, is_brief_template, split_chapters

ROOT = Path(__file__).resolve().parents[1]
TPL = ROOT / "examples" / "정책이슈브리프-template.hwpx"
OLD = ROOT / "examples" / "house-forms" / "정책이슈브리프.normalized.hwpx"

pytestmark = pytest.mark.skipif(not TPL.is_file(), reason="brief template absent")

#: institute boilerplate the template legitimately carries (not manuscript text)
BOILERPLATE = {
    "VOL.", "Ⅰ. ", "Ⅱ. ", "Ⅲ. ", "Ⅳ. ", "참고문헌", "발행처:", " 제주연구원",
    "발행인:", "제주연구원 정책이슈브리프   vol.{{volume}}",
    "제주연구원은 지역사회가 안고 있는 ", "현안 문제에 대해 해결 방안을 모색하고자 ",
    "다양한 정책 방안을 제시하고 있습니다. ", "본 연구를 토대로 보다 합리적이고 ",
    "발전적 대안들이 도출되어 ", "도민의 삶의 질적 향상과 제주발전에 ",
    "디딤돌이 되기를 바랍니다.",
}

FRONT = """---
제목: 가상 정책 이슈 제목입니다 // 두 번째 줄 부제
호수: "123"
저자: 홍길동 제주연구원 연구위원 ; 김철수 제주연구원 부연구위원
머리제목: 가상 머리 제목
요지: 가상 요지 문장
발행인: 가 상 인
---
"""
BODY = (
    FRONT
    + "# Ⅰ. 들어가며\n\n| 가상 요약 문장입니다 |\n|---|\n\n- 첫째 장 불릿\n\n"
    + "# Ⅱ. 가상 현황\n\n- 둘째 장 불릿\n\n"
    + "# Ⅲ. 가상 분석\n\n- 셋째 장 불릿\n\n"
    + "# Ⅳ. 가상 시사점\n\n- 넷째 장 불릿\n\n"
    + "# 부록. 가상 부록\n\n- 부록 불릿\n"
)
REFS = "**보고서**\n\n가상 기관, 가상 보고서.\n"


def _texts(z: zipfile.ZipFile, name: str) -> str:
    return re.sub(r"<[^>]+>", "|", z.read(name).decode())


def test_new_template_is_a_brief_template_and_the_old_one_is_not() -> None:
    assert is_brief_template(TPL)
    if OLD.is_file():
        assert not is_brief_template(OLD)


def test_split_chapters_and_slots() -> None:
    chapters = split_chapters("앞말\n# Ⅰ. 하나\n가\n# Ⅱ. 둘\n나\n")
    assert [c.title for c in chapters] == ["Ⅰ. 하나", "Ⅱ. 둘"]
    assert "앞말" in chapters[0].body and chapters[1].body.strip() == "나"

    bp = brief_parts(BODY.split("---\n", 2)[2])
    assert bp.slots["ch1_title"] == "Ⅰ. 들어가며" and bp.slots["ch2_title"] == "Ⅱ. 가상 현황"
    assert bp.slots["ch3_title"] == "Ⅲ. 가상 분석"
    # chapters 3… share the last section; its wing lists them all, appendix left out
    assert bp.slots["wing_3"] == "Ⅲ. 가상 분석 · Ⅳ. 가상 시사점"
    assert "# Ⅳ. 가상 시사점" in bp.parts["ch3"] and "# 부록. 가상 부록" in bp.parts["ch3"]
    assert "# Ⅲ" not in bp.parts["ch3"]  # the section's first title is the slot, not repeated
    assert [bp.slots[f"toc_{k}"] for k in (1, 2, 3, 4)] == ["들어가며", "가상 현황", "가상 분석", "가상 시사점"]


def test_fewer_chapters_warn_and_blank_the_unused_sections() -> None:
    bp = brief_parts("# Ⅰ. 하나\n\n- 가\n")
    assert bp.slots["ch2_title"] == "" and bp.slots["wing_3"] == ""
    assert any("비워 둠" in w for w in bp.warnings)


def test_template_carries_no_manuscript_traces() -> None:
    with zipfile.ZipFile(TPL) as z:
        bindata = {n: z.getinfo(n).file_size for n in z.namelist() if n.startswith("BinData/")}
        assert set(Path(n).stem for n in bindata) == {"image1", "image2", "image3", "image12", "image13"}
        # the chapter ornament is cropped to its own few pixels (not a page screenshot)
        assert bindata["BinData/image3.png"] < 20_000 and bindata["BinData/image12.png"] < 20_000
        for n in z.namelist():
            if re.search(r"(section|masterpage)\d+\.xml$", n):
                xml = z.read(n).decode()
                for t in re.findall(r"<hp:t>([^<]*)</hp:t>", xml):
                    assert not t.strip() or "{{" in t or t in BOILERPLATE, (n, t)
                for c in re.findall(r"<hp:shapeComment>(.*?)</hp:shapeComment>", xml, re.S):
                    assert not re.search(r"스크린샷|\d{6}|\.hwp", c), c  # no original file names
                if "section" in n:  # no example footnotes or tables; masterpage wings hold their own tbl
                    # (the one sample table is blanked: its only text is the caption slots)
                    assert not re.search(r"<hp:footNote[ >]", xml), n
                    assert xml.count("<hp:tbl") == (1 if n.endswith("section1.xml") else 0), n
        hpf = z.read("Contents/content.hpf").decode()
        assert "Fasoo" not in hpf and "코로나" not in hpf
        for name in ("creator", "subject", "description", "lastsaveby", "keyword"):
            assert re.search(rf'<opf:meta name="{name}" content="text"/>', hpf), name
        assert z.read("Preview/PrvText.txt").decode().strip() == "정책이슈브리프 서식"
        assert len(z.read("Preview/PrvImage.png")) < 1000


def test_build_fills_chapters_wings_cover_and_references(tmp_path: Path) -> None:
    (tmp_path / "b.md").write_text(BODY, encoding="utf-8")
    (tmp_path / "r.md").write_text(REFS, encoding="utf-8")
    manifest = tmp_path / "m.json"
    manifest.write_text(
        json.dumps({
            "template": str(TPL), "output": "out.hwpx",
            "parts": {"body": "b.md", "references": "r.md"},
        }),
        encoding="utf-8",
    )
    result = build_report(manifest)
    assert not [w for w in result.warnings if "marker" in w or "비워" in w], result.warnings
    with zipfile.ZipFile(tmp_path / "out.hwpx") as z:
        s = {i: _texts(z, f"Contents/section{i}.xml") for i in range(5)}
        mp = {i: _texts(z, f"Contents/masterpage{i}.xml") for i in range(5)}
        everything = "".join(s.values()) + "".join(mp.values())
    # 표지·차례
    assert "123" in s[0] and "가상 정책 이슈 제목입니다" in s[0] and "두 번째 줄 부제" in s[0]
    # name and 소속·직위 land in separate runs (#117)
    assert re.search(r"홍길동\s*\|+제주연구원 연구위원", s[0]), s[0]
    assert re.search(r"김철수\s*\|+제주연구원 부연구위원", s[0])
    assert "가상 요지 문장" in s[0] and "가상 시사점" in s[0]  # headline + Contents entries
    # 장 구역: chapter 1 → s0, chapter 2 → s1, chapters 3… → s2
    assert "첫째 장 불릿" in s[0] and "둘째 장 불릿" not in s[0]
    assert "Ⅱ. 가상 현황" in s[1] and "둘째 장 불릿" in s[1]
    assert "Ⅲ. 가상 분석" in s[2] and "셋째 장 불릿" in s[2]
    assert "Ⅳ. 가상 시사점" in s[2] and "넷째 장 불릿" in s[2] and "부록 불릿" in s[2]
    assert "가상 기관, 가상 보고서." in s[3] and "참고문헌" in s[3]
    assert "vol." in s[4] and "123" in s[4] and "가 상 인" in s[4]
    # 장 날개 / 머리제목
    assert "가상 머리 제목" in mp[0]
    assert "Ⅰ. 들어가며" in mp[1] and "Ⅱ. 가상 현황" in mp[2]
    assert "Ⅲ. 가상 분석 · Ⅳ. 가상 시사점" in mp[3]
    assert "참고문헌" in mp[4]
    assert "{{" not in everything  # every slot and marker consumed


def test_template_decoration_is_not_numbered() -> None:
    """#101: uncaptioned decoration must stay out of 그림·표 차례."""
    from tests.test_numbering import _uncaptioned_numbered

    assert _uncaptioned_numbered(TPL) == 0


def test_footnote_definitions_follow_their_references_across_the_split(tmp_path: Path) -> None:
    """Review on #112: definitions at the end of the file must reach every chapter part."""
    body = (
        FRONT
        + "# Ⅰ. 하나\n\n- 첫째 장 본문[^a]\n\n# Ⅱ. 둘\n\n- 둘째 장 본문[^b]\n\n"
        + "# Ⅲ. 셋\n\n- 셋째 장 본문\n\n[^a]: 첫째 각주 설명입니다\n[^b]: 둘째 각주 설명입니다\n"
    )
    (tmp_path / "b.md").write_text(body, encoding="utf-8")
    manifest = tmp_path / "m.json"
    manifest.write_text(
        json.dumps({"template": str(TPL), "output": "out.hwpx", "parts": {"body": "b.md"}}),
        encoding="utf-8",
    )
    result = build_report(manifest)
    assert not [w for w in result.warnings if "footnote" in w], result.warnings
    with zipfile.ZipFile(tmp_path / "out.hwpx") as z:
        s0, s1 = _texts(z, "Contents/section0.xml"), _texts(z, "Contents/section1.xml")
    assert "첫째 각주 설명입니다" in s0 and "[^a]" not in s0
    assert "둘째 각주 설명입니다" in s1 and "[^b]" not in s1


def test_body_without_chapter_headings_is_rejected_clearly(tmp_path: Path) -> None:
    """Review on #112: do not silently drop the manuscript."""
    (tmp_path / "b.md").write_text(FRONT + "장 제목 없는 본문입니다\n", encoding="utf-8")
    manifest = tmp_path / "m.json"
    manifest.write_text(
        json.dumps({"template": str(TPL), "output": "out.hwpx", "parts": {"body": "b.md"}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="장 제목"):
        build_report(manifest)


def _png(path: Path) -> Path:
    import struct
    import zlib

    w, h = 80, 40
    raw = b"".join(b"\x00" + b"\x80\x80\xff" * w for _ in range(h))

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))

    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )
    return path


def test_chapter_captions_keep_the_chapter_label_and_table_caption(tmp_path: Path) -> None:
    """The chapter heading is a slot, so the part has no `# Ⅱ.`: captions still read
    Ⅱ-1 (not 그림 1), and the table caption is not dropped for lack of a captioned
    reference table in the template."""
    _png(tmp_path / "a.png")
    body = (
        FRONT
        + "# Ⅰ. 들어가며\n\n- 첫째 장 불릿\n\n"
        + "# Ⅱ. 가상 현황\n\n- 둘째 장 불릿\n\n<표 Ⅱ-1> 가상 지표 비교\n\n"
        + "| 구분 | 2024 |\n|---|---|\n| 가상 A | 10 |\n\n주) 가상 주석\n\n"
        + "[그림 Ⅱ-1] 가상 사진\n![가상](a.png)\n"
    )
    (tmp_path / "b.md").write_text(body, encoding="utf-8")
    (tmp_path / "r.md").write_text(REFS, encoding="utf-8")
    manifest = tmp_path / "m.json"
    manifest.write_text(
        json.dumps({"template": str(TPL), "output": "out.hwpx",
                    "parts": {"body": "b.md", "references": "r.md"}}),
        encoding="utf-8",
    )
    build_report(manifest)
    with zipfile.ZipFile(tmp_path / "out.hwpx") as z:
        s1 = _texts(z, "Contents/section1.xml")
    flat = re.sub(r"\|+", "", s1)
    # the label sits in the table-title box (#82), the title in the box's next paragraph;
    # the brief numbers tables through the whole document, as published
    assert "<표 1>" in flat.replace("&lt;", "<").replace("&gt;", ">") and "가상 지표 비교" in flat
    assert "[그림 Ⅱ-1]" in flat and "그림 1]" not in flat
    assert "가상 주석" in flat


def test_later_chapters_in_the_last_section_start_a_page_with_the_ornament(tmp_path: Path) -> None:
    """Ⅳ·부록 share section2 with Ⅲ; as in the published brief each starts a new page
    (pageBreak) and carries the chapter ornament paragraph."""
    (tmp_path / "b.md").write_text(BODY, encoding="utf-8")
    (tmp_path / "r.md").write_text(REFS, encoding="utf-8")
    manifest = tmp_path / "m.json"
    manifest.write_text(
        json.dumps({"template": str(TPL), "output": "out.hwpx",
                    "parts": {"body": "b.md", "references": "r.md"}}),
        encoding="utf-8",
    )
    build_report(manifest)
    from lxml import etree

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"
    with zipfile.ZipFile(tmp_path / "out.hwpx") as z:
        root = etree.fromstring(z.read("Contents/section2.xml"))
    paras = root.findall(f"{{{hp}}}p")
    texts = ["".join(p.itertext()) for p in paras]
    for title in ("Ⅳ. 가상 시사점", "부록. 가상 부록"):
        i = next(k for k, t in enumerate(texts) if t.startswith(title))
        assert paras[i].get("pageBreak") == "1", title
        assert paras[i + 1].find(f".//{{{hp}}}pic") is not None, title
    ids = [e.get("id") for e in root.iter(f"{{{hp}}}pic")]
    assert len(ids) == len(set(ids)) == 3  # Ⅲ's ornament + one per later chapter


def test_generated_tables_follow_the_published_table_sample(tmp_path: Path) -> None:
    """#115: the template carries a blanked sample of the published data table; a built
    table copies its borderFill zones, caption (paraPr/charPr) and note row, and the
    sample itself does not survive the fill. (Caption path: ``caption_box`` off, #82.)"""
    from lxml import etree

    hp = "http://www.hancom.co.kr/hwpml/2011/paragraph"
    with zipfile.ZipFile(TPL) as z:
        sroot = etree.fromstring(z.read("Contents/section1.xml"))
    sample = next(sroot.iter(f"{{{hp}}}tbl"))
    assert "".join(t.text or "" for t in sample.iter(f"{{{hp}}}t")).count("{{table_template:sample}}") == 1
    assert not "".join(
        t.text or "" for tr in sample.findall(f"{{{hp}}}tr") for t in tr.iter(f"{{{hp}}}t")
    ).strip()  # cells carry no text
    assert "4294967295" not in etree.tostring(sample).decode()  # no inherited -1 margins
    sample_cap_pr = sample.find(f"{{{hp}}}caption").find(f".//{{{hp}}}p").get("paraPrIDRef")
    sample_bf = [[tc.get("borderFillIDRef") for tc in tr.findall(f"{{{hp}}}tc")]
                 for tr in sample.findall(f"{{{hp}}}tr")]

    body = (
        FRONT + "# Ⅰ. 들어가며\n\n- 첫째 장 불릿\n\n# Ⅱ. 가상 현황\n\n- 둘째 장 불릿\n\n"
        "<표 Ⅱ-1> 가상 지표 비교\n\n| 구분 | 2024 | 2025 |\n|---|---|---|\n| 가상 A | 1 | 2 |\n"
        "| 가상 B | 3 | 4 |\n\n주) 가상 주석\n"
    )
    (tmp_path / "b.md").write_text(body, encoding="utf-8")
    (tmp_path / "r.md").write_text(REFS, encoding="utf-8")
    manifest = tmp_path / "m.json"
    manifest.write_text(
        json.dumps({"template": str(TPL), "output": "out.hwpx",
                    "parts": {"body": "b.md", "references": "r.md"},
                    "caption_box": False}),
        encoding="utf-8",
    )
    result = build_report(manifest)
    assert not [w for w in result.warnings if "table_template" in w or "table…" in w], result.warnings
    with zipfile.ZipFile(tmp_path / "out.hwpx") as z:
        root = etree.fromstring(z.read("Contents/section1.xml"))
    tbls = list(root.iter(f"{{{hp}}}tbl"))
    assert len(tbls) == 1  # the sample is gone, only the generated table is left
    tbl = tbls[0]
    assert "".join(t.text or "" for t in tbl.find(f"{{{hp}}}caption").iter(f"{{{hp}}}t")).replace(" ", "") == "<표1>가상지표비교"
    assert tbl.find(f"{{{hp}}}caption").find(f".//{{{hp}}}p").get("paraPrIDRef") == sample_cap_pr
    got = [[tc.get("borderFillIDRef") for tc in tr.findall(f"{{{hp}}}tc")]
           for tr in tbl.findall(f"{{{hp}}}tr")]
    # header row: published first / interior / last-column fills (the sample has 5 columns)
    assert got[0] == [sample_bf[0][0], sample_bf[0][1], sample_bf[0][-1]]
    assert got[-1] == sample_bf[-1]  # and the note row its own


def test_cover_title_and_authors_follow_the_institute_form() -> None:
    """표지 제목은 왼쪽(JUSTIFY), 저자는 제목 아래 오른쪽 정렬 — 기관 서식(2026-06-15)대로."""
    from lxml import etree

    hp = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"
    hh = "{http://www.hancom.co.kr/hwpml/2011/head}"
    with zipfile.ZipFile(TPL) as z:
        s0 = etree.fromstring(z.read("Contents/section0.xml"))
        header = etree.fromstring(z.read("Contents/header.xml"))
    align = {p.get("id"): p.find(f"{hh}align").get("horizontal") for p in header.iter(f"{hh}paraPr")}
    ratio = {c.get("id"): c.find(f"{hh}ratio").get("hangul") for c in header.iter(f"{hh}charPr")}
    height = {c.get("id"): c.get("height") for c in header.iter(f"{hh}charPr")}

    def box(token: str):
        rect = next(r for r in s0.iter(f"{hp}rect") if any(t.text == token for t in r.iter(f"{hp}t")))
        p = next(p for p in rect.iter(f"{hp}p") if any(t.text == token for t in p.iter(f"{hp}t")))
        pos, sz = rect.find(f"{hp}pos"), rect.find(f"{hp}sz")
        return p, int(pos.get("vertOffset")), int(pos.get("horzOffset")), int(sz.get("width")), int(sz.get("height"))

    tp, tv, th, tw, theight = box("{{title_1}}")
    ap, av, ah, aw, _ = box("{{authors}}")
    assert align[tp.get("paraPrIDRef")] == "JUSTIFY" and align[ap.get("paraPrIDRef")] == "RIGHT"
    assert ratio[tp.find(f"{hp}run").get("charPrIDRef")] == "95"
    # name run at 13pt, then an empty 11pt run carrying the form's 소속 shape (charPr 16)
    name_run, affil_run = ap.findall(f"{hp}run")[:2]
    assert height[name_run.get("charPrIDRef")] == "1300"
    assert height[affil_run.get("charPrIDRef")] == "1100"
    assert "".join(t.text or "" for t in affil_run.iter(f"{hp}t")) == ""
    assert (th, tw) == (8855, 36633) and (ah, aw) == (35433, 18160)
    assert av >= tv + theight  # authors sit under the title box


def test_cover_authors_split_into_name_and_affiliation_runs(tmp_path: Path) -> None:
    """#117: 저자마다 이름은 13pt, '제주연구원 직위'는 11pt run — 서식(2026-06-15)대로."""
    from lxml import etree

    hp = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"
    hh = "{http://www.hancom.co.kr/hwpml/2011/head}"
    body = BODY.replace(
        "저자: 홍길동 제주연구원 연구위원 ; 김철수 제주연구원 부연구위원",
        "저자: 홍길동 제주연구원 연구위원 ; 김철수  제주연구원 부연구위원 ; 이름만",
    )
    (tmp_path / "b.md").write_text(body, encoding="utf-8")
    (tmp_path / "m.json").write_text(
        json.dumps({"template": str(TPL), "output": "out.hwpx", "parts": {"body": "b.md"}}),
        encoding="utf-8",
    )
    build_report(tmp_path / "m.json")
    with zipfile.ZipFile(tmp_path / "out.hwpx") as z:
        s0 = etree.fromstring(z.read("Contents/section0.xml"))
        header = etree.fromstring(z.read("Contents/header.xml"))
    height = {c.get("id"): c.get("height") for c in header.iter(f"{hh}charPr")}
    p = next(
        p for p in s0.iter(f"{hp}p")
        if any("홍길동" in (t.text or "") for t in p.findall(f"{hp}run/{hp}t"))
    )
    got = []
    for r in p.findall(f"{hp}run"):
        for t in r.findall(f"{hp}t"):
            breaks = (c for c in t if c.tag == f"{hp}lineBreak")
            text = (t.text or "") + "".join("\n" + (c.tail or "") for c in breaks)
            got.append((height[r.get("charPrIDRef")], text))
    assert got == [
        ("1300", "홍길동  "), ("1100", "제주연구원 연구위원\n"),
        ("1300", "김철수  "), ("1100", "제주연구원 부연구위원\n"),
        ("1300", "이름만"),
    ], got


HP = "http://www.hancom.co.kr/hwpml/2011/paragraph"


def _box_paras(rect) -> list[str]:
    return ["".join(t.text or "" for t in p.iter(f"{{{HP}}}t"))
            for p in rect.findall(f"{{{HP}}}drawText/{{{HP}}}subList/{{{HP}}}p")]


def test_template_has_the_table_title_box_prototype() -> None:
    """#82: the published side title box, blanked to ``{{table_title_box}}{{label}}`` /
    ``{{title}}`` and anchored to its paragraph, rides with the sample table."""
    from lxml import etree

    with zipfile.ZipFile(TPL) as z:
        root = etree.fromstring(z.read("Contents/section1.xml"))
    host = next(p for p in root.findall(f"{{{HP}}}p") if p.find(f".//{{{HP}}}tbl") is not None)
    rect = next(host.iter(f"{{{HP}}}rect"))
    assert _box_paras(rect) == ["{{table_title_box}}{{label:serial}}", "{{title}}"]
    pos = rect.find(f"{{{HP}}}pos")
    anchor = (pos.get("vertRelTo"), pos.get("vertOffset"), pos.get("horzRelTo"))
    assert anchor == ("PARA", "0", "PAPER")


def _build_tables(tmp_path: Path, body_tail: str, **extra):
    from lxml import etree

    body = (
        FRONT + "# Ⅰ. 들어가며\n\n- 첫째 장 불릿\n\n# Ⅱ. 가상 현황\n\n- 둘째 장 불릿\n\n"
        + body_tail
    )
    (tmp_path / "b.md").write_text(body, encoding="utf-8")
    (tmp_path / "r.md").write_text(REFS, encoding="utf-8")
    manifest = tmp_path / "m.json"
    manifest.write_text(
        json.dumps({"template": str(TPL), "output": "out.hwpx",
                    "parts": {"body": "b.md", "references": "r.md"}, **extra}),
        encoding="utf-8",
    )
    result = build_report(manifest)
    with zipfile.ZipFile(tmp_path / "out.hwpx") as z:
        xml = {n: z.read(n).decode() for n in z.namelist() if re.search(r"section\d+\.xml$", n)}
    return result, etree.fromstring(xml["Contents/section1.xml"].encode()), xml


def test_table_titles_go_into_copies_of_the_title_box(tmp_path: Path) -> None:
    """#82: a captioned table gets a filled copy of the title box in its own paragraph
    and no <hp:caption>; a table without a caption gets neither; no token survives."""
    long_title = (
        "가상 지표를 여러 해에 걸쳐 지역별·부문별로 나누어 비교한 "
        "꽤 긴 표 제목으로 원형 상자의 높이를 넘김"
    )
    result, root, xml = _build_tables(
        tmp_path,
        "<표 Ⅱ-1> 가상 지표 비교\n\n| 구분 | 2024 |\n|---|---|\n| 가상 A | 10 |\n\n"
        f"{long_title}\n| 구분 | 2025 |\n|---|---|\n| 가상 B | 20 |\n\n"
        "| 캡션 | 없음 |\n|---|---|\n| 1 | 2 |\n",
    )
    assert not [w for w in result.warnings if "table_title_box" in w], result.warnings
    for name, text in xml.items():
        assert "{{table_title_box}}" not in text and "{{label}}" not in text, name
    runs = [r for r in root.iter(f"{{{HP}}}run") if r.find(f"{{{HP}}}tbl") is not None]
    assert len(runs) == 3  # the sample (and its box) went with the fill
    boxes = [r.findall(f"{{{HP}}}rect") for r in runs]
    assert [len(b) for b in boxes] == [1, 1, 0]
    assert all(r.find(f"{{{HP}}}tbl").find(f"{{{HP}}}caption") is None for r in runs)
    first, second = boxes[0][0], boxes[1][0]
    assert _box_paras(first) == ["<표 1>", "가상 지표 비교"]
    assert _box_paras(second) == ["<표 2>", long_title]
    assert first.getnext() is runs[0].find(f"{{{HP}}}tbl")  # box right before its table
    assert first.get("id") != second.get("id") and first.get("instid") != second.get("instid")
    for rect in (first, second):
        assert not list(rect.iter(f"{{{HP}}}linesegarray"))
        assert rect.find(f"{{{HP}}}pos").get("vertRelTo") == "PARA"
    h = lambda r: int(r.find(f"{{{HP}}}sz").get("height"))  # noqa: E731
    assert h(second) > h(first)  # a title longer than the prototype holds grows the box


def test_caption_box_off_keeps_the_caption(tmp_path: Path) -> None:
    _, root, _ = _build_tables(
        tmp_path, "<표 Ⅱ-1> 가상 지표 비교\n\n| 구분 | 2024 |\n|---|---|\n| 가상 A | 10 |\n",
        caption_box=False,
    )
    run = next(r for r in root.iter(f"{{{HP}}}run") if r.find(f"{{{HP}}}tbl") is not None)
    assert run.find(f"{{{HP}}}rect") is None
    assert run.find(f"{{{HP}}}tbl").find(f"{{{HP}}}caption") is not None


def _proto_rect(paras: list[list[str]]):
    """A minimal text-box prototype: one paragraph per list, one run per string."""
    from lxml import etree

    ps = "".join(
        '<hp:p paraPrIDRef="0" styleIDRef="0">'
        + "".join(f'<hp:run charPrIDRef="0"><hp:t>{t}</hp:t></hp:run>' for t in runs)
        + "</hp:p>"
        for runs in paras
    )
    return etree.fromstring(
        f'<hp:rect xmlns:hp="{HP}" id="1" instid="2"><hp:sz width="9451" height="3000"/>'
        f'<hp:drawText lastWidth="9451"><hp:subList>{ps}</hp:subList></hp:drawText></hp:rect>'
    )


def test_title_box_tokens_split_across_runs_are_still_filled() -> None:
    """Re-saving the prototype in Hangul may split a token over runs (#146 review)."""
    from hwp_agent.ops.author import _title_box

    proto = _proto_rect([["{{table_title", "_box}}{{la", "bel}}"], ["{{tit", "le}}"]])
    box = _title_box(proto, "<표 Ⅱ-1>", "가상 제목", shape_id=10)
    assert _box_paras(box) == ["<표 Ⅱ-1>", "가상 제목"]


def test_table_of_tables_lists_tables_titled_by_a_title_box() -> None:
    """A table titled by the box (no <hp:caption>) still gets its 표 차례 entry, linked
    to the table (#146 review)."""
    from lxml import etree

    from hwp_agent.ops.toc import _caption_entries

    run = etree.fromstring(
        f'<hp:run xmlns:hp="{HP}"><hp:rect id="5"><hp:drawText><hp:subList>'
        '<hp:p><hp:run><hp:t>&lt;표 Ⅱ-1&gt;</hp:t></hp:run></hp:p>'
        '<hp:p><hp:run><hp:t>가상 지표 비교</hp:t></hp:run></hp:p>'
        '</hp:subList></hp:drawText></hp:rect>'
        '<hp:tbl id="7" numberingType="TABLE"/></hp:run>'
    )
    entry = _caption_entries(run.find(f"{{{HP}}}tbl"), "table", {})
    assert entry is not None and entry.text == "<표 Ⅱ-1> 가상 지표 비교" and entry.target_id == "7"
    bare = etree.fromstring(
        f'<hp:run xmlns:hp="{HP}"><hp:tbl id="8" numberingType="TABLE"/></hp:run>'
    )
    assert _caption_entries(bare.find(f"{{{HP}}}tbl"), "table", {}) is None


def test_brief_table_numbers_run_through_the_document(tmp_path: Path) -> None:
    """The brief's box declares {{label:serial}}: "<표 1>", "<표 2>" across chapters
    (sections) and untitled tables take no number; manifest "table_numbering":
    "chapter" brings back "<표 Ⅱ-1>"."""
    tbl = "| 구분 | 값 |\n|---|---|\n| 가 | 1 |\n\n"
    body = (
        FRONT + "# Ⅰ. 들어가며\n\n- 첫째 장 불릿\n\n<표> 가상 첫 표\n" + tbl
        + "# Ⅱ. 가상 현황\n\n- 둘째 장 불릿\n\n" + tbl
        + "<표> 가상 둘째 표\n" + tbl + "# Ⅲ. 가상 분석\n\n- 셋째\n\n<표> 가상 셋째 표\n" + tbl
    )
    (tmp_path / "b.md").write_text(body, encoding="utf-8")
    (tmp_path / "r.md").write_text(REFS, encoding="utf-8")

    def labels(**extra) -> list[str]:
        from lxml import etree

        manifest = tmp_path / "m.json"
        manifest.write_text(json.dumps({
            "template": str(TPL), "output": "out.hwpx",
            "parts": {"body": "b.md", "references": "r.md"}, **extra,
        }), encoding="utf-8")
        build_report(manifest)
        out = []
        with zipfile.ZipFile(tmp_path / "out.hwpx") as z:
            for n in ("Contents/section0.xml", "Contents/section1.xml", "Contents/section2.xml"):
                root = etree.fromstring(z.read(n))
                out += [_box_paras(r)[0] for r in root.iter(f"{{{HP}}}rect")
                        if _box_paras(r) and _box_paras(r)[0].startswith("<표")]
        return out

    assert labels() == ["<표 1>", "<표 2>", "<표 3>"]
    assert labels(table_numbering="chapter") == ["<표 Ⅰ-1>", "<표 Ⅱ-2>", "<표 Ⅲ-1>"]


def test_title_runs_go_where_the_title_field_is() -> None:
    """Text after {{title}} in the same paragraph stays after the title (#146 review)."""
    from hwp_agent.ops.author import _title_box

    def writer(adapter, text, char):
        adapter.add_run(text, char_pr_id_ref=char)

    proto = _proto_rect([["{{table_title_box}}{{label}} {{title}} (단위: 명)"], ["끝"]])
    box = _title_box(proto, "<표 1>", "인구", shape_id=10, run_writer=writer)
    assert _box_paras(box) == ["<표 1> 인구 (단위: 명)", "끝"]

def test_template_has_the_section_title_box_prototype() -> None:
    """#82 PR2: the published "01 / 절 제목" box, blanked to ``{{h2_box}}{{num}}`` /
    ``{{title}}``, sits in its own paragraph of section1, anchored to it, and is not
    numbered as a picture."""
    from lxml import etree

    with zipfile.ZipFile(TPL) as z:
        root = etree.fromstring(z.read("Contents/section1.xml"))
        header = z.read("Contents/header.xml").decode()
    rect = next(r for r in root.iter(f"{{{HP}}}rect") if "{{h2_box}}" in "".join(r.itertext()))
    assert _box_paras(rect) == ["{{h2_box}}{{num}}", "{{title}}"]
    assert rect.get("numberingType") == "NONE"
    pos = rect.find(f"{{{HP}}}pos")
    assert (pos.get("vertRelTo"), pos.get("vertOffset")) == ("PARA", "0")
    # the number and title keep their own (transplanted) char shapes
    chars = [p.find(f"{{{HP}}}run").get("charPrIDRef")
             for p in rect.findall(f"{{{HP}}}drawText/{{{HP}}}subList/{{{HP}}}p")]
    for c in chars:
        assert f'<hh:charPr id="{c}"' in header
    assert chars[0] != chars[1]


def _section_boxes(root) -> list[list[str]]:
    return [
        _box_paras(r) for r in root.iter(f"{{{HP}}}rect")
        if _box_paras(r) and re.fullmatch(r"\d{2}", _box_paras(r)[0])
    ]


def test_section_headings_become_numbered_boxes(tmp_path: Path) -> None:
    """Each `##` becomes a filled copy of the section box: "01", "02" … restarting each
    chapter, the heading's own "1." dropped; no heading paragraph carries the title;
    a section too short for its box title is padded so the next box can't overlap."""
    from lxml import etree

    body = (
        FRONT + "# Ⅰ. 들어가며\n\n## 1. 가상 배경\n\n- 첫째 불릿\n\n"
        "## 2. 가상 짧은 절\n\n짧음\n\n## 3. 가상 셋째 절\n\n<표> 가상 표\n"
        "| 가 | 나 |\n|---|---|\n| 1 | 2 |\n\n## 4. 가상 넷째 절\n\n본문\n\n"
        "# Ⅱ. 가상 현황\n\n## 1. 둘째 장 첫 절\n\n- 둘째 장 불릿\n"
    )
    (tmp_path / "b.md").write_text(body, encoding="utf-8")
    (tmp_path / "r.md").write_text(REFS, encoding="utf-8")
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"template": str(TPL), "output": "out.hwpx",
                                    "parts": {"body": "b.md", "references": "r.md"}}),
                        encoding="utf-8")
    build_report(manifest)
    with zipfile.ZipFile(tmp_path / "out.hwpx") as z:
        s0 = etree.fromstring(z.read("Contents/section0.xml"))
        s1 = etree.fromstring(z.read("Contents/section1.xml"))
        every = "".join(z.read(n).decode() for n in z.namelist() if n.endswith(".xml"))
    assert _section_boxes(s0) == [
        ["01", "가상 배경"], ["02", "가상 짧은 절"], ["03", "가상 셋째 절"], ["04", "가상 넷째 절"],
    ]
    assert _section_boxes(s1) == [["01", "둘째 장 첫 절"]]
    assert "{{h2_box}}" not in every and "{{num}}" not in every
    top = s0.findall(f"{{{HP}}}p")
    texts = [
        "".join(t.text or "" for r in p.findall(f"{{{HP}}}run") for t in r.findall(f"{{{HP}}}t"))
        for p in top
    ]
    assert not any("가상 배경" in t for t in texts)  # title lives only in the box

    def anchor(title: str) -> int:
        return next(i for i, p in enumerate(top)
                    if any(_box_paras(r)[1:] == [title] for r in p.iter(f"{{{HP}}}rect")))

    # "짧음" alone is shorter than box 02's title block: blank lines pad before 03;
    # section 03 holds a table, tall enough, so 04 follows without padding
    assert anchor("가상 셋째 절") - anchor("가상 짧은 절") > 3
    tbl_at = next(i for i, p in enumerate(top) if p.find(f".//{{{HP}}}tbl") is not None)
    between = top[tbl_at + 1: anchor("가상 넷째 절")]
    assert sum(1 for p in between if not "".join(p.itertext()).strip()) <= 1  # heading gap


def test_titled_table_opening_a_section_starts_below_the_section_box(tmp_path: Path) -> None:
    """Both boxes hang in the left column: a titled table right under `##` is pushed
    below the section box's title by blank lines, so the two boxes don't overlap."""
    from lxml import etree

    body = (
        FRONT + "# Ⅰ. 들어가며\n\n- 첫째 장 불릿\n\n# Ⅱ. 가상 현황\n\n## 1. 가상 절\n\n"
        "<표> 가상 표\n| 가 | 나 |\n|---|---|\n| 1 | 2 |\n"
    )
    (tmp_path / "b.md").write_text(body, encoding="utf-8")
    (tmp_path / "r.md").write_text(REFS, encoding="utf-8")
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"template": str(TPL), "output": "out.hwpx",
                                    "parts": {"body": "b.md", "references": "r.md"}}),
                        encoding="utf-8")
    build_report(manifest)
    with zipfile.ZipFile(tmp_path / "out.hwpx") as z:
        top = etree.fromstring(z.read("Contents/section1.xml")).findall(f"{{{HP}}}p")
    box_at = next(i for i, p in enumerate(top)
                  if any(_box_paras(r)[:1] == ["01"] for r in p.iter(f"{{{HP}}}rect")))
    tbl_at = next(i for i, p in enumerate(top) if p.find(f".//{{{HP}}}tbl") is not None)
    assert tbl_at - box_at >= 3
    assert all(not "".join(p.itertext()).strip() for p in top[box_at + 1: tbl_at])


def test_section_box_title_drops_multilevel_numbers_and_short_objects_still_pad(
    tmp_path: Path,
) -> None:
    """#147 review: "## 1.1 배경" gives "배경" (not "1 배경"); a section holding only a
    small untitled table still pads before the next box (a table is not taken as
    taller than any title)."""
    from lxml import etree

    long_title = "가상으로 길게 이어지는 절 제목이 상자에서 여러 줄로 접히는 경우"
    body = (
        FRONT + "# Ⅰ. 들어가며\n\n- 첫째 장 불릿\n\n# Ⅱ. 가상 현황\n\n"
        f"## 1.1 {long_title}\n\n| 가 | 나 |\n|---|---|\n| 1 | 2 |\n\n"
        "## 1.2. 가상 다음 절\n\n본문\n"
    )
    (tmp_path / "b.md").write_text(body, encoding="utf-8")
    (tmp_path / "r.md").write_text(REFS, encoding="utf-8")
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"template": str(TPL), "output": "out.hwpx",
                                    "parts": {"body": "b.md", "references": "r.md"}}),
                        encoding="utf-8")
    build_report(manifest)
    with zipfile.ZipFile(tmp_path / "out.hwpx") as z:
        s1 = etree.fromstring(z.read("Contents/section1.xml"))
    assert _section_boxes(s1) == [["01", long_title], ["02", "가상 다음 절"]]
    top = s1.findall(f"{{{HP}}}p")
    tbl_at = next(i for i, p in enumerate(top) if p.find(f".//{{{HP}}}tbl") is not None)
    nxt = next(i for i, p in enumerate(top)
               if any(_box_paras(r)[:1] == ["02"] for r in p.iter(f"{{{HP}}}rect")))
    assert nxt - tbl_at > 2  # padding beyond the heading gap
