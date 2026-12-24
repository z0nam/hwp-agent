"""정책이슈브리프: split the body into chapters and derive the chapter slots (#91 2단계).

The brief template (``examples/정책이슈브리프-template.hwpx``, built from a published
brief by ``scripts/build-brief-template.py``) has three chapter sections: ``{{ch1}}`` in
section0, ``{{ch2}}`` in section1, ``{{ch3}}`` in section2, each with its opening title
(``{{chN_title}}``) and its own odd-page wing (``{{wing_N}}``, a masterpage).
:func:`expand_template` fits a copy of it to the manuscript before it is filled: a
section and a wing for every chapter after the third (#9), one Contents row per chapter
plus 참고문헌 (#10), and no wing on the cover and the Contents page (#21).
"""

from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

_H1_RE = re.compile(r"^#\s+(.*\S)\s*$")
_FN_DEF_RE = re.compile(r"^\[\^([^\]\s]+)\]:[ \t]?")
_FN_REF_RE = re.compile(r"\[\^([^\]\s]+)\]")
_APPENDIX_RE = re.compile(r"^\s*부록")
_ROMAN_RE = re.compile(r"^\s*(?:[IVXⅠ-Ⅻ]+|\d+)\s*[.)]\s*")
_ROMAN = "ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩⅪⅫ"
SECTIONS = 3  # chapter sections in the template; later chapters get copies of the last


@dataclass
class Chapter:
    title: str  # the H1 text as written ("Ⅰ. 들어가며")
    body: str  # everything up to the next H1


@dataclass
class BriefParts:
    parts: dict[str, str] = field(default_factory=dict)  # "ch1" → markdown
    slots: dict[str, str] = field(default_factory=dict)  # title / wing / toc slots
    warnings: list[str] = field(default_factory=list)
    # "ch1" → chapter label ("Ⅰ") of the heading that became a slot, for caption numbers
    lead_chapters: dict[str, str] = field(default_factory=dict)
    # Contents rows: (label, title), e.g. ("Ⅰ. ", "들어가며"), ("", "부록. 조사표")
    toc: list[tuple[str, str]] = field(default_factory=list)


def is_brief_template(template: Path | str) -> bool:
    """True when *template* carries the ``{{ch1}}`` chapter marker."""
    try:
        with zipfile.ZipFile(template) as z:
            return any(
                b"{{ch1}}" in z.read(n)
                for n in z.namelist()
                if n.startswith("Contents/section") and n.endswith(".xml")
            )
    except (OSError, zipfile.BadZipFile):
        return False


def split_chapters(markdown: str) -> list[Chapter]:
    """Cut *markdown* at its ``# `` headings. Text before the first H1 belongs to the
    first chapter (it is kept in front of that chapter's body)."""
    chapters: list[Chapter] = []
    cur: Chapter | None = None
    pre: list[str] = []
    fence = False
    for line in markdown.splitlines():
        if line.lstrip().startswith("```"):
            fence = not fence
        m = None if fence else _H1_RE.match(line)
        if m:
            cur = Chapter(m.group(1).strip(), "")
            chapters.append(cur)
            continue
        if cur is None:
            pre.append(line)
        else:
            cur.body += line + "\n"
    if chapters and any(s.strip() for s in pre):
        chapters[0].body = "\n".join(pre).strip("\n") + "\n\n" + chapters[0].body
    return chapters


def _pull_footnote_defs(markdown: str) -> tuple[str, dict[str, str]]:
    """Take the ``[^id]: text`` definition blocks (with their indented continuation
    lines) out of *markdown*, verbatim, so each chapter part can be given the ones its
    own references need — ``fill_from_markdown`` resolves footnotes per part."""
    lines = markdown.split("\n")
    body: list[str] = []
    defs: dict[str, str] = {}
    i = 0
    while i < len(lines):
        m = _FN_DEF_RE.match(lines[i])
        if not m:
            body.append(lines[i])
            i += 1
            continue
        block = [lines[i]]
        i += 1
        while i < len(lines) and lines[i].strip() and lines[i][:1] in (" ", "\t"):
            block.append(lines[i])
            i += 1
        defs[m.group(1)] = "\n".join(block)
    return "\n".join(body), defs


