"""App shell for the new P2055dn; legacy manual driver stays untouched on disk."""
import uuid
import threading
import base64
import binascii
import hashlib
from io import BytesIO
from pathlib import Path
from pypdf import PdfReader
from contextlib import asynccontextmanager

import app as legacy
from fastapi.staticfiles import StaticFiles
from fastmcp import FastMCP

from print_auto import (
    router as automatic_router, printer_status as device_status,
    PacketRequest, Document, Options, PrintRequest,
    create_packet, print_packet as dispatch_print, _settings, _init as init_auto, _queue_worker, _summary, UPLOADS, MAX_SOURCE_PAGES,
)

print_mcp = FastMCP("HP P2055dn", instructions=(
    "Minimal MCP for HP LaserJet P2055dn at fixed 192.0.2.10. "
    "Use prepare_packet to build a complete PDF with blank backs at document boundaries. "
    "Only invoke print_prepared after an explicit user instruction to physically print. "
    "No automatic retries. Old manual-feed tools are not exposed."
))

@print_mcp.tool
def printer_status() -> dict:
    """Read printer status, page counter and duplex capability (SNMP/EWS). Does not print."""
    data=device_status()
    return {key:data.get(key) for key in (
        "ip","status","ready","pages_total","duplex_pages_total",
        "duplex_installed","manual_feed","physical_print_enabled","snmp","ews"
    )}

@print_mcp.tool
def upload_pdf(base64_data: str, filename: str = "document.pdf") -> dict:
    """Stage a PDF sent directly by an MCP client; no printing. Accepts strict Base64, maximum 8 MiB decoded. Returns source upload:<id> for prepare_packet."""
    max_bytes = 8 * 1024 * 1024
    if len(base64_data) > (max_bytes * 4 // 3 + 8):
        raise ValueError("PDF exceeds 8 MiB; use a pre-existing NAS source for larger documents")
    try:
        raw = base64.b64decode(base64_data, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("Invalid Base64 PDF content") from None
    if not raw.startswith(b"%PDF-") or len(raw) > max_bytes or len(raw) < 50:
        raise ValueError("Invalid PDF header or size; maximum 8 MiB")
    try:
        reader = PdfReader(BytesIO(raw))
        if reader.is_encrypted:
            raise ValueError("Encrypted PDF is not supported")
        pages = len(reader.pages)
    except ValueError:
        raise
    except Exception:
        raise ValueError("PDF could not be parsed") from None
    if not 1 <= pages <= MAX_SOURCE_PAGES:
        raise ValueError("Invalid PDF page count")
    UPLOADS.mkdir(parents=True, exist_ok=True)
    ident = uuid.uuid4().hex
    dest = UPLOADS / (ident + ".pdf")
    try:
        with dest.open("xb") as f:
            f.write(raw)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return {"source": "upload:" + ident, "file_id": ident, "filename": Path(filename).name[:180],
            "pages": pages, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), "printed": False}

@print_mcp.tool
def prepare_packet(
    documents: list[dict],
    title: str = "Komplet dokumentów",
    duplex: bool | None = None,
    binding: str | None = None,
    tray: str | None = None,
    copies: int | None = None,
    dpi: int | None = None,
) -> dict:
    """Prepare without printing. Each document: source upload:<id>, legal:<relative.pdf>, or input:<relative.pdf>; optional boundaries_after:[page numbers] to split an already merged PDF. Odd-ended sections receive a blank back. Returns packet_id and PDF page/sheet summary."""
    default=_settings()
    incoming={"duplex":duplex,"binding":binding,"tray":tray,"copies":copies,"dpi":dpi}
    effective={k:(default[k] if v is None else v) for k,v in incoming.items()}
    request=PacketRequest(
        documents=[Document.model_validate(item) for item in documents],
        title=title,options=Options(**effective)
    )
    packet=create_packet(request)
    return {key:packet.get(key) for key in (
        "id","title","status","pages","sheets","inserted_blanks","options"
    )}

@print_mcp.tool
def print_prepared(packet_id: str, confirmation: str) -> dict:
    """PHYSICAL PRINT: call ONLY when user explicitly requests printing this approved packet. Set confirmation exactly DRUKUJ. Sends once to hardcoded 192.0.2.10; never auto-retries."""
    if confirmation!="DRUKUJ":
        raise ValueError("Explicit confirmation DRUKUJ required")
    response=dispatch_print(PrintRequest(
        packet_id=packet_id,request_id=str(uuid.uuid4()),approved=True))
    return {key:response.get(key) for key in (
        "id","status","pages","sheets","printer_before","error"
    )}

@print_mcp.tool
def packet_status(packet_id: str) -> dict:
    """Read the status of one prepared or submitted print packet. Shows sent/completed/uncertain state, page counts, SNMP counters and errors. Never prints or retries."""
    record=_summary(packet_id)
    return {key:record.get(key) for key in (
        "id","status","pages","sheets","inserted_blanks",
        "printer_before","printer_after","error","updated_at"
    )}

# Replace ONLY the public routes. Old app.py and its PCL/manual-feed logic
# are deliberately not edited; the historic data and source remain intact.
legacy.app.router.routes[:] = [
    route for route in legacy.app.router.routes
    if getattr(route, "path", "") not in ("/mcp", "/ui")
]
legacy.app.include_router(automatic_router)
small_mcp_asgi=print_mcp.http_app(path="/")
legacy.app.mount("/mcp",small_mcp_asgi,name="hp-p2055dn-mcp")
legacy.app.mount("/ui",StaticFiles(directory="/app/auto-ui",html=True),name="hp-print-studio")

@asynccontextmanager
async def studio_lifespan(asgi_app):
    # Startup-only recovery. Plain imports must never mutate a live queue.
    init_auto()
    stop=threading.Event()
    worker=threading.Thread(target=_queue_worker,args=(stop,),daemon=True,name="hp-auto-queue")
    worker.start()
    try:
        async with legacy.lifespan(asgi_app):
            async with small_mcp_asgi.lifespan(asgi_app):
                yield
    finally:
        stop.set()
        worker.join(timeout=3)

legacy.app.router.lifespan_context=studio_lifespan
class MCPPathAdapter:
    """Handle POST /mcp directly instead of redirecting to /mcp/.

    Cloudflare's MCP sync client may follow a 307 with GET and then drop the
    MCP session. Rewriting the ASGI path preserves POST, headers and body.
    """
    def __init__(self, downstream):
        self.downstream=downstream

    async def __call__(self, scope, receive, send):
        if scope["type"]=="http" and scope.get("path")=="/mcp":
            scope=dict(scope)
            scope["path"]="/mcp/"
            scope["raw_path"]=b"/mcp/"
        await self.downstream(scope,receive,send)

app=MCPPathAdapter(legacy.app)
