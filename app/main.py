"""SuperPDF – FastAPI server.

The uploaded file is stored untouched; edits live on the client as a JSON list
and are applied to a fresh copy of the original for every preview and export.
"""

from __future__ import annotations

import base64
import io
import json
import re
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path

import pymupdf
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .engine.editor import EditContext, Span, apply_document_edits, extract_page, font_catalog
from .engine.paragraphs import detect_paragraphs
from .engine import ocr as ocr_engine
from .engine.fonts import FontManager

ROOT = Path(__file__).resolve().parent
DATA = ROOT.parent / "data" / "docs"
DATA.mkdir(parents=True, exist_ok=True)
STATIC = ROOT / "static"

MAX_UPLOAD = 150 * 1024 * 1024
MAX_IMAGE = 25 * 1024 * 1024
ID_RE = re.compile(r"^[a-f0-9]{32}$")

# PyMuPDF is not thread-safe; FastAPI runs sync endpoints in a thread pool.
LOCK = threading.RLock()

app = FastAPI(title="SuperPDF", docs_url=None, redoc_url=None)


# --------------------------------------------------------------------------
# document cache
# --------------------------------------------------------------------------


class Loaded:
    def __init__(self, doc_id: str):
        self.id = doc_id
        self.dir = DATA / doc_id
        self.bytes = (self.dir / "original.pdf").read_bytes()
        self.doc = pymupdf.open(stream=self.bytes, filetype="pdf")
        self.fm = FontManager(self.doc)
        self._spans: dict[int, dict[str, Span]] = {}
        self.meta = json.loads((self.dir / "meta.json").read_text())

    def ocr_file(self, pno: int) -> Path:
        return self.dir / "ocr" / f"{pno}.json"

    def spans(self, pno: int) -> dict[str, Span]:
        if pno not in self._spans:
            raw = None
            if self.ocr_file(pno).exists():
                raw = json.loads(self.ocr_file(pno).read_text())
            found = extract_page(self.doc, self.fm, pno, raw=raw)
            if raw is not None:
                found = ocr_engine.refine(self.doc[pno], found)
            self._spans[pno] = {s.id: s for s in found}
        return self._spans[pno]

    def forget(self, pno: int) -> None:
        self._spans.pop(pno, None)

    def image(self, image_id) -> bytes | None:
        if not isinstance(image_id, str) or not ID_RE.match(image_id):
            return None
        p = self.dir / "images" / image_id
        return p.read_bytes() if p.exists() else None

    def fresh(self) -> pymupdf.Document:
        return pymupdf.open(stream=self.bytes, filetype="pdf")

    def context(self, doc: pymupdf.Document) -> EditContext:
        return EditContext(doc, self.fm, self.spans, self.image)


_cache: OrderedDict[str, Loaded] = OrderedDict()


# The UI works in the page as displayed (rotated); the engine works in the
# unrotated page space that PyMuPDF uses for text. Convert at the boundary.

def _vec(v: pymupdf.Point, m: pymupdf.Matrix) -> pymupdf.Point:
    return v * m - pymupdf.Point(0, 0) * m


def edits_to_engine(page: pymupdf.Page, edits: list[dict]) -> list[dict]:
    if not page.rotation:
        return edits
    m = page.derotation_matrix
    out = []
    for e in edits:
        e = dict(e)
        try:
            t = e.get("type")
            if t in ("text_edit", "para_edit") and (e.get("dx") or e.get("dy")):
                v = _vec(pymupdf.Point(float(e.get("dx") or 0), float(e.get("dy") or 0)), m)
                e["dx"], e["dy"] = v.x, v.y
            elif t in ("add_text", "note"):
                p = pymupdf.Point(float(e["x"]), float(e["y"])) * m
                e["x"], e["y"] = p.x, p.y
                d = _vec(pymupdf.Point(1, 0), m)
                e["_dir"] = [d.x, d.y]
            if t == "highlight" and isinstance(e.get("rect"), list) and len(e["rect"]) == 4:
                x0, y0, x1, y1 = map(float, e["rect"])
                corners = [pymupdf.Point(x0, y0), pymupdf.Point(x1, y0), pymupdf.Point(x0, y1), pymupdf.Point(x1, y1)]
                e["_quad"] = [[(c * m).x, (c * m).y] for c in corners]
            if isinstance(e.get("rect"), list) and len(e["rect"]) == 4:
                r = pymupdf.Rect(*map(float, e["rect"])) * m
                e["rect"] = [r.x0, r.y0, r.x1, r.y1]
        except (KeyError, TypeError, ValueError):
            pass
        out.append(e)
    return out