def _with_defs(text: str, defs: dict[str, str]) -> str:
    """*text* followed by the definitions of the footnotes it references."""
    used = [fid for fid in dict.fromkeys(_FN_REF_RE.findall(text)) if fid in defs]
    if not used:
        return text
    return text.rstrip("\n") + "\n\n" + "\n".join(defs[f] for f in used) + "\n"


def _plain_title(title: str) -> str:
    return _ROMAN_RE.sub("", title, count=1).strip()


def brief_parts(markdown: str) -> BriefParts:
    """Chapter markdown per section marker and the slot values derived from the H1s."""
    out = BriefParts()
    markdown, defs = _pull_footnote_defs(markdown)
    chapters = split_chapters(markdown)
    if not chapters:
        raise ValueError(
            "정책이슈브리프 템플릿은 본문을 '# Ⅰ. 장 제목' 으로 시작하는 장 단위로 채웁니다 — "
            "본문 원고에 '# ' 장 제목이 하나도 없습니다"
        )
    from .author import chapter_label_of

    for k in range(1, max(SECTIONS, len(chapters)) + 1):  # one section per chapter
        if k > len(chapters):
            out.parts[f"ch{k}"] = out.slots[f"ch{k}_title"] = out.slots[f"wing_{k}"] = ""
            out.warnings.append(
                f"정책이슈브리프: 장이 {len(chapters)}개뿐이라 {k}번째 장 구역은 비워 둠"
            )
            continue
        ch = chapters[k - 1]
        out.parts[f"ch{k}"] = _with_defs(ch.body, defs)
        out.slots[f"ch{k}_title"] = out.slots[f"wing_{k}"] = ch.title
        if (lab := chapter_label_of(ch.title)):
            out.lead_chapters[f"ch{k}"] = lab
        if _APPENDIX_RE.match(ch.title):
            out.toc.append(("", ch.title))
        else:
            num = _ROMAN_RE.match(ch.title)
            label = num.group(0).strip() if num else f"{_ROMAN[min(k, len(_ROMAN)) - 1]}."
            out.toc.append((label + " ", _plain_title(ch.title)))
            out.slots[f"toc_{k}"] = _plain_title(ch.title)
    return out


_HP = "http://www.hancom.co.kr/hwpml/2011/paragraph"


_HC = "http://www.hancom.co.kr/hwpml/2011/core"
_HH = "http://www.hancom.co.kr/hwpml/2011/head"

#: Contents rows (HWPUNIT). The template's four rows sit 8738 apart; more rows close up
#: so that the last one stays at or above _ROW_LAST, as in a hand-finished brief.
_ROW_PITCH, _ROW_LAST, _ROW_MIN = 8738, 72185, 3344
#: page-number box at the right end of a row
_NUM_LEFT, _NUM_WIDTH = 52192, 2600
#: shape comment that marks those boxes, so :func:`fill_toc_pages` finds them again
TOC_PAGE_MARK = "차례 쪽 번호"


def _hp(tag: str) -> str:
    return f"{{{_HP}}}{tag}"


def _text(el) -> str:
    return "".join(t.text or "" for t in el.iter(_hp("t")))


def _set_text(el, text: str) -> None:
    """Put *text* in the first ``<hp:t>`` of shape *el*, empty the others, and drop the
    saved line layout (it belonged to the old text)."""
    for i, t in enumerate(list(el.iter(_hp("t")))):
        for child in list(t):
            t.remove(child)
        t.text = text if i == 0 else ""
    for seg in list(el.iter(_hp("linesegarray"))):
        seg.getparent().remove(seg)


