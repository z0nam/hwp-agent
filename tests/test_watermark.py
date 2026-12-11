"""`hwp-agent watermark` — text / picture watermark as each section's page background (#6)."""

from __future__ import annotations

import io
import json
import re
import zipfile
from pathlib import Path

import pytest

_PAGE_RE = re.compile(r'<hp:pagePr[^>]*width="(\d+)" height="(\d+)"')

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from hwp_agent import mcp_server  # noqa: E402
from hwp_agent.cli.main import main  # noqa: E402
from hwp_agent.ops.watermark import (  # noqa: E402
    WatermarkError,
    add_watermark,
    find_font,
)

FIXTURES = Path(__file__).parent / "fixtures"
SAMPLE = FIXTURES / "sample_hwpx.hwpx"

_FONT, _ = find_font(None)
needs_font = pytest.mark.skipif(_FONT is None, reason="no Korean font on this machine")


def _pixels(img) -> list:
    """Every pixel (Pillow 14 drops getdata for get_flattened_data)."""
    get = getattr(img, "get_flattened_data", None) or img.getdata
    return list(get())


def _parts(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as z:
        return {n: z.read(n) for n in z.namelist()}


def _picture(tmp_path: Path) -> Path:
    p = tmp_path / "logo.png"
    Image.new("RGB", (40, 20), (30, 80, 160)).save(p)
    return p


def _sections(parts: dict[str, bytes]) -> list[str]:
    return sorted(n for n in parts if re.match(r"Contents/section\d+\.xml$", n))


def _both_fill(xml: str) -> str:
    m = re.search(r'<hp:pageBorderFill type="BOTH" borderFillIDRef="(\d+)"', xml)
    assert m
    return m.group(1)


def _borderfill(header: str, bf_id: str) -> str:
    m = re.search(rf'<hh:borderFill id="{bf_id}"[^>]*>(.*?)</hh:borderFill>', header, re.S)
    assert m, bf_id
    return m.group(1)


@needs_font
def test_text_watermark_sets_every_section_page_background(tmp_path: Path) -> None:
    out = tmp_path / "out.hwpx"
    res = add_watermark(SAMPLE, out, text="대외비")
    before, after = _parts(SAMPLE), _parts(out)

    # one new picture, registered in the manifest, stored before header.xml like Hangul
    new = sorted(set(after) - set(before))
    assert new == res.images == ["BinData/image10.png"]
    names = list(after)
    assert names.index("BinData/image10.png") < names.index("Contents/header.xml")
    hpf = after["Contents/content.hpf"].decode()
    assert '<opf:item id="image10" href="BinData/image10.png" media-type="image/png"' in hpf

    # every section's BOTH page fill points at one new borderFill holding the picture
    header = after["Contents/header.xml"].decode()
    secs = _sections(after)
    assert res.sections == list(range(len(secs)))
    ids = {_both_fill(after[s].decode()) for s in secs}
    assert len(ids) == 1
    body = _borderfill(header, ids.pop())
    assert '<hc:imgBrush mode="TOTAL">' in body
    assert 'binaryItemIDRef="image10" bright="70" contrast="-50" effect="REAL_PIC"' in body
    n = len(re.findall(r"<hh:borderFill\b", header))
    assert f'<hh:borderFills itemCnt="{n}">' in header

    # EVEN/ODD fills and every part we did not mean to touch stay as they were
    for s in secs:
        assert re.findall(r'type="(?:EVEN|ODD)" borderFillIDRef="\d+"', after[s].decode()) == \
            re.findall(r'type="(?:EVEN|ODD)" borderFillIDRef="\d+"', before[s].decode())
    touched = {"Contents/header.xml", "Contents/content.hpf", *secs}
    for name, data in before.items():
        if name not in touched:
            assert after[name] == data, name

    # the picture has the paper's proportions (A4) and is mostly transparent
    img = Image.open(io.BytesIO(after["BinData/image10.png"]))
    assert img.mode == "RGBA"
    sec0 = after["Contents/section0.xml"].decode()
    w, h = (int(v) for v in _PAGE_RE.search(sec0).groups())
    assert abs(img.width / img.height - w / h) < 0.005
    # Hangul skips partly transparent background pixels: alpha is 0 or 255 only. With the
    # 워터마크 효과 the default transparency is 0, so the ink stays black (the effect fades it).
    assert set(_pixels(img.getchannel("A"))) == {0, 255}
    assert min(p[0] for p in _pixels(img) if p[3]) == 0
    assert not any("fade the watermark" in w for w in res.warnings)


@needs_font
def test_text_transparency_is_baked_toward_white(tmp_path: Path) -> None:
    res = add_watermark(SAMPLE, tmp_path / "o.hwpx", text="대외비", effect="none")
    img = Image.open(io.BytesIO(_parts(tmp_path / "o.hwpx")[res.images[0]]))
    assert set(_pixels(img.getchannel("A"))) == {0, 255}
    assert 120 <= min(p[0] for p in _pixels(img) if p[3]) <= 135  # 50%: mid-grey
    loud = add_watermark(SAMPLE, tmp_path / "l.hwpx", text="대외비", transparency=50)
    assert any("fade the watermark to white" in w for w in loud.warnings)


def test_picture_watermark_effect_and_transparency(tmp_path: Path) -> None:
    out = tmp_path / "out.hwpx"
    res = add_watermark(SAMPLE, out, image=_picture(tmp_path), effect="gray",
                        brightness=10, contrast=-20, transparency=0, scale=50)
    after = _parts(out)
    header = after["Contents/header.xml"].decode()
    body = _borderfill(header, _both_fill(after["Contents/section0.xml"].decode()))
    assert 'bright="10" contrast="-20" effect="GRAY_SCALE"' in body
    img = Image.open(io.BytesIO(after[res.images[0]]))
    box = img.getchannel("A").getbbox()
    assert box is not None
    assert abs((box[2] - box[0]) / img.width - 0.5) < 0.01  # half the page wide, centred
    assert abs((box[0] + box[2]) / 2 - img.width / 2) <= 1
    assert set(_pixels(img.getchannel("A"))) == {0, 255}
    assert (30, 80, 160, 255) in set(_pixels(img))  # no transparency: colour kept as is

    faded = add_watermark(SAMPLE, tmp_path / "f.hwpx", image=_picture(tmp_path),
                          transparency=50)
    px = set(_pixels(Image.open(io.BytesIO(_parts(tmp_path / "f.hwpx")[faded.images[0]]))))
    ink = [p for p in px if p[3]]
    assert len(ink) == 1  # halfway to white: (30+255)/2, (80+255)/2, (160+255)/2
    assert all(abs(a - b) <= 1 for a, b in zip(ink[0], (142, 167, 207, 255), strict=True))


def test_existing_page_background_is_refused_unless_forced(tmp_path: Path) -> None:
    once = tmp_path / "once.hwpx"
    add_watermark(SAMPLE, once, image=_picture(tmp_path))
    with pytest.raises(WatermarkError, match="already have a page background"):
        add_watermark(once, tmp_path / "twice.hwpx", image=_picture(tmp_path))
    assert not (tmp_path / "twice.hwpx").exists()
    res = add_watermark(once, tmp_path / "twice.hwpx", image=_picture(tmp_path), force=True)
    assert res.replaced == res.sections and res.images == ["BinData/image11.png"]


@pytest.mark.parametrize(
    "kwargs, msg",
    [
        ({}, "exactly one"),
        ({"text": "a", "image": "x.png"}, "exactly one"),
        ({"text": "  "}, "empty"),
        ({"image": "missing.png"}, "not found"),
        ({"text": "a", "transparency": 100}, "transparency"),
        ({"text": "a", "effect": "sepia"}, "effect"),
        ({"text": "a", "position": "margin"}, "position"),
        ({"text": "a", "scale": 0}, "scale"),
        ({"text": "a", "color": "not-a-color"}, "color"),
    ],
)
def test_bad_input_is_refused(tmp_path: Path, kwargs: dict, msg: str) -> None:
    if "color" in kwargs and _FONT is None:
        pytest.skip("no Korean font on this machine")
    with pytest.raises(WatermarkError, match=msg):
        add_watermark(SAMPLE, tmp_path / "o.hwpx", **kwargs)


def test_page_position_uses_the_area_inside_the_margins(tmp_path: Path) -> None:
    out = tmp_path / "out.hwpx"
    res = add_watermark(SAMPLE, out, image=_picture(tmp_path), position="page")
    after = _parts(out)
    sec = after["Contents/section0.xml"].decode()
    assert re.search(r'type="BOTH" borderFillIDRef="\d+"[^>]*fillArea="PAGE"', sec)
    img = Image.open(io.BytesIO(after[res.images[0]]))
    w, h = (int(v) for v in _PAGE_RE.search(sec).groups())
    assert img.width / img.height != pytest.approx(w / h, abs=0.005)


@needs_font
def test_cli(tmp_path: Path, capsys) -> None:
    out = tmp_path / "out.hwpx"
    rc = main(["watermark", str(SAMPLE), "--text", "대외\\n비", "-o", str(out), "--json"])
    assert rc == 0
    res = json.loads(capsys.readouterr().out)
    assert res["kind"] == "text" and res["images"] == ["BinData/image10.png"]
    assert main(["watermark", str(out), "--text", "x", "-o", str(tmp_path / "b.hwpx")]) == 2
    assert "--force" in capsys.readouterr().err


def test_mcp_tool(tmp_path: Path) -> None:
    out = tmp_path / "out.hwpx"
    res = json.loads(mcp_server.add_watermark(str(SAMPLE), str(out), image=str(_picture(tmp_path))))
    assert res["kind"] == "image" and out.is_file()
    bad = json.loads(mcp_server.add_watermark(str(out), str(tmp_path / "b.hwpx"),
                                              image=str(_picture(tmp_path))))
    assert "already have a page background" in bad["error"]


def _cli_dests() -> set[str]:
    import argparse

    from hwp_agent.cli.main import build_parser

    for a in build_parser()._actions:
        if isinstance(a, argparse._SubParsersAction):
            return {x.dest for x in a.choices["watermark"]._actions
                    if not isinstance(x, argparse._HelpAction)}
    raise AssertionError


def test_mcp_and_rest_cover_every_cli_option() -> None:
    import inspect

    cli = _cli_dests() - {"input", "json"}  # MCP takes `path`, always returns JSON
    params = set(inspect.signature(mcp_server.add_watermark).parameters)
    assert cli - params == set()
    pytest.importorskip("fastapi")
    pytest.importorskip("multipart")
    from hwp_agent.server.app import create_app

    route = next(r for r in create_app().routes if getattr(r, "path", "") == "/api/watermark")
    fields = {p.name for p in route.dependant.body_params}
    assert cli - fields == {"output"}  # REST returns the file as the body


def test_rest_endpoint(tmp_path: Path) -> None:
    pytest.importorskip("fastapi")
    pytest.importorskip("multipart")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from hwp_agent.server.app import create_app

    client = TestClient(create_app())
    files = {
        "file": ("doc.hwpx", SAMPLE.read_bytes(), "application/octet-stream"),
        "image": ("logo.png", _picture(tmp_path).read_bytes(), "image/png"),
    }
    r = client.post("/api/watermark", files=files, data={"scale": "40"})
    assert r.status_code == 200, r.text
    out = tmp_path / "out.hwpx"
    out.write_bytes(r.content)
    assert "BinData/image10.png" in _parts(out)
    again = client.post("/api/watermark", files={
        "file": ("doc.hwpx", out.read_bytes(), "application/octet-stream"),
        "image": ("logo.png", _picture(tmp_path).read_bytes(), "image/png"),
    })
    assert again.status_code == 422
    path_font = client.post("/api/watermark", files={"file": files["file"]},
                            data={"text": "x", "font": "/etc/passwd"})
    assert path_font.status_code == 422


def test_warns_when_a_master_page_picture_covers_the_background(tmp_path: Path) -> None:
    # the sample's master pages (바탕쪽) are full-page JPEGs above the page background
    res = add_watermark(SAMPLE, tmp_path / "o.hwpx", image=_picture(tmp_path))
    hidden = [w for w in res.warnings if "will hide the watermark" in w]
    assert hidden and all("바탕쪽" in w for w in hidden)


def test_page_border_is_kept(tmp_path: Path) -> None:
    # a red page border on the borderFill the sections point at must survive (Codex P2)
    src = tmp_path / "bordered.hwpx"
    parts = _parts(SAMPLE)
    header = parts["Contents/header.xml"].decode()
    m = re.search(r'<hh:borderFill id="1"[^>]*>.*?</hh:borderFill>', header, re.S)
    red = re.sub(r'<hh:(left|right|top|bottom)Border type="NONE" width="[^"]*" color="[^"]*"',
                 r'<hh:\1Border type="SOLID" width="0.4 mm" color="#FF0000"', m.group(0))
    assert red != m.group(0)
    parts["Contents/header.xml"] = header.replace(m.group(0), red).encode()
    with zipfile.ZipFile(SAMPLE) as zin, zipfile.ZipFile(src, "w") as zout:
        for info in zin.infolist():
            zout.writestr(info, parts[info.filename])

    out = tmp_path / "out.hwpx"
    res = add_watermark(src, out, image=_picture(tmp_path))
    assert res.replaced == []
    after = _parts(out)
    head = after["Contents/header.xml"].decode()
    body = _borderfill(head, _both_fill(after["Contents/section0.xml"].decode()))
    assert body.count('type="SOLID" width="0.4 mm" color="#FF0000"') == 4
    assert body.count("<hc:fillBrush>") == 1 and "<hc:imgBrush" in body
    assert red in head  # the original definition is untouched (cells may share it)