def rect_to_display(page: pymupdf.Page, r) -> list[float]:
    rr = pymupdf.Rect(r) * page.rotation_matrix if page.rotation else pymupdf.Rect(r)
    return [round(v, 3) for v in rr]


def span_to_display(page: pymupdf.Page, js: dict) -> dict:
    if page.rotation:
        js["bbox"] = rect_to_display(page, js["bbox"])
        o = pymupdf.Point(js["origin"]) * page.rotation_matrix
        js["origin"] = [round(o.x, 3), round(o.y, 3)]
    return js


def get_doc(doc_id: str) -> Loaded:
    if not ID_RE.match(doc_id):
        raise HTTPException(404, "Unknown document")
    with LOCK:
        if doc_id in _cache:
            _cache.move_to_end(doc_id)
            return _cache[doc_id]
        if not (DATA / doc_id / "original.pdf").exists():
            raise HTTPException(404, "Unknown document")
        loaded = Loaded(doc_id)
        _cache[doc_id] = loaded
        while len(_cache) > 6:
            _, old = _cache.popitem(last=False)
            old.doc.close()
        return loaded


def clean_edits(edits) -> list[dict]:
    if not isinstance(edits, list):
        raise HTTPException(400, "edits must be a list")
    return [e for e in edits if isinstance(e, dict)][:20000]


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------


@app.post("/api/documents")
async def upload(file: UploadFile = File(...)):
    data = await file.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "File too large (max 150 MB)")
    if not data.lstrip()[:5].startswith(b"%PDF"):
        raise HTTPException(400, "This is not a PDF file")
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:
        raise HTTPException(400, "The PDF could not be opened (damaged file?)")
    if doc.needs_pass:
        raise HTTPException(400, "This PDF is password protected. Remove the password first.")
    if doc.page_count == 0:
        raise HTTPException(400, "The PDF has no pages")
    doc_id = uuid.uuid4().hex
    d = DATA / doc_id
    (d / "images").mkdir(parents=True)
    (d / "original.pdf").write_bytes(data)
    name = Path(file.filename or "document.pdf").name
    meta = {
        "id": doc_id,
        "name": name,
        "uploaded": time.time(),
        "pages": [
            {"w": round(p.rect.width, 3), "h": round(p.rect.height, 3), "rotation": p.rotation}
            for p in doc
        ],
    }
    (d / "meta.json").write_text(json.dumps(meta))
    doc.close()
    return document_info(doc_id)


@app.get("/api/documents/{doc_id}")
def document_info(doc_id: str):
    ld = get_doc(doc_id)
    with LOCK:
        fonts = font_catalog(ld.fm)
    return {**ld.meta, "fonts": fonts}


@app.get("/api/documents/{doc_id}/pages/{pno}/spans")
def page_spans(doc_id: str, pno: int):
    ld = get_doc(doc_id)
    if not 0 <= pno < ld.doc.page_count:
        raise HTTPException(404, "No such page")
    with LOCK:
        page = ld.doc[pno]
        spans = [span_to_display(page, s.to_json()) for s in ld.spans(pno).values()]
        paras = []
        para_of = {}
        for p in detect_paragraphs(ld.spans(pno)):
            js = p.to_json()
            js["bbox"] = rect_to_display(page, js["bbox"])
            paras.append(js)
            for sid in p.span_ids:
                para_of[sid] = p.id
        for js in spans:
            js["para"] = para_of.get(js["id"])
        scanned = ocr_engine.is_scanned(page, len(spans)) or ld.ocr_file(pno).exists()
    return {"page": pno, "spans": spans, "paragraphs": paras, "rotation": page.rotation,
            "scanned": scanned, "ocr": ld.ocr_file(pno).exists()}


@app.get("/api/ocr")
def ocr_status():
    return ocr_engine.status()


class OcrReq(BaseModel):
    language: str = "eng"


@app.post("/api/documents/{doc_id}/pages/{pno}/ocr")
def run_ocr(doc_id: str, pno: int, req: OcrReq):
    ld = get_doc(doc_id)
    if not 0 <= pno < ld.doc.page_count:
        raise HTTPException(404, "No such page")
    st = ocr_engine.status()
    if not st["available"]:
        raise HTTPException(409, f"OCR is not installed. Run: {st['install']}")
    lang = "+".join(l for l in req.language.split("+") if l in st["languages"]) or st["languages"][0]
    with LOCK:
        try:
            raw = ocr_engine.recognise(ld.doc[pno], language=lang)
        except Exception as exc:
            raise HTTPException(500, f"OCR failed: {exc}")
        ld.ocr_file(pno).parent.mkdir(exist_ok=True)
        ld.ocr_file(pno).write_text(json.dumps(raw))
        ld.forget(pno)
    return page_spans(doc_id, pno)


