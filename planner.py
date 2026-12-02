"""PDF sheet planner for the HP GUI.

Planning and exporting never contact the printer. Physical printing remains
exclusively behind the existing MCP job gate (PRINT_ENABLED).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from pypdf import PdfReader, PdfWriter

MAX_SOURCE_PAGES = 600
MAX_PLANNED_PAGES = 1800


class PlanSpec(BaseModel):
    file_id: str
    title: str = Field(min_length=1, max_length=160)
    mode: Literal["manual", "automatic"] = "manual"
    binding: Literal["long", "short"] = "long"
    slots: list[int | None] = Field(min_length=1, max_length=1000)
    copies: int = Field(default=1, ge=1, le=20)
    pad_final: bool = True


def create_router(
    data_dir: Path,
    printing_enabled: bool,
    renderer: str,
    printer_state: Callable[[], dict],
    prepare_job: Callable[..., dict],
) -> APIRouter:
    router = APIRouter(prefix="/v1/planner", tags=["Print planner"])
    files = data_dir / "files"
    plans_dir = data_dir / "planner"
    thumbs_dir = plans_dir / "thumbs"
    exports_dir = plans_dir / "exports"
    db_path = data_dir / "queue.sqlite3"

    def db():
        data_dir.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(db_path, timeout=20)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA busy_timeout=20000")
        c.execute(
            """CREATE TABLE IF NOT EXISTS planner_plans (
              id TEXT PRIMARY KEY, file_id TEXT NOT NULL, title TEXT NOT NULL,
              mode TEXT NOT NULL, binding TEXT NOT NULL, slots TEXT NOT NULL,
              copies INTEGER NOT NULL, pad_final INTEGER NOT NULL,
              created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS planner_jobs (
              plan_id TEXT NOT NULL, job_id TEXT NOT NULL, created_at TEXT NOT NULL,
              PRIMARY KEY (plan_id, job_id)
            )"""
        )
        return c

    def source_path(fid: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{32}", fid):
            raise HTTPException(404, "Nieprawidłowy identyfikator PDF")
        f = files / (fid + ".pdf")
        if not f.is_file():
            raise HTTPException(404, "Plik PDF nie jest dostępny")
        return f

    def inspect(fid: str):
        path = source_path(fid)
        try:
            reader = PdfReader(str(path))
            if reader.is_encrypted:
                raise HTTPException(422, "Zaszyfrowany PDF nie jest obsługiwany")
            n = len(reader.pages)
            if n < 1 or n > MAX_SOURCE_PAGES:
                raise HTTPException(422, f"PDF musi zawierać 1–{MAX_SOURCE_PAGES} stron")
            sizes = []
            a4 = True
            for page in reader.pages:
                w, h = float(page.mediabox.width), float(page.mediabox.height)
                rotation = int(page.get("/Rotate", 0)) % 360
                width, height = (h, w) if rotation in (90, 270) else (w, h)
                sizes.append({"width_pt": round(width, 2), "height_pt": round(height, 2)})
                if not (abs(width - 595.276) < 1.6 and abs(height - 841.89) < 1.6):
                    a4 = False
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(422, f"Nie można odczytać PDF: {type(exc).__name__}")
        return {"file_id": fid, "page_count": n, "size_bytes": path.stat().st_size,
                "all_a4_portrait": a4, "sizes": sizes}

    def expanded(spec: PlanSpec, n: int) -> dict:
        ordered = [x for x in spec.slots if x is not None]
        if ordered != list(range(1, n + 1)):
            raise HTTPException(422, "Wszystkie strony źródłowe muszą wystąpić dokładnie raz, w oryginalnej kolejności")
        if len(spec.slots) > n + 250:
            raise HTTPException(422, "Zbyt dużo wstawionych pustych stron")
        # Copies always start on a fresh front side. Even with pad_final=False,
        # an odd-length copy requires a separator blank before the next copy.
        sheets = []
        total_pdf_pages = 0
        automatic_blanks = 0
        unprinted_backs = 0
        for copy in range(1, spec.copies + 1):
            template = list(spec.slots)
            auto_pad = bool(len(template) % 2 and
                            (spec.pad_final or copy < spec.copies))
            if auto_pad:
                template.append(None)
            total_pdf_pages += len(template)
            automatic_blanks += int(auto_pad)
            unprinted_backs += int(len(template) % 2)
            for i in range(0, len(template), 2):
                sheet = {"sheet": len(sheets) + 1, "copy": copy}
                for label, pos in (("front", i), ("back", i + 1)):
                    if pos >= len(template):
                        cell = {"source_page": None, "blank": "unused", "position": pos + 1}
                    else:
                        original = template[pos]
                        blank_kind = ("automatic" if auto_pad and pos == len(spec.slots)
                                      else "inserted" if original is None else None)
                        cell = {"source_page": original, "blank": blank_kind, "position": pos + 1}
                    sheet[label] = cell
                sheets.append(sheet)
        if len(sheets) * 2 > MAX_PLANNED_PAGES:
            raise HTTPException(422, "Plan przekracza limit liczby stron")
        return {
            "sheets": sheets,
            "sheet_count": len(sheets),
            "source_pages": n,
            "pages_per_copy": len(spec.slots) + int(bool(len(spec.slots) % 2 and spec.pad_final)),
            "total_pdf_pages": total_pdf_pages,
            "inserted_blanks": spec.slots.count(None) * spec.copies,
            "automatic_blanks": automatic_blanks,
            "unprinted_backs": unprinted_backs,
        }

    def record_to_json(row) -> dict:
        fields = dict(row)
        fields["pad_final"] = bool(fields["pad_final"])
        fields["slots"] = json.loads(fields["slots"])
        spec = PlanSpec(**{k: fields[k] for k in PlanSpec.model_fields})
        info = inspect(spec.file_id)
        plan = expanded(spec, info["page_count"])
        return {**fields, **plan, "all_a4_portrait": info["all_a4_portrait"]}

    def find_plan(plan_id: str):
        if not re.fullmatch(r"[a-f0-9]{32}", plan_id):
            raise HTTPException(404, "Nie znaleziono planu")
        with db() as c:
            row = c.execute("SELECT * FROM planner_plans WHERE id=?", (plan_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Nie znaleziono planu")
        return row

    def export_pdf(plan_id: str):
        record = record_to_json(find_plan(plan_id))
        src = source_path(record["file_id"])
        out = exports_dir / (plan_id + ".pdf")
        if out.is_file():
            return out
        exports_dir.mkdir(parents=True, exist_ok=True)
        reader = PdfReader(str(src))
        writer = PdfWriter()
        for copy in range(1, record["copies"] + 1):
            slots = list(record["slots"])
            if len(slots) % 2 and (record["pad_final"] or copy < record["copies"]):
                slots.append(None)
            for i, original in enumerate(slots):
                if original is not None:
                    writer.add_page(reader.pages[original - 1])
                else:
                    # Blank side has the size of the neighboring source page.
                    near = next((x for x in slots[i + 1:] if x is not None), None)
                    if near is None:
                        near = next((x for x in reversed(slots[:i]) if x is not None), 1)
                    ref = reader.pages[near - 1]
                    writer.add_blank_page(width=float(ref.mediabox.width),
                                          height=float(ref.mediabox.height))
        tmp = out.with_suffix("." + uuid.uuid4().hex + ".tmp")
        try:
            with tmp.open("wb") as f:
                writer.write(f)
            os.replace(tmp, out)
        finally:
            tmp.unlink(missing_ok=True)
        return out

    @router.get("/status")
    def status():
        return {"service": "hp-manual-duplex", "renderer": renderer,
                "physical_print_enabled": printing_enabled,
                "manual_duplex_available": printing_enabled,
                "automatic_duplex_available": False,
                "printer": printer_state()}

    @router.get("/files/{file_id}")
    def file_details(file_id: str):
        return inspect(file_id)

    @router.get("/files/{file_id}/pages/{page}.png")
    def thumbnail(file_id: str, page: int):
        info = inspect(file_id)
        if not 1 <= page <= info["page_count"]:
            raise HTTPException(404, "Nie znaleziono strony")
        directory = thumbs_dir / file_id
        directory.mkdir(parents=True, exist_ok=True)
        result = directory / f"{page:04d}.png"
        if not result.is_file():
            prefix = directory / (uuid.uuid4().hex + "-render")
            generated = prefix.with_suffix(".png")
            args = ["pdftoppm", "-f", str(page), "-l", str(page),
                    "-scale-to", "480", "-singlefile", "-png",
                    str(source_path(file_id)), str(prefix)]
            try:
                p = subprocess.run(args, timeout=40, capture_output=True, check=False)
                if p.returncode or not generated.is_file():
                    raise HTTPException(422, "Nie udało się wygenerować miniatury PDF")
                os.replace(generated, result)
            except subprocess.TimeoutExpired:
                raise HTTPException(504, "Przekroczono czas renderowania strony")
            finally:
                generated.unlink(missing_ok=True)
        return FileResponse(result, media_type="image/png",
                            headers={"Cache-Control": "private, max-age=600"})

    @router.get("/plans")
    def list_plans():
        with db() as c:
            rows = c.execute(
                """SELECT id, file_id, title, mode, copies, pad_final, created_at,
                   updated_at FROM planner_plans ORDER BY updated_at DESC LIMIT 40"""
            ).fetchall()
        return {"plans": [dict(row) for row in rows]}

    @router.post("/plans", status_code=201)
    def save_plan(spec: PlanSpec):
        name = spec.title.strip()
        if not name:
            raise HTTPException(422, "Podaj nazwę planu")
        info = inspect(spec.file_id)
        expanded(spec, info["page_count"])
        ident = uuid.uuid4().hex
        now = datetime.now(timezone.utc).isoformat()
        with db() as c:
            c.execute(
                """INSERT INTO planner_plans
                   (id,file_id,title,mode,binding,slots,copies,pad_final,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (ident, spec.file_id, name, spec.mode, spec.binding,
                 json.dumps(spec.slots), spec.copies, int(spec.pad_final), now, now),
            )
        return record_to_json(find_plan(ident))

    @router.put("/plans/{plan_id}")
    def update_plan(plan_id: str, spec: PlanSpec):
        old = find_plan(plan_id)
        if old["file_id"] != spec.file_id:
            raise HTTPException(422, "Nie można podmienić dokumentu w zapisanym planie")
        name = spec.title.strip()
        if not name:
            raise HTTPException(422, "Podaj nazwę planu")
        info = inspect(spec.file_id)
        expanded(spec, info["page_count"])
        with db() as c:
            attached = c.execute("SELECT count(*) FROM planner_jobs WHERE plan_id=?",
                                 (plan_id,)).fetchone()[0]
            if attached:
                raise HTTPException(409, "Plan z przygotowanym zadaniem jest niezmienny; zapisz nowy")
            c.execute(
                """UPDATE planner_plans SET title=?,mode=?,binding=?,slots=?,copies=?,
                   pad_final=?,updated_at=? WHERE id=?""",
                (name, spec.mode, spec.binding, json.dumps(spec.slots), spec.copies,
                 int(spec.pad_final), datetime.now(timezone.utc).isoformat(), plan_id),
            )
        (exports_dir / (plan_id + ".pdf")).unlink(missing_ok=True)
        return record_to_json(find_plan(plan_id))

    @router.get("/plans/{plan_id}")
    def get_plan(plan_id: str):
        return record_to_json(find_plan(plan_id))

    @router.get("/plans/{plan_id}/pdf")
    def download_plan(plan_id: str):
        path = export_pdf(plan_id)
        return FileResponse(path, media_type="application/pdf",
                            filename=f"dupleks-plan-{plan_id[:8]}.pdf",
                            headers={"Cache-Control": "private, no-store"})

    @router.post("/plans/{plan_id}/prepare")
    def prepare_manual_plan(plan_id: str):
        plan = record_to_json(find_plan(plan_id))
        if plan["mode"] != "manual":
            raise HTTPException(409, "Automatyczny dupleks jest w trybie planowania, bez obsługi fizycznej")
        if plan["binding"] != "long":
            raise HTTPException(409, "Dupleks po krótkim boku wymaga osobnej kalibracji; dostępny jest eksport PDF")
        if not plan["all_a4_portrait"]:
            raise HTTPException(422, "Sterownik HP wymaga stron A4 w orientacji pionowej")
        composed = export_pdf(plan_id)
        identifier = uuid.uuid4().hex
        dest = files / (identifier + ".pdf")
        import shutil
        shutil.copyfile(composed, dest)
        try:
            # The existing MCP queue prepares data ONLY; PRINT_ENABLED stays false.
            result = prepare_job(identifier, "source")
        except Exception:
            dest.unlink(missing_ok=True)
            raise
        with db() as c:
            c.execute("INSERT INTO planner_jobs (plan_id,job_id,created_at) VALUES (?,?,?)",
                      (plan_id, result["job_id"], datetime.now(timezone.utc).isoformat()))
        return {**result, "plan_id": plan_id, "physical_print_enabled": printing_enabled}

    @router.get("/plans/{plan_id}/jobs")
    def plan_jobs(plan_id: str):
        find_plan(plan_id)
        with db() as c:
            rows = c.execute("SELECT * FROM planner_jobs WHERE plan_id=? ORDER BY created_at DESC",
                             (plan_id,)).fetchall()
        return {"jobs": [dict(x) for x in rows]}

    @router.delete("/plans/{plan_id}")
    def delete_plan(plan_id: str):
        find_plan(plan_id)
        with db() as c:
            if c.execute("SELECT count(*) FROM planner_jobs WHERE plan_id=?",
                         (plan_id,)).fetchone()[0]:
                raise HTTPException(409, "Plan ma przygotowane zadania i nie może być usunięty")
            c.execute("DELETE FROM planner_plans WHERE id=?", (plan_id,))
        (exports_dir / (plan_id + ".pdf")).unlink(missing_ok=True)
        return {"deleted": plan_id}

    return router