def _set_box_width(rect, width: int) -> None:
    sz = rect.find(_hp("sz"))
    old = int(sz.get("width"))
    sz.set("width", str(width))
    rect.find(_hp("curSz")).set("width", str(width))
    rect.find(_hp("drawText")).set("lastWidth", str(width))
    rect.find(_hp("rotationInfo")).set("centerX", str(width // 2))
    sca = rect.find(f".//{{{_HC}}}scaMatrix")
    sca.set("e1", f"{float(sca.get('e1')) * width / old:.6g}")


class _Ids:
    """Fresh object ids and z-orders for shapes copied inside one document."""

    def __init__(self, roots: list) -> None:
        def top(attr: str) -> int:
            return max(
                (int(e.get(attr)) for r in roots for e in r.iter()
                 if (e.get(attr) or "").isdigit() and e.get("zOrder") is not None),
                default=0,
            )

        self.id, self.z = max(top("id"), top("instid")), top("zOrder")

    def renew(self, el) -> None:
        for e in el.iter():
            if e.get("zOrder") is None:
                continue
            for attr in ("id", "instid"):
                if e.get(attr) is not None:
                    self.id += 1
                    e.set(attr, str(self.id))
            self.z += 1
            e.set("zOrder", str(self.z))


def _right_para_pr(header, base: str) -> str:
    """Id of a right-aligned copy of paraPr *base*, added to *header*."""
    import copy

    props = header.find(f".//{{{_HH}}}paraProperties")
    clone = copy.deepcopy(props.find(f"{{{_HH}}}paraPr[@id='{base}']"))
    new = str(max(int(p.get("id")) for p in props) + 1)
    clone.set("id", new)
    clone.find(f"{{{_HH}}}align").set("horizontal", "RIGHT")
    props.append(clone)
    props.set("itemCnt", str(len(props)))
    return new


def _rebuild_contents(root, header, rows: list[tuple[str, str]], ids: _Ids) -> bool:
    """Redraw the Contents rows of section0 *root*, one per entry of *rows* (#10).

    The template draws a row as a label box, a rule and a title box; the third row, the
    first not grouped, is the pattern. False when *root* has no such page."""
    import copy

    host = next((p for p in root.findall(_hp("p")) if "{{toc_3}}" in _text(p)), None)
    if host is None:
        return False
    shapes = [e for run in host.findall(_hp("run")) for e in run]
    shapes = [e for e in shapes if e.find(_hp("pos")) is not None]

    def y(e) -> int:
        return int(e.find(_hp("pos")).get("vertOffset"))

    title = next((e for e in shapes if _text(e) == "{{toc_3}}"), None)
    labels = [e for e in shapes if re.fullmatch(rf"[{_ROMAN}]\.\s*", _text(e))]
    label = next((e for e in labels if _text(e).startswith("Ⅲ")), None)
    if title is None or label is None:
        return False
    rule = next((e for e in shapes if e.tag == _hp("line") and y(e) == y(label)), None)
    if rule is None:
        return False
    old = [e for e in shapes if "{{toc_" in _text(e)] + labels
    tops = {y(e) for e in labels}
    old += [e for e in shapes if e.tag == _hp("line") and y(e) in tops]
    top, drop = min(y(e) for e in old), y(title) - y(label)
    pitch = min(_ROW_PITCH, (_ROW_LAST - top) // max(1, len(rows) - 1))

    number = copy.deepcopy(title)
    _set_text(number, "")
    _set_box_width(number, _NUM_WIDTH)
    number.find(_hp("pos")).set("horzOffset", str(_NUM_LEFT))
    number.find(_hp("shapeComment")).text = TOC_PAGE_MARK
    para = next(number.iter(_hp("p")))
    para.set("paraPrIDRef", _right_para_pr(header, para.get("paraPrIDRef")))
    title = copy.deepcopy(title)  # it stops where the page number begins
    _set_box_width(title, _NUM_LEFT - int(title.find(_hp("pos")).get("horzOffset")))

    run = label.getparent()
    at = run.index(label)
    new = []
    for i, (lab, text) in enumerate(rows):
        for proto, dy, content in (
            (label, 0, lab), (rule, 0, None), (title, drop, text), (number, drop, "")
        ):
            el = copy.deepcopy(proto)
            if content is not None:
                _set_text(el, content)
            el.find(_hp("pos")).set("vertOffset", str(top + i * pitch + dy))
            ids.renew(el)
            new.append(el)
    for el in reversed(new):
        run.insert(at, el)
    for el in old:
        el.getparent().remove(el)
    return True


def _hide_wing(p) -> None:
    """Hide the masterpage (wing, page number) on the page paragraph *p* is on (#21).
    Page borders and fills stay: a watermark is one."""
    from lxml import etree

    if p.find(f"{_hp('run')}/{_hp('ctrl')}/{_hp('pageHiding')}") is not None:
        return
    runs = p.findall(_hp("run"))
    run = etree.Element(_hp("run"), charPrIDRef=runs[-1].get("charPrIDRef", "0"))
    etree.SubElement(
        etree.SubElement(run, _hp("ctrl")), _hp("pageHiding"),
        hideHeader="1", hideFooter="1", hideMasterPage="1",
        hideBorder="0", hideFill="0", hidePageNum="1",
    )
    runs[-1].addnext(run)


def expand_template(
    src: Path | str, dst: Path | str, brief: BriefParts, *, references: bool = False
) -> list[str]:
    """Write *dst*: the brief template *src* fitted to the chapters of *brief*.

    *references* adds a 참고문헌 row to the Contents. Returns warnings."""
    import copy

    from lxml import etree

    warnings: list[str] = []
    extra = max(0, len(brief.toc) - SECTIONS)
    rows = brief.toc + ([("", "참고문헌")] if references else [])
    with zipfile.ZipFile(src) as z:
        infos = z.infolist()
        data = {i.filename: z.read(i.filename) for i in infos}

    def dump(root) -> bytes:
        return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)

    sec_re = re.compile(r"Contents/section(\d+)\.xml")
    roots = {n: etree.fromstring(b) for n, b in data.items() if sec_re.fullmatch(n)}
    header = etree.fromstring(data["Contents/header.xml"])
    ids = _Ids(list(roots.values()))

    first = roots["Contents/section0.xml"]
    paras = first.findall(_hp("p"))
    contents = next((p for p in paras if "{{toc_" in _text(p)), None)
    if not _rebuild_contents(first, header, rows, ids):
        if len(rows) > 4:
            warnings.append(
                "정책이슈브리프: 템플릿의 차례 쪽 구조가 달라 차례를 4줄까지만 채움 — "
                "나머지는 한글에서 직접 넣으세요"
            )
    elif len(rows) > 1 and (_ROW_LAST - 36185) // (len(rows) - 1) < _ROW_MIN:
        warnings.append(f"정책이슈브리프: 차례가 {len(rows)}줄이라 줄이 겹칠 수 있음")
    for p in (paras[0], contents):
        if p is not None:
            _hide_wing(p)
    data["Contents/section0.xml"] = dump(first)

    order = [i.filename for i in infos]
    if extra:
        base = f"Contents/section{SECTIONS - 1}.xml"
        wing = next(
            n for n, b in data.items()
            if n.startswith("Contents/masterpage") and b"{{wing_%d}}" % SECTIONS in b
        )
        # sections after the chapters (참고문헌, back cover) move up to make room
        moved = {
            n: f"section{int(sec_re.fullmatch(n).group(1)) + extra}"
            for n in roots if int(sec_re.fullmatch(n).group(1)) >= SECTIONS
        }
        rename = {n: f"Contents/{v}.xml" for n, v in moved.items()}
        texts = {n: data[n].decode("utf-8")
                 for n in ("Contents/content.hpf", "META-INF/container.rdf") if n in data}
        for n, new in sorted(moved.items(), reverse=True):  # highest first: no clash
            stem = Path(n).stem
            texts = {k: re.sub(rf"\b{stem}\b", new, t) for k, t in texts.items()}
        order = [rename.get(n, n) for n in order]
        data = {rename.get(n, n): b for n, b in data.items()}

        n_wing = 1 + max(
            int(m.group(1)) for n in data
            if (m := re.fullmatch(r"Contents/masterpage(\d+)\.xml", n))
        )
        base_xml, wing_xml = data[base].decode("utf-8"), data[wing].decode("utf-8")
        prev, wing_id = Path(base).stem, Path(wing).stem
        for i in range(extra):
            k, sec, mp = SECTIONS + 1 + i, f"section{SECTIONS + i}", f"masterpage{n_wing + i}"
            xml = base_xml.replace(f"{{{{ch{SECTIONS}", f"{{{{ch{k}")
            root = etree.fromstring(xml.encode("utf-8"))
            ids.renew(root)
            for ref in root.iter(_hp("masterPage")):
                if ref.get("idRef") == wing_id:
                    ref.set("idRef", mp)
            data[f"Contents/{sec}.xml"] = dump(root)
            data[f"Contents/{mp}.xml"] = (
                wing_xml.replace(f"{{{{wing_{SECTIONS}}}}}", f"{{{{wing_{k}}}}}")
                .replace(f'id="{wing_id}"', f'id="{mp}"').encode("utf-8")
            )
            at = order.index(f"Contents/{prev}.xml") + 1
            order[at:at] = [f"Contents/{mp}.xml", f"Contents/{sec}.xml"]
            texts = {name: _declare_section(t, prev, sec, mp) for name, t in texts.items()}
            prev = sec
        data.update({n: t.encode("utf-8") for n, t in texts.items()})
        header.set("secCnt", str(len(roots) + extra))
    data["Contents/header.xml"] = dump(header)

    by_name = {i.filename: i for i in infos}
    with zipfile.ZipFile(dst, "w") as out:
        for name in order:
            info = by_name.get(name)
            if info is None:
                info = copy.copy(by_name["Contents/header.xml"])
                info.filename = info.orig_filename = name
            out.writestr(info, data[name])
    return warnings


def _declare_section(text: str, prev: str, sec: str, mp: str) -> str:
    """Declare section *sec* (and its masterpage *mp*) after *prev* in a package file:
    content.hpf's manifest and spine, or container.rdf's part list."""
    item = re.search(rf'<opf:item id="{prev}"[^>]*/>', text)
    if item:
        own = item.group(0)
        text = text.replace(own, own + own.replace(prev, mp) + own.replace(prev, sec), 1)
        ref = re.search(rf'<opf:itemref idref="{prev}"[^>]*/>', text).group(0)
        return text.replace(ref, ref + ref.replace(prev, sec), 1)
    inner = r"(?:(?!</rdf:Description>).)*?"
    parts = re.findall(
        rf"<rdf:Description\b{inner}{prev}\.xml{inner}</rdf:Description>", text, re.S
    )
    if parts:
        text = text.replace(parts[-1], parts[-1] + "".join(d.replace(prev, sec) for d in parts), 1)
    return text


@dataclass
class TocPages:
    pages: dict[str, int] = field(default_factory=dict)  # row title → page
    engine: str = ""
    warnings: list[str] = field(default_factory=list)


def _toc_rows(root) -> list[tuple[str, object]]:
    """(entry text, page-number box) of each Contents row, top to bottom."""
    boxes = [e for e in root.iter(_hp("rect")) if e.find(_hp("pos")) is not None]

    def y(e) -> int:
        return int(e.find(_hp("pos")).get("vertOffset"))

    marked = [
        e for e in boxes
        if (e.findtext(_hp("shapeComment")) or "").strip() == TOC_PAGE_MARK
    ]
    out = []
    for num in sorted(marked, key=y):
        title = next((e for e in boxes if e is not num and y(e) == y(num) and _text(e)), None)
        if title is not None:
            out.append((_text(title).strip(), num))
    return out


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


def pages_of_titles(
    pdf: Path | str, headings: list[str], min_size: float, contents: list[str]
) -> list[int | None]:
    """1-based page on which each of *headings* is printed (in text of at least
    *min_size* points), each looked for after the page of the one before it. The search
    starts after the Contents page, the first one with every title of *contents*: a
    cover title may well hold a chapter's."""
    import pymupdf  # optional dependency

    big, front = [], 0
    with pymupdf.open(str(pdf)) as doc:
        for page in doc:
            spans = [
                s["text"] for b in page.get_text("dict")["blocks"]
                for ln in b.get("lines", []) for s in ln["spans"] if s["size"] >= min_size
            ]
            big.append(_squash("".join(spans)))
            if not front:
                whole = _squash(page.get_text())
                front = len(big) if all(_squash(t) in whole for t in contents) else 0
    out: list[int | None] = []
    start = front
    for t in headings:
        want = _squash(t)
        hit = next((i for i in range(start, len(big)) if want in big[i]), None)
        out.append(None if hit is None else hit + 1)
        start = start if hit is None else hit + 1
    return out


def fill_toc_pages(path: Path | str, *, engine: str = "hwp2pdf", render=None) -> TocPages:
    """Write the page numbers of a built brief's Contents page, read off a render (#10).

    Only Hangul's own layout counts by default: rhwp's page breaks differ, and a wrong
    number is worse than a blank. When nothing can render, or a heading is not found,
    the number is left as it was and a warning says so. *path* is changed in place."""
    import tempfile

    from lxml import etree

    from ..render.select import render_document
    from .container import _rewrite_zip_preserving

    path = Path(path)
    res = TocPages()
    name = "Contents/section0.xml"
    with zipfile.ZipFile(path) as z:
        root = etree.fromstring(z.read(name))
        header = etree.fromstring(z.read("Contents/header.xml"))
        heads = [
            next((p for p in etree.fromstring(z.read(n)).findall(_hp("p"))
                  if p.get("styleIDRef") == "1" and _text(p).strip()), None)
            for n in z.namelist() if re.fullmatch(r"Contents/section\d+\.xml", n)
        ]
    rows = _toc_rows(root)
    if not rows:
        res.warnings.append("쪽 번호 칸이 있는 차례를 찾지 못함 (정책이슈브리프 build 결과만 지원)")
        return res
    try:
        import pymupdf  # noqa: F401
    except ImportError:
        res.warnings.append("차례 쪽 번호를 읽으려면 PyMuPDF가 필요함: pip install pymupdf")
        return res
    sizes = [
        int(cp.get("height")) for p in heads if p is not None
        if (cp := header.find(
            f".//{{{_HH}}}charPr[@id='{p.find(_hp('run')).get('charPrIDRef')}']")) is not None
    ]
    min_size = min(sizes, default=1600) / 100 * 0.85
    with tempfile.TemporaryDirectory() as td:
        pdf = Path(td) / "toc.pdf"
        r = (render or render_document)(path, pdf, fmt="pdf", engine=engine)
        if not r.ok:
            res.warnings.append(f"차례 쪽 번호를 채우지 못함 — 렌더 실패: {r.stderr.strip()}")
            return res
        res.engine = r.backend
        # the heading as printed, with its number: "Ⅰ. 가상 현황", not "가상 현황"
        printed = {}
        for p in heads:
            if p is not None:
                full = _text(p).strip()
                printed.update({_squash(full): full, _squash(_plain_title(full)): full})
        titles = [t for t, _ in rows]
        pages = pages_of_titles(
            pdf, [printed.get(_squash(t), t) for t in titles], min_size, titles
        )
    for (title, box), page in zip(rows, pages, strict=True):
        if page is None:
            res.warnings.append(f"차례 '{title}': 렌더에서 장 제목을 찾지 못해 쪽 번호를 그대로 둠")
            continue
        res.pages[title] = page
        _set_text(box, str(page))
    if res.pages:
        tmp = path.with_suffix(".tocp.tmp")
        xml = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
        _rewrite_zip_preserving(path, tmp, {name: xml})
        tmp.replace(path)
    return res
