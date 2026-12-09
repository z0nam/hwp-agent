"""#141 — ``--seed``/``--now``: the same input written twice gives the same bytes."""

from __future__ import annotations

import json
import struct
import zipfile
import zlib
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from hwp_agent.cli.main import main
from hwp_agent.ops import determinism as det

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "examples" / "정책과제-template.hwpx"
REPRO = ["--seed", "7", "--now", "2026-01-01T09:00:00+09:00"]

BODY = """# Ⅰ. 서론

## 1. 배경

본문 문단입니다. 링크 [예시](https://example.com) 와 수식 $a^2+b^2=c^2$ 이 있습니다.[^1]

* 첫째 항목입니다

<표 1> 가상 표

| 구분 | 값 |
|---|---|
| 가 | 1 |

자료: 가상 자료

<그림 1> 가상 그림

![가상 그림](fig.png)

자료: 가상 자료

[^1]: 각주 내용입니다.
"""


def _png(w: int = 40, h: int = 30) -> bytes:
    raw = b"".join(b"\x00" + bytes([200, 100, 50]) * w for _ in range(h))

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


@pytest.fixture
def src(tmp_path: Path) -> Path:
    (tmp_path / "fig.png").write_bytes(_png())
    md = tmp_path / "body.md"
    md.write_text(BODY, encoding="utf-8")
    return md


def _write(md: Path, out: Path, *extra: str) -> bytes:
    assert main(["write", str(md), "-o", str(out), *extra]) == 0
    return out.read_bytes()


def test_write_twice_with_seed_and_now_is_byte_identical(src: Path, tmp_path: Path) -> None:
    a = _write(src, tmp_path / "a.hwpx", *REPRO)
    b = _write(src, tmp_path / "b.hwpx", *REPRO)
    assert a == b
    with zipfile.ZipFile(tmp_path / "a.hwpx") as z:
        fp = json.loads(z.read("META-INF/hwpagent.sha256"))
        assert fp["written_at"] == "2026-01-01T09:00:00"
        assert {i.date_time for i in z.infolist() if i.filename != "mimetype"} == {
            (2026, 1, 1, 9, 0, 0)
        }
        assert "2026-01-01T00:00:00Z" in z.read("Contents/content.hpf").decode()


def test_another_seed_gives_other_ids(src: Path, tmp_path: Path) -> None:
    a = _write(src, tmp_path / "a.hwpx", *REPRO)
    b = _write(src, tmp_path / "b.hwpx", "--seed", "8", "--now", REPRO[3])
    assert a != b


@pytest.mark.skipif(not GOLDEN.is_file(), reason="golden template absent")
def test_build_golden_twice_is_byte_identical(src: Path, tmp_path: Path) -> None:
    (tmp_path / "s.md").write_text("요약문 가상 내용입니다\n", encoding="utf-8")
    (tmp_path / "r.md").write_text("**국내 문헌**\n\n홍길동 (2021). 제목.\n", encoding="utf-8")
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({
        "template": str(GOLDEN), "output": "out.hwpx",
        "parts": {"summary": "s.md", "body": src.name, "references": "r.md"},
    }), encoding="utf-8")
    outs = []
    for name in ("a.hwpx", "b.hwpx"):
        assert main(["build", str(manifest), "-o", str(tmp_path / name), *REPRO]) == 0
        outs.append((tmp_path / name).read_bytes())
    assert outs[0] == outs[1]


def test_inactive_by_default() -> None:
    assert det.open_kwargs() == {}
    assert det.zip_date_time() is None
    assert abs(det.utc_now() - datetime.now(UTC)) < timedelta(minutes=1)


def test_block_scopes_the_state() -> None:
    now = datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone(timedelta(hours=9)))
    with det.deterministic(seed=1, now=now):
        first = det.open_kwargs()
        second = det.open_kwargs()
        assert first["now"] == now and first["seed"] != second["seed"]
        assert det.utc_now() == datetime(2026, 3, 3, 20, 6, 7, tzinfo=UTC)
        assert det.local_now() == datetime(2026, 3, 4, 5, 6, 7)
        assert det.zip_date_time() == (2026, 3, 4, 5, 6, 7)
        ids = [det.randint(0, 2**31) for _ in range(3)]
    with det.deterministic(seed=1, now=now):
        det.open_kwargs(), det.open_kwargs()
        assert [det.randint(0, 2**31) for _ in range(3)] == ids
    assert det.open_kwargs() == {}


def test_parse_now_accepts_z_and_dates() -> None:
    assert det.parse_now("2026-01-01T00:00:00Z") == datetime(2026, 1, 1, tzinfo=UTC)
    assert det.parse_now("2026-01-01") == datetime(2026, 1, 1)


def test_bad_now_is_a_usage_error(src: Path, tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        main(["write", str(src), "-o", str(tmp_path / "x.hwpx"), "--now", "어제"])
