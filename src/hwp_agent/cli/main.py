"""Command-line entry point: ``hwp-agent``."""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from .. import __version__
from ..convert import Hwp2HwpxBackend

#: input file the current command is processing, for the manifest-fallback note
_ACTIVE_HWPX: str | None = None


class _ManifestFallbackFilter(logging.Filter):
    """Collapse python-hwpx's benign manifest-fallback warnings into one clear note.

    python-hwpx logs a warning whenever an .hwpx's OPC manifest doesn't declare its
    history/version parts and it falls back to searching by filename — once per part,
    on every open, so a single command emits the pair several times (``author`` opens
    the document three times). It almost always means the file was saved directly by
    Hangul (the desktop app), which omits those manifest entries; the fallback is
    harmless. We rewrite the first such warning into a plain-language note (naming the
    file) and drop the repeats.
    """

    _NOISE = ("찾지 못해", "fallback")

    def __init__(self) -> None:
        super().__init__()
        self._noted = False

    def filter(self, record: logging.LogRecord) -> bool:
        if not any(hint in record.getMessage() for hint in self._NOISE):
            return True  # a different hwpx warning — let it through unchanged
        if self._noted:
            return False  # benign repeat — drop
        self._noted = True
        where = f"'{_ACTIVE_HWPX}'" if _ACTIVE_HWPX else "입력 hwpx"
        record.msg = (
            f"참고: {where}의 manifest에 history/version 파트가 선언돼 있지 않아 "
            "파일명 기반 탐색으로 대체합니다 — 한글에서 직접 저장한 hwpx에서 흔한 "
            "정상 동작이며 결과에는 영향이 없습니다."
        )
        record.args = ()
        return True


def _quiet_hwpx_logging() -> None:
    """Route python-hwpx's logging through the manifest-fallback filter (CLI only)."""
    lg = logging.getLogger("hwpx")
    handler = logging.StreamHandler()  # stderr, like logging's last-resort handler
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(_ManifestFallbackFilter())
    lg.addHandler(handler)
    lg.propagate = False  # don't also hit the root/last-resort handler (avoids dupes)


def _guard_output(intended: Path):
    """Pick a safe output path that won't clobber an externally-edited file."""
    from ..ops import plan_output

    return plan_output(intended)


def _guard_finalize(gr, *, quiet: bool = False) -> None:
    """Stamp the provenance fingerprint; warn if we versioned to avoid a clobber."""
    from ..ops import stamp_fingerprint

    stamp_fingerprint(gr.target)
    if gr.versioned and not quiet:
        why = (
            "기존 출력이 외부에서 수정됨"
            if gr.reason == "versioned-drift"
            else "기존 파일에 hwp-agent 지문 없음"
        )
        print(f"  ⚠ 덮어쓰기 가드: {why} → 새 버전으로 저장 ({gr.target.name})")


def _cmd_convert(args: argparse.Namespace) -> int:
    backend = Hwp2HwpxBackend(jar_path=args.jar)
    if not backend.is_available():
        if not backend.has_java():
            print(
                "error: .hwp 변환에는 Java(JRE)가 필요합니다.\n"
                "  - 설치 프로그램(hwp-agent-setup.exe)으로 설치하면 Java가 함께 깔립니다, 또는\n"
                "  - Temurin JRE 17을 직접 설치: https://adoptium.net/temurin/releases/?version=17\n"
                "  (폼 채우기·편집은 Java 없이 됩니다 — .hwp→.hwpx 변환에만 필요)",
                file=sys.stderr,
            )
        else:
            print(
                f"error: 변환기 jar를 찾을 수 없습니다 (jar={backend.jar_path}).\n"
                "  `hwp-agent setup` 으로 내려받으세요 (또는 scripts/bootstrap.sh 로 빌드).",
                file=sys.stderr,
            )
        return 2

    result = backend.convert(args.input, args.output)
    if not result.ok:
        if result.stderr:
            print(result.stderr.rstrip(), file=sys.stderr)
        print(
            f"error: conversion failed (exit {result.returncode}): {args.input} -> {args.output}",
            file=sys.stderr,
        )
        return 1

    print(f"wrote {result.hwpx_path}")
    if result.normalized:
        print(f"  normalized: {', '.join(result.normalized)}")
    return 0


def _setup_rhwp(*, force: bool, diag_out) -> None:
    """Fetch the pinned rhwp (fallback render engine). A failure only warns —
    conversion works without it; renders then need Hancom (hwp2pdf)."""
    from ..render.fetch_rhwp import RHWP_VERSION, download_rhwp, installed_version, rhwp_dest

    if installed_version() == RHWP_VERSION and not force:
        print(f"rhwp {RHWP_VERSION} already present: {rhwp_dest()}", file=diag_out)
        return
    print(f"downloading rhwp {RHWP_VERSION} (fallback render engine)\n  to   {rhwp_dest()}",
          file=diag_out)
    try:
        dest = download_rhwp(force=force)
    except Exception as exc:  # noqa: BLE001 — optional engine; never fail setup over it
        print(f"warn: could not download rhwp: {exc}", file=sys.stderr)
        print("  renders will need Hancom (hwp2pdf); retry later or set RHWP_RELEASE_URL.",
              file=sys.stderr)
        return
    print(f"ok: rhwp ready at {dest}", file=diag_out)


