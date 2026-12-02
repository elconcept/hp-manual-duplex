"""HP P2055dn automatic duplex engine.

Independent of app.py's historical manual-feed driver.
Only 192.0.2.10 can receive print data. SNMP is READ ONLY.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sqlite3
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal
from urllib.request import urlopen

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from pypdf import PdfReader, PdfWriter

PRINTER_IP = "192.0.2.10"
DATA = Path("/data")
STORE = DATA / "automatic"
UPLOADS = DATA / "files"
INPUT = Path("/input")
LEGAL = Path("/legal")
DB = STORE / "queue.sqlite3"
CONFIG = STORE / "settings.json"
PRINT_ENABLED = os.environ.get("AUTO_PRINT_ENABLED", "false").lower() == "true"
GUARD = threading.RLock()
MAX_SOURCE_PAGES = 600
MAX_FINAL_PAGES = 1200

class TextOnly(HTMLParser):
    def __init__(self):
        super().__init__()
        self.texts = []
    def handle_data(self, data):
        s = " ".join(data.split())
        if s: self.texts.append(s)

def _text(url_path):
    with urlopen(f"http://{PRINTER_IP}{url_path}", timeout=5) as r:
        p = TextOnly()
        p.feed(r.read(220000).decode("utf-8", "replace"))
    return p.texts

def _length(n):
    if n < 128: return bytes([n])
    b = n.to_bytes((n.bit_length()+7)//8, "big")
    return bytes([128 + len(b)]) + b

def _tlv(t, data):
    return bytes([t]) + _length(len(data)) + data

def _ber_int(n):
    return _tlv(2, n.to_bytes(4,"big",signed=True))

def _oid(value):
    a = list(map(int, value.split(".")))
    output = bytearray([40*a[0]+a[1]])
    for n in a[2:]:
        digits = [n & 127]
        n >>= 7
        while n:
            digits.insert(0, (n & 127) | 0x80)
            n >>= 7
        output.extend(digits)
    return _tlv(6,bytes(output))

def _read_tlv(b, at):
    tag = b[at]
    n = b[at+1]
    pos = at+2
    if n & 128:
        count=n & 127
        n=int.from_bytes(b[pos:pos+count],"big")
        pos+=count
    if pos+n>len(b): raise ValueError("Invalid BER")
    return tag, b[pos:pos+n], pos+n

def snmp_get(oid):
    """SNMP v2c GET only. Does not alter printer configuration."""
    data = _tlv(0x30, _tlv(2,b"\x01") + _tlv(4,b"public") +
        _tlv(0xa0, _ber_int(20261114) + _ber_int(0) + _ber_int(0) +
        _tlv(0x30, _tlv(0x30, _oid(oid) + _tlv(5,b"")))))
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
        s.settimeout(1.2)
        s.sendto(data,(PRINTER_IP,161))
        response, remote=s.recvfrom(8192)
        if remote[0] != PRINTER_IP: raise OSError("Unexpected SNMP responder")
    _,body,_=_read_tlv(response,0)
    _,_,pos=_read_tlv(body,0)
    _,_,pos=_read_tlv(body,pos)
    _,pdu,pos=_read_tlv(body,pos)
    _,_,i=_read_tlv(pdu,0)
    _,err,i=_read_tlv(pdu,i)
    if int.from_bytes(err,"big") != 0: raise ValueError("SNMP returned an error")
    _,_,i=_read_tlv(pdu,i)
    _,vbs,i=_read_tlv(pdu,i)
    _,vb,i=_read_tlv(vbs,0)
    _,_,i=_read_tlv(vb,0)
    tag,val,i=_read_tlv(vb,i)
    if tag in (2,0x41,0x42,0x43,0x46):
        return int.from_bytes(val,"big",signed=(tag==2))
    if tag==4: return val.decode("utf-8","replace")
    return None

def printer_status():
    result = {"ip":PRINTER_IP,"model":"HP LaserJet P2055dn",
              "transport":"JetDirect 9100","snmp":"unavailable",
              "status":"UNKNOWN","ready":False,
              "duplex_installed":True,"physical_print_enabled":PRINT_ENABLED}
    try:
        result["pages_total"]=snmp_get("1.3.6.1.2.1.43.10.2.1.4.1.1")
        result["snmp"]="ok"
    except Exception as exc:
        result["snmp_error"]=type(exc).__name__
    try:
        status=_text("/hp/device/index.htm")
        for i,s in enumerate(status):
            if s in ("Stan:","Status:") and i+1<len(status):
                result["status"]=status[i+1].strip().split()[0].upper()
                break
        info=_text("/hp/device/info_configuration.htm")
        for i,s in enumerate(info):
            if s in ("Strony wydrukowane z dupleksu:","Duplex Pages Printed:") and i+1<len(info):
                try:result["duplex_pages_total"]=int(info[i+1].replace(" ",""))
                except ValueError:pass
            if s in ("Dupleks:","Duplex:") and i+1<len(info):
                result["duplex_installed"]=info[i+1].lower() in ("włączone","enabled","on")
            if s in ("Podawanie ręczne:","Manual Feed:") and i+1<len(info):
                result["manual_feed"]=info[i+1]
        result["ready"]=result["status"].upper() in ("GOTOWY","READY")
        result["ews"]="ok"
    except Exception as exc:
        result["ews"]=type(exc).__name__
    return result

class Options(BaseModel):
    duplex: bool = True
    binding: Literal["long","short"] = "long"
    tray: Literal["tray2","tray1"] = "tray2"
    dpi: Literal[300,600] = 300
    copies: int = Field(1,ge=1,le=20)
    paper: Literal["A4"] = "A4"

class Document(BaseModel):
    source: str = Field(min_length=3,max_length=900)
    boundaries_after: list[int] = Field(default_factory=list,max_length=150)
    title: str | None = Field(default=None,max_length=180)

class PacketRequest(BaseModel):
    documents: list[Document] = Field(min_length=1,max_length=40)
    title: str = Field("Komplet dokumentów",min_length=1,max_length=180)
    options: Options = Field(default_factory=Options)

class PrintRequest(BaseModel):
    packet_id: str
    request_id: str
    approved: bool = False

def _init():
    STORE.mkdir(parents=True,exist_ok=True)
    with _db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS packets(
          id TEXT PRIMARY KEY,created_at TEXT NOT NULL,title TEXT NOT NULL,
          status TEXT NOT NULL,manifest TEXT NOT NULL,options TEXT NOT NULL,
          pages INTEGER NOT NULL,sheets INTEGER NOT NULL,inserted_blanks INTEGER NOT NULL,
          pdf_sha256 TEXT NOT NULL,printer_before INTEGER,printer_after INTEGER,
          request_id TEXT UNIQUE,error TEXT,updated_at TEXT NOT NULL)""")
        # A printer may finish a submitted task after a restart. Never auto-repeat.
        c.execute("UPDATE packets SET status='uncertain',error='Server restarted during print or monitoring' WHERE status IN ('queued','sending','submitted','monitoring')")

