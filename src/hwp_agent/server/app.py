"""FastAPI app: web upload UI + REST API for hwp-agent."""

from __future__ import annotations

import base64
import json
import os
import shutil
import tempfile
from pathlib import Path

from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.background import BackgroundTask

from ..ops import (
    analyze_form,
    autofit_table,
    dump_grid,
    fill_form,
    fill_from_profile,
    load_profile,
    parse_min_widths,
    parse_row_ops,
)

API_KEY_ENV = "HWP_AGENT_API_KEY"  # optional; if set, REST API requires X-API-Key
REPORT_HEADER = "X-HWP-Agent-Report"  # bounded JSON summary riding along a download
_API_KEY_HEADER = Header(default=None, alias="X-API-Key")


def _require_key(request_key: str | None) -> None:
    expected = os.environ.get(API_KEY_ENV)
    if expected and request_key != expected:
        raise HTTPException(status_code=401, detail="invalid or missing API key")


def _ensure_hwpx(src: Path, workdir: Path) -> Path:
    """Return an .hwpx path: convert in place if a .hwp was uploaded."""
    if src.suffix.lower() == ".hwpx":
        return src
    from ..convert import Hwp2HwpxBackend

    backend = Hwp2HwpxBackend()
    if not backend.is_available():
        raise HTTPException(
            status_code=503,
            detail="conversion needs Java + the converter jar; run `hwp-agent setup` "
            "on the server, or upload an .hwpx instead.",
        )
    out = workdir / (src.stem + ".hwpx")
    result = backend.convert(src, out)
    if result.returncode != 0 or not out.is_file():
        raise HTTPException(status_code=500, detail="hwp→hwpx conversion failed")
    return out


def _save_upload(upload: UploadFile, workdir: Path) -> Path:
    name = Path(upload.filename or "form.hwpx").name
    dest = workdir / name
    with dest.open("wb") as fh:
        shutil.copyfileobj(upload.file, fh)
    return dest


def _header_summary(report: dict) -> str:
    """Bounded header form of a report: list fields collapse to their counts.

    Headers have per-header/total size limits at clients and proxies, and a fill
    report grows with every mapping key — the full report goes in the body
    (``response=json``), never in a header. ASCII-escaped: headers are latin-1.
    """
    return json.dumps(
        {k: (len(v) if isinstance(v, list) else v) for k, v in report.items()},
        ensure_ascii=True,
    )


def _download(
    path: Path, workdir: Path, filename: str, report: dict | None = None
) -> FileResponse:
    headers = {REPORT_HEADER: _header_summary(report)} if report is not None else None
    return FileResponse(
        path,
        filename=filename,
        media_type="application/octet-stream",
        headers=headers,
        background=BackgroundTask(shutil.rmtree, workdir, ignore_errors=True),
    )


def _process_upload(upload: UploadFile, suffix: str, edit, response: str = "file"):
    """Save → (convert) → ``edit(hwpx, out) -> report`` → return ``out``.

    ``response="file"`` downloads the .hwpx with a bounded summary header;
    ``response="json"`` returns ``{"report", "filename", "file_base64"}`` so the
    complete report travels in the body.

    ``ValueError`` from ``edit`` (bad row spec, split merge, bad mapping JSON…)
    becomes a 422 with nothing returned; the temp dir is always cleaned up.
    """
    workdir = Path(tempfile.mkdtemp(prefix="hwpsrv-"))
    try:
        src = _save_upload(upload, workdir)
        hwpx = _ensure_hwpx(src, workdir)
        out = workdir / (Path(upload.filename or "form").stem + suffix)
        if response not in ("file", "json"):
            raise ValueError(f"response must be 'file' or 'json', got {response!r}")
        report = edit(hwpx, out)
        if response == "json":
            payload = {
                "report": report,
                "filename": out.name,
                "file_base64": base64.b64encode(out.read_bytes()).decode("ascii"),
            }
            shutil.rmtree(workdir, ignore_errors=True)
            return JSONResponse(payload)
        return _download(out, workdir, out.name, report)
    except HTTPException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    except ValueError as exc:  # RowOpError, json.JSONDecodeError, …
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


