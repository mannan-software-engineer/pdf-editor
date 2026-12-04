"""Fidelity check: rewrite every text span with its own text and count pixels
that differ from the original rendering. 0 % means indistinguishable.

Usage: .venv/bin/python tools/fidelity_check.py file.pdf [pages] [png-prefix]
"""
import sys, pymupdf
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))
from app.engine.fonts import FontManager
from app.engine.editor import extract_page, apply_document_edits, EditContext

path = sys.argv[1]; pages = int(sys.argv[2]) if len(sys.argv) > 2 else 2
orig = pymupdf.open(path)
fm0 = FontManager(orig)
cache = {}
def spans(p):
    if p not in cache: cache[p] = {s.id: s for s in extract_page(orig, fm0, p)}
    return cache[p]
for pno in range(min(pages, orig.page_count)):
    sp = spans(pno)
    edits = [{"type": "text_edit", "page": pno, "span": sid, "text": s.text} for sid, s in sp.items()]
    doc = pymupdf.open(path)
    ctx = EditContext(doc, fm0, spans, lambda i: None)  # shared registry, as in the server
    apply_document_edits(ctx, edits, pages=[pno])
    a = orig[pno].get_pixmap(dpi=150, colorspace=pymupdf.csGRAY)
    b = doc[pno].get_pixmap(dpi=150, colorspace=pymupdf.csGRAY)
    sa, sb = a.samples, b.samples
    diff = sum(1 for x, y in zip(sa, sb) if abs(x - y) > 40)
    ink = sum(1 for x in sa if x < 200)
    usable = sum(1 for s in sp.values() if s.font_xref and fm0.font(s.font_xref).usable)
    print(f"page {pno}: spans={len(sp)} docfont-usable={usable} differing px={diff} / ink px={ink} ({100*diff/max(ink,1):.2f}%)")
    if len(sys.argv) > 3:
        pix = pymupdf.Pixmap(b); b.save(f"{sys.argv[3]}_p{pno}_edit.png"); a.save(f"{sys.argv[3]}_p{pno}_orig.png")