def _cmd_setup(args: argparse.Namespace) -> int:
    """Fetch the converter jar and/or register the MCP server in AI clients."""
    import json
    import shutil

    from ..ops import (
        CLIENT_LABELS,
        CLIENT_ORDER,
        config_path_for,
        detect_installed_clients,
        format_registration_report,
        format_unregistration_report,
        register_clients,
        resolve_targets,
        unregister_clients,
    )

    has_mcp_action = bool(
        getattr(args, "register", None)
        or getattr(args, "unregister", None)
        or getattr(args, "detect", False)
    )

    # 1. Converter jar download (default when no MCP flag is given, or when --force is passed).
    if not has_mcp_action or getattr(args, "force", False):
        from ..convert.fetch_jar import JAR_URL, download_jar, jar_dest

        json_mode = getattr(args, "json", False)
        diag_out = sys.stderr if json_mode else None

        dest = jar_dest()
        if dest.is_file() and not args.force:
            print(f"converter jar already present: {dest}", file=diag_out)
        else:
            print(f"downloading converter jar\n  from {JAR_URL}\n  to   {dest}", file=diag_out)
            try:
                dest = download_jar(force=args.force)
            except Exception as exc:  # noqa: BLE001 — surface any network/IO error plainly
                print(f"error: could not download jar: {exc}", file=sys.stderr)
                print(
                    "  set HWP2HWPX_JAR_URL to a reachable mirror, or build with "
                    "scripts/bootstrap.sh.",
                    file=sys.stderr,
                )
                return 1
            print(f"ok: jar ready at {dest}", file=diag_out)

        java = shutil.which("java")
        if java:
            print(f"ok: java runtime found ({java})", file=diag_out)
        else:
            print(
                "warn: no `java` on PATH — install a JRE 17+ to run conversions "
                "(e.g. Temurin: https://adoptium.net/).",
                file=sys.stderr,
            )
        _setup_rhwp(force=args.force, diag_out=diag_out)
        if not has_mcp_action:
            print("\nyou can now run:  hwp-agent convert input.hwp output.hwpx")
            return 0

    # 2. Client detection (--detect)
    if getattr(args, "detect", False) and not (
        getattr(args, "register", None) or getattr(args, "unregister", None)
    ):
        detected = detect_installed_clients()
        if getattr(args, "json", False):
            payload = {
                "detected": list(detected),
                "clients": [
                    {
                        "client": c,
                        "label": CLIENT_LABELS[c],
                        "installed": c in detected,
                        "config_path": str(config_path_for(c)),
                    }
                    for c in CLIENT_ORDER
                ],
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print("[감지된 AI 클라이언트]")
            for c in CLIENT_ORDER:
                mark = "✓" if c in detected else " "
                print(f"  [{mark}] {CLIENT_LABELS[c]} ({c}) -> {config_path_for(c)}")
        return 0

    # 3. Unregister (--unregister)
    unreg_actions = []
    if getattr(args, "unregister", None):
        try:
            targets = resolve_targets(args.unregister)
            unreg_actions = unregister_clients(
                targets,
                matching_command=getattr(args, "matching_command", None),
                dry_run=getattr(args, "dry_run", False),
            )
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    # 4. Register (--register)
    reg_actions = []
    if getattr(args, "register", None):
        try:
            targets = resolve_targets(args.register)
            if not targets:
                msg = (
                    "감지된 AI 클라이언트가 없습니다. "
                    "직접 지정하려면 `hwp-agent setup --register claude,codex,gemini`를 실행하세요."
                )
                if getattr(args, "json", False):
                    print(
                        json.dumps(
                            {
                                "dry_run": bool(getattr(args, "dry_run", False)),
                                "actions": [],
                                "message": msg,
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                else:
                    print(msg)
                return 0
            reg_actions = register_clients(
                targets,
                command=getattr(args, "mcp_command", None),
                dry_run=getattr(args, "dry_run", False),
            )
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    dry_run = bool(getattr(args, "dry_run", False))
    report_parts: list[str] = []
    if unreg_actions:
        report_parts.append(format_unregistration_report(unreg_actions, dry_run=dry_run))
    if reg_actions:
        report_parts.append(format_registration_report(reg_actions, dry_run=dry_run))
    report_text = "\n\n".join(report_parts)

    guide_out = getattr(args, "guide_out", None)
    if guide_out is not None:
        Path(guide_out).parent.mkdir(parents=True, exist_ok=True)
        # UTF-8 with BOM (utf-8-sig) so Windows Inno Setup LoadStringsFromFile
        # decodes Korean text cleanly without CP949 mojibake.
        Path(guide_out).write_text(report_text + "\n", encoding="utf-8-sig")

    if getattr(args, "json", False):
        payload: dict[str, object] = {"dry_run": dry_run}
        if reg_actions:
            payload["registered"] = [a.as_dict() for a in reg_actions]
        if unreg_actions:
            payload["unregistered"] = [a.as_dict() for a in unreg_actions]
        payload["guide"] = report_text
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif report_text:
        print(report_text)

    has_error = any(a.status == "error" for a in reg_actions + unreg_actions)
    return 2 if has_error else 0


def _cmd_serve(args: argparse.Namespace) -> int:
    """Run the self-hosted HTTP server (web UI + REST API + OpenAPI)."""
    try:
        import uvicorn

        from ..server import create_app
    except ModuleNotFoundError:
        print(
            "error: the server needs extra packages. Install them with:\n"
            '  pip install "hwp-agent[serve]"\n'
            '  (or: uv pip install fastapi "uvicorn[standard]" python-multipart)',
            file=sys.stderr,
        )
        return 2
    print(
        f"hwp-agent serve → http://{args.host}:{args.port}  "
        "(web UI at /, OpenAPI at /openapi.json)"
    )
    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="info")
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    """Run the local stdio MCP server (for Claude Desktop / Claude Code / Codex)."""
    from ..mcp_server import main as mcp_main

    return mcp_main()


def _cmd_meta(args: argparse.Namespace) -> int:
    from ..ops import read_metadata, update_metadata

    if args.set:
        values: dict[str, str] = {}
        for item in args.set:
            if "=" not in item:
                print(f"error: --set expects KEY=VALUE, got {item!r}", file=sys.stderr)
                return 2
            key, value = item.split("=", 1)
            values[key.strip()] = value
        try:
            written = update_metadata(args.file, output=args.output, **values)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"updated {', '.join(written)} -> {args.output or args.file}")
        return 0

    data = read_metadata(args.file).as_dict()
    if not data:
        print("(no metadata)")
    for key, value in data.items():
        print(f"{key}: {value}")
    return 0


def _cmd_form(args: argparse.Namespace) -> int:
    import json

    from ..ops import analyze_form, dump_grid, fill_form

    if args.action == "autofit":
        from ..ops import autofit_table, parse_min_widths

        try:
            mins = parse_min_widths(args.min_width)
        except ValueError as exc:
            print(f"error: --{exc}", file=sys.stderr)
            return 2
        gr = _guard_output(args.output or args.file)
        try:
            summary = autofit_table(
                args.file, args.table, min_widths=mins or None, output=gr.target
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        _guard_finalize(gr)
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            olds = ", ".join(str(w) for w in summary["old_widths"])
            news = ", ".join(str(w) for w in summary["new_widths"])
            print(f"table {summary['table_index']} ({summary['ncols']} cols) -> {gr.target}")
            print(f"  widths: [{olds}]  ->  [{news}]  (total {summary['total']})")
        return 0

    if args.action == "analyze":
        if args.grid:
            cells = dump_grid(args.file)
            if args.json:
                print(
                    json.dumps(
                        {"cells": [c.as_dict() for c in cells]},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                if not cells:
                    print("(no tables found)")
                for c in cells:
                    preview = c.text.replace("\n", " ")
                    if len(preview) > 60:
                        preview = preview[:57] + "..."
                    print(f"{c.cell_path:16} {preview}")
            return 0

        spec = analyze_form(args.file)
        if args.json:
            print(json.dumps(spec.as_dict(), ensure_ascii=False, indent=2))
        else:
            if not spec.slots:
                print("(no fillable slots found)")
            for s in spec.slots:
                cur = f"  [{s.current}]" if s.current else ""
                print(f"{s.kind:11} {s.name}  ->  {s.locator}{cur}")
            if spec.slots:
                print(
                    "\nnote: slots cover label -> empty-neighbour cells only. "
                    "To overwrite a cell that already has text, address it "
                    "directly with --set 'cell:<table>:<row>:<col>=...' "
                    "(list them with --grid)."
                )
        return 0

    # fill from a personal-data profile (auto-map standing data to slots)
    if args.profile is not None:
        from ..ops import fill_from_profile

        prof_path = args.profile or None  # "" (bare --profile) -> default location
        gr = _guard_output(args.output or args.file)
        try:
            result = fill_from_profile(
                args.file, prof_path, output=gr.target, date=args.date,
                precise=args.precise,
            )
        except FileNotFoundError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            _guard_finalize(gr, quiet=True)
            d = result.as_dict()
            d["output"] = str(gr.target)
            d["versioned"] = gr.versioned
            print(json.dumps(d, ensure_ascii=False, indent=2))
            return 0
        _guard_finalize(gr)
        print(f"filled {len(result.filled)} from profile -> {gr.target}")
        for m in result.filled:
            print(f"  ok: {m.slot}  <-  {m.field} = {m.value}")
        if result.blank:
            print(f"  left blank ({len(result.blank)}): {', '.join(result.blank)}")
        return 0

    # fill
    mapping: dict[str, str] = {}
    if args.map:
        mapping.update(json.loads(Path(args.map).read_text(encoding="utf-8")))
    for item in args.set or []:
        if "=" not in item:
            print(f"error: --set expects KEY=VALUE, got {item!r}", file=sys.stderr)
            return 2
        key, value = item.split("=", 1)
        mapping[key.strip()] = value

    from ..ops import RowOpError, parse_row_ops

    try:
        row_ops = parse_row_ops(args.delete_rows, args.append_rows, args.repeat_group)
    except RowOpError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not mapping and not row_ops:
        print("error: nothing to fill (use --map FILE or --set KEY=VALUE)", file=sys.stderr)
        return 2

    gr = _guard_output(args.output or args.file)
    try:
        result = fill_form(
            args.file, mapping, output=gr.target, precise=args.precise,
            allow_table_flow=getattr(args, "allow_table_flow", False),
            row_ops=row_ops,
        )
    except RowOpError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        _guard_finalize(gr, quiet=True)
        d = result.as_dict()
        d["output"] = str(gr.target)
        d["versioned"] = gr.versioned
        print(json.dumps(d, ensure_ascii=False, indent=2))
        return 1 if result.missing and not result.filled else 0
    _guard_finalize(gr)
    for line in result.rows:
        print(f"rows: {line}")
    print(f"filled {len(result.filled)} -> {gr.target}")
    if result.filled:
        print(f"  ok: {', '.join(result.filled)}")
    if result.missing:
        print(f"  missing: {', '.join(result.missing)}")
    for w in result.warnings:
        print(f"  warning: {w}", file=sys.stderr)
    return 1 if result.missing and not result.filled else 0


def _render_cmd(args: argparse.Namespace, *, fmt: str, engine: str) -> int:
    import dataclasses

    from ..render import (
        ENGINE_LABELS,
        RHWP_NOTICE,
        render_document,
        resolve_engine,
        resolve_hwp2pdf_config,
    )

    src: Path = args.input
    if not src.is_file():
        print(f"error: input not found: {src}", file=sys.stderr)
        return 2
    out: Path = args.output or src.with_suffix(f".{fmt}")

    config = resolve_hwp2pdf_config(getattr(args, "config", None))
    if config is not None and getattr(args, "timeout", None):
        config = dataclasses.replace(config, convert_timeout=args.timeout)

    try:
        engine = resolve_engine(engine)
    except ValueError as exc:  # bad $HWP_AGENT_RENDER_ENGINE
        print(f"error: {exc}", file=sys.stderr)
        return 2
    result = render_document(
        src, out, fmt=fmt, engine=engine, config=config,
        rhwp_bin=getattr(args, "rhwp", None), timeout=getattr(args, "timeout", None),
    )
    if result.note:
        print(f"note: {result.note}", file=sys.stderr)
    if result.ok:
        label = ENGINE_LABELS.get(result.backend, "")
        print(f"wrote {out}  (via {result.backend}{f' · {label}' if label else ''})")
        if result.backend == "rhwp":
            print(RHWP_NOTICE)
        return 0
    print(f"error: {result.stderr}", file=sys.stderr)
    return result.returncode or 1


def _cmd_pdf(args: argparse.Namespace) -> int:
    return _render_cmd(args, fmt="pdf", engine=args.engine)


def _cmd_docx(args: argparse.Namespace) -> int:
    return _render_cmd(args, fmt="docx", engine=args.engine)


def _signature_from_profile(profile: Path | None) -> Path | None:
    """``signature_image`` (or ``signature``) from the personal-data profile, if set."""
    import json

    from ..ops.profile import resolve_profile_path

    path = resolve_profile_path(profile)
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    value = data.get("signature_image") or data.get("signature")
    return Path(value).expanduser() if value else None


def _cmd_sign(args: argparse.Namespace) -> int:
    """Stamp the signature image on a PDF's "(인)" mark (hwp-agent#88)."""
    import json
    import tempfile

    try:
        import fitz  # noqa: F401  (PyMuPDF — optional dependency)
    except ModuleNotFoundError:
        print(
            "error: 서명에는 PyMuPDF가 필요합니다:\n"
            '  pip install "hwp-agent[verify]"   (또는: uv pip install pymupdf)',
            file=sys.stderr,
        )
        return 2
    from ..ops.sign import DEFAULT_ANCHORS, sign_pdf

    src: Path = args.input
    image = args.image or _signature_from_profile(args.profile)
    if image is None:
        print(
            "error: 서명 이미지가 없습니다. --image 로 주거나 profile.json 에 "
            '"signature_image": "<투명 배경 PNG 경로>" 를 넣으세요.',
            file=sys.stderr,
        )
        return 2
    if not image.is_file():
        print(f"error: 서명 이미지를 찾을 수 없습니다: {image}", file=sys.stderr)
        return 2
    out: Path | None = None if args.dry_run else (
        args.output or src.with_name(f"{src.stem}_서명.pdf")
    )
    anchors = tuple(args.anchor) if args.anchor else DEFAULT_ANCHORS

    with tempfile.TemporaryDirectory(prefix="hwp-agent-sign-") as tmp:
        pdf = src
        if src.suffix.lower() != ".pdf":  # .hwp/.hwpx: render to PDF first
            from ..render import render_document, resolve_engine, resolve_hwp2pdf_config

            pdf = Path(tmp) / "unsigned.pdf"
            try:
                engine = resolve_engine(args.engine)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            rendered = render_document(
                src, pdf, fmt="pdf", engine=engine,
                config=resolve_hwp2pdf_config(None), rhwp_bin=None, timeout=None,
            )
            if not rendered.ok:
                print(f"error: PDF 변환 실패: {rendered.stderr}", file=sys.stderr)
                return rendered.returncode or 1
            if rendered.backend == "rhwp":
                print(
                    "note: 한컴 엔진을 쓸 수 없어 rhwp로 PDF를 만들었습니다. 조판이 한글과 "
                    "다를 수 있으니 제출 전 확인하세요.",
                    file=sys.stderr,
                )
        try:
            result = sign_pdf(
                pdf, out, image, anchors=anchors, width=args.width, page=args.page,
                every=args.all, dx=args.dx, dy=args.dy, preview=args.preview,
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    if args.json:
        print(json.dumps({
            "output": str(result.output) if result.output else None,
            "placements": [p.as_dict() for p in result.placements],
            "previews": [str(p) for p in result.previews],
            "warnings": result.warnings,
        }, ensure_ascii=False, indent=2))
        return 0 if result.ok else 1
    for w in result.warnings:
        print(f"warning: {w}", file=sys.stderr)
    if not result.ok:
        return 1
    for p in result.placements:
        x0, y0, x1, y1 = p.image_rect
        print(f"  p.{p.page}  \"{p.anchor}\"  → 서명 ({x0:.0f},{y0:.0f})-({x1:.0f},{y1:.0f}) pt")
    for p in result.previews:
        print(f"preview {p}")
    print(f"wrote {out}" if out else "dry run — 아무 파일도 쓰지 않았습니다")
    return 0


def _cmd_watermark(args: argparse.Namespace) -> int:
    """Add a text or picture watermark as each section's page background (hwp-agent#6)."""
    import json

    from ..ops.watermark import WatermarkError, add_watermark

    src: Path = args.input
    out: Path = args.output or src.with_name(f"{src.stem}_워터마크.hwpx")
    try:
        result = add_watermark(
            src, out, text=args.text.replace("\\n", "\n") if args.text is not None else None,
            image=args.image, font=args.font, size=args.size,
            color=args.color, angle=args.angle, transparency=args.transparency,
            scale=args.scale, effect=args.effect, brightness=args.brightness,
            contrast=args.contrast, position=args.position, force=args.force,
        )
    except WatermarkError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))
        return 0
    for w in result.warnings:
        print(f"warning: {w}", file=sys.stderr)
    if result.replaced:
        print(f"note: 기존 쪽 배경을 덮어썼습니다 (구역 {result.replaced})", file=sys.stderr)
    print(f"wrote {out}  ({result.kind} 워터마크, 구역 {len(result.sections)}개)")
    return 0


def _cmd_verify_bands(args: argparse.Namespace) -> int:
    """Deterministic section-band view (issue #10) — no vision model / API key."""
    import json

    from ..ops import detect_document_bands

    try:
        report = detect_document_bands(args.file, rhwp_bin=args.rhwp)
    except FileNotFoundError as exc:  # rhwp binary missing (.hwp/.hwpx input)
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ModuleNotFoundError:
        print(
            "error: 밴드 검출에는 PyMuPDF가 필요합니다:\n"
            '  pip install "hwp-agent[verify]"   (또는: uv pip install pymupdf)',
            file=sys.stderr,
        )
        return 2

    if args.json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
        return 0 if report.error is None else 1

    if report.error:
        print(f"error: {report.error}", file=sys.stderr)
        return 1
    print(f"{report.source}  ({report.page_count} pages)")
    if not report.decidable:
        print("  판정 불가 — 페이지 배경(쪽날개) 그림 구분이 없어 밴드를 나눌 수 없음")
        return 0
    for b in report.bands:
        span = f"p.{b.start_page}" if b.start_page == b.end_page \
            else f"p.{b.start_page}-{b.end_page}"
        print(f"  {span:<12} band {b.band_id}  (배경 이미지 {b.recurring_images}개)")
    print(f"  → {len(report.bands)} band(s); 내용이 기대한 밴드에 있는지 확인하세요")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    import json
    import os

    from ..ops import verify_document

    # --bands is deterministic (recurring-background hashing): no vision, no API key.
    if getattr(args, "bands", False):
        return _cmd_verify_bands(args)

    # vision verification goes through the Anthropic API; fail fast (before
    # rendering/rasterizing) if the key is missing.
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print(
            "error: 비전 검증에는 ANTHROPIC_API_KEY 환경변수가 필요합니다.\n"
            "  export ANTHROPIC_API_KEY=sk-ant-...  후 다시 실행하세요.",
            file=sys.stderr,
        )
        return 2
    try:
        result = verify_document(
            args.file, dpi=args.dpi, model=args.model, max_pages=args.max_pages,
            rhwp_bin=args.rhwp, engine=args.engine,
        )
    except ValueError as exc:  # bad $HWP_AGENT_RENDER_ENGINE
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:  # rhwp binary missing (.hwp/.hwpx input)
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ModuleNotFoundError:
        print(
            "error: 검증에는 추가 패키지가 필요합니다:\n"
            '  pip install "hwp-agent[verify]"\n'
            "  (또는: uv pip install pymupdf anthropic)",
            file=sys.stderr,
        )
        return 2

    if args.json:
        print(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))
        return 0 if result.passed else 1

    if result.error:
        print(f"error: {result.error}", file=sys.stderr)
        return 1
    status = "PASS" if result.passed else "FAIL"
    via = ""
    if result.engine:
        from ..render import ENGINE_LABELS

        via = f", via {result.engine} · {ENGINE_LABELS.get(result.engine, '')}"
    print(
        f"{status}  {result.pdf}  "
        f"({len(result.pages)}/{result.page_count} pages @ {result.dpi}dpi, {result.model}{via})"
    )
    if result.engine == "rhwp":
        print("  note: rhwp 렌더라 쪽나눔·간격은 한컴과 다를 수 있음 — 레이아웃 판정은 참고용")
    if result.engine_note:
        print(f"  note: {result.engine_note}")
    for p in result.pages:
        mark = "✓" if p.ok else "✗"
        print(f"  {mark} p.{p.page}")
        for i in p.issues:
            print(f"      - {i.type}: {i.detail}")
        if p.note and not p.ok:
            print(f"      note: {p.note}")
    if result.problem_pages:
        print(f"problem pages: {', '.join(map(str, result.problem_pages))}")
    return 0 if result.passed else 1


def _cmd_classify(args: argparse.Namespace) -> int:
    from ..ops import classify_document

    print(classify_document(args.file))
    return 0


def _cmd_styles(args: argparse.Namespace) -> int:
    import json

    from ..ops import read_style_system, role_map

    roles = role_map(args.file)
    if args.json:
        infos = [i.as_dict() for i in read_style_system(args.file)]
        print(json.dumps({"roles": roles, "styles": infos}, ensure_ascii=False, indent=2))
        return 0
    if not roles:
        print("(no machine roles detected)")
    for role, sid in sorted(roles.items()):
        print(f"{role:<12} -> style {sid}")
    return 0


def _cmd_extract(args: argparse.Namespace) -> int:
    from ..ops import extract_markdown

    md = extract_markdown(args.file, body_only=args.body_only)
    if args.output:
        Path(args.output).write_text(md, encoding="utf-8")
        print(f"wrote {args.output}  ({len(md):,} chars, {md.count(chr(10)):,} lines)")
    else:
        sys.stdout.write(md)
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    import json

    from ..ops import diagnose_template

    r = diagnose_template(str(args.file))
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0

    print(f"{r['file']}  [{r['classification']}]   "
          f"styles={r['styles_total']} roled={r['roles_mapped']}")
    for name in ("HEADING", "BULLET", "ORDERED"):
        rungs = r["ladders"].get(name) or []
        if not rungs and name == "ORDERED":
            continue
        print(f"{name} ladder:")
        if not rungs:
            print("  (none)")
        for rung in rungs:
            print(f"  {rung['role']:<11} -> style {rung['style']:<3} "
                  f"{rung['name']:<16} {rung['size']}pt")
    if r["body"]:
        b = r["body"]
        print(f"BODY        -> style {b['style']:<3} {b['name']:<16} {b['size']}pt")
    print(f"INSTRUCTION -> {r['instruction'] or '(none)'}")

    if r["unmapped_ladder_siblings"]:
        print("un-mapped ladder siblings (author can't target these):")
        for e in r["unmapped_ladder_siblings"][:10]:
            print(f"  style {e['style']:<3} {e['name']:<16} {e['size']}pt  "
                  f"{e['heading']} L{e['level']}  used {e['use']}×")
    if r["unmapped_structural"]:
        print(f"un-mapped structural styles ({len(r['unmapped_structural'])}):")
        for e in r["unmapped_structural"][:12]:
            print(f"  style {e['style']:<3} {e['name']:<16} {e['size']}pt  used {e['use']}×")

    lm = r.get("lineseg_mismatches") or []
    if lm:
        print(f"stale linesegarray ({len(lm)}) — lines added past the layout cache:")
        for e in lm[:10]:
            print(f"  {e['section'].split('/')[-1]} p#{e['index']}: "
                  f"lineBreak {e['linebreaks']} / lineseg {e['linesegs']}  {e['text']!r}")

    integrity = r.get("integrity") or []
    if integrity:
        print(f"package integrity ({len(integrity)}) — header/section 구조 손상:")
        for e in integrity:
            print(f"  [{e['kind']}] {e['where']}: {e['detail']}")

    links = r.get("links") or {}
    if links.get("hyperlinks") or links.get("bare_urls"):
        bare = links.get("bare_urls") or []
        print(f"hyperlinks: {links.get('hyperlinks', 0)} field(s), "
              f"{len(bare)} URL text(s) not linked")
        for u in bare[:5]:
            print(f"  · {u}")
        if len(bare) > 5:
            print(f"  … +{len(bare) - 5}")

    eqs = r.get("equations") or {}
    if eqs.get("count") or eqs.get("latex_text"):
        left = eqs.get("latex_text") or []
        print(f"equations: {eqs.get('count', 0)} object(s), "
              f"{len(left)} LaTeX span(s) left as text")
        for t in left[:5]:
            print(f"  · ${t}$")
        if len(left) > 5:
            print(f"  … +{len(left) - 5}")

    markers = r.get("markers") or []
    if markers:
        print("insertion markers (write/build 삽입 지점):")
        for e in markers:
            dup = "  ⚠ 중복" if e["count"] > 1 else ""
            print(f"  {e['token']:<18} 구역 {e['section']}  ×{e['count']}{dup}")

    if r["warnings"]:
        print("\nfindings:")
        for w in r["warnings"]:
            print(f"  ⚠ {w}")
    else:
        print("\n✓ no issues found")
    return 0


def _cmd_normalize(args: argparse.Namespace) -> int:
    import json

    from ..ops import (
        apply_normalization,
        drop_stale_linesegarrays,
        iter_mismatches,
        plan_normalization,
    )

    plan = plan_normalization(args.file)
    output = args.output or args.file.with_suffix(".normalized.hwpx")
    drop = getattr(args, "drop_linesegarray", False)
    stale = iter_mismatches(str(args.file)) if drop else []

    def _write() -> int:
        """Apply style declarations and/or the linesegarray drop; return #dropped."""
        if plan.actions:
            apply_normalization(args.file, plan, output)
            return drop_stale_linesegarrays(output, output) if drop else 0
        # no style actions — the drop (if any) is the only change
        return drop_stale_linesegarrays(args.file, output) if drop else 0

    if args.json:
        report = plan.as_dict()
        do_write = not args.dry_run and (bool(plan.actions) or drop)
        report["applied"] = bool(plan.actions) and not args.dry_run
        if drop:
            report["lineseg_mismatches"] = [m.as_dict() for m in stale]
        dropped = _write() if do_write else 0
        if drop:
            report["linesegs_dropped"] = dropped
        report["output"] = str(output) if do_write else None
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print(f"{plan.file}  [{plan.classification_before}]")
    if plan.actions:
        print("선언 계획:")
        for a in plan.actions:
            size = f"{a.size}pt" if a.size is not None else "?pt"
            print(f"  style {a.style_id:<3} '{a.name}' {size:<7} → {a.declaration}"
                  f"  (근거: {a.rationale})")
    else:
        print("선언할 항목 없음.")
    if plan.already_declared:
        print(f"기존 선언 {len(plan.already_declared)}건:")
        for d in plan.already_declared:
            print(f"  style {d['style_id']:<3} '{d['name']}' → {d['role']}")
    if plan.skipped:
        print("건너뜀 (사람 판단 필요):")
        for s in plan.skipped:
            print(f"  style {s.style_id:<3} '{s.name}' (사용 {s.use_count}×) — {s.reason}")
    for w in plan.warnings:
        print(f"  ⚠ {w}")
    if drop:
        print(f"stale linesegarray: {len(stale)}건" + (" 감지" if stale else " 없음"))

    if args.dry_run or (not plan.actions and not drop):
        print("\n(변경 없음 — dry-run이거나 적용할 항목이 없습니다)")
        return 0

    dropped = _write()
    if plan.actions:
        print(f"\nwrote {output}  [{plan.classification_before} → {plan.classification_expected}]")
    else:
        print(f"\nwrote {output}  (linesegarray 정리만 적용)")
    if drop:
        print(f"  linesegarray 제거: {dropped}개 문단 (한글이 열 때 재계산)")
    if not plan.actions:
        return 0
    print("다음 단계:")
    print("  1. 한글에서 결과 파일을 열어 보안 경고가 없는지, 스타일(F6) 영문 이름에")
    print("     AI:HEADING_n/AI:BULLET_n이 들어갔는지 확인")
    print(f"  2. hwp-agent classify '{output}' / hwp-agent check '{output}'")
    print(f"  3. hwp-agent write content.md --template '{output}' -o result.hwpx 로 시험")
    print("  ※ 이 서식의 헤딩 번호는 리터럴 텍스트입니다 — 마크다운에 번호를 직접")
    print("     쓰세요 (예: '# Ⅰ. 서론', '## 1. 추진 배경').")
    return 0


def _cmd_fit_tails(args: argparse.Namespace) -> int:
    import json

    from ..ops import (
        apply_tail_fits,
        detect_tail_fits_with_engine,
        format_no_engine_report,
        format_tail_fit_report,
    )

    src = Path(args.file)
    max_chars = getattr(args, "max_chars", 4)
    min_spacing = getattr(args, "min_spacing", -5)
    min_ratio = getattr(args, "min_ratio", 95)
    include_footnotes = getattr(args, "include_footnotes", False)
    dry_run = getattr(args, "dry_run", False)
    as_json = getattr(args, "json", False)

    detection = detect_tail_fits_with_engine(
        src,
        max_chars=max_chars,
        min_spacing=min_spacing,
        min_ratio=min_ratio,
        include_footnotes=include_footnotes,
    )
    candidates = detection.candidates

    if as_json:
        payload = {
            "file": str(src),
            "max_chars": max_chars,
            "min_spacing": min_spacing,
            "min_ratio": min_ratio,
            "engine": detection.engine,
            "resaved_by": detection.resaved_by,
            "judged": detection.judged,
            "partial": detection.partial,
            "paragraphs": detection.counts,
            "notes": detection.notes,
            "candidates": [c.as_dict() for c in candidates],
            "fittable_count": sum(1 for c in candidates if c.fittable),
            "total_candidates": len(candidates),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        if not detection.judged:
            return _FIT_NO_ENGINE
        if not dry_run and any(c.fittable for c in candidates):
            out = getattr(args, "output", None) or src
            gr = _guard_output(out)
            apply_tail_fits(
                src,
                gr.target,
                candidates=candidates,
                max_chars=max_chars,
                min_spacing=min_spacing,
                min_ratio=min_ratio,
                include_footnotes=include_footnotes,
            )
            _guard_finalize(gr)
        return 0

    if not detection.judged:
        print(format_no_engine_report(detection), file=sys.stderr)
        return _FIT_NO_ENGINE
    for note in detection.notes:
        print(f"note: {note}", file=sys.stderr)

    report = format_tail_fit_report(
        candidates,
        max_chars=max_chars,
        min_spacing=min_spacing,
        min_ratio=min_ratio,
        engine_label=detection.engine_label,
        partial=detection.partial,
    )
    print(report)

    if dry_run:
        print("\n(--dry-run: 실제 변경은 적용되지 않았습니다)")
        return 0

    to_fit = [c for c in candidates if c.fittable]
    if not to_fit:
        return 0

    out = getattr(args, "output", None) or src
    gr = _guard_output(out)
    fitted = apply_tail_fits(
        src,
        gr.target,
        candidates=candidates,
        max_chars=max_chars,
        min_spacing=min_spacing,
        min_ratio=min_ratio,
        include_footnotes=include_footnotes,
    )
    _guard_finalize(gr)
    print(f"\n적용 완료: {fitted}개 문단 꼬리 줄 압축 -> {gr.target}")
    return 0


#: ``fit tails`` exit code when no layout engine could judge the document
#: (distinct from 0 = judged, whether or not anything was found).
_FIT_NO_ENGINE = 3


def _fit_tails_in_place(path: Path) -> None:
    """``write``/``build --fit-tails``: fit *path* in place; warn, never fail."""
    from ..ops import apply_tail_fits, detect_tail_fits_with_engine

    detection = detect_tail_fits_with_engine(path)
    if not detection.judged:
        print(
            "  warning: --fit-tails 미적용 — 판정 엔진 없음 (문서는 그대로 생성)",
            file=sys.stderr,
        )
        for note in detection.notes:
            print(f"    - {note}", file=sys.stderr)
        return
    for note in detection.notes:
        print(f"  note: {note}", file=sys.stderr)
    fitted = apply_tail_fits(path, path, candidates=detection.candidates)
    partial = " — 일부만 판정" if detection.partial else ""
    print(
        f"  --fit-tails: {fitted} paragraph widow tail(s) fitted{partial} "
        f"[판정: {detection.engine_label}]"
    )


def _tails_first(src: Path, td: str, quiet: bool) -> Path:
    """``--fit-tails`` with ``fit pages``: widow tails first (#40), into a temp copy."""
    from ..ops import apply_tail_fits, detect_tail_fits_with_engine

    detection = detect_tail_fits_with_engine(src)
    if not detection.judged:
        print("note: 꼬리 줄 압축 미적용 — 판정 엔진 없음", file=sys.stderr)
        return src
    work = Path(td) / src.name
    fitted = apply_tail_fits(src, work, candidates=detection.candidates)
    if not quiet:
        print(f"꼬리 줄 압축 먼저: {fitted}개 문단 [판정: {detection.engine_label}]")
    return work


def _cmd_fit_pages(args: argparse.Namespace) -> int:
    import json
    import tempfile

    from ..ops import fit_pages, format_page_fit_no_engine_report, format_page_fit_report

    src = Path(args.file)
    dry_run = args.dry_run
    with tempfile.TemporaryDirectory() as td:
        work = _tails_first(src, td, args.json) if args.fit_tails else src
        gr = None if dry_run else _guard_output(args.output or src)
        detection = fit_pages(
            work,
            None if dry_run else gr.target,
            dry_run=dry_run,
            max_spacing_cut=args.max_spacing_cut,
            max_linespacing_cut=args.max_linespacing_cut,
            gap_threshold=args.gap_threshold,
            max_lines=args.max_lines,
        )
        if gr is not None and detection.judged:
            _guard_finalize(gr, quiet=args.json)
    if args.json:
        print(json.dumps({
            "file": str(src),
            "dry_run": dry_run,
            "engine": detection.engine,
            "resaved_by": detection.resaved_by,
            "judged": detection.judged,
            "pages_by_engine": detection.pages,
            "notes": detection.notes,
            "applied": detection.applied,
            "fits": [f.as_dict() for f in detection.fits],
            "output": None if gr is None or not detection.judged else str(gr.target),
        }, ensure_ascii=False, indent=2))
        return 0 if detection.judged else _FIT_NO_ENGINE
    if not detection.judged:
        print(format_page_fit_no_engine_report(detection), file=sys.stderr)
        return _FIT_NO_ENGINE
    for note in detection.notes:
        print(f"note: {note}", file=sys.stderr)
    print(format_page_fit_report(detection, dry_run))
    if dry_run:
        print("\n(--dry-run: 실제 변경은 적용되지 않았습니다. 쪽마다 따로 본 추정이며,"
              " 적용할 때는 앞 쪽부터 한 곳씩 적용하고 다시 조판해 확인합니다)")
    else:
        print(f"\n적용 완료: {detection.applied}곳 -> {gr.target}")
    return 0


def _fit_pages_in_place(path: Path) -> None:
    """``write``/``build --fit-pages``: fill pages in place; warn, never fail."""
    from ..ops import fit_pages

    detection = fit_pages(path, path)
    if not detection.judged:
        print(
            "  warning: --fit-pages 미적용 — 판정 엔진 없음 (문서는 그대로 생성)",
            file=sys.stderr,
        )
        for note in detection.notes:
            print(f"    - {note}", file=sys.stderr)
        return
    for note in detection.notes:
        print(f"  note: {note}", file=sys.stderr)
    manual = sum(1 for f in detection.fits if f.status == "unfittable" and f.kind == "gap")
    extra = f", 여백 과다 {manual}쪽은 수동 판단 필요" if manual else ""
    print(
        f"  --fit-pages: {detection.applied} page(s) pulled back{extra} "
        f"[판정: {detection.engine_label}]"
    )


def _print_toc_pages(res) -> None:
    for w in res.warnings:
        print(f"  warning: {w}", file=sys.stderr)
    if res.pages:
        pages = ", ".join(f"{t} {n}" for t, n in res.pages.items())
        print(f"  차례 쪽 번호: {pages} [렌더: {res.engine}]")


def _cmd_toc_pages(args: argparse.Namespace) -> int:
    import shutil

    from ..ops import fill_toc_pages

    if not args.file.is_file():
        print(f"file not found: {args.file}", file=sys.stderr)
        return 2
    gr = _guard_output(args.output or args.file)
    if gr.target.resolve() != args.file.resolve():
        shutil.copyfile(args.file, gr.target)
    res = fill_toc_pages(gr.target, engine=args.engine)
    _guard_finalize(gr)
    _print_toc_pages(res)
    return 0 if res.pages else 1


def _cmd_toc(args: argparse.Namespace) -> int:
    import json

    from ..ops import restyle_toc

    if not args.file.is_file():
        print(f"file not found: {args.file}", file=sys.stderr)
        return 2
    res = restyle_toc(args.file, args.output, drop_titles=args.drop_titles)
    if args.json:
        print(json.dumps({"fields": res.fields, "runs": res.runs, "titles": res.titles},
                         ensure_ascii=False))
        return 0
    target = args.output or args.file
    if not res.fields:
        print(f"차례 필드가 없습니다: {args.file} (바꾼 것 없음)")
    elif not res.changed:
        print(f"차례 필드 {res.fields}개 — 되돌릴 링크 글자 모양이 없습니다 (바꾼 것 없음)")
    else:
        extra = f", 표제 줄 {res.titles}개 삭제" if res.titles else ""
        print(f"차례 필드 {res.fields}개: 링크 글자 {res.runs}곳을 차례 스타일 모양으로 "
              f"되돌림{extra} -> {target}")
    return 0


def _cmd_image(args: argparse.Namespace) -> int:
    import json

    from ..ops import list_images, replace_image

    if args.action == "list":
        pics = list_images(args.file)
        if args.json:
            print(json.dumps([p.as_dict() for p in pics], ensure_ascii=False, indent=2))
            return 0
        if not pics:
            print("(no figure images found)")
            return 0
        for p in pics:
            ratio = f"{p.extent_ratio}" if p.extent_ratio is not None else "?"
            px = f"{p.px_w}x{p.px_h}px" if p.px_w and p.px_h else "?px"
            print(f"{p.ref:<8} .{p.slot_format:<4} {px:<12} ratio={ratio:<7} {p.caption}")
        return 0

    # replace
    if bool(args.ref) == bool(args.caption):
        print("error: pass exactly one of --ref or --caption", file=sys.stderr)
        return 2

    gr = _guard_output(args.output or args.file)
    result = replace_image(
        args.file,
        ref=args.ref,
        caption=args.caption,
        image=args.image,
        fit=args.fit,
        output=gr.target,
    )
    for o in result.outcomes:
        detail = f"  ({o.detail})" if o.detail else ""
        print(f"{o.status}: {o.selector} <- {o.image}{detail}")
    for w in result.warnings:
        print(f"  warning: {w}", file=sys.stderr)
    if result.replaced:
        _guard_finalize(gr)
        print(f"replaced {result.replaced} -> {gr.target}")
        return 0
    return 1


def _cmd_text(args: argparse.Namespace) -> int:
    import json

    from ..ops import TextEditError, find_anchors, insert_markdown

    if args.action == "find":
        hits = find_anchors(args.file, args.anchor)
        if args.json:
            print(json.dumps([h.__dict__ for h in hits], ensure_ascii=False, indent=2))
            return 0
        if not hits:
            print("(no paragraph matched)")
            return 1
        for i, h in enumerate(hits, 1):
            print(f"[{i}] {h.section} #{h.index} depth={h.depth}  {h.text[:70]}")
        return 0

    # insert
    if bool(args.after) == bool(args.before):
        print("error: pass exactly one of --after or --before", file=sys.stderr)
        return 2
    if bool(args.md) == bool(args.text):
        print("error: pass exactly one of --md or --text", file=sys.stderr)
        return 2

    markdown = Path(args.md).read_text(encoding="utf-8") if args.md else args.text
    gr = _guard_output(args.output or args.file)
    try:
        result = insert_markdown(
            args.file,
            markdown,
            anchor=args.after or args.before,
            where="after" if args.after else "before",
            output=gr.target,
            occurrence=args.occurrence,
            anchor_level=args.anchor_level,
        )
    except TextEditError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for w in result.warnings:
        print(f"  warning: {w}", file=sys.stderr)
    _guard_finalize(gr)
    print(
        f"inserted {result.inserted} paragraph(s) {result.where} "
        f"{result.anchor.section} #{result.anchor.index} -> {gr.target}"
    )
    return 0


def _cmd_instructions(args: argparse.Namespace) -> int:
    import json

    from ..ops import read_instructions

    data = read_instructions(args.file)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    instructions = data.get("instructions") or []
    slots = data.get("slots") or []
    if not instructions and not slots:
        print("(no AI:INSTRUCTION directions or {{slots}} found)")
        return 0
    if instructions:
        print("instructions:")
        for line in instructions:
            print(f"  - {line}")
    if slots:
        print("slots:")
        for slot in slots:
            print(f"  - {slot}")
    return 0


def _finalize(path: Path, chapter_header: bool):
    """Side wings + decoration numbering (ops.finalize_report); returns the wing result."""
    from ..ops import finalize_report

    fin = finalize_report(path, chapter_header=chapter_header)
    for warning in fin.warnings:
        print(f"  warning: {warning}", file=sys.stderr)
    return fin.wings


def _repro(args: argparse.Namespace):
    """``--seed``/``--now`` → the :func:`~hwp_agent.ops.determinism.deterministic` block (#141)."""
    from ..ops.determinism import deterministic

    return deterministic(getattr(args, "seed", None), getattr(args, "now", None))


def _cmd_write(args: argparse.Namespace) -> int:
    with _repro(args):
        return _write(args)


def _write(args: argparse.Namespace) -> int:
    from ..ops import fill_from_markdown
    from ..ops.template import describe_template_source, resolve_template_path

    template = resolve_template_path(args.template)
    if not template.is_file():
        print(f"template not found: {template}", file=sys.stderr)
        return 2
    if args.template is None:
        print(f"using {describe_template_source(None)} template: {template}")
    from ..ops.report_meta import (
        finish_report_meta,
        first_heading,
        load_meta,
        meta_keys,
        split_front_matter,
    )

    front, markdown = split_front_matter(Path(args.md).read_text(encoding="utf-8"))
    front = meta_keys(front)
    try:
        meta_file = load_meta(args.meta) if args.meta else {}
    except (OSError, ValueError) as exc:
        print(f"error: bad --meta: {exc}", file=sys.stderr)
        return 2
    meta = {**front, **meta_file} if (front or args.meta) else None
    # in-place default targets the markdown's stem, never the (possibly shared)
    # template — writing back onto the bundled default would corrupt it.
    default_out = args.output or Path(args.md).with_suffix(".hwpx")
    gr = _guard_output(default_out)
    section = getattr(args, "section", None)
    marker_token = ("{{" + section + "}}") if section else None
    opts = dict(
        chapter=args.chapter,
        table_template=args.table_template,
        equal_columns=getattr(args, "equal_columns", False),
        caption_box=getattr(args, "caption_box", True),
        table_numbering=getattr(args, "table_numbering", None),
        links=getattr(args, "links", True),
        blue_links=getattr(args, "blue_links", False),
        math=getattr(args, "math", True),
        link_align=getattr(args, "link_align", "auto"),
        literal_numbering=getattr(args, "literal_numbering", False),
        literal_bullets=getattr(args, "literal_bullets", False),
        base_dir=Path(args.md).parent,
    )
    # bare '# 요약' / '# 들어가며' / '# 참고문헌' go to their own markers (#94)
    parts = None if section else _report_parts(template, markdown)
    if parts:
        from ..ops import fill_sections

        result = fill_sections(template, parts, output=gr.target, **opts)
        body = next((md for tok, md in parts if tok == "{{body}}"), markdown)
    else:
        result = fill_from_markdown(
            template, markdown, output=gr.target, marker_token=marker_token,
            strip_other_markers=True, **opts,
        )
        body = markdown
    if getattr(args, "toc", True):  # the golden 목차 section, as `build` does (#132)
        from ..ops.toc import fill_toc

        toc_res = fill_toc(gr.target)
        if toc_res.filled:
            result.toc = toc_res.summary()
        result.warnings += [f"[목차] {w}" for w in toc_res.warnings]
    finish_report_meta(
        result, gr.target, meta,
        fallback_title=first_heading(body), author=args.author,
    )
    wings = _finalize(gr.target, getattr(args, "chapter_header", True))
    if getattr(args, "fit_tails", False):
        _fit_tails_in_place(gr.target)
    if getattr(args, "fit_pages", False):
        _fit_pages_in_place(gr.target)
    _guard_finalize(gr)
    print(f"placed {result.placed} block(s) -> {gr.target}")
    if wings is not None and wings.count:
        print(f"  set the side wing (쪽날개) of {wings.count} chapter(s)")
    _print_meta(result.meta)
    if result.links:
        print(f"  linked {result.links} URL(s) as hyperlink fields")
    if result.equations:
        print(f"  converted {result.equations} LaTeX math span(s) to equations")
    if result.figures:
        print(f"  placed {result.figures} figure(s)")
    _print_toc(result.toc)
    if result.instructions_removed:
        print(f"  removed {result.instructions_removed} instruction paragraph(s)")
    if result.unmapped_roles:
        print(f"  unmapped (fell back to BODY): {', '.join(result.unmapped_roles)}")
    for warning in result.warnings:
        print(f"  warning: {warning}", file=sys.stderr)
    return 0


def _report_parts(template: Path, markdown: str) -> list[tuple[str, str]] | None:
    """The manuscript split by bare 요약/들어가며/참고문헌 H1s, when the template has a
    marker for every part found (and is not a 정책이슈브리프); else None (#94)."""
    import zipfile

    from ..ops.brief import is_brief_template
    from ..ops.report_parts import split_report_parts

    parts = split_report_parts(markdown)
    if not parts or is_brief_template(template):
        return None
    with zipfile.ZipFile(template) as z:
        xml = "".join(
            z.read(n).decode("utf-8", "replace")
            for n in z.namelist()
            if n.startswith("Contents/section")
        )
    return parts if all(tok in xml for tok, _ in parts) else None


def _print_meta(meta: dict | None) -> None:
    """One line on the cover/colophon fill and the document properties (#32)."""
    if not meta:
        return
    if meta.get("filled") or meta.get("blank"):
        line = f"  cover/colophon: filled {len(meta['filled'])} slot(s)"
        if meta.get("blank"):
            line += f", blanked {', '.join(meta['blank'])}"
        print(line)
    props = [f"{k}={meta[k]!r}" for k in ("title", "creator") if meta.get(k)]
    if props:
        print(f"  document info: {', '.join(props)}")


def _add_repro_args(p: argparse.ArgumentParser) -> None:
    """``--seed`` / ``--now``: same input, same output bytes (#141)."""
    from ..ops.determinism import parse_now

    def _now(value: str):
        try:
            return parse_now(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"not an ISO 8601 time: {value!r}") from exc

    p.add_argument(
        "--seed",
        type=int,
        default=None,
        help="draw new paragraph/object/field ids from this seed instead of at random, "
        "so the same input gives the same file (with --now: byte for byte)",
    )
    p.add_argument(
        "--now",
        type=_now,
        default=None,
        metavar="ISO",
        help="use this time (e.g. 2026-01-01T09:00:00+09:00) for every timestamp the "
        "output records — document info, provenance fingerprint, ZIP entries",
    )


def _add_meta_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--meta",
        type=Path,
        default=None,
        metavar="JSON",
        help="cover/colophon metadata (title, report_number, lead_researcher, "
        "co_researchers, pub_date, isbn, …) filled into the {{…}} slots; Markdown "
        "front matter works too. Without either, the slots are left for form fill",
    )
    p.add_argument(
        "--author",
        default=None,
        help="document creator (content.hpf) when the metadata names none "
        "(default: the 연구책임 name, else the profile's name)",
    )


def _print_toc(t: dict | None) -> None:
    """One line on the rewritten 목차 lists (`build`, `write`)."""
    if t:
        print(f"  목차: 차례 {t['headings']} · 표 차례 {t['tables']} · 그림 차례 {t['figures']} "
              + _toc_page_hint(t))


def _toc_page_hint(t: dict) -> str:
    """How each 목차 list gets its page numbers: a field fills them on Hangul's
    차례 새로 고침, a static list needs them typed in."""
    lists = [
        ("차례", t["headings"], t.get("field")),
        ("표 차례", t["tables"], t.get("table_field")),
        ("그림 차례", t["figures"], t.get("figure_field")),
    ]
    refresh = [name for name, n, field in lists if n and field]
    manual = [name for name, n, field in lists if n and not field]
    parts = []
    if refresh:
        parts.append(f"{'·'.join(refresh)}는 한글에서 차례 새로 고침")
    if manual:
        parts.append(f"{'·'.join(manual)}는 직접 입력")
    if not parts:
        return ""
    hint = f"(쪽 번호: {', '.join(parts)}"
    if t["headings"] and not t.get("field") and t.get("matter_outline"):
        hint += " — 요약·들어가며 등의 개요 제목을 새로 고침이 다시 모으므로 차례는 필드 없이 씀"
    elif t["headings"] and not t.get("field"):
        hint += (" — 제목이 개요 문단이 아니라 차례는 필드 없이 씀; "
                 "--literal-numbering이면 차례도 새로 고침")
    return hint + ")"


def _cmd_build(args: argparse.Namespace) -> int:
    with _repro(args):
        return _build(args)


def _build(args: argparse.Namespace) -> int:
    import json

    from ..ops import build_report

    # resolve the output up front so we can guard it and report the path
    try:
        mdata = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"error: bad manifest: {exc}", file=sys.stderr)
        return 2
    out = args.output or mdata.get("output")
    if not out:
        print("error: manifest needs 'output' (or pass -o OUT)", file=sys.stderr)
        return 2
    out = Path(out)
    if not args.output and not out.is_absolute():
        out = Path(args.manifest).parent / out

    gr = _guard_output(out)
    try:
        result = build_report(
            args.manifest, output=gr.target,
            links=getattr(args, "links", None),
            blue_links=getattr(args, "blue_links", None),
            math=getattr(args, "math", None),
            link_align=getattr(args, "link_align", None),
            literal_numbering=getattr(args, "literal_numbering", None),
            literal_bullets=getattr(args, "literal_bullets", None),
            meta=args.meta,
            author=args.author,
            toc=getattr(args, "toc", None),
        )
    except (OSError, ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    wings = _finalize(gr.target, mdata.get("chapter_header", True))
    if getattr(args, "fit_tails", False):
        _fit_tails_in_place(gr.target)
    if getattr(args, "fit_pages", False):
        _fit_pages_in_place(gr.target)
    toc_pages = None
    if args.toc_pages or mdata.get("toc_pages", False):  # last: the fits move pages
        from ..ops import fill_toc_pages

        toc_pages = fill_toc_pages(gr.target)
    _guard_finalize(gr)
    print(f"assembled {result.placed} block(s) -> {gr.target}")
    _print_meta(result.meta)
    if result.links:
        print(f"  linked {result.links} URL(s) as hyperlink fields")
    if result.equations:
        print(f"  converted {result.equations} LaTeX math span(s) to equations")
    if result.figures:
        print(f"  placed {result.figures} figure(s)")
    if wings is not None and wings.count:
        print(f"  set the side wing (쪽날개) of {wings.count} chapter(s)")
    _print_toc(result.toc)
    if toc_pages is not None:
        _print_toc_pages(toc_pages)
    elif result.toc_page_slots:
        print("  차례 쪽 번호는 비워 둠 — 편집을 마친 뒤 `hwp-agent toc pages <파일>`"
              " (또는 build --toc-pages)")
    if result.unmapped_roles:
        print(f"  unmapped (fell back to BODY): {', '.join(result.unmapped_roles)}")
    for warning in result.warnings:
        print(f"  warning: {warning}", file=sys.stderr)
    return 0


def _cmd_eq(args: argparse.Namespace) -> int:
    """LaTeX → Hangul equation script, for pasting into 한글's 수식 편집기 (issue #5)."""
    from ..ops.equation import latex_to_hwp, math_pieces

    src = args.latex if args.latex is not None else sys.stdin.read()
    # accept a bare formula or one still wrapped in $…$ / $$…$$
    pieces = [t for t, k in math_pieces(src.strip()) if k is not None]
    formulas = pieces or [src]
    for latex in formulas:
        res = latex_to_hwp(latex)
        print(res.script)
        for w in res.warnings:
            print(f"  warning: {w}", file=sys.stderr)
    return 0


def _add_link_args(p: argparse.ArgumentParser, *, default_links) -> None:
    """``--no-links`` / ``--blue-links`` (issue #27), shared by write and build.

    build passes ``None`` defaults so the manifest's own keys apply unless a flag
    is given."""
    p.add_argument(
        "--no-links",
        dest="links",
        action="store_false",
        default=default_links,
        help="keep [text](url) and bare URLs as plain text "
        "(default: Hangul hyperlink fields, Ctrl+click to open)",
    )
    p.add_argument(
        "--blue-links",
        dest="blue_links",
        action="store_true",
        default=None if default_links is None else False,
        help="draw link text blue + underlined (default: the template's 하이퍼링크 "
        "style if it has one, else the surrounding text's look)",
    )
    p.add_argument(
        "--no-math",
        dest="math",
        action="store_false",
        default=default_links,
        help="keep $…$ / $$…$$ as plain text (default: LaTeX → Hangul equation objects)",
    )
    p.add_argument(
        "--link-align",
        dest="link_align",
        choices=["auto", "left", "keep"],
        default=None if default_links is None else "auto",
        help="paragraph alignment for URLs: auto (left-align if unbroken URL >= 30 chars), "
        "left (always left-align links), keep (keep template alignment, default: auto)",
    )


def _add_literal_args(p: argparse.ArgumentParser, *, default_literal) -> None:
    """``--literal-numbering`` / ``--literal-bullets`` (issue #52), shared by write and build.

    build passes ``None`` defaults so the manifest's own keys apply unless a flag
    is given."""
    p.add_argument(
        "--literal-numbering",
        dest="literal_numbering",
        action="store_true",
        default=default_literal,
        help="keep Markdown heading numbers as literal text without template autonum",
    )
    p.add_argument(
        "--literal-bullets",
        dest="literal_bullets",
        action="store_true",
        default=default_literal,
        help="keep bullet markers (-, □, ◦) as literal text in body paragraphs",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hwp-agent",
        description="Edit HWP/HWPX documents directly, without a lossy DOCX round-trip.",
    )
    parser.add_argument(
        "--version", action="version", version=f"hwp-agent {__version__}"
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    conv = sub.add_parser("convert", help="convert an HWP file to HWPX")
    conv.add_argument("input", type=Path, help="source .hwp file (never modified)")
    conv.add_argument("output", type=Path, help="destination .hwpx file")
    conv.add_argument(
        "--jar",
        type=Path,
        default=None,
        help="path to hwp2hwpx.jar (default: vendor/hwp2hwpx.jar or $HWP2HWPX_JAR)",
    )
    conv.set_defaults(func=_cmd_convert)

    setup = sub.add_parser(
        "setup",
        help="download the converter jar and/or register the MCP server in AI clients",
    )
    setup.add_argument(
        "--force", action="store_true", help="re-download even if the jar exists"
    )
    setup.add_argument(
        "--register",
        action="append",
        nargs="?",
        const="auto",
        default=None,
        metavar="CLIENTS",
        help="register hwp-agent MCP server in AI client configs "
        "(comma-separated: claude, claude-desktop, claude-code, codex, gemini, all, auto)",
    )
    setup.add_argument(
        "--unregister",
        action="append",
        nargs="?",
        const="all",
        default=None,
        metavar="CLIENTS",
        help="remove hwp-agent MCP server from AI client configs "
        "(default when no value given: all)",
    )
    setup.add_argument(
        "--matching-command",
        dest="matching_command",
        default=None,
        metavar="PATH",
        help="only unregister entries whose command matches this path",
    )
    setup.add_argument(
        "--detect",
        action="store_true",
        help="list detected AI clients on this machine",
    )
    setup.add_argument(
        "--command",
        dest="mcp_command",
        default=None,
        metavar="PATH",
        help="explicit hwp-agent executable path to write into MCP configs",
    )
    setup.add_argument(
        "--guide-out",
        dest="guide_out",
        type=Path,
        default=None,
        metavar="FILE",
        help="write the registration guide text (UTF-8 with BOM) to a file",
    )
    setup.add_argument(
        "--dry-run",
        action="store_true",
        help="preview MCP config changes without writing files",
    )
    setup.add_argument(
        "--json",
        action="store_true",
        help="emit MCP registration/detection report as JSON",
    )
    setup.set_defaults(func=_cmd_setup)

    srv = sub.add_parser("serve", help="run the self-hosted web UI + REST API server")
    srv.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    srv.add_argument("--port", type=int, default=8765, help="port (default 8765)")
    srv.set_defaults(func=_cmd_serve)

    mcpp = sub.add_parser("mcp", help="run the local stdio MCP server (for AI clients)")
    mcpp.set_defaults(func=_cmd_mcp)

    meta = sub.add_parser("meta", help="show or set HWPX document metadata")
    meta.add_argument("file", type=Path, help=".hwpx file")
    meta.add_argument(
        "--set",
        action="append",
        metavar="KEY=VALUE",
        help="set a field (repeatable); keys: title, language, creator, subject, "
        "description, keyword, date, created, modified, lastsaveby",
    )
    meta.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="write to a different file (default: edit in place)",
    )
    meta.set_defaults(func=_cmd_meta)

    form = sub.add_parser("form", help="discover or fill form slots in an HWPX")
    form_sub = form.add_subparsers(dest="action", metavar="<analyze|fill>")

    fa = form_sub.add_parser("analyze", help="list fillable slots")
    fa.add_argument("file", type=Path, help=".hwpx form")
    fa.add_argument("--json", action="store_true", help="emit slots as JSON (for an AI)")
    fa.add_argument(
        "--grid",
        action="store_true",
        help="list every table cell with its cell:<table>:<row>:<col> fill path",
    )
    fa.set_defaults(func=_cmd_form)

    faf = form_sub.add_parser(
        "autofit", help="rebalance a table's column widths by content (no text change)"
    )
    faf.add_argument("file", type=Path, help=".hwpx form")
    faf.add_argument("--table", type=int, default=0, help="table index (document order, default 0)")
    faf.add_argument(
        "--min-width", action="append", metavar="COL=N", dest="min_width",
        help="pin a column's minimum width in HWPUNIT (repeatable)",
    )
    faf.add_argument("--json", action="store_true", help="emit the width summary as JSON")
    faf.add_argument(
        "-o", "--output", type=Path, default=None, help="destination (default in place)"
    )
    faf.set_defaults(func=_cmd_form)

    ff = form_sub.add_parser("fill", help="fill slots by name/path/profile")
    ff.add_argument("file", type=Path, help=".hwpx form")
    ff.add_argument("--map", type=Path, default=None, help="JSON file of {slot: value}")
    ff.add_argument(
        "--set", action="append", metavar="KEY=VALUE", help="fill one slot (repeatable)"
    )
    ff.add_argument(
        "--profile",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help="auto-fill from a personal-data profile "
        "(default: ~/.config/hwp-agent/profile.json)",
    )
    ff.add_argument(
        "--date", choices=["today"], default=None, help="resolve date slots to today"
    )
    ff.add_argument(
        "--allow-table-flow",
        dest="allow_table_flow",
        action="store_true",
        help="let long cell content flow across pages (treatAsChar=0, pageBreak=CELL) "
        "instead of being truncated — changes the table's layout semantics (issue #12)",
    )
    ff.add_argument(
        "--precise",
        dest="precise",
        action="store_true",
        default=True,
        help="precise label-cell detection (default)",
    )
    ff.add_argument(
        "--no-precise",
        dest="precise",
        action="store_false",
        help="emit every empty-neighbour cell as a slot (blank templates)",
    )
    ff.add_argument(
        "--delete-rows",
        dest="delete_rows",
        action="append",
        metavar="cell:T:S-E",
        help="delete table T's rows S..E (0-based, inclusive; repeatable). Runs "
        "first, on the original row numbers (issue #43)",
    )
    ff.add_argument(
        "--append-rows",
        dest="append_rows",
        action="append",
        metavar="cell:T:+N",
        help="append N blank copies of table T's last row (format kept, text "
        "cleared). Runs after --delete-rows and before --set, so --set can fill "
        "the new rows (see `form analyze --grid`)",
    )
    ff.add_argument(
        "--repeat-group",
        dest="repeat_group",
        action="append",
        metavar="cell:T:S-E:+N",
        help="insert N blank copies of table T's rows S..E right after row E "
        "(e.g. a shaded category row + its detail rows). Same phase as "
        "--append-rows; rows are numbered after --delete-rows. Ranges must not "
        "overlap within one call",
    )
    ff.add_argument("--json", action="store_true", help="emit fill report as JSON")
    ff.add_argument("-o", "--output", type=Path, default=None, help="output file")
    ff.set_defaults(func=_cmd_form)

    form.set_defaults(func=lambda _args: (form.print_help(), 0)[1])

    vfy = sub.add_parser(
        "verify",
        help="check a rendered PDF's quality with a vision model "
        "(missing figures, broken layout, blank pages)",
    )
    vfy.add_argument(
        "file",
        type=Path,
        help="PDF (Hancom-rendered, authoritative), or .hwp/.hwpx (rendered first; "
        "see --engine)",
    )
    vfy.add_argument(
        "--engine", choices=("auto", "hwp2pdf", "local", "remote", "rhwp"), default=None,
        help="render engine for .hwp/.hwpx input (same as `pdf --engine`; default auto)",
    )
    vfy.add_argument(
        "--rhwp", default=None,
        help="path to the rhwp CLI for .hwp/.hwpx input (default: $RHWP_BIN or PATH)",
    )
    vfy.add_argument("--dpi", type=int, default=150, help="rasterization DPI (default 150)")
    vfy.add_argument(
        "--model", default="claude-opus-4-8", help="vision model (default claude-opus-4-8)"
    )
    vfy.add_argument(
        "--max-pages", type=int, default=None, dest="max_pages",
        help="only check the first N pages",
    )
    vfy.add_argument(
        "--bands",
        action="store_true",
        help="deterministic section-band check: group pages by recurring background "
        "(쪽날개) image to reveal 표지/목차/본문/참고문헌 boundaries — no vision/API key "
        "needed. Catches content landing in the wrong section (issue #10).",
    )
    vfy.add_argument("--json", action="store_true", help="emit the report as JSON")
    vfy.set_defaults(func=_cmd_verify)

    rpdf = sub.add_parser(
        "pdf", help="render an HWP/HWPX to PDF (Hancom via hwp2pdf if usable, else rhwp)",
    )
    rpdf.add_argument("input", type=Path, help="source .hwp/.hwpx file")
    rpdf.add_argument(
        "-o", "--output", type=Path, default=None,
        help="destination .pdf (default: alongside input)",
    )
    rpdf.add_argument(
        "--engine", choices=("auto", "hwp2pdf", "local", "remote", "rhwp"), default=None,
        help="auto (default, or $HWP_AGENT_RENDER_ENGINE) = hwp2pdf-cli on this PC → "
        "hwp2pdf server → rhwp, skipping any that would overlap a running Hangul; "
        "hwp2pdf = Hancom only (cli → server); local / remote / rhwp = that one only",
    )
    rpdf.add_argument("--rhwp", default=None, help="path to the rhwp CLI (Tier-1)")
    rpdf.add_argument(
        "--config", type=Path, default=None,
        help="hwp2pdf server config (default: ~/.config/hwp-agent/hwp2pdf.json)",
    )
    rpdf.add_argument(
        "--timeout", type=int, default=None, dest="timeout",
        help="hwp2pdf convert timeout in seconds (overrides config)",
    )
    rpdf.set_defaults(func=_cmd_pdf)

    rdocx = sub.add_parser(
        "docx", help="render an HWP/HWPX to DOCX (Hancom only: hwp2pdf-cli → server)",
    )
    rdocx.add_argument("input", type=Path, help="source .hwp/.hwpx file")
    rdocx.add_argument(
        "-o", "--output", type=Path, default=None,
        help="destination .docx (default: alongside input)",
    )
    rdocx.add_argument(
        "--config", type=Path, default=None, help="hwp2pdf server config",
    )
    rdocx.add_argument(
        "--engine", choices=("hwp2pdf", "local", "remote"), default="hwp2pdf",
        help="hwp2pdf = this PC's hwp2pdf-cli, else the server; local / remote = that one only",
    )
    rdocx.add_argument(
        "--timeout", type=int, default=None, dest="timeout",
        help="convert timeout in seconds (overrides config)",
    )
    rdocx.set_defaults(func=_cmd_docx)

    sgn = sub.add_parser(
        "sign",
        help="stamp a signature image on the \"(인)\" mark of a PDF (an .hwp/.hwpx is "
        "rendered to PDF first)",
    )
    sgn.add_argument("input", type=Path, help="source .pdf / .hwpx / .hwp")
    sgn.add_argument(
        "-o", "--output", type=Path, default=None,
        help="signed .pdf (default: <input>_서명.pdf alongside the input)",
    )
    sgn.add_argument(
        "--image", type=Path, default=None,
        help="signature image, transparent-background PNG preferred "
        "(default: profile.json \"signature_image\")",
    )
    sgn.add_argument(
        "--profile", type=Path, default=None,
        help="profile holding signature_image (default: ~/.config/hwp-agent/profile.json)",
    )
    sgn.add_argument(
        "--anchor", action="append", default=None,
        help="mark text to sign on; repeatable, first found wins "
        "(default: \"(인)\", then \"(서명)\", then \"서명\")",
    )
    sgn.add_argument("--width", type=float, default=72.0, help="signature width in pt (72)")
    sgn.add_argument("--page", type=int, default=None, help="only look on this page (1-based)")
    sgn.add_argument(
        "--all", action="store_true",
        help="sign every mark found (default: only the last one in the document)",
    )
    sgn.add_argument("--dx", type=float, default=0.0, help="nudge right, in pt")
    sgn.add_argument("--dy", type=float, default=0.0, help="nudge down, in pt")
    sgn.add_argument(
        "--preview", type=Path, default=None,
        help="also save a PNG crop around each signature (to check the placement)",
    )
    sgn.add_argument(
        "--dry-run", action="store_true",
        help="report where it would sign (and --preview), without writing the PDF",
    )
    sgn.add_argument(
        "--engine", choices=("auto", "hwp2pdf", "local", "remote", "rhwp"), default=None,
        help="PDF engine for .hwp/.hwpx input (same as `hwp-agent pdf`)",
    )
    sgn.add_argument("--json", action="store_true", help="emit the result as JSON")
    sgn.set_defaults(func=_cmd_sign)

    wm = sub.add_parser(
        "watermark",
        help="add a text or picture watermark to every page (as the page background, "
        "like 쪽 테두리/배경 → 그림 + 워터마크 효과)",
    )
    wm.add_argument("input", type=Path, help="source .hwpx")
    wm.add_argument(
        "-o", "--output", type=Path, default=None,
        help="output .hwpx (default: <input>_워터마크.hwpx alongside the input)",
    )
    wm_what = wm.add_mutually_exclusive_group(required=True)
    wm_what.add_argument("--text", default=None, help="watermark text (\\n for a line break)")
    wm_what.add_argument("--image", type=Path, default=None, help="watermark picture (PNG/JPG…)")
    wm.add_argument("--font", default=None,
                    help="font name or .ttf/.otf path for --text (default: 함초롬돋움)")
    wm.add_argument("--size", type=float, default=80.0, help="text size in pt (80)")
    wm.add_argument("--color", default="#000000", help="text color, #RRGGBB (#000000)")
    wm.add_argument("--angle", type=float, default=None,
                    help="rotation in degrees, as in Hangul's dialog; -45 runs ↗ "
                    "(default: -45 for text, 0 for a picture)")
    wm.add_argument("--transparency", type=float, default=None,
                    help="percent, 0-99 (default: 0 with --effect watermark, which already "
                    "fades it; else 50 for text, 0 for a picture)")
    wm.add_argument("--scale", type=float, default=60.0,
                    help="picture width as percent of the page width (60)")
    wm.add_argument("--effect", choices=("watermark", "none", "gray", "bw"), default="watermark",
                    help="picture effect: Hangul's 워터마크 효과 (default), none, gray, bw")
    wm.add_argument("--brightness", type=int, default=0,
                    help="-100..100, used when --effect is not watermark (0)")
    wm.add_argument("--contrast", type=int, default=0,
                    help="-100..100, used when --effect is not watermark (0)")
    wm.add_argument("--position", choices=("paper", "page"), default="paper",
                    help="fill the whole paper (종이 기준) or the area inside the margins "
                    "(쪽 기준)")
    wm.add_argument("--force", action="store_true",
                    help="overwrite a section's existing page background")
    wm.add_argument("--json", action="store_true", help="emit the result as JSON")
    wm.set_defaults(func=_cmd_watermark)

    cls = sub.add_parser("classify", help="classify a doc: structured | weak | flat")
    cls.add_argument("file", type=Path, help=".hwpx file")
    cls.set_defaults(func=_cmd_classify)

    sty = sub.add_parser("styles", help="show machine style roles (for an AI)")
    sty.add_argument("file", type=Path, help=".hwpx file")
    sty.add_argument("--json", action="store_true", help="emit roles + styles as JSON")
    sty.set_defaults(func=_cmd_styles)

    chk = sub.add_parser(
        "check",
        aliases=["doctor"],
        help="check a template's style system (gaps, hierarchy, unmapped styles)",
    )
    chk.add_argument("file", type=Path, help=".hwpx template")
    chk.add_argument("--json", action="store_true", help="emit the full report as JSON")
    chk.set_defaults(func=_cmd_check)

    norm = sub.add_parser(
        "normalize",
        help="declare AI:HEADING_n/AI:BULLET_n on a flat template so classify/write work",
    )
    norm.add_argument("file", type=Path, help=".hwpx flat template (never modified)")
    norm.add_argument(
        "-o", "--output", type=Path, default=None,
        help="output path (default: <input>.normalized.hwpx)",
    )
    norm.add_argument("--dry-run", action="store_true", help="print the plan, write nothing")
    norm.add_argument(
        "--drop-linesegarray",
        dest="drop_linesegarray",
        action="store_true",
        help="also clear stale <hp:linesegarray> caches (issue #15) so Hangul "
        "recomputes line layout on open — fixes lines piled onto one",
    )
    norm.add_argument("--json", action="store_true", help="emit the report as JSON")
    norm.set_defaults(func=_cmd_normalize)

    fit = sub.add_parser("fit", help="layout-fitting adjustments (tails, pages)")
    fit_sub = fit.add_subparsers(dest="fit_subcommand", required=True)

    ft = fit_sub.add_parser(
        "tails",
        help="shorten paragraph widow tail lines by slightly reducing spacing/ratio",
    )
    ft.add_argument("file", type=Path, help="HWPX file to inspect or adjust")
    ft.add_argument(
        "-o", "--output", type=Path, default=None,
        help="output path (default: in-place)",
    )
    ft.add_argument(
        "--max-chars",
        type=int,
        default=4,
        help="maximum characters on the last line to consider a widow tail (default: 4)",
    )
    ft.add_argument(
        "--min-spacing",
        type=int,
        default=-5,
        help="minimum letter-spacing percentage (default: -5)",
    )
    ft.add_argument(
        "--min-ratio",
        type=int,
        default=95,
        help="minimum character ratio percentage (default: 95)",
    )
    ft.add_argument(
        "--include-footnotes",
        action="store_true",
        default=False,
        help="also fit footnote paragraphs (default: False)",
    )
    ft.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="show candidates and adjustments without modifying the file",
    )
    ft.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="emit the report as JSON",
    )
    ft.set_defaults(func=_cmd_fit_tails)

    fp = fit_sub.add_parser(
        "pages",
        help="pull a short chunk back onto the previous page by slightly tightening "
        "that page's paragraph/line spacing (report-only when it cannot fit)",
    )
    fp.add_argument("file", type=Path, help="HWPX file to inspect or adjust")
    fp.add_argument(
        "-o", "--output", type=Path, default=None, help="output path (default: in-place)",
    )
    fp.add_argument(
        "--max-spacing-cut", type=int, default=50,
        help="largest cut of paragraph spacing before/after, %% (default: 50)",
    )
    fp.add_argument(
        "--max-linespacing-cut", type=int, default=10,
        help="largest cut of line spacing, %% of its value (default: 10, 160%%→144%%)",
    )
    fp.add_argument(
        "--gap-threshold", type=float, default=25.0,
        help="bottom band (%% of the body height) reported as too large (default: 25)",
    )
    fp.add_argument(
        "--max-lines", type=int, default=3,
        help="largest chunk (lines) pulled back from a nearly full page (default: 3)",
    )
    fp.add_argument(
        "--fit-tails", action="store_true", default=False,
        help="shorten widow tail lines first (fit tails), then fill pages",
    )
    fp.add_argument(
        "--dry-run", action="store_true", default=False,
        help="report per page without modifying the file",
    )
    fp.add_argument("--json", action="store_true", default=False, help="emit the report as JSON")
    fp.set_defaults(func=_cmd_fit_pages)

    ins = sub.add_parser(
        "instructions", help="show a template's AI:INSTRUCTION directions and {{slots}}"
    )
    ins.add_argument("file", type=Path, help=".hwpx template")
    ins.add_argument("--json", action="store_true", help="emit directions + slots as JSON")
    ins.set_defaults(func=_cmd_instructions)

    ext = sub.add_parser(
        "extract",
        help="extract an HWPX as body-focused Markdown (complex tables unmerged)",
    )
    ext.add_argument("file", type=Path, help=".hwpx file")
    ext.add_argument(
        "--body-only",
        action="store_true",
        help="skip front matter (cover, TOC, ...): emit from the first level-1 heading on",
    )
    ext.add_argument("-o", "--output", type=Path, default=None, help="output .md file")
    ext.set_defaults(func=_cmd_extract)

    img = sub.add_parser(
        "image", help="list or replace embedded figure images in an HWPX"
    )
    img_sub = img.add_subparsers(dest="action", metavar="<list|replace>")

    il = img_sub.add_parser("list", help="list figure image slots (ref, format, size, caption)")
    il.add_argument("file", type=Path, help=".hwpx file")
    il.add_argument("--json", action="store_true", help="emit slots as JSON (for an AI)")
    il.set_defaults(func=_cmd_image)

    ir = img_sub.add_parser("replace", help="replace one figure image in place")
    ir.add_argument("file", type=Path, help=".hwpx file")
    ir.add_argument("image", type=Path, help="new image file")
    ir.add_argument("--ref", default=None, help="target by binaryItemIDRef (e.g. image7)")
    ir.add_argument(
        "--caption", default=None, help="target by caption text (exact, then substring)"
    )
    ir.add_argument(
        "--fit",
        choices=("aspect", "none"),
        default="aspect",
        help="aspect: keep width, recompute height so the image isn't stretched "
        "(default); none: leave the box as-is",
    )
    ir.add_argument("-o", "--output", type=Path, default=None, help="output file")
    ir.set_defaults(func=_cmd_image)

    img.set_defaults(func=lambda _args: (img.print_help(), 0)[1])

    toc = sub.add_parser("toc", help="차례 (table of contents) fields")
    toc_sub = toc.add_subparsers(dest="action", metavar="<restyle|pages>")
    tr = toc_sub.add_parser(
        "restyle",
        help="after a 차례 새로 고침 in Hangul (and saving): set the 차례 link text, which "
        "Hangul paints blue + underlined, back to the 차례 styles' look",
    )
    tr.add_argument("file", type=Path, help=".hwpx file saved by Hangul")
    tr.add_argument("-o", "--output", type=Path, default=None, help="output file")
    tr.add_argument(
        "--drop-titles",
        action="store_true",
        help="also remove the '<제목 차례>' / '<표 차례>' title lines Hangul inserts "
        "(they come back on the next refresh)",
    )
    tr.add_argument("--json", action="store_true", help="emit the result as JSON")
    tr.set_defaults(func=_cmd_toc)
    tp = toc_sub.add_parser(
        "pages",
        help="정책이슈브리프: write the 차례 page numbers, read off a render of the file "
        "(run again after editing it by hand)",
    )
    tp.add_argument("file", type=Path, help=".hwpx file made by build")
    tp.add_argument("-o", "--output", type=Path, default=None, help="output file")
    tp.add_argument(
        "--engine", choices=("hwp2pdf", "rhwp"), default="hwp2pdf",
        help="hwp2pdf = Hangul on this PC or the server (default); rhwp only "
        "approximates Hangul's page breaks, so its numbers can be off",
    )
    tp.set_defaults(func=_cmd_toc_pages)
    toc.set_defaults(func=lambda _args: (toc.print_help(), 0)[1])

    txt = sub.add_parser(
        "text",
        help="insert paragraphs into an already type-set HWPX (no re-typeset)",
    )
    txt_sub = txt.add_subparsers(dest="action", metavar="<find|insert>")

    tf = txt_sub.add_parser("find", help="list paragraphs matching an anchor")
    tf.add_argument("file", type=Path, help=".hwpx file")
    tf.add_argument("anchor", help="text to look for (substring)")
    tf.add_argument("--json", action="store_true", help="emit matches as JSON")
    tf.set_defaults(func=_cmd_text)

    ti = txt_sub.add_parser("insert", help="insert Markdown paragraphs next to an anchor")
    ti.add_argument("file", type=Path, help=".hwpx file")
    ti.add_argument("--after", default=None, help="anchor paragraph to insert after")
    ti.add_argument("--before", default=None, help="anchor paragraph to insert before")
    ti.add_argument("--md", type=Path, default=None, help="Markdown file to insert")
    ti.add_argument("--text", default=None, help="Markdown text to insert")
    ti.add_argument(
        "--occurrence",
        type=int,
        default=None,
        help="1-based pick when the anchor matches several paragraphs",
    )
    ti.add_argument(
        "--anchor-level",
        type=int,
        default=1,
        help="which Markdown bullet level the anchor paragraph itself sits at "
        "(default 1: a top-level bullet lands where the anchor is)",
    )
    ti.add_argument("-o", "--output", type=Path, default=None, help="output file")
    ti.set_defaults(func=_cmd_text)

    txt.set_defaults(func=lambda _args: (txt.print_help(), 0)[1])

    wr = sub.add_parser(
        "write",
        aliases=["author"],
        help="write Markdown into a structured template, using its styles",
    )
    wr.add_argument("md", type=Path, help="Markdown content file to write")
    wr.add_argument(
        "--template",
        type=Path,
        default=None,
        help=".hwpx template to fill (default: $HWP_AGENT_TEMPLATE, "
        "~/.config/hwp-agent/template.hwpx, or the bundled content template)",
    )
    wr.add_argument(
        "--chapter",
        default=None,
        help="chapter label/number for table captions (e.g. 7, A); "
        "recommended — auto-detection is unreliable on real documents",
    )
    wr.add_argument(
        "--table-template",
        default=None,
        metavar="CAPTION",
        help="caption text of the table whose format generated tables copy "
        "(use when the {{table_template}} token was consumed by a prior run)",
    )
    wr.add_argument(
        "--equal-columns",
        dest="equal_columns",
        action="store_true",
        help="keep generated table columns equal-width (default: fold as few cells as possible)",
    )
    wr.add_argument(
        "--no-caption-box",
        dest="caption_box",
        action="store_false",
        help="table and figure titles as ordinary captions even when the template has a "
        "{{table_title_box}} text box (default: fill a copy of that box per table)",
    )
    wr.add_argument(
        "--table-numbering",
        choices=("serial", "chapter"),
        default=None,
        help="table and figure numbers: serial '<표 1>' through the document, or per chapter "
        "'<표 Ⅱ-1>' (default: what the template's title box declares, else per chapter)",
    )
    wr.add_argument(
        "--section",
        default=None,
        choices=["summary", "intro", "body", "references", "appendix"],
        help="which marker to fill in a multi-marker template "
        "(default: {{body}} if present, else the first marker)",
    )
    _add_link_args(wr, default_links=True)
    _add_literal_args(wr, default_literal=False)
    wr.add_argument(
        "--fit-tails",
        action="store_true",
        default=False,
        help="shorten widow tail lines (layout: saved linesegarray > hwp2pdf > rhwp; "
        "warns and skips if none)",
    )
    wr.add_argument(
        "--fit-pages",
        action="store_true",
        default=False,
        help="pull short chunks back onto the previous page after --fit-tails "
        "(layout: saved linesegarray > hwp2pdf > rhwp; warns and skips if none)",
    )
    wr.add_argument(
        "--no-chapter-header",
        dest="chapter_header",
        action="store_false",
        default=True,
        help="leave the odd-page side wings (쪽날개) as the template has them "
        "(default: each chapter gets its own, like `build`)",
    )
    wr.add_argument(
        "--no-toc",
        dest="toc",
        action="store_false",
        default=True,
        help="keep the template's 목차 as is (default: rewrite 차례·표 차례·그림 차례 "
        "from the body headings and captions, like `build`; page numbers are left "
        "for Hangul's 차례 새로 고침)",
    )
    _add_meta_args(wr)
    _add_repro_args(wr)
    wr.add_argument("-o", "--output", type=Path, default=None, help="output file")
    wr.set_defaults(func=_cmd_write)

    eq = sub.add_parser(
        "eq",
        help="convert LaTeX math to a Hangul equation script (paste into 수식 편집기)",
    )
    eq.add_argument(
        "latex", nargs="?", default=None,
        help="the formula (default: read stdin; $…$ wrappers are accepted)",
    )
    eq.set_defaults(func=_cmd_eq)

    bd = sub.add_parser(
        "build",
        help="assemble a multi-section report from a JSON manifest "
        "(요약·들어가며·본문·참고문헌 → 각 섹션)",
    )
    bd.add_argument("manifest", type=Path, help="JSON manifest (template + parts by marker)")
    bd.add_argument(
        "-o", "--output", type=Path, default=None,
        help="output file (overrides the manifest's 'output')",
    )
    _add_link_args(bd, default_links=None)
    _add_literal_args(bd, default_literal=None)
    bd.add_argument(
        "--fit-tails",
        action="store_true",
        default=False,
        help="shorten widow tail lines (layout: saved linesegarray > hwp2pdf > rhwp; "
        "warns and skips if none)",
    )
    bd.add_argument(
        "--fit-pages",
        action="store_true",
        default=False,
        help="pull short chunks back onto the previous page after --fit-tails "
        "(layout: saved linesegarray > hwp2pdf > rhwp; warns and skips if none)",
    )
    bd.add_argument(
        "--toc-pages",
        action="store_true",
        default=False,
        help="정책이슈브리프: also write the 차례 page numbers, read off a Hangul render "
        "(this PC or the hwp2pdf server; warns and leaves them blank if neither)",
    )
    bd.add_argument(
        "--no-toc",
        dest="toc",
        action="store_false",
        default=None,
        help="keep the template's 목차 as is (default: rewrite 차례·표 차례·그림 차례 "
        "from the headings and captions; page numbers are left for Hangul's "
        "차례 새로 고침)",
    )
    _add_meta_args(bd)
    _add_repro_args(bd)
    bd.set_defaults(func=_cmd_build)

    return parser


def _force_utf8_stdio() -> None:
    """Windows 콘솔·파이프(cp1252/cp949)에서도 한글 출력이 UnicodeEncodeError로 죽지 않게 한다."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def main(argv: Sequence[str] | None = None) -> int:
    global _ACTIVE_HWPX
    _force_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    # validate input files up front so a missing path is a clear message, not a
    # Python traceback (output paths are never checked — they're created).
    for attr in ("input", "file", "template", "md", "image", "manifest"):
        path = getattr(args, attr, None)
        if path is not None and not Path(path).is_file():
            print(f"error: 파일을 찾을 수 없습니다: {path}", file=sys.stderr)
            return 2
    _quiet_hwpx_logging()
    src = (
        getattr(args, "template", None)
        or getattr(args, "file", None)
        or getattr(args, "input", None)
    )
    _ACTIVE_HWPX = str(src) if src else None
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