def _db():
    c=sqlite3.connect(DB,timeout=15)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA busy_timeout=15000")
    return c

def _settings():
    if not CONFIG.is_file():return Options().model_dump()
    try:return Options.model_validate_json(CONFIG.read_text()).model_dump()
    except Exception:return Options().model_dump()

def store_settings(opts:Options):
    STORE.mkdir(exist_ok=True,parents=True)
    temp=CONFIG.with_name("settings-"+uuid.uuid4().hex+".tmp")
    temp.write_text(opts.model_dump_json())
    os.replace(temp,CONFIG)
    return opts.model_dump()

def _source(key):
    """Only uploaded PDFs or allowlisted NAS volumes. No arbitrary file paths."""
    if re.fullmatch(r"(?:upload:)?[a-f0-9]{32}",key):
        ident=key.split(":")[-1]
        root,path=UPLOADS,UPLOADS/(ident+".pdf")
    elif key.startswith("legal:"):
        root,path=LEGAL,LEGAL/key[6:]
    elif key.startswith("input:"):
        root,path=INPUT,INPUT/key[6:]
    else:
        raise HTTPException(422,"Use upload:<file_id>, legal:<relative.pdf> or input:<relative.pdf>")
    root_real=root.resolve()
    resolved=path.resolve()
    if not resolved.is_relative_to(root_real) or resolved.suffix.lower()!=".pdf":
        raise HTTPException(422,"Only PDFs within configured roots are allowed")
    if not resolved.is_file():
        raise HTTPException(404,"Document not found")
    if resolved.stat().st_size > 150*1024*1024:
        raise HTTPException(422,"Document exceeds 150 MB")
    return resolved

