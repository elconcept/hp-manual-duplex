import hmac
import jwt
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import urlopen

from bs4 import BeautifulSoup
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastmcp import FastMCP
from pydantic import BaseModel, Field
from pypdf import PdfReader, PdfWriter, Transformation

DATA = Path("/data")
INPUT = Path("/input")
DBPATH = DATA / "queue.sqlite3"
JOBS = DATA / "jobs"
FILES = DATA / "files"
TOKEN = os.environ["API_TOKEN"]
CF_ACCESS_AUD = os.environ.get("CF_ACCESS_AUD", "")
CF_GUI_ACCESS_AUD = os.environ.get("CF_GUI_ACCESS_AUD", "")
CF_ACCESS_ISSUER = os.environ.get("CF_ACCESS_ISSUER", "https://example.cloudflareaccess.com").rstrip("/")
JWKS = jwt.PyJWKClient(CF_ACCESS_ISSUER + "/cdn-cgi/access/certs", cache_jwk_set=True, lifespan=600)

HP = os.environ.get("HP_HOST", "10.0.10.210")
PRINT_ENABLED = os.environ.get("PRINT_ENABLED", "false").lower() == "true"
POLL = float(os.environ.get("POLL_SECONDS", "1"))
WAIT = int(os.environ.get("WAIT_SECONDS", "180"))
RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS", "30"))
RENDER_BACKEND = os.environ.get("RENDER_BACKEND", "postscript").lower()
REQUIRE_SOURCE_PDF = os.environ.get("REQUIRE_SOURCE_PDF", "true").lower() == "true"
if RENDER_BACKEND not in ("postscript", "pcl", "pcl6"):
    raise RuntimeError("RENDER_BACKEND must be postscript, pcl or pcl6")
SEND_LOCK = threading.RLock()
MCP = FastMCP("HP LaserJet P2055dn manual duplex")


