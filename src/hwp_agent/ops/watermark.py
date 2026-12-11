"""Put a text or picture watermark on every page of an HWPX (hwp-agent#6).

Where Hangul keeps a watermark
------------------------------
Hangul's own "워터마크" (print dialog → 워터마크 tab, Alt+P) is **not stored in the
document**: it lives in the program settings
(``HKCU\\Software\\HNC\\Hwp\\<ver>\\PrintWatermark``) and is stamped at print time, so a
file sent to someone else shows nothing (verified 2026-12-11: saving after the print
preview adds only a default ``PrintInfo`` block to ``settings.xml``; the text is in no
part of the zip).

What a document *does* carry is a page background picture — 쪽 → 쪽 테두리/배경 →
배경 → 그림, with 그림 효과 '워터마크 효과'. Saved by Hangul, that is:

* the picture as ``BinData/imageN.<ext>`` plus an ``opf:item`` in ``content.hpf``;
* a ``hh:borderFill`` in ``header.xml`` whose ``hc:fillBrush`` holds
  ``<hc:imgBrush mode="TOTAL"><hc:img binaryItemIDRef="imageN" bright="70"
  contrast="-50" effect="REAL_PIC" alpha="0"/></hc:imgBrush>`` —
  bright 70 / contrast -50 *is* the 워터마크 효과;
* each section's ``hp:secPr/hp:pageBorderFill type="BOTH"`` pointing its
  ``borderFillIDRef`` at that borderFill (``fillArea="PAPER"`` = 종이 기준).

``mode="TOTAL"`` stretches the picture over the whole paper (Hangul's preview and rhwp
agree). So this module draws the watermark — rotated text, or the user's picture scaled
and rotated — onto a transparent canvas with the paper's proportions and installs it
that way: one picture per paper size, set once per section, never per page.

Limits that follow from the storage: a page background is always **behind** the text
(the print dialog's '글 앞으로' has no document equivalent), and a section can have only
one background — an existing one is refused unless ``force``.
"""

from __future__ import annotations

import io
import math
import os
import re
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from .container import _read_text

#: Hangul's 워터마크 효과 (그림 효과) as stored in ``hc:img``.
WATERMARK_BRIGHT = 70
WATERMARK_CONTRAST = -50

#: Defaults of Hangul's print-dialog watermark (registry PrintWatermark, 2026-12-11).
DEFAULT_SIZE_PT = 80.0
DEFAULT_ANGLE = -45.0
#: Transparency (percent) when the caller gives none. With the 워터마크 효과 it is 0: the
#: effect already fades the picture, and baking transparency in as well washes it out to
#: white (Hangul and rhwp both showed nothing, 2026-12-11). Without the effect, text gets
#: the print dialog's 50%.
DEFAULT_TEXT_TRANSPARENCY = 50
DEFAULT_IMAGE_TRANSPARENCY = 0
DEFAULT_IMAGE_SCALE = 60.0  # percent of the paper width
DEFAULT_FONT = "함초롬돋움"

#: canvas resolution; the picture is stretched over the paper, so this only sets detail.
_DPI = 150
_HWPUNIT_PER_INCH = 7200

EFFECTS = ("watermark", "none", "gray", "bw")
POSITIONS = ("paper", "page")

_EFFECT_XML = {"none": "REAL_PIC", "watermark": "REAL_PIC",
               "gray": "GRAY_SCALE", "bw": "BLACK_WHITE"}
_FILL_AREA = {"paper": "PAPER", "page": "PAGE"}

_SECTION_RE = re.compile(r"^Contents/section(\d+)\.xml$")
_SECPR_RE = re.compile(r"<hp:secPr\b.*?</hp:secPr>", re.S)
_PAGEPR_RE = re.compile(r"<hp:pagePr\b([^>]*)>(.*?)</hp:pagePr>", re.S)
_MARGIN_RE = re.compile(r"<hp:margin\b([^>]*)/>")
_PBF_RE = re.compile(r"<hp:pageBorderFill\b([^>]*?)(/?)>")
_BORDERFILLS_RE = re.compile(r"(<hh:borderFills\b[^>]*>)(.*?)(</hh:borderFills>)", re.S)
_BORDERFILL_RE = re.compile(r"<hh:borderFill\b[^>]*\bid=\"(\d+)\"[^>]*>(.*?)</hh:borderFill>", re.S)
_ATTR_RE = re.compile(r'(\w+)="([^"]*)"')