@app.get("/api/documents/{doc_id}/pages/{pno}/thumb")
def page_thumb(doc_id: str, pno: int):
    ld = get_doc(doc_id)
    if not 0 <= pno < ld.doc.page_count:
        raise HTTPException(404, "No such page")
    with LOCK:
        page = ld.doc[pno]
        zoom = 180 / max(page.rect.width, page.rect.height)
        png = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False).tobytes("png")
    return Response(png, media_type="image/png", headers={"Cache-Control": "max-age=86400"})


class RenderReq(BaseModel):
    page: int
    edits: list = Field(default_factory=list)
    scale: float = 2.0


@app.post("/api/documents/{doc_id}/render")
def render(doc_id: str, req: RenderReq):
    ld = get_doc(doc_id)
    if not 0 <= req.page < ld.doc.page_count:
        raise HTTPException(404, "No such page")
    edits = [e for e in clean_edits(req.edits) if e.get("page") == req.page and e.get("type") != "page_delete"]
    scale = min(max(req.scale, 0.25), 5.0)
    with LOCK:
        doc = ld.fresh()
        try:
            ctx = ld.context(doc)
            errors = []
            try:
                apply_document_edits(ctx, edits_to_engine(doc[req.page], edits), pages=[req.page])
            except Exception as exc:  # keep the editor usable, report the problem
                errors.append(str(exc))
                doc.close()
                doc = ld.fresh()
            page = doc[req.page]
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False, annots=True)
            png = pix.tobytes("png")
            boxes = {k: rect_to_display(page, r) for k, r in ctx.boxes.items()}
        finally:
            doc.close()
    return {
        "image": "data:image/png;base64," + base64.b64encode(png).decode(),
        "width": pix.width,
        "height": pix.height,
        "boxes": boxes,
        "errors": errors,
    }


class ExportReq(BaseModel):
    edits: list = Field(default_factory=list)


@app.post("/api/documents/{doc_id}/export")
def export(doc_id: str, req: ExportReq):
    ld = get_doc(doc_id)
    edits = clean_edits(req.edits)
    with LOCK:
        doc = ld.fresh()
        try:
            by_page: dict[int, list[dict]] = {}
            for e in edits:
                by_page.setdefault(e.get("page"), []).append(e)
            converted = []
            for pno, items in by_page.items():
                if isinstance(pno, int) and 0 <= pno < doc.page_count:
                    converted += edits_to_engine(doc[pno], items)
            apply_document_edits(ld.context(doc), converted)
            # keep the original metadata (producer, dates...) untouched
            out = io.BytesIO()
            doc.save(out, garbage=3, deflate=True, clean=False)
            data = out.getvalue()
        finally:
            doc.close()
    name = ld.meta.get("name") or "document.pdf"
    safe = re.sub(r"[^A-Za-z0-9._ -]", "_", name) or "document.pdf"
    return Response(
        data,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{safe}"'},
    )


@app.post("/api/documents/{doc_id}/images")
async def upload_image(doc_id: str, file: UploadFile = File(...)):
    ld = get_doc(doc_id)
    data = await file.read(MAX_IMAGE + 1)
    if len(data) > MAX_IMAGE:
        raise HTTPException(413, "Image too large (max 25 MB)")
    try:
        pix = pymupdf.Pixmap(data)
        w, h = pix.width, pix.height
    except Exception:
        raise HTTPException(400, "Unsupported image (use PNG or JPEG)")
    image_id = uuid.uuid4().hex
    (ld.dir / "images" / image_id).write_bytes(data)
    return {"image": image_id, "w": w, "h": h}


@app.get("/api/documents/{doc_id}/images/{image_id}")
def get_image(doc_id: str, image_id: str):
    ld = get_doc(doc_id)
    data = ld.image(image_id)
    if data is None:
        raise HTTPException(404, "No such image")
    return Response(data, media_type="application/octet-stream")


@app.exception_handler(pymupdf.FileDataError)
def _bad_pdf(_req, exc):
    return JSONResponse({"detail": "The PDF could not be processed"}, status_code=400)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