def log_event(event, job_id=None, page=None):
    print(json.dumps({"time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      "event": event, "job_id": job_id, "page": page},
                     separators=(",", ":")), flush=True)


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect_db():
    c = sqlite3.connect(DBPATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    return c


def init_db():
    DATA.mkdir(exist_ok=True)
    JOBS.mkdir(exist_ok=True)
    FILES.mkdir(exist_ok=True)
    with connect_db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, file_id TEXT NOT NULL, state TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            total_pages INTEGER NOT NULL, start_page INTEGER NOT NULL,
            end_page INTEGER NOT NULL, next_page INTEGER NOT NULL,
            input_mode TEXT NOT NULL, preview TEXT NOT NULL,
            last_error TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS operations (
            job_id TEXT NOT NULL, request_id TEXT NOT NULL, page INTEGER NOT NULL,
            state TEXT NOT NULL, before_count INTEGER, after_count INTEGER,
            detail TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            PRIMARY KEY(job_id, request_id)
        )""")
        # A process that dies during submission must never silently resubmit.
        c.execute("UPDATE jobs SET state='uncertain', last_error='restart during sending/monitoring' WHERE state IN ('reserved', 'sending', 'monitoring')")
        c.execute("UPDATE operations SET state='uncertain', detail='restart during sending/monitoring' WHERE state IN ('reserved', 'sending', 'monitoring')")


def cleanup_retention():
    # Never discard unresolved or active physical print operations.
    if RETENTION_DAYS <= 0:
        return
    cutoff = (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).isoformat(timespec="seconds")
    with connect_db() as c:
        expired = c.execute("SELECT id FROM jobs WHERE state IN ('completed','canceled') AND updated_at < ?", (cutoff,)).fetchall()
        for row in expired:
            shutil.rmtree(JOBS / row["id"], ignore_errors=True)
            c.execute("UPDATE jobs SET state='expired', preview='', updated_at=? WHERE id=?", (timestamp(), row["id"]))
        for path in FILES.iterdir():
            if not path.is_file() or not re.fullmatch(r"[a-f0-9]{32}", path.stem):
                continue
            if datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(timespec="seconds") >= cutoff:
                continue
            references = c.execute("SELECT COUNT(*) FROM jobs WHERE file_id=? AND state!='expired'", (path.stem,)).fetchone()[0]
            # Saved sheet plans pin their original PDF even after transient jobs expire.
            planner_table = c.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='planner_plans'"
            ).fetchone()[0]
            pinned = c.execute(
                "SELECT count(*) FROM planner_plans WHERE file_id=?", (path.stem,)
            ).fetchone()[0] if planner_table else 0
            if not references and not pinned:
                path.unlink(missing_ok=True)


def retention_loop(stop):
    while not stop.wait(6 * 3600):
        try:
            cleanup_retention()
        except Exception as exc:
            print("retention cleanup error:", type(exc).__name__, flush=True)


def page_direction(page):
    return "front" if page % 2 else "back"


def serialize_job(c, job_id):
    j = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not j:
        raise HTTPException(404, "Job not found")
    o = c.execute("SELECT * FROM operations WHERE job_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1", (job_id,)).fetchone()
    page = j["next_page"] if j["next_page"] <= j["end_page"] else None
    return {
        "job_id": j["id"], "state": j["state"],
        "total_pages": j["total_pages"],
        "range": [j["start_page"], j["end_page"]],
        "next_page": page,
        "direction": page_direction(page) if page else None,
        "operator_action": (
            ("Front: automatically feed from loaded tray 1" if page % 2 else
             "Back: reinsert the previous sheet into tray 1, then press OK at the printer")
            if j["state"] == "waiting_operator" and page else
            "Inspect physical result; resolve explicitly" if j["state"] == "uncertain" else
            "Do not load/release another sheet" if j["state"] in ("reserved", "sending", "monitoring") else None),
        "created_at": j["created_at"], "updated_at": j["updated_at"],
        "preview_url": (f"/v1/jobs/{job_id}/preview" if j["preview"] else None),
        "error": j["last_error"],
        "last_operation": dict(o) if o else None,
    }


def file_path(file_id):
    if file_id.startswith("input:"):
        rel = file_id[6:]
        p = (INPUT / rel).resolve()
        if not p.is_relative_to(INPUT.resolve()) or not p.is_file():
            raise HTTPException(400, "Invalid file path under /input")
    else:
        if not re.fullmatch(r"[a-f0-9]{32}", file_id):
            raise HTTPException(400, "Invalid file ID")
        found = list(FILES.glob(file_id + ".*"))
        if len(found) != 1:
            raise HTTPException(404, "File not found")
        p = found[0]
    if p.suffix.lower() not in (".pdf", ".docx"):
        raise HTTPException(400, "Only PDF/DOCX accepted")
    return p


def hp_lines(url):
    with urlopen(f"http://{HP}{url}", timeout=5) as resp:
        raw = resp.read(1024 * 1024)
    soup = BeautifulSoup(raw, "html.parser")
    for element in soup(["script", "style"]):
        element.decompose()
    return [re.sub(r"\s+", " ", x.strip()) for x in soup.stripped_strings if x.strip()]


def next_to_label(lines, patterns):
    for i, x in enumerate(lines):
        if any(re.search(p, x, re.I) for p in patterns):
            if i + 1 < len(lines):
                return lines[i + 1]
    raise ValueError("Cannot identify HP page label: " + repr(patterns))


def printer_state():
    lines = hp_lines("/hp/device/index.htm")
    return next_to_label(lines, [r"^Stan:$", r"^Status:$", r"^Device Status:$"])


def printer_counter():
    lines = hp_lines("/hp/device/info_configuration.htm")
    val = next_to_label(lines, [r"^Wydrukowane strony \(w sumie\):$", r"^Pages Printed \(Total\):$", r"^Total Page Count:$"])
    val = val.replace(" ", "").replace(",", "")
    if not re.fullmatch(r"\d+", val):
        raise ValueError("Unexpected HP page count: " + repr(val))
    return int(val)


def get_hp():
    try:
        return {"status": printer_state(), "total_pages": printer_counter(), "reachable": True}
    except Exception as exc:
        return {"reachable": False, "error": str(exc)[:150]}


def is_ready(status):
    return status.strip().upper() in ("GOTOWY", "READY")


def pdf_from_docx(src, target_dir):
    with tempfile.TemporaryDirectory(prefix="lo-", dir="/tmp") as profile:
        cmd = ["libreoffice", "-env:UserInstallation=file://" + profile,
               "--headless", "--convert-to", "pdf", "--outdir",
               str(target_dir), str(src)]
        proc = subprocess.run(cmd, timeout=120, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, check=False)
        pdf = target_dir / (src.stem + ".pdf")
        if proc.returncode != 0 or not pdf.exists():
            raise HTTPException(422, "LibreOffice could not convert DOCX; check document validity and fonts")
        return pdf


def prepare(file_id, input_mode="source", start_page=1, end_page=None):
    if input_mode not in ("source", "prepared_manual_duplex"):
        raise HTTPException(422, "Invalid input_mode")
    src = file_path(file_id)
    if src.suffix.lower() == ".docx" and REQUIRE_SOURCE_PDF:
        raise HTTPException(422, "PDF source required: export DOCX in Microsoft Word to preserve layout and fonts")
    job_id = uuid.uuid4().hex
    directory = JOBS / job_id
    directory.mkdir(parents=True)
    try:
        src_pdf = pdf_from_docx(src, directory) if src.suffix.lower() == ".docx" else src
        reader = PdfReader(str(src_pdf))
        n = len(reader.pages)
        end_page = n if end_page is None else end_page
        if not n or not (1 <= start_page <= end_page <= n):
            raise HTTPException(422, f"Invalid page range for {n} pages")
        writer = PdfWriter()
        for number, page in enumerate(reader.pages, 1):
            # Normalize page rotation; then actually transform page contents.
            if page.get("/Rotate", 0):
                page.transfer_rotation_to_content()
            w, h = float(page.mediabox.width), float(page.mediabox.height)
            if abs(w - 595.276) > 1.5 or abs(h - 841.89) > 1.5:
                raise HTTPException(422, f"Page {number} is not portrait A4 ({w:.1f} x {h:.1f} pt)")
            if number % 2 == 0 and input_mode == "source":
                page.add_transformation(Transformation().rotate(180).translate(tx=w, ty=h))
            writer.add_page(page)
        preview = directory / "prepared.pdf"
        with preview.open("wb") as out:
            writer.write(out)
        for page in range(start_page, end_page + 1):
            if RENDER_BACKEND == "pcl6":
                pxl = directory / f"{page:04d}.pxl"
                # PCL XL MediaSource: multipurpose Tray 1 = 3, manual feed = 2; 4 is upper cassette/Tray 2.
                # Each Ghostscript output already includes complete PJL/UEL framing.
                media_pos = 3 if page % 2 else 2
                cmd = ["gs", "-q", "-dSAFER", "-dNOPAUSE", "-dBATCH", "-dFIXEDMEDIA",
                       "-sDEVICE=pxlmono", "-r300", "-sPAPERSIZE=a4",
                       f"-dMediaPosition={media_pos}",
                       "-dFirstPage=" + str(page), "-dLastPage=" + str(page),
                       "-sOutputFile=" + str(pxl), str(preview)]
                proc = subprocess.run(cmd, timeout=90, capture_output=True, check=False)
                if proc.returncode or not pxl.exists() or pxl.stat().st_size < 100:
                    raise RuntimeError(f"PCL XL render failed page {page}: {proc.stderr[:240]!r}")
                raw = pxl.read_bytes()
                uel = b"\x1b%-12345X"
                if not (raw.startswith(uel + b"@PJL") and
                        b"@PJL ENTER LANGUAGE = PCLXL\n" in raw[:300] and
                        raw.endswith(uel) and raw.count(uel) == 2):
                    raise RuntimeError("Malformed PCL XL framing; refusing output")
            elif RENDER_BACKEND == "postscript":
                ps = directory / f"{page:04d}.ps"
                cmd = ["pdftops", "-level3", "-origpagesizes",
                       "-f", str(page), "-l", str(page),
                       str(preview), str(ps)]
                proc = subprocess.run(cmd, timeout=90, capture_output=True, check=False)
                if proc.returncode or not ps.exists() or ps.stat().st_size < 100:
                    raise RuntimeError(f"PostScript render failed on page {page}: {proc.stderr[:240]!r}")
                raw = ps.read_bytes()
                if not raw.startswith(b"%!PS-Adobe") or len(re.findall(rb"(?m)^%%Page: ",raw)) != 1:
                    raise RuntimeError("Expected a single-page DSC PostScript file")
                # Poppler's page setup sets A4 first. Inject source selection AFTER it
                # but BEFORE pdfStartPage; otherwise it may override media selection.
                marker = b"pdfStartPage\n"
                if raw.count(marker) != 1:
                    raise RuntimeError("Unexpected PostScript page setup; refusing unverified output")
                if page % 2:
                    media = b"<< /Duplex false /Tumble false /ManualFeed false /MediaPosition 3 >> setpagedevice\n"
                else:
                    media = b"<< /Duplex false /Tumble false /ManualFeed true /MediaPosition 3 >> setpagedevice\n"
                raw = raw.replace(marker, media + marker, 1)
                ps.write_bytes(raw)
            else:
                pcl = directory / f"{page:04d}.pcl"
                cmd = ["gs", "-q", "-dSAFER", "-dNOPAUSE", "-dBATCH", "-dFIXEDMEDIA",
                       "-sDEVICE=ljet4", "-r300", "-sPAPERSIZE=a4",
                       "-dFirstPage=" + str(page), "-dLastPage=" + str(page),
                       "-sOutputFile=" + str(pcl), str(preview)]
                proc = subprocess.run(cmd, timeout=90, capture_output=True, check=False)
                if proc.returncode or not pcl.exists() or pcl.stat().st_size < 100:
                    raise RuntimeError(f"PCL render failed on page {page}: {proc.stderr[:240]!r}")
                raw = pcl.read_bytes()
                # PCL 5e: Tray 1 automatic = &l4H; manual feed = &l2H.
                source = b"\x1b&l4H" if page % 2 else b"\x1b&l2H"
                prefix = b"\x1b&l26A" + source + b"\x1b&l0S\x1b&l1G\x1b&l1X"
                if b"\x1bE" not in raw:
                    raise RuntimeError("Ghostscript output lacks PCL reset")
                pcl.write_bytes(raw.replace(b"\x1bE", b"\x1bE" + prefix, 1))
        now = timestamp()
        with connect_db() as c:
            c.execute("""INSERT INTO jobs (id,file_id,state,created_at,updated_at,
                total_pages,start_page,end_page,next_page,input_mode,preview)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (job_id, file_id, "waiting_operator", now, now, n, start_page, end_page,
                 start_page, input_mode, str(preview)))
            result = serialize_job(c, job_id)
        result["sheet_map"] = [
            {"sheet": (p + 1) // 2, "page": p, "side": page_direction(p)}
            for p in range(start_page, end_page + 1)]
        result["warnings"] = (["DOCX converted by LibreOffice: pagination may differ from Word"]
                             if src.suffix.lower() == ".docx" else [])
        log_event("prepared", job_id, start_page)
        return result
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def update_uncertain(job_id, request_id, reason):
    now = timestamp()
    with connect_db() as c:
        c.execute("UPDATE jobs SET state='uncertain',last_error=?,updated_at=? WHERE id=?",
                  (str(reason)[:250], now, job_id))
        c.execute("UPDATE operations SET state='uncertain',detail=?,updated_at=? WHERE job_id=? AND request_id=?",
                  (str(reason)[:250], now, job_id, request_id))
        op = c.execute("SELECT page FROM operations WHERE job_id=? AND request_id=?", (job_id, request_id)).fetchone()
    log_event("uncertain", job_id, op["page"] if op else None)


def _print_one(job_id, request_id, page):
    try:
        with SEND_LOCK:
            with connect_db() as c:
                j = c.execute("SELECT state,cancel_requested FROM jobs WHERE id=?", (job_id,)).fetchone()
                if not j or j["cancel_requested"]:
                    raise RuntimeError("Canceled before transmission")
            before = printer_counter()
            if not is_ready(printer_state()):
                raise RuntimeError("Printer not READY before transmission")
            with connect_db() as c:
                c.execute("UPDATE operations SET state='sending',before_count=?,updated_at=? WHERE job_id=? AND request_id=?",
                          (before, timestamp(), job_id, request_id))
                c.execute("UPDATE jobs SET state='sending',updated_at=? WHERE id=?", (timestamp(), job_id))
            # Never send legacy PCL when the safe backend is PostScript:
            # an interrupted or malformed old raster stream must not be resumed.
            extension = { "postscript": ".ps", "pcl": ".pcl", "pcl6": ".pxl" }[RENDER_BACKEND]
            path = JOBS / job_id / f"{page:04d}{extension}"
            if not path.is_file():
                raise RuntimeError("Prepared page missing for selected backend; legacy job must not resume")
            raw = path.read_bytes()
            if extension == ".pxl":
                # Ghostscript pxlmono emits its own PJL/UEL; double wrapping
                # would place a second PJL language switch inside PCL XL.
                header, footer = b"", b""
            else:
                language = "POSTSCRIPT" if extension == ".ps" else "PCL"
                label = f"manual-{job_id[:8]}-p{page:04d}"
                header = (b"\x1b%-12345X" + f'@PJL JOB NAME="{label}"\r\n@PJL ENTER LANGUAGE={language}\r\n'.encode())
                footer = (b"\x1b%-12345X" + f'@PJL EOJ NAME="{label}"\r\n'.encode() + b"\x1b%-12345X")
            with socket.create_connection((HP, 9100), timeout=6) as sock:
                sock.settimeout(20)
                sock.sendall(header + raw + footer)
            log_event("transmitted", job_id, page)
            with connect_db() as c:
                c.execute("UPDATE operations SET state='monitoring',updated_at=? WHERE job_id=? AND request_id=?",
                          (timestamp(), job_id, request_id))
                c.execute("UPDATE jobs SET state='monitoring',updated_at=? WHERE id=?", (timestamp(), job_id))
            end = time.monotonic() + WAIT
            while time.monotonic() < end:
                time.sleep(POLL)
                after = printer_counter()
                if after > before + 1:
                    raise RuntimeError("Printer counter increased by more than one; other job/dupe possible")
                if after == before + 1 and is_ready(printer_state()):
                    with connect_db() as c:
                        c.execute("BEGIN IMMEDIATE")
                        job = c.execute("SELECT end_page,cancel_requested FROM jobs WHERE id=?", (job_id,)).fetchone()
                        state = ("canceled" if job["cancel_requested"] else
                                 "completed" if page == job["end_page"] else "waiting_operator")
                        c.execute("UPDATE jobs SET state=?,next_page=?,updated_at=?,last_error=NULL WHERE id=?",
                                  (state, page + 1, timestamp(), job_id))
                        c.execute("UPDATE operations SET state='printed',after_count=?,updated_at=? WHERE job_id=? AND request_id=?",
                                  (after, timestamp(), job_id, request_id))
                    log_event("page_confirmed", job_id, page)
                    return
            raise TimeoutError("No confirmation of exactly one completed page before timeout")
    except Exception as exc:
        update_uncertain(job_id, request_id, str(exc))


def advance(job_id, expected_page, request_id, sheet_loaded):
    try:
        uuid.UUID(request_id)
    except Exception:
        raise HTTPException(422, "request_id must be a UUID")
    with SEND_LOCK:
        with connect_db() as c:
            c.execute("BEGIN IMMEDIATE")
            prior = c.execute("SELECT * FROM operations WHERE job_id=? AND request_id=?",
                              (job_id, request_id)).fetchone()
            if prior:
                return {"operation": dict(prior), "idempotent_replay": True}
            job = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not job:
                raise HTTPException(404, "Job not found")
            if not PRINT_ENABLED:
                raise HTTPException(423, "PRINT_ENABLED=false; physical printing locked")
            if job["state"] != "waiting_operator" or job["next_page"] != expected_page:
                raise HTTPException(409, "State or expected_page mismatch")
            if expected_page % 2 == 0 and not sheet_loaded:
                raise HTTPException(422, "Back side requires operator to reinsert sheet and press OK")
            if c.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('reserved','sending','monitoring','uncertain')").fetchone()[0]:
                raise HTTPException(409, "Another printer operation is active")
            now = timestamp()
            c.execute("INSERT INTO operations (job_id,request_id,page,state,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                      (job_id, request_id, expected_page, "reserved", now, now))
            c.execute("UPDATE jobs SET state='reserved',updated_at=? WHERE id=?", (now, job_id))
        threading.Thread(target=_print_one, args=(job_id, request_id, expected_page), daemon=True).start()
    log_event("reserved", job_id, expected_page)
    return {"job_id": job_id, "page": expected_page, "request_id": request_id, "state": "reserved"}


def resolve(job_id, resolution):
    if resolution not in ("printed", "retry"):
        raise HTTPException(422, "resolution must be printed or retry")
    with SEND_LOCK:
        with connect_db() as c:
            c.execute("BEGIN IMMEDIATE")
            j = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not j:
                raise HTTPException(404, "Job not found")
            if j["state"] != "uncertain":
                raise HTTPException(409, "Job does not require resolution")
            o = c.execute("SELECT * FROM operations WHERE job_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
                          (job_id,)).fetchone()
            if not o:
                raise HTTPException(409, "Missing operation")
            if resolution == "printed":
                next_page = o["page"] + 1
                state = "completed" if next_page > j["end_page"] else "waiting_operator"
                opstate = "operator_confirmed_printed"
            else:
                next_page = o["page"]
                state = "waiting_operator"
                opstate = "operator_selected_retry"
            c.execute("UPDATE operations SET state=?,detail=?,updated_at=? WHERE job_id=? AND request_id=?",
                      (opstate, resolution, timestamp(), job_id, o["request_id"]))
            c.execute("UPDATE jobs SET state=?,next_page=?,last_error=NULL,updated_at=? WHERE id=?",
                      (state, next_page, timestamp(), job_id))
            log_event("operator_resolved_" + resolution, job_id, o["page"])
            return serialize_job(c, job_id)


def cancel(job_id):
    # Do not wait for the print worker's long polling lock: cancellation
    # must be recorded immediately even if a page is already in flight.
    with connect_db() as c:
        c.execute("BEGIN IMMEDIATE")
        j = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not j:
            raise HTTPException(404, "Job not found")
        in_flight = j["state"] in ("reserved", "sending", "monitoring")
        c.execute("UPDATE jobs SET cancel_requested=1,state=?,updated_at=? WHERE id=?",
                  (j["state"] if in_flight else "canceled", timestamp(), job_id))
        log_event("cancel_requested", job_id, j["next_page"])
        return {"job_id": job_id, "cancel_requested": True, "may_have_reached_printer": in_flight}


class JobRequest(BaseModel):
    file_id: str
    input_mode: str = "source"
    start_page: int = 1
    end_page: int | None = None


class AdvanceRequest(BaseModel):
    expected_page: int
    request_id: str
    sheet_loaded: bool


class ResolveRequest(BaseModel):
    resolution: str


@MCP.tool
def prepare_job(file_id: str, input_mode: str = "source", start_page: int = 1,
                end_page: int | None = None) -> dict:
    """Prepare PDF or DOCX without printing. file_id comes from REST upload or input:relative/path."""
    return prepare(file_id, input_mode, start_page, end_page)


@MCP.tool
def get_job(job_id: str) -> dict:
    """Get persistent job state and HP device status."""
    with connect_db() as c:
        res = serialize_job(c, job_id)
    res["printer"] = get_hp()
    return res


@MCP.tool
def advance_page(job_id: str, expected_page: int, request_id: str, sheet_loaded: bool) -> dict:
    """Release exactly ONE page after physical operator loaded ONE sheet. Requires explicit true."""
    return advance(job_id, expected_page, request_id, sheet_loaded)


@MCP.tool
def resolve_page(job_id: str, resolution: str) -> dict:
    """Resolve an uncertain physical output as printed or retry; never automatic."""
    return resolve(job_id, resolution)


@MCP.tool
def cancel_job(job_id: str) -> dict:
    """Cancel remaining pages; a page already sent to JetDirect may still print."""
    return cancel(job_id)


mcp_asgi = MCP.http_app(path="/")


@asynccontextmanager
async def lifespan(_app):
    init_db()
    cleanup_retention()
    stop = threading.Event()
    maint = threading.Thread(target=retention_loop, args=(stop,), daemon=True)
    maint.start()
    try:
        async with mcp_asgi.lifespan(_app):
            yield
    finally:
        stop.set()


app = FastAPI(title="HP Manual Duplex", version="0.1.0", lifespan=lifespan)
app.mount("/mcp", mcp_asgi)


@app.middleware("http")
async def authorization(request: Request, call_next):
    if request.url.path == "/healthz":
        return await call_next(request)
    token = request.headers.get("authorization", "")
    if hmac.compare_digest(token, "Bearer " + TOKEN):
        return await call_next(request)
    # Cloudflare Access validates the identity or a service token before
    # passing a signed assertion to the origin. Verify the JWT ourselves;
    # arbitrary headers from LAN clients are NOT trusted.
    host = request.headers.get("host", "").split(":", 1)[0].lower()
    # Distinct, signed Cloudflare Access audiences for MCP and the private GUI.
    audience = (
        CF_GUI_ACCESS_AUD if host == "service-3.example.invalid" else
        CF_ACCESS_AUD if host == "service-1.example.invalid" else ""
    )
    if audience and request.url.path.startswith(("/ui", "/v1/", "/mcp", "/")):
        assertion = request.headers.get("cf-access-jwt-assertion", "")
        if assertion:
            try:
                key = JWKS.get_signing_key_from_jwt(assertion)
                jwt.decode(assertion, key.key, algorithms=["RS256"],
                           audience=audience, issuer=CF_ACCESS_ISSUER,
                           options={"require": ["exp", "aud", "iss"]})
                # Protect authenticated browser writes against cross-origin POSTs.
                if (host == "service-3.example.invalid" and request.method not in ("GET", "HEAD", "OPTIONS")
                        and request.headers.get("origin") != "https://service-3.example.invalid"):
                    return JSONResponse({"detail": "Invalid Origin"}, status_code=403)
                return await call_next(request)
            except Exception:
                pass
    return JSONResponse({"detail": "Unauthorized"}, status_code=401)


@app.get("/healthz")
def health():
    return {"ok": True, "printing_enabled": PRINT_ENABLED}


@app.get("/v1/printer")
def read_printer():
    return get_hp()


@app.post("/v1/files")
async def upload(file: UploadFile = File(...)):
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in (".pdf", ".docx"):
        raise HTTPException(422, "Only PDF/DOCX accepted")
    ident = uuid.uuid4().hex
    target = FILES / (ident + suffix)
    size = 0
    try:
        with target.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > 50 * 1024 * 1024:
                    raise HTTPException(413, "Maximum upload 50 MB")
                out.write(chunk)
        with target.open("rb") as src:
            sig = src.read(5)
        if suffix == ".pdf" and not sig.startswith(b"%PDF-"):
            raise HTTPException(422, "Not a PDF file")
        if suffix == ".docx" and not sig.startswith(b"PK"):
            raise HTTPException(422, "Not a DOCX ZIP file")
        return {"file_id": ident, "size": size, "type": suffix[1:]}
    except Exception:
        target.unlink(missing_ok=True)
        raise


@app.post("/v1/jobs")
def create_job(req: JobRequest):
    return prepare(req.file_id, req.input_mode, req.start_page, req.end_page)


@app.get("/v1/jobs/{job_id}")
def job_status(job_id: str):
    with connect_db() as c:
        result = serialize_job(c, job_id)
    result["printer"] = get_hp()
    return result


@app.get("/v1/jobs/{job_id}/preview")
def preview(job_id: str):
    with connect_db() as c:
        job = c.execute("SELECT preview FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not job:
        raise HTTPException(404, "Job not found")
    if not job["preview"] or not Path(job["preview"]).is_file():
        raise HTTPException(410, "Prepared PDF expired or unavailable")
    return FileResponse(job["preview"], media_type="application/pdf")


@app.post("/v1/jobs/{job_id}/advance")
def release(job_id: str, req: AdvanceRequest):
    return advance(job_id, req.expected_page, req.request_id, req.sheet_loaded)


@app.post("/v1/jobs/{job_id}/resolve")
def resolution(job_id: str, req: ResolveRequest):
    return resolve(job_id, req.resolution)


@app.post("/v1/jobs/{job_id}/cancel")
def cancellation(job_id: str):
    return cancel(job_id)


# Printable PDF sheet planner; separated from the printer-dispatch gate.
from planner import create_router as create_planner_router
app.include_router(create_planner_router(DATA, PRINT_ENABLED, RENDER_BACKEND, get_hp, prepare))
app.mount("/ui", StaticFiles(directory="/app/ui", html=True), name="ui")

@app.get("/", include_in_schema=False)
def gui_home():
    return RedirectResponse(url="/ui/", status_code=307)
