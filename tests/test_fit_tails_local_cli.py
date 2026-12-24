"""#72: fit tails/pages re-save the HWPX through this PC's Hangul first.

Order: ``hwp2pdf-cli --resave-hwpx`` (this PC) → hwp2pdf server → rhwp. The CLI
is used only when its ``--help`` lists ``--resave-hwpx`` (z0nam/hwp2pdf#14); an
older CLI leaves the server path as it was. A Hangul open on this PC (busy) is
never disturbed: noted, and the server is tried next.

The CLI is a fake executable mimicking hwp2pdf: ``--help``; ``<x>.hwpx
--resave-hwpx`` copies a prepared "Hangul re-save" to ``<x>.resaved.hwpx``;
``FAKE_H2P_MODE=running`` refuses like a running Hangul.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from conftest import resave_with_linesegs
from hwp_agent.ops.fit_tails import (
    HangulResaver,
    detect_tail_fits_with_engine,
    engine_label,
    usable_hwp2pdf,
)
from hwp_agent.render.local_hwp2pdf import LocalHwp2PdfBackend

SAMPLE = Path(__file__).parent / "data" / "tail_fit_sample.hwpx"

FAKE_CLI = '''\
import json, os, shutil, sys
from pathlib import Path
args = sys.argv[1:]
calls = os.environ["FAKE_H2P_CALLS"]
with open(calls, "a", encoding="utf-8") as f:
    f.write(json.dumps(args) + "\\n")
if "--help" in args:
    print("usage: hwp2pdf [-h] [--pdf] [--docx] [--hwpx]"
          + ("" if os.environ.get("FAKE_H2P_OLD") else " [--resave-hwpx]"))
    sys.exit(0)
if os.environ.get("FAKE_H2P_MODE") == "running":
    print("ERROR: HWP is already running. Close it first, or run with --kill-hwp / "
          "--allow-running-hwp. Detected: PID 4242", file=sys.stderr)
    sys.exit(1)
target = Path(args[0])
if "--resave-hwpx" in args and target.suffix == ".hwpx":
    shutil.copyfile(os.environ["FAKE_H2P_RESAVED"], target.with_name(target.stem + ".resaved.hwpx"))
elif "--hwpx" in args and target.suffix == ".hwp":
    shutil.copyfile(os.environ["FAKE_H2P_RESAVED"], target.with_suffix(".hwpx"))
else:
    print("ERROR: 선택한 입력에 적용할 출력 형식이 없습니다.", file=sys.stderr)
    sys.exit(1)
print("변환 완료")
'''


@pytest.fixture
def fake_cli(tmp_path: Path, monkeypatch) -> Path:
    exe = tmp_path / "bin" / "hwp2pdf-cli"
    exe.parent.mkdir()
    if os.name == "nt":
        script = exe.with_suffix(".py")
        script.write_text(FAKE_CLI, encoding="utf-8")
        exe = exe.with_suffix(".cmd")
        exe.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        exe.write_text(f"#!{sys.executable}\n{FAKE_CLI}", encoding="utf-8")
        exe.chmod(0o755)
    resaved = tmp_path / "hangul-resaved.hwpx"
    resaved.write_bytes(resave_with_linesegs(SAMPLE.read_bytes()))
    monkeypatch.setenv("HWP2PDF_CLI", str(exe))
    monkeypatch.setenv("FAKE_H2P_CALLS", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("FAKE_H2P_RESAVED", str(resaved))
    monkeypatch.setattr("hwp_agent.render.local_hwp2pdf._is_windows", lambda: True)
    monkeypatch.setattr("hwp_agent.render.local_hwp2pdf._resave_support", {})
    return exe


def _calls(tmp_path: Path) -> list[list[str]]:
    path = tmp_path / "calls.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _conversions(tmp_path: Path) -> list[list[str]]:
    return [c for c in _calls(tmp_path) if "--help" not in c]


def test_this_pcs_hangul_comes_first(tmp_path, fake_cli, fake_hwp2pdf, no_rhwp) -> None:
    det = detect_tail_fits_with_engine(SAMPLE, max_chars=4)

    assert det.engine == "hwp2pdf" and det.resaved_by == "이 PC의 한글"
    assert det.engine_label.startswith("한글 조판(이 PC의 한글로 다시 저장한 HWPX)")
    assert det.candidates
    (conv,) = _conversions(tmp_path)
    assert "--resave-hwpx" in conv and Path(conv[0]).name == "doc.hwpx"
    assert fake_hwp2pdf.run_payloads == []  # the server was never asked
    assert det.notes == []


def test_old_cli_leaves_the_server_path_as_before(
    tmp_path, fake_cli, fake_hwp2pdf, no_rhwp, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_H2P_OLD", "1")
    det = detect_tail_fits_with_engine(SAMPLE, max_chars=4)

    assert det.engine == "hwp2pdf" and det.resaved_by == "hwp2pdf 서버의 한글"
    assert any("구버전" in n and "--resave-hwpx" in n for n in det.notes)
    assert _conversions(tmp_path) == []  # an old CLI is never run on HWPX
    assert [p["output_format"] for p in fake_hwp2pdf.run_payloads] == ["HWPX"]


def test_hangul_open_on_this_pc_moves_on_to_the_server(
    tmp_path, fake_cli, fake_hwp2pdf, no_rhwp, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_H2P_MODE", "running")
    det = detect_tail_fits_with_engine(SAMPLE, max_chars=4)

    assert det.engine == "hwp2pdf" and det.resaved_by == "hwp2pdf 서버의 한글"
    assert any("이 PC의 한글" in n and "한글이 실행 중" in n for n in det.notes)
    assert [p["output_format"] for p in fake_hwp2pdf.run_payloads] == ["HWPX"]


def test_hangul_open_here_and_on_the_server_is_no_engine_without_rhwp(
    tmp_path, fake_cli, fake_hwp2pdf, no_rhwp, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_H2P_MODE", "running")
    fake_hwp2pdf.hwp_running = ["777"]
    det = detect_tail_fits_with_engine(SAMPLE, max_chars=4)

    assert det.engine == "none" and det.candidates == []
    assert any("이 PC의 한글" in n for n in det.notes)
    assert any("한글이 실행 중" in n and "hwp2pdf 미사용" in n for n in det.notes)
    assert fake_hwp2pdf.run_payloads == []


def test_local_only_without_a_server(tmp_path, fake_cli, no_rhwp) -> None:
    det = detect_tail_fits_with_engine(SAMPLE, max_chars=4)
    assert det.engine == "hwp2pdf" and det.resaved_by == "이 PC의 한글"


def test_use_hwp2pdf_false_skips_the_local_cli_too(tmp_path, fake_cli, no_rhwp) -> None:
    det = detect_tail_fits_with_engine(SAMPLE, max_chars=4, use_hwp2pdf=False)
    assert det.engine == "none"
    assert _calls(tmp_path) == []


def test_a_failed_local_resave_is_not_retried(
    tmp_path, fake_cli, fake_hwp2pdf, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_H2P_MODE", "running")
    notes: list[str] = []
    resaver = usable_hwp2pdf(None, True, notes)
    assert isinstance(resaver, HangulResaver)
    for i in range(2):
        resaver.convert(SAMPLE, tmp_path / f"out{i}.hwpx", "hwpx")
    assert len(_conversions(tmp_path)) == 1
    assert len([n for n in notes if "이 PC의 한글" in n]) == 1
    assert resaver.used == ["hwp2pdf"]


def test_backend_resave_flags(tmp_path, fake_cli) -> None:
    be = LocalHwp2PdfBackend()
    assert be.resave_status().usable
    out = tmp_path / "re.hwpx"
    assert be.render(SAMPLE, out, fmt="hwpx").ok and out.is_file()
    hwp = tmp_path / "legacy.hwp"
    hwp.write_bytes(b"HWP Document File")
    assert be.render(hwp, tmp_path / "legacy.hwpx", fmt="hwpx").ok
    flags = [c[1] for c in _conversions(tmp_path)]
    assert flags == ["--resave-hwpx", "--hwpx"]
    assert "hwpx" not in be.formats  # not a render-chain output format


def test_backend_old_cli_refuses_hwpx_resave(tmp_path, fake_cli, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_H2P_OLD", "1")
    be = LocalHwp2PdfBackend()
    st = be.resave_status()
    assert not st.usable and "구버전" in st.reason
    result = be.render(SAMPLE, tmp_path / "re.hwpx", fmt="hwpx")
    assert not result.ok and "구버전" in result.stderr
    assert be.status().usable  # PDF/DOCX are unaffected
    # --help is probed once per CLI
    be.resave_status()
    assert len([c for c in _calls(tmp_path) if "--help" in c]) == 1


def test_labels() -> None:
    assert engine_label("hwp2pdf", "이 PC의 한글") == "한글 조판(이 PC의 한글로 다시 저장한 HWPX)"
    assert engine_label("hwp2pdf") == "한글 조판(다시 저장한 HWPX)"
    assert "추정" in engine_label("rhwp") and "한글과 다를 수 있음" in engine_label("rhwp")