# Font name → family names / file stems it is published under.
_FONT_ALIASES = {
    "함초롬돋움": ("HANDotum", "HCR Dotum", "HCRDotum", "Hamchorom Dotum"),  # HANDotum.ttf
    "함초롬바탕": ("HANBatang", "HCR Batang", "HCRBatang", "Hamchorom Batang"),
    "맑은 고딕": ("Malgun Gothic", "malgun"),
    "나눔고딕": ("NanumGothic",),
    "나눔바른고딕": ("NanumBarunGothic",),
}
# Tried when the requested font is missing: Korean faces common on Windows / macOS.
_FALLBACK_FONTS = ("함초롬돋움", "맑은 고딕", "Apple SD Gothic Neo", "AppleSDGothicNeo",
                   "나눔고딕", "나눔바른고딕", "Noto Sans KR", "Noto Sans CJK KR")


class WatermarkError(ValueError):
    """The watermark cannot be added as asked (bad input, existing background, …)."""


@dataclass
class WatermarkResult:
    output: Path
    kind: str  # "text" | "image"
    sections: list[int] = field(default_factory=list)
    images: list[str] = field(default_factory=list)  # BinData parts added
    font: str | None = None  # font file used for a text watermark
    replaced: list[int] = field(default_factory=list)  # sections whose background was overwritten
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "output": str(self.output),
            "kind": self.kind,
            "sections": self.sections,
            "images": self.images,
            "font": self.font,
            "replaced": self.replaced,
            "warnings": self.warnings,
        }


# --------------------------------------------------------------------------- #
# geometry
# --------------------------------------------------------------------------- #
def _attrs(s: str) -> dict[str, str]:
    return dict(_ATTR_RE.findall(s))


def _area_size(secpr: str, position: str) -> tuple[int, int]:
    """(width, height) in HWPUNIT of the area the background fills, as displayed."""
    m = _PAGEPR_RE.search(secpr)
    if not m:
        raise WatermarkError("section has no hp:pagePr (page size unknown)")
    a = _attrs(m.group(1))
    w, h = int(a.get("width", 59528)), int(a.get("height", 84186))
    # OWPML: WIDELY = portrait as stored (Hangul's default), NARROWLY = turned sideways.
    if a.get("landscape") == "NARROWLY":
        w, h = h, w
    if position == "page":
        mm = _MARGIN_RE.search(m.group(2))
        if mm:
            g = {k: int(v) for k, v in _attrs(mm.group(1)).items() if v.lstrip("-").isdigit()}
            w -= g.get("left", 0) + g.get("right", 0) + g.get("gutter", 0)
            h -= g.get("top", 0) + g.get("bottom", 0)
    if w <= 0 or h <= 0:
        raise WatermarkError("page area has no size")
    return w, h


def _canvas_px(size: tuple[int, int]) -> tuple[int, int]:
    return tuple(max(1, round(v / _HWPUNIT_PER_INCH * _DPI)) for v in size)  # type: ignore[return-value]


# --------------------------------------------------------------------------- #
# drawing (Pillow)
# --------------------------------------------------------------------------- #
def _pil():
    try:
        from PIL import Image, ImageColor, ImageDraw, ImageFont
    except ModuleNotFoundError as exc:
        raise WatermarkError(
            'watermark needs Pillow: pip install "hwp-agent[watermark]" '
            "(or: uv pip install pillow)"
        ) from exc
    return Image, ImageColor, ImageDraw, ImageFont