_PAGE = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>HWP 폼 자동 채우기</title>
<style>
 body{font-family:system-ui,sans-serif;max-width:640px;margin:6vh auto;padding:0 1.2rem;color:#222}
 h1{font-size:1.4rem} .card{border:1px solid #ddd;border-radius:12px;padding:1.4rem;margin-top:1rem}
 label{display:block;margin:.8rem 0 .3rem;font-weight:600} input[type=file]{width:100%}
 .row{display:flex;gap:1.2rem;align-items:center;margin:.6rem 0}
 button{margin-top:1.2rem;background:#1a6;color:#fff;border:0;border-radius:8px;padding:.8rem 1.4rem;font-size:1rem;cursor:pointer}
 .muted{color:#777;font-size:.9rem}
</style></head><body>
<h1>HWP 평가위원 폼 자동 채우기</h1>
<p class="muted">폼 파일(.hwp 또는 .hwpx)을 올리면 저장된 내 정보로 채워 돌려드립니다. 파일은 이 서버에만 머뭅니다.</p>
<div class="card">
<form action="fill" method="post" enctype="multipart/form-data">
  <label>① 폼 파일</label>
  <input type="file" name="file" accept=".hwp,.hwpx" required>
  <div class="row"><input type="checkbox" id="t" name="date" value="today" checked><label for="t" style="margin:0">오늘 날짜로 작성일 채우기</label></div>
  __TOKEN_FIELD__
  <button type="submit">② 내 정보로 채우기 → 내려받기</button>
</form>
</div>
<p class="muted">채워지지 않은 칸(주소·계좌 등 서식마다 다름)은 받은 파일에서 직접 확인하세요.</p>
</body></html>"""


def create_app() -> FastAPI:
    app = FastAPI(
        title="hwp-agent",
        version="0.1.0",
        description="Fill and convert Korean HWP/HWPX forms. Self-hosted; files stay "
        "on this server. Use as a ChatGPT custom-GPT Action or a web upload page.",
    )
    web_token = os.environ.get("HWP_AGENT_WEB_TOKEN", "")

    def _check_web_token(token: str | None) -> None:
        if web_token and token != web_token:
            raise HTTPException(status_code=403, detail="missing or wrong token")

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse)
    def home(token: str | None = None) -> str:
        _check_web_token(token)
        field = (
            f'<input type="hidden" name="token" value="{token}">' if web_token else ""
        )
        return _PAGE.replace("__TOKEN_FIELD__", field)

    @app.post("/fill")
    def web_fill(
        file: UploadFile = File(...),
        date: str | None = Form(None),
        token: str | None = Form(None),
    ):
        """Web form + GPT Action: fill an uploaded form from the server profile."""
        _check_web_token(token)
        workdir = Path(tempfile.mkdtemp(prefix="hwpsrv-"))
        try:
            src = _save_upload(file, workdir)
            hwpx = _ensure_hwpx(src, workdir)
            out = workdir / (Path(file.filename or "form").stem + "_채움.hwpx")
            try:
                load_profile(None)
            except FileNotFoundError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            fill_from_profile(hwpx, None, output=out, date=date or None)
            return _download(out, workdir, out.name)
        except HTTPException:
            shutil.rmtree(workdir, ignore_errors=True)
            raise
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(workdir, ignore_errors=True)
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    # The form endpoints mirror `hwp-agent form analyze/fill/autofit` option-for-
    # option (field = CLI flag in snake_case); tests/test_surface_parity.py checks it.
    @app.post("/api/analyze")
    def api_analyze(
        file: UploadFile = File(...),
        grid: bool = Form(False),
        x_api_key: str | None = _API_KEY_HEADER,
    ):
        """List fillable slots, or with grid=true every table cell and its
        cell:<table>:<row>:<col> path (= `form analyze --grid`)."""
        _require_key(x_api_key)
        workdir = Path(tempfile.mkdtemp(prefix="hwpsrv-"))
        try:
            src = _save_upload(file, workdir)
            hwpx = _ensure_hwpx(src, workdir)
            if grid:
                return JSONResponse({"cells": [c.as_dict() for c in dump_grid(hwpx)]})
            return JSONResponse(analyze_form(hwpx).as_dict())
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    @app.post("/api/fill")
    def api_fill(
        file: UploadFile = File(...),
        mapping_json: str = Form("{}"),
        delete_rows: list[str] | None = Form(None),
        append_rows: list[str] | None = Form(None),
        repeat_group: list[str] | None = Form(None),
        allow_table_flow: bool = Form(False),
        precise: bool = Form(True),
        response: str = Form("file"),
        x_api_key: str | None = _API_KEY_HEADER,
    ):
        """Fill slots and/or restructure table rows (= `form fill`); returns the .hwpx.

        mapping_json: {slot_key: value} — a label, "label > right",
        "cell:<t>:<r>:<c>", "checkbox:<label>", "tab:<anchor>" or a placeholder.
        delete_rows ["cell:T:S-E"], append_rows ["cell:T:+N"], repeat_group
        ["cell:T:S-E:+N"] run first (delete → append/repeat → fill), so "cell:"
        keys address the restructured rows. A vertical merge straddling a range
        boundary → 422. response="file" (default) returns the .hwpx with counts
        in the X-HWP-Agent-Report header; response="json" returns the full report
        (rows/filled/missing/warnings) plus the file as base64 in the body.
        """
        _require_key(x_api_key)

        def edit(hwpx: Path, out: Path) -> dict:
            mapping = json.loads(mapping_json or "{}")
            if not isinstance(mapping, dict):
                raise ValueError("mapping_json must be a JSON object")
            row_ops = parse_row_ops(delete_rows, append_rows, repeat_group)
            res = fill_form(
                hwpx, {str(k): str(v) for k, v in mapping.items()}, output=out,
                precise=precise, allow_table_flow=allow_table_flow, row_ops=row_ops,
            )
            return res.as_dict()

        return _process_upload(file, "_채움.hwpx", edit, response)

    @app.post("/api/autofit")
    def api_autofit(
        file: UploadFile = File(...),
        table: int = Form(0),
        min_width: list[str] | None = Form(None),
        response: str = Form("file"),
        x_api_key: str | None = _API_KEY_HEADER,
    ):
        """Rebalance a table's column widths by content (= `form autofit`).

        min_width: ["COL=N", ...] pins a column's minimum width (HWPUNIT).
        response="file" returns the .hwpx (summary header); "json" returns the
        width summary plus the file as base64 in the body.
        """
        _require_key(x_api_key)

        def edit(hwpx: Path, out: Path) -> dict:
            return autofit_table(
                hwpx, table, min_widths=parse_min_widths(min_width) or None, output=out
            )

        return _process_upload(file, "_autofit.hwpx", edit, response)

    @app.post("/api/fill-profile")
    def api_fill_profile(
        file: UploadFile = File(...),
        date: str | None = Form(None),
        x_api_key: str | None = _API_KEY_HEADER,
    ):
        """Fill from the server-side profile; returns the filled .hwpx."""
        _require_key(x_api_key)
        workdir = Path(tempfile.mkdtemp(prefix="hwpsrv-"))
        try:
            src = _save_upload(file, workdir)
            hwpx = _ensure_hwpx(src, workdir)
            out = workdir / (Path(file.filename or "form").stem + "_채움.hwpx")
            fill_from_profile(hwpx, None, output=out, date=date or None)
            return _download(out, workdir, out.name)
        except HTTPException:
            shutil.rmtree(workdir, ignore_errors=True)
            raise
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(workdir, ignore_errors=True)
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/watermark")
    def api_watermark(
        file: UploadFile = File(...),
        text: str | None = Form(None),
        image: UploadFile | None = File(None),
        font: str | None = Form(None),
        size: float = Form(80.0),
        color: str = Form("#000000"),
        angle: float | None = Form(None),
        transparency: float | None = Form(None),
        scale: float = Form(60.0),
        effect: str = Form("watermark"),
        brightness: int = Form(0),
        contrast: int = Form(0),
        position: str = Form("paper"),
        force: bool = Form(False),
        response: str = Form("file"),
        x_api_key: str | None = _API_KEY_HEADER,
    ):
        """Add a text or picture watermark to every page (= `hwp-agent watermark`).

        Give `text`, or upload the picture as `image`. Stored as each section's page
        background (쪽 배경 + 워터마크 효과), always behind the text. A section that
        already has a page background is a 422 unless force=true. `font` is a font
        name installed on the server.
        """
        _require_key(x_api_key)
        from ..ops.watermark import add_watermark

        def edit(hwpx: Path, out: Path) -> dict:
            pic = None
            if image is not None and image.filename:
                pic = out.parent / ("wm-" + Path(image.filename).name)
                with pic.open("wb") as fh:
                    shutil.copyfileobj(image.file, fh)
            if font and Path(font).name != font:
                raise ValueError("font must be a font name, not a path")
            return add_watermark(
                hwpx, out, text=text, image=pic, font=font, size=size, color=color,
                angle=angle, transparency=transparency, scale=scale, effect=effect,
                brightness=brightness, contrast=contrast, position=position, force=force,
            ).as_dict() | {"output": out.name}

        return _process_upload(file, "_워터마크.hwpx", edit, response)

    @app.post("/api/convert")
    def api_convert(file: UploadFile = File(...), x_api_key: str | None = _API_KEY_HEADER):
        _require_key(x_api_key)
        workdir = Path(tempfile.mkdtemp(prefix="hwpsrv-"))
        try:
            src = _save_upload(file, workdir)
            if src.suffix.lower() != ".hwp":
                raise HTTPException(status_code=400, detail="upload a .hwp file")
            hwpx = _ensure_hwpx(src, workdir)
            return _download(hwpx, workdir, hwpx.name)
        except HTTPException:
            shutil.rmtree(workdir, ignore_errors=True)
            raise

    return app