def _validate_id(pid):
    if not re.fullmatch(r"[a-f0-9]{32}",pid):raise HTTPException(404,"Packet not found")

def _packet_path(pid):
    _validate_id(pid)
    return STORE/"jobs"/pid

def _get(pid):
    _validate_id(pid)
    with _db() as c:
        row=c.execute("SELECT * FROM packets WHERE id=?",(pid,)).fetchone()
    if row is None:raise HTTPException(404,"Packet not found")
    d=dict(row)
    d["options"]=json.loads(d["options"])
    d["manifest"]=json.loads(d["manifest"])
    return d

def create_packet(spec: PacketRequest):
    """Assemble original PDF objects and explicit blank backs at each document boundary."""
    total_sources=0
    source_files=[]
    for doc in spec.documents:
        path=_source(doc.source)
        try:
            reader=PdfReader(str(path))
            if reader.is_encrypted:raise ValueError("Encrypted PDF")
            count=len(reader.pages)
        except Exception as exc:
            raise HTTPException(422,f"Cannot read PDF: {type(exc).__name__}")
        if count<1:raise HTTPException(422,"Document has zero pages")
        if count>MAX_SOURCE_PAGES:raise HTTPException(422,"Too many pages in a source")
        boundaries=doc.boundaries_after
        if len(set(boundaries))!=len(boundaries) or boundaries!=sorted(boundaries):
            raise HTTPException(422,"Boundaries must be unique and increasing")
        if any(x<1 or x>=count for x in boundaries):
            raise HTTPException(422,"Boundary must be between pages, not after the final page")
        total_sources+=count
        source_files.append((doc,path,reader,count,hashlib.sha256(path.read_bytes()).hexdigest()))
    if total_sources*spec.options.copies > MAX_FINAL_PAGES:
        raise HTTPException(422,"Packet is too large")
    writer=PdfWriter()
    pages=[]
    inserted=0
    manifest=[]
    for copy in range(1,spec.options.copies+1):
        for doc,path,reader,count,digest in source_files:
            label=doc.title or path.name
            boundaries=set(doc.boundaries_after+[count])
            parts=[]
            start=1
            for number,page in enumerate(reader.pages,1):
                writer.add_page(page)
                pages.append({"copy":copy,"document":label,"source":doc.source,"source_page":number,"blank":False})
                if number in boundaries:
                    blank=False
                    if spec.options.duplex and len(pages)%2:
                        writer.add_blank_page(width=float(page.mediabox.width),
                                              height=float(page.mediabox.height))
                        pages.append({"copy":copy,"document":label,"source":doc.source,
                                      "source_page":None,"blank":True})
                        inserted+=1
                        blank=True
                    parts.append({"from":start,"to":number,"padded":blank})
                    start=number+1
            manifest.append({"copy":copy,"name":label,"source":doc.source,
                             "sha256":digest,"pages":count,"sections":parts})
    if len(pages)>MAX_FINAL_PAGES:raise HTTPException(422,"Packet exceeds allowed pages")
    ident=uuid.uuid4().hex
    directory=_packet_path(ident)
    directory.mkdir(parents=True,exist_ok=False)
    target=directory/"packet.pdf"
    try:
        with target.open("wb") as f:writer.write(f)
        output_reader=PdfReader(str(target))
        if len(output_reader.pages)!=len(pages):
            raise ValueError("Prepared page count mismatch")
        sha=hashlib.sha256(target.read_bytes()).hexdigest()
        now=datetime.now(timezone.utc).isoformat()
        with _db() as c:
            c.execute("""INSERT INTO packets(id,created_at,title,status,manifest,options,
                pages,sheets,inserted_blanks,pdf_sha256,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (ident,now,spec.title,"prepared",json.dumps({"files":manifest,"pages":pages},ensure_ascii=False),
                 spec.options.model_dump_json(),len(pages),((len(pages)+1)//2 if spec.options.duplex else len(pages)),inserted,sha,now))
    except Exception:
        target.unlink(missing_ok=True)
        try:directory.rmdir()
        except OSError:pass
        raise
    return _summary(ident)

def _summary(pid):
    job=_get(pid)
    return {k:job[k] for k in ("id","title","status","created_at","updated_at",
                              "pages","sheets","inserted_blanks","options",
                              "printer_before","printer_after","error","request_id")}

# Ghostscript pxlmono has emitted FrontMediaSide for *every* page.
# Correct each PCL XL BeginPage side, preserving the pxlmono duplex mode mapping.
# Device test on HP P2055dn: forcing mode 0 for portrait long-edge
# produced a 180-degree inverted back side. pxlmono non-tumble mode 1
# avoids this; mode 0 is reserved here for short-edge/tumble.
def _pclxl_mode(binding: str) -> int:
    return 1 if binding == "long" else 0
_PCLXL_DUPLEX_PAGE=re.compile(rb"\xC0[\x00-\x01]\xF8\x35\xC0[\x00-\x01]\xF8\x36\x43")
_PCLXL_SIMPLEX_PAGE=b"\xC0\x00\xF8\x34\x43"
_PJL_PCLXL_ENTER=b"@PJL ENTER LANGUAGE = PCLXL\n"

def _validate_pclxl_pages(payload, options, expected_pages):
    if not (payload.startswith(b"\x1b%-12345X@PJL")
            and payload.endswith(b"\x1b%-12345X")
            and payload.count(_PJL_PCLXL_ENTER)==1):
        raise RuntimeError("Invalid PCL XL PJL framing")
    expected_duplex=(b"@PJL SET DUPLEX=ON\r\n" if options.duplex
                     else b"@PJL SET DUPLEX=OFF\r\n")
    if expected_duplex not in payload[:360]:
        raise RuntimeError("Missing job-specific duplex control")
    if options.duplex:
        binding=(b"@PJL SET BINDING=LONGEDGE\r\n" if options.binding=="long"
                 else b"@PJL SET BINDING=SHORTEDGE\r\n")
        if binding not in payload[:360]:
            raise RuntimeError("Missing job-specific binding control")
        matches=list(_PCLXL_DUPLEX_PAGE.finditer(payload))
        if len(matches)!=expected_pages:
            raise RuntimeError(f"Expected {expected_pages} PCL XL duplex pages; got {len(matches)}")
        mode=_pclxl_mode(options.binding)
        for idx,found in enumerate(matches):
            if payload[found.start()+1]!=mode or payload[found.start()+5]!=(idx%2):
                raise RuntimeError(f"Wrong PCL XL binding or sheet side on page {idx+1}")
        if payload.count(_PCLXL_SIMPLEX_PAGE):
            raise RuntimeError("Duplex stream contains simplex BeginPage")
    else:
        if payload.count(_PCLXL_SIMPLEX_PAGE)!=expected_pages:
            raise RuntimeError("Wrong PCL XL simplex page count")
        if _PCLXL_DUPLEX_PAGE.search(payload):
            raise RuntimeError("Simplex stream contains duplex BeginPage")
    return True

def _finalize_pclxl(raw, options, expected_pages):
    if raw.count(_PJL_PCLXL_ENTER)!=1 or not raw.startswith(b"\x1b%-12345X@PJL"):
        raise RuntimeError("Unexpected Ghostscript PJL framing")
    prefix=b"@PJL SET DUPLEX="+(b"ON" if options.duplex else b"OFF")+b"\r\n"
    if options.duplex:
        prefix+=b"@PJL SET BINDING="+(
            b"LONGEDGE" if options.binding=="long" else b"SHORTEDGE"
        )+b"\r\n"
    patched=raw.replace(_PJL_PCLXL_ENTER,prefix+_PJL_PCLXL_ENTER,1)
    if options.duplex:
        matches=list(_PCLXL_DUPLEX_PAGE.finditer(patched))
        if len(matches)!=expected_pages:
            raise RuntimeError(f"PCL XL BeginPage structure mismatch: {len(matches)} != {expected_pages}")
        mutable=bytearray(patched)
        mode=_pclxl_mode(options.binding)
        for idx,match in enumerate(matches):
            mutable[match.start()+1]=mode
            mutable[match.start()+5]=idx%2
        patched=bytes(mutable)
    _validate_pclxl_pages(patched,options,expected_pages)
    return patched

def _render(job):
    pid=job["id"]
    output=_packet_path(pid)/"packet.pxl"
    pdf=_packet_path(pid)/"packet.pdf"
    options=Options.model_validate(job["options"])
    if output.exists():
        b=output.read_bytes()
        try:
            _validate_pclxl_pages(b,options,job["pages"])
            return output
        except RuntimeError:
            # A pre-fix cache may have all pages marked FrontMediaSide.
            # Regenerate it from the immutable source PDF before *any* send.
            pass
    temp=output.with_name("render-"+uuid.uuid4().hex+".tmp")
    command=["gs","-q","-dSAFER","-dNOPAUSE","-dBATCH",
             "-sDEVICE=pxlmono",f"-r{options.dpi}",
             "-sPAPERSIZE=a4","-dFIXEDMEDIA","-dPDFFitPage",
             f"-dDuplex={str(options.duplex).lower()}",
             f"-dTumble={str(options.binding=='short').lower()}",
             f"-dMediaPosition={4 if options.tray=='tray2' else 3}",
             "-sOutputFile="+str(temp),str(pdf)]
    try:
        p=subprocess.run(command,capture_output=True,timeout=900,check=False)
        if p.returncode!=0 or not temp.is_file() or temp.stat().st_size<100:
            raise RuntimeError("PCL XL conversion error: "+p.stderr[:250].decode(errors="replace"))
        payload=_finalize_pclxl(temp.read_bytes(),options,job["pages"])
        temp.write_bytes(payload)
        os.replace(temp,output)
    finally:
        temp.unlink(missing_ok=True)
    return output

def _set_state(pid,state,**params):
    params["updated_at"]=datetime.now(timezone.utc).isoformat()
    cols=", ".join(k+"=?" for k in params)
    with _db() as c:
        c.execute("UPDATE packets SET status=?,"+cols+" WHERE id=?",
                  [state,*params.values(),pid])

def _send_and_watch(pid, before):
    try:
        job=_get(pid)
        file=_render(job)
        raw=file.read_bytes()
        with socket.create_connection((PRINTER_IP,9100),timeout=12) as client:
            client.settimeout(30)
            for start in range(0,len(raw),1<<20):
                client.sendall(raw[start:start+(1<<20)])
            client.shutdown(socket.SHUT_WR)
        _set_state(pid,"submitted")
        # Count-based monitoring is a heuristic; other clients may also print.
        target=before+job["pages"]
        deadline=time.monotonic()+max(150,min(1500,job["pages"]*25))
        while time.monotonic()<deadline:
            time.sleep(3)
            status=printer_status()
            count=status.get("pages_total")
            if count is None:continue
            if count>target:
                _set_state(pid,"uncertain",printer_after=count,
                           error="Counter exceeded expected pages; printer may have other jobs")
                return
            if count==target and status.get("ready"):
                _set_state(pid,"completed_counter",printer_after=count)
                return
        _set_state(pid,"uncertain",printer_after=printer_status().get("pages_total"),
                   error="Printer counter did not confirm all pages within the deadline")
    except Exception as exc:
        _set_state(pid,"uncertain",error=type(exc).__name__+": "+str(exc)[:240])

def _queue_worker(stop_event):
    """Durable server-owned print executor. Never retries an uncertain job.

    Accepted jobs are atomically claimed from SQLite. Startup recovery marks
    any pending/active job uncertain, so no restart can surprise-print it.
    """
    while not stop_event.is_set():
        try:
            with _db() as c:
                c.execute("BEGIN IMMEDIATE")
                item=c.execute(
                    "SELECT id,printer_before FROM packets "
                    "WHERE status='queued' ORDER BY updated_at LIMIT 1"
                ).fetchone()
                if item is not None:
                    changed=c.execute(
                        "UPDATE packets SET status='sending',updated_at=? "
                        "WHERE id=? AND status='queued'",
                        (datetime.now(timezone.utc).isoformat(),item["id"]),
                    )
                    if changed.rowcount!=1:
                        item=None
            if item is not None:
                _send_and_watch(item["id"],item["printer_before"])
                continue
        except Exception:
            # Fail closed. The unclaimed job remains queued until restart
            # recovery changes it to uncertain; no transport-level retries.
            pass
        stop_event.wait(0.75)

def print_packet(request:PrintRequest):
    if not request.approved:
        raise HTTPException(422,"Explicit confirmation required for physical printing")
    if not PRINT_ENABLED:
        raise HTTPException(423,"Automatic printing is disabled")
    if not re.fullmatch(r"[a-f0-9-]{36}",request.request_id):
        raise HTTPException(422,"Invalid request id")
    with GUARD:
        with _db() as c:
            c.execute("BEGIN IMMEDIATE")
            job=c.execute("SELECT * FROM packets WHERE id=?",(request.packet_id,)).fetchone()
            if job is None:raise HTTPException(404,"Packet not found")
            if job["request_id"]==request.request_id:
                return _summary(request.packet_id)
            if job["status"]!="prepared":
                raise HTTPException(409,"Packet already dispatched or requires manual resolution; never auto-retry")
            other=c.execute("SELECT id FROM packets WHERE status IN ('queued','sending','submitted') LIMIT 1").fetchone()
            if other:raise HTTPException(409,"Another print task is active")
        state=printer_status()
        if not state.get("ready") or not isinstance(state.get("pages_total"),int):
            raise HTTPException(503,"Printer not ready or SNMP counter unavailable")
        # Render/validate the entire job BEFORE reserving the physical send.
        _render(_get(request.packet_id))
        with _db() as c:
            c.execute("BEGIN IMMEDIATE")
            count=c.execute("SELECT count(*) FROM packets WHERE status IN ('queued','sending','submitted')").fetchone()[0]
            if count:raise HTTPException(409,"Another print task is active")
            c.execute("UPDATE packets SET status='queued',printer_before=?,request_id=?,updated_at=? WHERE id=? AND status='prepared'",
                      (state["pages_total"],request.request_id,datetime.now(timezone.utc).isoformat(),request.packet_id))
            if c.total_changes!=1:raise HTTPException(409,"Packet state changed")
        # Only persist the instruction. The long-running uvicorn worker claims
        # and executes it, surviving a transient MCP/Portainer client exit.
        return _summary(request.packet_id)

def list_packets():
    with _db() as c:
        ids=[r[0] for r in c.execute("SELECT id FROM packets ORDER BY created_at DESC LIMIT 30")]
    return [_summary(i) for i in ids]

router=APIRouter(prefix="/v1/auto",tags=["HP automatic duplex"])

@router.get("/source")
def source_info(key: str):
    path=_source(key)
    try:
        reader=PdfReader(str(path))
        if reader.is_encrypted:
            raise HTTPException(422,"Encrypted PDF not supported")
        pages=len(reader.pages)
        if not 1<=pages<=MAX_SOURCE_PAGES:
            raise HTTPException(422,"Invalid source page count")
        return {"source":key,"name":path.name,"pages":pages,
                "bytes":path.stat().st_size,
                "page_formats":[[round(float(x.mediabox.width),1),
                                 round(float(x.mediabox.height),1)]
                                for x in reader.pages[:6]]}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422,"Unable to inspect PDF: "+type(exc).__name__)

@router.get("/printer")
def read_device():
    return printer_status()

@router.get("/settings")
def read_settings():
    return {"printer_ip":PRINTER_IP,"defaults":_settings(),
            "print_enabled":PRINT_ENABLED,"advanced_device_url":f"http://{PRINTER_IP}/"}

@router.put("/settings")
def update_settings(opts:Options):
    return {"defaults":store_settings(opts),"printer_ip":PRINTER_IP}

@router.post("/packets",status_code=201)
def plan_packet(spec:PacketRequest):
    return create_packet(spec)

@router.get("/packets")
def recent_packets():
    return {"packets":list_packets()}

@router.get("/packets/{pid}")
def packet_info(pid:str):
    return _get(pid)

@router.get("/packets/{pid}/pdf")
def packet_pdf(pid:str):
    _get(pid)
    return FileResponse(_packet_path(pid)/"packet.pdf",media_type="application/pdf",
                        filename="pakiet-"+pid[:8]+".pdf",headers={"Cache-Control":"private, no-store"})

@router.post("/packets/{pid}/print")
def dispatch(pid:str,request:PrintRequest):
    if pid!=request.packet_id:raise HTTPException(422,"Packet id mismatch")
    return print_packet(request)

@router.post("/packets/{pid}/render")
def render_only(pid:str):
    job=_get(pid)
    if job["status"]!="prepared":raise HTTPException(409,"Only prepared tasks can be rendered")
    out=_render(job)
    return {"id":pid,"bytes":out.stat().st_size,"format":"PCL XL",
            "physical_print":False}

