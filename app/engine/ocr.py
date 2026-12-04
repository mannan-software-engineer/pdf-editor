"""OCR for scanned pages (Tesseract through PyMuPDF).

Recognised lines become ordinary editable spans. Their size comes from the
OCR boxes, their ink and paper colours are measured from the scan, so an edit
can patch the old word and write the new one in a matching tone.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

from dataclasses import replace

import numpy as np
import pymupdf


@lru_cache(maxsize=1)
def tessdata_dir() -> str | None:
    env = os.environ.get("TESSDATA_PREFIX")
    if env and Path(env).is_dir():
        return env
    try:
        found = pymupdf.get_tessdata()
        if found:
            return found
    except Exception:
        pass
    for base in Path("/usr/share/tesseract-ocr").glob("*/tessdata"):
        return str(base)
    for cand in ("/usr/share/tessdata", "/usr/local/share/tessdata", "/opt/homebrew/share/tessdata"):
        if Path(cand).is_dir():
            return cand
    return None


def status() -> dict:
    tess = shutil.which("tesseract")
    data = tessdata_dir()
    langs: list[str] = []
    if data:
        langs = sorted(p.stem for p in Path(data).glob("*.traineddata") if p.stem != "osd")
    return {
        "available": bool(tess and data and langs),
        "languages": langs,
        "install": "sudo apt install tesseract-ocr tesseract-ocr-eng",
    }


def is_scanned(page: pymupdf.Page, span_count: int) -> bool:
    """No text, but images covering a good part of the page."""
    if span_count:
        return False
    area = abs(page.rect)
    covered = 0.0
    for img in page.get_images(full=True):
        for r in page.get_image_rects(img[0]):
            covered += abs(r & page.rect)
    return area > 0 and covered > 0.3 * area


def recognise(page: pymupdf.Page, language: str = "eng", dpi: int = 300) -> dict:
    """Run OCR on the page, return a PyMuPDF rawdict (JSON-serialisable)."""
    tp = page.get_textpage_ocr(
        flags=pymupdf.TEXT_PRESERVE_WHITESPACE,
        language=language,
        dpi=dpi,
        full=True,
        tessdata=tessdata_dir(),
    )
    raw = page.get_text("rawdict", textpage=tp)
    for block in raw.get("blocks", []):
        block.pop("image", None)  # binary payloads are not needed
    return raw


# --------------------------------------------------------------------------
# turning raw OCR lines into well-measured, editable spans
# --------------------------------------------------------------------------

CANDIDATES = [("Times-Roman", "tiro"), ("Times-Bold", "tibo"), ("Times-Italic", "tiit"),
              ("Helvetica", "helv"), ("Helvetica-Bold", "hebo"), ("Helvetica-Oblique", "heit"),
              ("Courier", "cour"), ("Courier-Bold", "cobo")]
FAMILY = {"Times": "Times", "Helv": "Helvetica", "Cour": "Courier"}
GRID_H = 24
JUNK = "|‘’`"
ZOOM = 3.0


def _family(name: str) -> str:
    return name.split("-")[0]


def _gray(pix: pymupdf.Pixmap) -> np.ndarray:
    g = pymupdf.Pixmap(pymupdf.csGRAY, pix) if pix.n != 1 else pix
    return np.frombuffer(g.samples, dtype=np.uint8).reshape(g.height, g.stride)[:, : g.width].astype(np.float32)


def _rgb(pix: pymupdf.Pixmap) -> np.ndarray:
    return np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.stride)[:, : pix.width * pix.n].reshape(pix.height, pix.width, pix.n)[:, :, :3]


def _resample(mask: np.ndarray, gw: int) -> np.ndarray:
    h, w = mask.shape
    ys = ((np.arange(GRID_H) + 0.5) * h / GRID_H).astype(int).clip(0, h - 1)
    xs = ((np.arange(gw) + 0.5) * w / gw).astype(int).clip(0, w - 1)
    return mask[np.ix_(ys, xs)]


@lru_cache(maxsize=2048)
def _candidate(code: str, text: str):
    """Rendered ink mask of text in a base-14 face at 40 pt (cached)."""
    size = 40.0
    font = pymupdf.Font(code)
    doc = pymupdf.open()
    page = doc.new_page(width=font.text_length(text, fontsize=size) + 2 * size, height=size * 3)
    base = size * 2
    page.insert_text((size, base), text, fontname=code, fontsize=size)
    g = _gray(page.get_pixmap(matrix=pymupdf.Matrix(ZOOM, ZOOM), alpha=False)) < 128
    rows, cols = np.where(g.any(axis=1))[0], np.where(g.any(axis=0))[0]
    if not len(rows) or not len(cols):
        return None
    y0, y1, x0, x1 = rows[0], rows[-1] + 1, cols[0], cols[-1] + 1
    return g[y0:y1, x0:x1], (y1 - base * ZOOM), size, (x0 - size * ZOOM)


def _scores(ink: np.ndarray, text: str) -> list[tuple]:
    """[(score, name, size_pt, below_baseline_pt, hscale, left_bearing_pt)] per candidate face."""
    h, w = ink.shape
    gw = max(8, min(240, int(GRID_H * w / max(h, 1))))
    target = _resample(ink, gw)
    out = []
    for name, code in CANDIDATES:
        c = _candidate(code, text)
        if c is None:
            continue
        mask, below_px, probe, lsb_px = c
        cand = _resample(mask, gw)
        union = np.logical_or(target, cand).sum() or 1
        score = float(np.logical_and(target, cand).sum() / union)
        k = h / mask.shape[0]                    # scan px per candidate px (same zoom)
        hscale = (w / mask.shape[1]) / k
        out.append((score, name, probe * k, below_px * k / ZOOM, hscale, lsb_px * k / ZOOM))
    return out


EDGE_JUNK = "|‘’`'\"([)]!"


def _rule_runs(lum: np.ndarray, x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    """x-ranges (points) of vertical rules crossing the band x0..x1 / y0..y1.
    A rule is any column darker than the paper (table borders are often
    light grey) that runs from above the text to below it; letter stems
    stop inside the text height."""
    H, W = lum.shape
    X0, X1 = max(int(x0 * ZOOM), 0), min(int(x1 * ZOOM), W)
    Y0, Y1 = max(int(y0 * ZOOM), 0), min(int(y1 * ZOOM), H)
    if X1 - X0 < 2 or Y1 - Y0 < 2:
        return []
    pad = int(1.5 * ZOOM)
    band = lum[max(Y0 - pad, 0):min(Y1 + pad, H), X0:X1]
    paper = float(np.percentile(band, 90))
    ink = float(band.min())
    rule = (band < paper - max(12.0, 0.12 * (paper - ink))).mean(axis=0) > 0.85
    runs, start = [], None
    for i, r in enumerate(list(rule) + [False]):
        if r and start is None:
            start = i
        elif not r and start is not None:
            runs.append(((X0 + start) / ZOOM, (X0 + i) / ZOOM))
            start = None
    return runs


def _split_at_rules(lum, spans) -> list:
    """OCR reads a table row as one line: cut it at every rule. Each piece
    is bounded by the rules, since OCR character boxes are only estimates."""
    out = []
    for sp in spans:
        x0, y0, x1, y1 = sp.bbox
        ext = 0.6 * sp.size
        runs = [r for r in _rule_runs(lum, x0 - ext, y0, x1 + ext, y1)]
        sp.rules = runs
        inner = [r for r in runs if x0 < (r[0] + r[1]) / 2 < x1]
        if not inner:
            out.append(sp)
            continue
        cuts = [(r[0] + r[1]) / 2 for r in inner]
        pieces: list[list] = [[] for _ in range(len(cuts) + 1)]
        for c in sp.chars:
            cx = (c["bbox"][0] + c["bbox"][2]) / 2
            pieces[sum(cx > k for k in cuts)].append(c)
        bounds = [x0 - ext] + [v for r in inner for v in r] + [x1 + ext]
        pno, b, l, g = sp.id.split("-")
        k = 0
        for i, chars in enumerate(pieces):
            while chars and chars[0]["c"] in " |":
                chars = chars[1:]
            while chars and chars[-1]["c"] in " |":
                chars = chars[:-1]
            text = "".join(c["c"] for c in chars)
            if not text.strip(JUNK + " "):
                continue
            lo, hi = bounds[2 * i], bounds[2 * i + 1]
            bx = (max(lo, x0 - ext) if i else x0, y0, min(hi, x1 + ext) if i < len(pieces) - 1 else x1, y1)
            out.append(replace(sp, id=f"{pno}-{b}-{l}-{int(g) * 16 + k}", text=text, chars=chars, bbox=bx,
                               origin=(bx[0], sp.origin[1]), rules=runs))
            k += 1
    return out


def _measure(rgb: np.ndarray, lum: np.ndarray, sp, grow: bool = True):
    """Colours, cleaned text, ink box, patches and face scores of one line.
    Returns (scores, ink_box_pt, ink_mask, ink_origin_px) or None."""
    H, W = lum.shape
    text = sp.text.strip()
    x0, y0, x1, y1 = sp.bbox
    # OCR boxes can clip a glyph's edge: search a little wider for the ink
    ex, ey = (0.25 * sp.size, 0.12 * sp.size) if grow else (0.0, 0.12 * sp.size)
    ox0, ox1 = x0, x1
    x0, y0, x1, y1 = x0 - ex, y0 - ey, x1 + ex, y1 + ey
    for r0, r1 in sp.rules or []:          # never reach into the next cell
        if r1 <= ox0 + 0.5:
            x0 = max(x0, r0)
        if r0 >= ox1 - 0.5:
            x1 = min(x1, r1)
    X0, Y0 = max(int(x0 * ZOOM), 0), max(int(y0 * ZOOM), 0)
    X1, Y1 = min(int(x1 * ZOOM), W), min(int(y1 * ZOOM), H)
    if X1 - X0 < 2 or Y1 - Y0 < 2:
        return None
    pad = max(3, (Y1 - Y0) // 3)
    PY0, PY1 = max(Y0 - pad, 0), min(Y1 + pad, H)
    PX0, PX1 = max(X0 - pad, 0), min(X1 + pad, W)
    ring = np.concatenate([rgb[PY0, PX0:PX1], rgb[PY1 - 1, PX0:PX1], rgb[PY0:PY1, PX0], rgb[PY0:PY1, PX1 - 1]])
    ring_l = ring @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    mid = np.argsort(ring_l)[len(ring_l) // 2]
    paper = ring[mid]
    box = rgb[Y0:Y1, X0:X1].reshape(-1, 3)
    box_l = lum[Y0:Y1, X0:X1].reshape(-1)
    darkest = box[np.argsort(box_l)[: max(1, len(box_l) // 20)]]
    ink_c = darkest.mean(axis=0)
    sp.paper = "#%02x%02x%02x" % tuple(int(v) for v in paper)
    sp.color = (int(ink_c[0]) << 16) | (int(ink_c[1]) << 8) | int(ink_c[2])
    thr = (float(ring_l[mid]) + float(box_l.min())) / 2
    rule = np.zeros(X1 - X0, dtype=bool)
    for r0, r1 in sp.rules or []:
        a, b = int(r0 * ZOOM) - X0 - 1, int(r1 * ZOOM) - X0 + 1
        rule[max(a, 0):max(min(b, X1 - X0), 0)] = True
    dark = lum[Y0:Y1, X0:X1] < thr
    dark[:, rule] = False
    rows, cols = np.where(dark.any(axis=1))[0], np.where(dark.any(axis=0))[0]
    if not len(rows) or not len(cols):
        return None
    r0, r1, c0, c1 = rows[0], rows[-1] + 1, cols[0], cols[-1] + 1
    clean = text.strip(JUNK + " ")
    ink_mask = dark[r0:r1, c0:c1]
    scores = sorted(_scores(ink_mask, clean), reverse=True) if clean else []
    # OCR also reads a rule next to the text as '(' or '!': keep the edge
    # character only if the page really shows it (better shape match)
    for variant in (clean[1:] if clean[:1] in EDGE_JUNK else None,
                    clean[:-1] if clean[-1:] in EDGE_JUNK and clean[-1:] not in ")]!" else None):
        if variant and variant.strip():
            alt = sorted(_scores(ink_mask, variant), reverse=True)
            if alt and scores and alt[0][0] > scores[0][0] + 0.03:
                clean, scores = variant, alt
    if clean != text:
        sp.text = clean
        sp.chars = [c for c in sp.chars if c["c"] not in JUNK]
        while sp.chars and "".join(c["c"] for c in sp.chars) != clean and len(sp.chars) > len(clean):
            if "".join(c["c"] for c in sp.chars).startswith(clean):
                sp.chars = sp.chars[:-1]
            else:
                sp.chars = sp.chars[1:]
    ix0, iy0 = (X0 + c0) / ZOOM, (Y0 + r0) / ZOOM
    ix1, iy1 = (X0 + c1) / ZOOM, (Y0 + r1) / ZOOM
    # patch = ink box + margin, split around the rules
    m = 0.1 * max(iy1 - iy0, 4) + 0.4   # + anti-aliased fringe
    mpx = int(m * ZOOM)
    free = ~rule
    patches, start = [], None
    lo, hi = max(c0 - mpx, 0), min(c1 + mpx, X1 - X0)
    for x in range(lo, hi + 1):
        ok = x < hi and free[x]
        if ok and start is None:
            start = x
        elif not ok and start is not None:
            patches.append(((X0 + start) / ZOOM, iy0 - m, (X0 + x) / ZOOM, iy1 + m))
            start = None
    sp.patches = patches or [(ix0 - m, iy0 - m, ix1 + m, iy1 + m)]
    return scores, (ix0, iy0, ix1, iy1), ink_mask, (X0 + c0, Y0 + r0)


def _word_segments(mask: np.ndarray, gap_px: float) -> list[tuple[int, int]]:
    """Column ranges of ink separated by gaps of at least gap_px."""
    cols = mask.any(axis=0)
    segs, start, last = [], None, -10 ** 9
    for i, v in enumerate(cols):
        if v:
            if start is None:
                start = i
            elif i - last - 1 >= gap_px:
                segs.append((start, last + 1))
                start = i
            last = i
    if start is not None:
        segs.append((start, last + 1))
    return segs


def _style_runs(sp, line_face: str, mask: np.ndarray, origin_px, size: float) -> list:
    """A line mixing regular and bold/italic words (\"Billed to: **Acme**\")
    is split into one span per style run. Each word is compared with the
    regular, bold and italic faces of the line's family."""
    words = sp.text.split(" ")
    if len(words) < 2 or any(not w for w in words):
        return [sp]
    segs = _word_segments(mask, 0.17 * size * ZOOM)
    if len(segs) != len(words):
        return [sp]
    faces = [(n, c) for n, c in CANDIDATES if _family(n) == _family(line_face)]
    labels = []
    for w, (a, b) in zip(words, segs):
        sub = mask[:, a:b]
        rows = np.where(sub.any(axis=1))[0]
        sub = sub[rows[0]:rows[-1] + 1]
        # stroke weight shows in the word's width and ink density at the
        # line's size; a stretched shape comparison would hide it
        err = {}
        for name, code in faces:
            c = _candidate(code, w)
            if c is None:
                continue
            cm, _below, probe, _lsb = c
            k = size / probe
            err[name] = abs(math.log(sub.shape[1] / (cm.shape[1] * k))) + abs(math.log(max(sub.mean(), 1e-6) / max(cm.mean(), 1e-6)))
        if not err:
            labels.append(line_face)
            continue
        best = min(err, key=err.get)
        labels.append(best if err.get(line_face, 9) - err[best] > 0.1 else line_face)
    if len(set(labels)) == 1:
        return [sp]
    # a single short word (≤3 chars) cannot outvote its neighbours
    for i, (w, st) in enumerate(zip(words, list(labels))):
        nb = {labels[j] for j in (i - 1, i + 1) if 0 <= j < len(labels)}
        if len(nb) == 1 and st not in nb and len(w.strip(".,:;")) <= 3:
            labels[i] = nb.pop()
    if len(set(labels)) == 1:
        return [sp]
    # map words to chars (OCR chars spell the text, spaces included)
    starts, pos = [], 0
    for w in words:
        starts.append(pos)
        pos += len(w) + 1
    pno, b, l, g = sp.id.split("-")
    out, i, k = [], 0, 0
    while i < len(words):
        j = i
        while j + 1 < len(words) and labels[j + 1] == labels[i]:
            j += 1
        text = " ".join(words[i:j + 1])
        chars = sp.chars[starts[i]:starts[j] + len(words[j])] if len(sp.chars) == len(sp.text) else []
        x_lo = (origin_px[0] + segs[i][0]) / ZOOM - 0.05 * size
        x_hi = (origin_px[0] + segs[j][1]) / ZOOM + 0.05 * size
        out.append(replace(sp, id=f"{pno}-{b}-{l}-{int(g) * 16 + k}", text=text,
                           chars=[dict(c) for c in chars] or [dict(sp.chars[0], c=ch) for ch in text],
                           bbox=(x_lo, sp.bbox[1], x_hi, sp.bbox[3]), origin=(x_lo, sp.origin[1])))
        i, k = j + 1, k + 1
    return out


def _snap(size: float) -> float:
    """Documents use whole or half points: snap when within 2%."""
    r = round(size * 2) / 2
    return r if abs(r - size) <= 0.02 * size else size


def refine(page: pymupdf.Page, spans) -> list:
    """Measure each OCR line from the scan: paper and ink colour, the
    closest standard typeface (by comparing rendered glyph shapes), exact
    size, baseline and width, and patch areas that cover the old text
    without erasing table rules next to it."""
    if not spans:
        return spans
    pix = page.get_pixmap(matrix=pymupdf.Matrix(ZOOM, ZOOM), colorspace=pymupdf.csRGB, alpha=False)
    rgb = _rgb(pix).astype(np.float32)
    lum = rgb @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    spans = _split_at_rules(lum, spans)
    measured = []
    for sp in spans:
        m = _measure(rgb, lum, sp)
        if m is not None:
            measured.append((sp, *m))

    # the page's main typeface family decides close calls
    votes: dict[str, float] = {}
    for sp, scores, *_ in measured:
        if scores:
            votes[_family(scores[0][1])] = votes.get(_family(scores[0][1]), 0.0) + scores[0][0] * len(sp.text)
    main_family = max(votes, key=votes.get) if votes else "Times"

    def pick(scores):
        best = scores[0]
        in_main = [s for s in scores if _family(s[1]) == main_family]
        if in_main and best[0] - in_main[0][0] < 0.08:
            best = in_main[0]
        return best

    # split lines that mix regular and bold / italic words
    final = []
    for sp, scores, box, mask, opx in measured:
        if not scores:
            final.append((sp, scores, box))
            continue
        best = pick(scores)
        parts = _style_runs(sp, best[1], mask, opx, best[2])
        if len(parts) == 1:
            final.append((sp, scores, box))
            continue
        for part in parts:
            m = _measure(rgb, lum, part, grow=False)
            if m is not None:
                final.append((part, m[0], m[1]))

    out = []
    for sp, scores, (ix0, iy0, ix1, iy1) in final:
        if scores:
            score, name, size, below, hscale, lsb = pick(scores)
            hscale = float(min(1.3, max(0.75, hscale)))
            ix0 -= lsb * hscale
            # widths of common fonts match the standard faces more closely
            # than their heights do: trust the width when it is near normal
            if abs(hscale - 1) < 0.06 or len(sp.text) < 3:
                if len(sp.text) >= 6:
                    size = size * hscale
                hscale = 1.0
            sp.font, sp.size, sp.hscale = name, _snap(size), hscale
            baseline = iy1 - below
            sp.match_score = round(score, 3)
        else:
            sp.size = (iy1 - iy0) / 0.9
            baseline = iy1 - 0.2 * sp.size
        sp.origin = (ix0, baseline)
        sp.ascender, sp.descender = 0.9, -0.22
        sp.alpha = 255          # the OCR text layer is invisible; edits are not
        sp.flags = 0
        sp.char_space = sp.word_extra = 0.0
        sp.bbox = (ix0, baseline - 0.9 * sp.size, ix1, baseline + 0.22 * sp.size)
        k = len(sp.chars)
        for i, c in enumerate(sp.chars):
            c["origin"] = (ix0 + (ix1 - ix0) * i / max(k, 1), baseline)
        out.append(sp)
    return out