def _font_dirs() -> list[Path]:
    dirs: list[Path] = []
    if sys.platform == "win32":
        dirs.append(Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts")
        local = os.environ.get("LOCALAPPDATA")
        if local:
            dirs.append(Path(local) / "Microsoft" / "Windows" / "Fonts")
    elif sys.platform == "darwin":
        dirs += [Path.home() / "Library/Fonts", Path("/Library/Fonts"),
                 Path("/System/Library/Fonts"), Path("/System/Library/Fonts/Supplemental")]
    else:
        dirs += [Path.home() / ".local/share/fonts", Path.home() / ".fonts",
                 Path("/usr/local/share/fonts"), Path("/usr/share/fonts")]
    return [d for d in dirs if d.is_dir()]


def _font_files() -> list[Path]:
    files: list[Path] = []
    for d in _font_dirs():
        for p in d.rglob("*"):
            if p.suffix.lower() in (".ttf", ".otf", ".ttc"):
                files.append(p)
    return files


def _norm(s: str) -> str:
    return re.sub(r"[\s_\-]", "", s).lower()


def find_font(name: str | None) -> tuple[Path | None, list[str]]:
    """A font file for ``name`` (a path or a family name), else a Korean fallback.

    Returns ``(path, warnings)``; ``path`` is None if no usable font exists.
    """
    warnings: list[str] = []
    if name and Path(name).expanduser().is_file():
        return Path(name).expanduser(), warnings
    _, _, _, ImageFont = _pil()
    files = _font_files()

    def lookup(n: str) -> Path | None:
        keys = {_norm(n), *(_norm(a) for a in _FONT_ALIASES.get(n, ()))}
        for p in files:  # cheap pass: file name
            if _norm(p.stem) in keys:
                return p
        for p in files:  # family name inside the file
            try:
                fam = ImageFont.truetype(str(p), 10).getname()[0]
            except Exception:  # noqa: BLE001 - unreadable/odd font files are skipped
                continue
            if fam and _norm(fam) in keys:
                return p
        return None

    if name:
        hit = lookup(name)
        if hit:
            return hit, warnings
    for fb in _FALLBACK_FONTS:
        if fb == name:
            continue
        hit = lookup(fb)
        if hit:
            if name:
                warnings.append(f"font {name!r} not found; drew with {hit.name}")
            return hit, warnings
    return None, warnings


def _parse_color(color: str) -> tuple[int, int, int]:
    _, ImageColor, _, _ = _pil()
    try:
        return ImageColor.getrgb(color)[:3]
    except ValueError as exc:
        raise WatermarkError(f"bad color {color!r} (use #RRGGBB or a color name)") from exc


def _check_pct(name: str, v: float, lo: float = 0, hi: float = 100) -> None:
    if not lo <= v <= hi:
        raise WatermarkError(f"{name} must be within {lo:g}-{hi:g}, got {v:g}")


def render_text(
    text: str, area: tuple[int, int], *, font_path: Path, size_pt: float,
    color: tuple[int, int, int], angle: float, transparency: float,
) -> bytes:
    """PNG of ``text`` centred and rotated on a transparent canvas the shape of ``area``."""
    Image, _, ImageDraw, ImageFont = _pil()
    cw, ch = _canvas_px(area)
    px = max(1, round(size_pt / 72 * _DPI))
    font = ImageFont.truetype(str(font_path), px)
    lines = text.split("\n")
    probe = ImageDraw.Draw(Image.new("L", (1, 1)))
    box = probe.multiline_textbbox((0, 0), "\n".join(lines), font=font, align="center")
    box = [math.floor(box[0]), math.floor(box[1]), math.ceil(box[2]), math.ceil(box[3])]
    tw, th = box[2] - box[0], box[3] - box[1]
    pad = px // 4
    layer = Image.new("RGBA", (tw + 2 * pad, th + 2 * pad), (0, 0, 0, 0))
    ImageDraw.Draw(layer).multiline_text(
        (pad - box[0], pad - box[1]), "\n".join(lines), font=font,
        fill=(*color, 255), align="center",
    )
    # Hangul's angle is counter-clockwise-negative like the print dialog (-45° = ↗).
    layer = layer.rotate(-angle, resample=Image.BICUBIC, expand=True)
    return _place(_fade(layer, transparency), (cw, ch))


def render_image(
    src: Path, area: tuple[int, int], *, scale: float, angle: float, transparency: float,
) -> bytes:
    """PNG of the picture at ``scale``% of the area width, centred, rotated, faded."""
    Image, _, _, _ = _pil()
    cw, ch = _canvas_px(area)
    try:
        img = Image.open(src)
        img.load()
    except Exception as exc:  # noqa: BLE001
        raise WatermarkError(f"cannot read image {src}: {exc}") from exc
    img = img.convert("RGBA")
    w = max(1, round(cw * scale / 100))
    h = max(1, round(img.height * w / img.width))
    img = img.resize((w, h), Image.LANCZOS)
    if angle:
        img = img.rotate(-angle, resample=Image.BICUBIC, expand=True)
    return _place(_fade(img, transparency), (cw, ch))


def _fade(layer, transparency: float):
    """Scale the alpha channel last, so resampling cannot push it past the target."""
    if transparency:
        k = (100 - transparency) / 100
        layer.putalpha(layer.getchannel("A").point(lambda v: round(v * k)))
    return layer


def _bake_on_white(img):
    """Make every pixel either fully clear or fully opaque, as Hangul needs.

    Hangul does not draw a page-background picture whose pixels are partly transparent
    (verified 2026-12-11: semi-transparent RGBA → nothing shown; alpha 0/255 → shown).
    So partial alpha — the transparency and the anti-aliased edges — is baked into the
    colour by mixing it with white paper, and every inked pixel becomes opaque.
    """
    Image, _, _, _ = _pil()
    mask = img.getchannel("A").point(lambda v: 255 if v else 0)
    flat = Image.new("RGBA", img.size, (255, 255, 255, 255))
    flat.alpha_composite(img)
    flat.putalpha(mask)
    return flat


def _place(layer, canvas: tuple[int, int]) -> bytes:
    Image, _, _, _ = _pil()
    cw, ch = canvas
    if layer.width > cw or layer.height > ch:  # shrink to fit, keeping the proportions
        k = min(cw / layer.width, ch / layer.height)
        layer = layer.resize((max(1, int(layer.width * k)), max(1, int(layer.height * k))),
                             Image.LANCZOS)
    out = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    out.alpha_composite(layer, ((cw - layer.width) // 2, (ch - layer.height) // 2))
    out = _bake_on_white(out)
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# XML patching
# --------------------------------------------------------------------------- #
def _existing_backgrounds(header: str) -> set[str]:
    """borderFill ids whose fill paints something (a colour, gradient or picture)."""
    ids = set()
    for m in _BORDERFILL_RE.finditer(header):
        body = m.group(2)
        if "<hc:imgBrush" in body or "<hc:gradation" in body:
            ids.add(m.group(1))
            continue
        wb = re.search(r"<hc:winBrush\b([^>]*)/?>", body)
        if wb:
            a = _attrs(wb.group(1))
            face = a.get("faceColor", "none").lower()
            if face not in ("none", "#ffffff") or a.get("hatchStyle") not in (None, "NONE", "-1"):
                ids.add(m.group(1))
    return ids


def _fill_xml(ref: str, effect: str, bright: int, contrast: int) -> str:
    if effect == "watermark":
        bright, contrast = WATERMARK_BRIGHT, WATERMARK_CONTRAST
    return (
        '<hc:fillBrush><hc:imgBrush mode="TOTAL">'
        f'<hc:img binaryItemIDRef="{ref}" bright="{bright}" contrast="{contrast}" '
        f'effect="{_EFFECT_XML[effect]}" alpha="0"/>'
        "</hc:imgBrush></hc:fillBrush>"
    )


# What Hangul writes for a borderless page background (견본 6-2).
_PLAIN_BORDERS = (
    '<hh:slash type="NONE" Crooked="0" isCounter="0"/>'
    '<hh:backSlash type="NONE" Crooked="0" isCounter="0"/>'
    '<hh:leftBorder type="NONE" width="0.1 mm" color="#000000"/>'
    '<hh:rightBorder type="NONE" width="0.1 mm" color="#000000"/>'
    '<hh:topBorder type="NONE" width="0.1 mm" color="#000000"/>'
    '<hh:bottomBorder type="NONE" width="0.1 mm" color="#000000"/>'
    '<hh:diagonal type="SOLID" width="0.1 mm" color="#000000"/>'
)


def _borderfill_xml(bf_id: int, fill: str, base: str | None) -> str:
    """A borderFill with ``fill`` as its fill brush.

    ``base`` is the section's current page borderFill element, if any: its borders (and
    attributes) are kept and only the fill brush is swapped, so a page border survives.
    """
    if base is None:
        return (
            f'<hh:borderFill id="{bf_id}" threeD="0" shadow="0" centerLine="NONE" '
            f'breakCellSeparateLine="0">{_PLAIN_BORDERS}{fill}</hh:borderFill>'
        )
    xml = re.sub(r'(<hh:borderFill\b[^>]*\bid=")\d+(")', rf"\g<1>{bf_id}\g<2>", base, count=1)
    xml = re.sub(r"<hc:fillBrush\b.*?</hc:fillBrush>|<hc:fillBrush\b[^>]*/>", "", xml, flags=re.S)
    return xml.replace("</hh:borderFill>", fill + "</hh:borderFill>", 1)


def _borderfill_elements(header: str) -> dict[str, str]:
    return {
        m.group(1): m.group(0)
        for m in re.finditer(r'<hh:borderFill\b[^>]*\bid="(\d+)"[^>]*>.*?</hh:borderFill>',
                             header, re.S)
    }


def _both_fill(secpr: str) -> str | None:
    for m in _PBF_RE.finditer(secpr):
        a = _attrs(m.group(1))
        if a.get("type", "BOTH") == "BOTH":
            return a.get("borderFillIDRef")
    return None


def _add_borderfills(header: str, new: list[str]) -> str:
    m = _BORDERFILLS_RE.search(header)
    if not m:
        raise WatermarkError("header.xml has no hh:borderFills")
    open_tag, body, close = m.groups()
    count = len(_BORDERFILL_RE.findall(body)) + len(new)
    open_tag = re.sub(r'itemCnt="\d+"', f'itemCnt="{count}"', open_tag)
    return header[: m.start()] + open_tag + body + "".join(new) + close + header[m.end():]


def _next_bf_id(header: str) -> int:
    return max((int(i) for i, _ in _BORDERFILL_RE.findall(header)), default=0) + 1


def _next_image_id(hpf: str, names: list[str]) -> int:
    used = {int(n) for n in re.findall(r'id="image(\d+)"', hpf)}
    used |= {int(n) for x in names for n in re.findall(r"^BinData/image(\d+)\.", x)}
    return max(used, default=0) + 1


def _add_manifest_item(hpf: str, ref: str, href: str) -> str:
    item = f'<opf:item id="{ref}" href="{href}" media-type="image/png" isEmbeded="1"/>'
    m = re.search(r"<opf:manifest\b[^>]*>", hpf)
    if not m:
        raise WatermarkError("content.hpf has no opf:manifest")
    return hpf[: m.end()] + item + hpf[m.end():]


def _set_page_fill(secpr: str, bf_id: int, fill_area: str) -> str:
    """Point the BOTH pageBorderFill at ``bf_id`` (insert one if the section has none)."""
    found = False

    def sub(m: re.Match) -> str:
        nonlocal found
        attrs = m.group(1)
        if _attrs(attrs).get("type", "BOTH") != "BOTH":
            return m.group(0)
        found = True
        attrs = re.sub(r'borderFillIDRef="\d+"', f'borderFillIDRef="{bf_id}"', attrs)
        attrs = re.sub(r'fillArea="\w+"', f'fillArea="{fill_area}"', attrs)
        return f"<hp:pageBorderFill{attrs}{m.group(2)}>"

    secpr = _PBF_RE.sub(sub, secpr)
    if not found:
        pbf = (f'<hp:pageBorderFill type="BOTH" borderFillIDRef="{bf_id}" textBorder="PAPER" '
               f'headerInside="0" footerInside="0" fillArea="{fill_area}">'
               '<hp:offset left="1417" right="1417" top="1417" bottom="1417"/>'
               "</hp:pageBorderFill>")
        secpr = secpr.replace("</hp:secPr>", pbf + "</hp:secPr>", 1)
    return secpr


_MASTER_REF_RE = re.compile(r'<hp:masterPage\s+idRef="([^"]+)"')
_PIC_SZ_RE = re.compile(r'<hp:pic\b.*?<hp:sz\s+width="(\d+)"[^>]*?height="(\d+)"', re.S)


def _covering_masters(secpr: str, area: tuple[int, int], hpf: str,
                      read: dict[str, str]) -> list[str]:
    """Master pages (바탕쪽) of the section holding a picture about as big as the paper.

    Such a picture sits above the page background, so it hides the watermark (the JRI
    report template's master pages are full-page JPEGs, for one).
    """
    hits = []
    for ref in _MASTER_REF_RE.findall(secpr):
        m = re.search(rf'<opf:item\s+id="{re.escape(ref)}"\s+href="([^"]+)"', hpf)
        xml = read.get(m.group(1), "") if m else ""
        for w, h in _PIC_SZ_RE.findall(xml):
            if int(w) * int(h) >= 0.8 * area[0] * area[1]:
                hits.append(ref)
                break
    return hits


def _section_fills(secpr: str) -> list[str]:
    return [_attrs(m.group(1)).get("borderFillIDRef", "") for m in _PBF_RE.finditer(secpr)]


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #
def add_watermark(
    src: str | Path,
    output: str | Path,
    *,
    text: str | None = None,
    image: str | Path | None = None,
    font: str | None = None,
    size: float = DEFAULT_SIZE_PT,
    color: str = "#000000",
    angle: float | None = None,
    transparency: float | None = None,
    scale: float = DEFAULT_IMAGE_SCALE,
    effect: str = "watermark",
    brightness: int = 0,
    contrast: int = 0,
    position: str = "paper",
    force: bool = False,
) -> WatermarkResult:
    """Add a text or picture watermark to every section of ``src`` and write ``output``.

    Exactly one of ``text`` / ``image``. ``transparency`` (percent) defaults to
    50 for text (Hangul's print dialog) and 0 for a picture (the
    워터마크 효과 alone fades it, as Hangul's 쪽 배경 does); ``angle`` defaults to -45° for
    text and 0 for a picture. ``effect="watermark"`` applies
    Hangul's 워터마크 효과 (``brightness``/``contrast`` are then ignored). A section
    that already has a page background is refused unless ``force``.
    """
    if (text is None) == (image is None):
        raise WatermarkError("give exactly one of text or image")
    if text is not None and not text.strip():
        raise WatermarkError("watermark text is empty")
    if effect not in EFFECTS:
        raise WatermarkError(f"effect must be one of {', '.join(EFFECTS)}")
    if position not in POSITIONS:
        raise WatermarkError(f"position must be one of {', '.join(POSITIONS)}")
    kind = "text" if text is not None else "image"
    if angle is None:
        angle = DEFAULT_ANGLE if kind == "text" else 0.0
    if transparency is None:
        transparency = (
            0 if effect == "watermark"
            else DEFAULT_TEXT_TRANSPARENCY if kind == "text" else DEFAULT_IMAGE_TRANSPARENCY
        )
    _check_pct("transparency", transparency, 0, 99)
    _check_pct("brightness", brightness, -100, 100)
    _check_pct("contrast", contrast, -100, 100)
    if size <= 0:
        raise WatermarkError("size must be positive")
    if not 0 < scale <= 100:
        raise WatermarkError("scale must be within 0-100 (percent of the page width)")
    if image is not None and not Path(image).is_file():
        raise WatermarkError(f"image not found: {image}")

    src, output = Path(src), Path(output)
    result = WatermarkResult(output=output, kind=kind)
    if effect == "watermark" and transparency >= 30:
        result.warnings.append(
            f"transparency {transparency:g}% on top of the 워터마크 효과 may fade the "
            "watermark to white; lower it, or use --effect none"
        )
    rgb = _parse_color(color) if kind == "text" else (0, 0, 0)
    font_path: Path | None = None
    if kind == "text":
        font_path, warns = find_font(font or DEFAULT_FONT)
        result.warnings += warns
        if font_path is None:
            raise WatermarkError("no Korean font found; pass --font <path to .ttf/.otf>")
        result.font = font_path.name

    with zipfile.ZipFile(src) as zin:
        names = zin.namelist()
        sections = sorted(
            (int(m.group(1)), n) for n in names if (m := _SECTION_RE.match(n))
        )
        if not sections:
            raise WatermarkError("no Contents/section*.xml — not an HWPX document?")
        header = _read_text(zin, "Contents/header.xml")
        hpf = _read_text(zin, "Contents/content.hpf")
        texts = {n: _read_text(zin, n) for _, n in sections}
        masters = {n: _read_text(zin, n) for n in names if "masterpage" in n.lower()}

    backgrounds = _existing_backgrounds(header)
    bf_next = _next_bf_id(header)
    img_next = _next_image_id(hpf, names)
    new_bfs: list[str] = []
    new_parts: dict[str, bytes] = {}
    pictures: dict[tuple[int, int], str] = {}  # one picture per area size
    made: dict[tuple[str, str | None], int] = {}  # (picture, base borderFill) → new id
    elements = _borderfill_elements(header)
    blocked: list[int] = []

    for idx, name in sections:
        xml = texts[name]
        m = _SECPR_RE.search(xml)
        if not m:
            continue  # a section without its own secPr inherits nothing we can set
        secpr = m.group(0)
        if any(f in backgrounds for f in _section_fills(secpr)):
            if not force:
                blocked.append(idx)
                continue
            result.replaced.append(idx)
        area = _area_size(secpr, position)
        covered = _covering_masters(secpr, _area_size(secpr, "paper"), hpf, masters)
        if covered:
            result.warnings.append(
                f"section {idx}: master page(s) {', '.join(covered)} (바탕쪽) hold a "
                "page-sized picture that sits above the page background and will hide "
                "the watermark"
            )
        if area not in pictures:
            ref = f"image{img_next}"
            img_next += 1
            png = (
                render_text(text, area, font_path=font_path, size_pt=size, color=rgb,  # type: ignore[arg-type]
                            angle=angle, transparency=transparency)
                if kind == "text"
                else render_image(Path(image), area, scale=scale, angle=angle,  # type: ignore[arg-type]
                                  transparency=transparency)
            )
            href = f"BinData/{ref}.png"
            new_parts[href] = png
            hpf = _add_manifest_item(hpf, ref, href)
            pictures[area] = ref
            result.images.append(href)
        ref = pictures[area]
        base_id = _both_fill(secpr)
        base = elements.get(base_id) if base_id else None
        key = (ref, base_id if base is not None else None)
        if key not in made:
            fill = _fill_xml(ref, effect, brightness, contrast)
            new_bfs.append(_borderfill_xml(bf_next, fill, base))
            made[key] = bf_next
            bf_next += 1
        new_secpr = _set_page_fill(secpr, made[key], _FILL_AREA[position])
        texts[name] = xml[: m.start()] + new_secpr + xml[m.end():]
        result.sections.append(idx)

    if blocked:
        raise WatermarkError(
            f"section(s) {', '.join(map(str, blocked))} already have a page background "
            "(쪽 배경); a watermark would replace it — pass --force to overwrite"
        )
    if not result.sections:
        raise WatermarkError("no section with a page definition (hp:secPr) found")

    overrides = {"Contents/header.xml": _add_borderfills(header, new_bfs).encode("utf-8"),
                 "Contents/content.hpf": hpf.encode("utf-8")}
    for _, name in sections:
        overrides[name] = texts[name].encode("utf-8")
    _write(src, output, overrides, new_parts)
    return result


def _write(src: Path, dst: Path, overrides: dict[str, bytes], new_parts: dict[str, bytes]) -> None:
    """Container-preserving rewrite (see ``container``) that also adds new BinData parts.

    New pictures go right before ``Contents/header.xml``, where Hangul puts BinData,
    stored uncompressed like Hangul's own.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(tmp, "w") as zout:
        pending = dict(new_parts)
        for info in zin.infolist():
            if pending and info.filename == "Contents/header.xml":
                _flush(zout, info, pending)
            data = overrides.get(info.filename)
            zout.writestr(info, zin.read(info.filename) if data is None else data)
        if pending:
            _flush(zout, None, pending)
    os.replace(tmp, dst)


def _flush(zout: zipfile.ZipFile, like: zipfile.ZipInfo | None, parts: dict[str, bytes]) -> None:
    for name, data in parts.items():
        zi = zipfile.ZipInfo(name, date_time=like.date_time if like else (1980, 1, 1, 0, 0, 0))
        zi.compress_type = zipfile.ZIP_STORED
        zout.writestr(zi, data)
    parts.clear()

