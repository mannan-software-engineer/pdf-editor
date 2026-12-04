"""Page model extraction and edit application.

Edits are a plain JSON list that always refers to the *original* document
(page indices and span ids of the uploaded file). Rendering or exporting
re-applies the list to a fresh copy of the original, so undo/redo is just
list manipulation on the client and nothing is ever applied twice.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

import pymupdf

from .paragraphs import Paragraph, detect_paragraphs, justify_style, kept_prefix, wrap_words
from .textremove import Target, remove_glyphs
from .fonts import (
    DocFont,
    FontManager,
    available_system_families,
    css_family,
    fallback_spec,
    fc_match,
    load_font,
    strip_subset,
    style_from_name,
)

# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def int_to_hex(color: int) -> str:
    return f"#{color & 0xFFFFFF:06x}"


def hex_to_rgb(value: str | None, default=(0.0, 0.0, 0.0)) -> tuple[float, float, float]:
    if not value or not isinstance(value, str):
        return default
    v = value.lstrip("#")
    if len(v) == 3:
        v = "".join(c * 2 for c in v)
    if not re.fullmatch(r"[0-9a-fA-F]{6}", v):
        return default
    return tuple(int(v[i:i + 2], 16) / 255 for i in (0, 2, 4))  # type: ignore[return-value]


def _num(v, default: float) -> float:
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------
# extraction
# --------------------------------------------------------------------------


@dataclass
class Span:
    id: str
    page: int
    text: str
    chars: list[dict]
    bbox: tuple[float, float, float, float]
    origin: tuple[float, float]
    dir: tuple[float, float]
    size: float
    color: int
    alpha: int
    font: str
    flags: int
    ascender: float
    descender: float
    font_xref: int | None = None
    hscale: float = 1.0       # Tz equivalent
    char_space: float = 0.0   # Tc equivalent (text space units)
    word_extra: float = 0.0   # extra advance on spaces (user units)
    render_mode: int = 0      # 0 fill, 1 stroke, 2 fill+stroke
    stroke_width: float = 0.0
    stroke_color: tuple[float, float, float] | None = None
    ocr: bool = False                 # recognised from a scanned image
    paper: str | None = None          # OCR: background colour around the text
    patches: list | None = None       # OCR: areas to cover when the text is replaced
    rules: list | None = None         # OCR: vertical table rules near the line (x ranges)

    def to_json(self) -> dict:
        bold, italic = style_from_name(self.font, self.flags)
        return {
            "id": self.id,
            "text": self.text,
            "bbox": [round(v, 3) for v in self.bbox],
            "origin": [round(v, 3) for v in self.origin],
            "dir": [round(v, 5) for v in self.dir],
            "size": round(self.size, 3),
            "color": int_to_hex(self.color),
            "font": self.font,
            "fontKey": f"doc:{self.font_xref}" if self.font_xref else None,
            "bold": bold,
            "italic": italic,
            "ascender": self.ascender,
            "descender": self.descender,
            "hscale": round(self.hscale, 4),
            "renderMode": self.render_mode,
            "ocr": self.ocr,
            # caret stops: distance along the baseline of each character boundary
            "charX": [round((c["origin"][0] - self.origin[0]) * self.dir[0] + (c["origin"][1] - self.origin[1]) * self.dir[1], 2)
                      for c in self.chars] + [round((self.chars[-1]["bbox"][2] - self.origin[0]) if self.dir[1] == 0 else 0, 2)],
            "css": css_family(fallback_spec(self.font, bold, italic, self.flags)),
        }


def _same_style(a: dict, b: dict) -> bool:
    return (
        a["font"] == b["font"]
        and abs(a["size"] - b["size"]) < 0.01
        and a["color"] == b["color"]
        and a.get("alpha", 255) == b.get("alpha", 255)
    )


def extract_page(doc: pymupdf.Document, fm: FontManager, pno: int, raw: dict | None = None) -> list[Span]:
    """Text spans of a page. `raw` = an OCR rawdict for scanned pages."""
    page = doc[pno]
    ocr = raw is not None
    if raw is None:
        raw = page.get_text("rawdict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_MEDIABOX_CLIP)
    spans: list[Span] = []
    # stroked text (render modes 1/2) is only visible in the text trace
    traces = []
    if not ocr:
        try:
            for t in page.get_texttrace():
                traces.append((t["type"], pymupdf.Rect(t["bbox"]), t.get("linewidth") or 0.0, t.get("color"), t.get("font")))
        except Exception:
            traces = []
    for bi, block in enumerate(raw.get("blocks", [])):
        if block.get("type") != 0:
            continue
        for li, line in enumerate(block.get("lines", [])):
            groups: list[list[dict]] = []
            for s in line.get("spans", []):
                chars = list(s.get("chars", []))
                if not chars:
                    continue
                s = dict(s, chars=chars)
                if groups:
                    prev = groups[-1][-1]
                    gap = chars[0]["bbox"][0] - prev["chars"][-1]["bbox"][2]
                    if line["dir"] != (1.0, 0.0):
                        gap = 0.0
                    spaced = prev["chars"][-1]["c"] == " " or chars[0]["c"] == " "
                    limit = (0.6 if spaced else 0.15) * s["size"]
                    if ocr:
                        # OCR words carry per-word size guesses: merge the line,
                        # split only at column-sized gaps
                        limit, same = 1.2 * max(s["size"], prev["size"]), True
                    else:
                        same = _same_style(prev, s)
                    if same and -0.5 < gap < limit:
                        groups[-1].append(s)
                        continue
                groups.append([s])
            for gi, group in enumerate(groups):
                chars = [c for s in group for c in s["chars"]]
                while chars and chars[0]["c"] == " ":
                    chars.pop(0)
                while chars and chars[-1]["c"] == " ":
                    chars.pop()
                if not chars:
                    continue
                text = "".join(c["c"] for c in chars)
                if not text.strip():
                    continue
                first = group[0]
                x0 = min(s["bbox"][0] for s in group)
                y0 = min(s["bbox"][1] for s in group)
                x1 = max(s["bbox"][2] for s in group)
                y1 = max(s["bbox"][3] for s in group)
                span = Span(
                    id=f"{pno}-{bi}-{li}-{gi}",
                    page=pno,
                    text=text,
                    chars=chars,
                    bbox=(x0, y0, x1, y1),
                    origin=tuple(chars[0]["origin"]),
                    dir=tuple(line["dir"]),
                    size=first["size"],
                    color=first["color"],
                    alpha=first.get("alpha", 255),
                    font=first["font"],
                    flags=first["flags"],
                    ascender=first.get("ascender", 0.9),
                    descender=first.get("descender", -0.2),
                )
                if traces:
                    _detect_render_mode(span, traces)
                if ocr:
                    span.ocr = True
                    spans.append(span)
                    continue
                df = fm.for_span(pno, span.font, text)
                if df is not None:
                    span.font_xref = df.xref
                    _note_ligatures(chars, df)
                _estimate_spacing(span, df)
                spans.append(span)
    return spans


def _note_ligatures(chars: list[dict], df: DocFont) -> None:
    """A ligature glyph shows up as components where one has zero advance.
    Only ligatures seen this way are reused: a font may list ligature codes
    whose glyphs were never embedded."""
    if not df.ligatures:
        return
    for i in range(1, len(chars) - 1):
        a, b = chars[i]["origin"], chars[i + 1]["origin"]
        if abs(a[0] - b[0]) < 0.01 and abs(a[1] - b[1]) < 0.01:
            for n in (3, 2):
                if i - n + 1 >= 0:
                    cand = "".join(c["c"] for c in chars[i - n + 1:i + 1])
                    if cand in df.ligatures:
                        df.seen_ligatures.add(cand)
                        break


def _detect_render_mode(span: Span, traces) -> None:
    box = pymupdf.Rect(span.bbox)
    area = max(box.get_area(), 1e-6)
    filled = stroked = False
    for kind, r, lw, color, font in traces:
        if strip_subset(font or "") != span.font:
            continue
        inter = pymupdf.Rect(r) & box
        if inter.is_empty or inter.get_area() < 0.3 * min(area, max(r.get_area(), 1e-6)):
            continue
        if kind == 0:
            filled = True
        elif kind == 1:
            stroked = True
            span.stroke_width = float(lw or 0.0)
            span.stroke_color = tuple(color) if color else None
    if stroked:
        span.render_mode = 2 if filled else 1


def _estimate_spacing(span: Span, df: DocFont | None) -> None:
    """Recover horizontal scaling (Tz), char spacing (Tc) and word spacing from
    the measured glyph origins, so re-written text keeps the same rhythm."""
    chars = span.chars
    if len(chars) < 2 or span.size <= 0:
        return
    dx, dy = span.dir
    bold, italic = style_from_name(span.font, span.flags)
    fb = load_font(fallback_spec(span.font, bold, italic, span.flags))
    xs, ys, space_extra = [], [], []
    for a, b in zip(chars, chars[1:]):
        actual = (b["origin"][0] - a["origin"][0]) * dx + (b["origin"][1] - a["origin"][1]) * dy
        c = a["c"]
        if a.get("synthetic") and c != " ":
            continue
        if df is not None and df.has(c) and df.widths:
            nominal = df.width(df.code_of[c]) * span.size
        else:
            nominal = fb.glyph_advance(ord(c)) * span.size if len(c) == 1 else 0
        if nominal <= 0 or actual <= 0:
            continue
        if c == " ":
            space_extra.append((actual, nominal))
        else:
            xs.append(nominal)
            ys.append(actual)
    # drop outliers (tab stops / table-cell jumps inside one line)
    if xs:
        ratios = sorted(y / x for x, y in zip(xs, ys))
        med = ratios[len(ratios) // 2]
        keep = [(x, y) for x, y in zip(xs, ys) if abs(y - med * x) <= 0.12 * span.size]
        xs, ys = [k[0] for k in keep], [k[1] for k in keep]
        space_extra = [(a, n) for a, n in space_extra if a - n * med <= 1.0 * span.size]
    r, c0 = 1.0, 0.0
    if len(xs) >= 3 and (max(xs) - min(xs)) > 0.05 * span.size:
        n = len(xs)
        mx, my = sum(xs) / n, sum(ys) / n
        var = sum((x - mx) ** 2 for x in xs)
        r = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / var
        c0 = my - r * mx
    elif xs:
        r = sum(ys) / sum(xs)
    if not 0.5 < r < 2.0:
        r, c0 = 1.0, 0.0
    if abs(r - 1) < 0.015:
        # unscaled: treat residual as pure character spacing
        c0 = (sum(ys) - sum(xs)) / len(xs) if xs else 0.0
        r = 1.0
    if abs(c0) < 0.01 * span.size:
        c0 = 0.0
    span.hscale = r
    span.char_space = c0 / r
    if space_extra:
        extra = [act - (nom + c0 / r) * r for act, nom in space_extra]
        e = sum(extra) / len(extra)
        span.word_extra = e if abs(e) > 0.02 * span.size else 0.0


# --------------------------------------------------------------------------
# low-level PDF writing
# --------------------------------------------------------------------------


def _resources_target(doc: pymupdf.Document, page: pymupdf.Page) -> tuple[int, str]:
    """(xref, key prefix) of the page's resources dictionary, creating it if needed."""
    kind, val = doc.xref_get_key(page.xref, "Resources")
    if kind == "xref":
        return int(val.split()[0]), ""
    if kind == "dict":
        return page.xref, "Resources/"
    # inherited resources: copy them down to the page
    node = page.xref
    for _ in range(32):
        pk, pv = doc.xref_get_key(node, "Parent")
        if pk != "xref":
            break
        node = int(pv.split()[0])
        rk, rv = doc.xref_get_key(node, "Resources")
        if rk == "xref":
            doc.xref_set_key(page.xref, "Resources", rv)
            return int(rv.split()[0]), ""
        if rk == "dict":
            doc.xref_set_key(page.xref, "Resources", rv)
            return page.xref, "Resources/"
    doc.xref_set_key(page.xref, "Resources", "<<>>")
    return page.xref, "Resources/"


def ensure_font_resource(doc: pymupdf.Document, page: pymupdf.Page, font_xref: int) -> str:
    for f in page.get_fonts(full=True):
        if f[0] == font_xref and f[6] == 0 and f[4]:
            return f[4]  # already in the page's own resources
    name = f"PEF{font_xref}"
    target, prefix = _resources_target(doc, page)
    fk, fv = doc.xref_get_key(target, prefix + "Font")
    if fk == "xref":
        doc.xref_set_key(int(fv.split()[0]), name, f"{font_xref} 0 R")
    else:
        doc.xref_set_key(target, f"{prefix}Font/{name}", f"{font_xref} 0 R")
    return name


def append_content(doc: pymupdf.Document, page: pymupdf.Page, data: bytes) -> None:
    if not data:
        return
    page.wrap_contents()
    nx = doc.get_new_xref()
    doc.update_object(nx, "<<>>")
    doc.update_stream(nx, data)
    kind, val = doc.xref_get_key(page.xref, "Contents")
    refs: list[str] = []
    if kind == "xref":
        ref = int(val.split()[0])
        if doc.xref_is_stream(ref):
            refs = [val]
        else:
            refs = re.findall(r"\d+\s+0\s+R", doc.xref_object(ref))
    elif kind == "array":
        refs = re.findall(r"\d+\s+0\s+R", val)
    refs.append(f"{nx} 0 R")
    doc.xref_set_key(page.xref, "Contents", "[" + " ".join(refs) + "]")


def _fitz_to_pdf(page: pymupdf.Page) -> pymupdf.Matrix:
    return ~page.transformation_matrix


def _f(v: float) -> str:
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return s if s not in ("-0", "") else "0"


# --------------------------------------------------------------------------
# text layout & writing
# --------------------------------------------------------------------------


@dataclass
class TextStyle:
    size: float
    color: tuple[float, float, float]
    hscale: float = 1.0
    char_space: float = 0.0
    word_extra: float = 0.0
    opacity: float = 1.0
    render_mode: int = 0
    stroke_width: float = 0.0
    stroke_color: tuple[float, float, float] | None = None


def _char_fallback(spec: str, ch: str) -> str:
    font = load_font(spec)
    if font.has_glyph(ord(ch)):
        return spec
    path = fc_match(f":charset={ord(ch):x}", False, False)
    if path:
        return f"file:{path}"
    return spec


def layout_runs(text: str, primary: DocFont | None, fb_spec: str, style: TextStyle,
                fixed: list[float] | None = None):
    """Split text into runs: [kind, codes|text, x, width, spec], kind "doc" or "fb".

    Doc runs carry the font's byte codes (ligatures included, as the original
    typesetter used them); fallback runs carry plain text. `fixed` gives exact
    baseline offsets for leading characters (the unchanged part of an edit)."""
    runs: list[list] = []
    x = 0.0
    s, th, tc = style.size, style.hscale, style.char_space
    text = text.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    i = 0
    while i < len(text):
        if fixed is not None and i < len(fixed):
            x = fixed[i]
        ch = text[i]
        step = 1
        lig = None
        if primary is not None and primary.ligatures:
            for n in (3, 2):
                cand = text[i:i + n]
                if len(cand) == n and cand in primary.ligatures and cand in primary.seen_ligatures:
                    lig = cand
                    break
        if lig is not None:
            code = primary.ligatures[lig]  # type: ignore[union-attr]
            adv = (primary.width(code) * s + tc) * th  # type: ignore[union-attr]
            kind, spec, payload, step = "doc", None, [code], len(lig)
        elif primary is not None and primary.has(ch) and not (ch == " " and style.word_extra):
            code = primary.code_of[ch]
            adv = (primary.width(code) * s + tc) * th
            kind, spec, payload = "doc", None, [code]
        elif ch == " ":
            fb = load_font(fb_spec)
            if primary is not None and primary.has(" "):
                base = primary.width(primary.code_of[" "]) * s
            else:
                base = fb.glyph_advance(32) * s
            x += (base + tc) * th + style.word_extra
            i += 1
            continue
        else:
            spec = _char_fallback(fb_spec, ch)
            adv = (load_font(spec).glyph_advance(ord(ch)) * s + tc) * th
            kind, payload = "fb", ch
        if runs and runs[-1][0] == kind and runs[-1][4] == spec and abs(runs[-1][2] + runs[-1][3] - x) < 1e-3:
            runs[-1][1] += payload
            runs[-1][3] += adv
        else:
            runs.append([kind, payload if kind == "fb" else list(payload), x, adv, spec])
        x += adv
        i += step
    return runs, x


def _fallback_font_xref(doc: pymupdf.Document, page: pymupdf.Page, spec: str, cache: dict) -> int:
    """Embed a fallback font once per document (Type0/Identity-H, codes = glyph ids)."""
    if spec not in cache:
        font = load_font(spec)
        xref = page.insert_font(fontname=f"PEB{len(cache) + 1}", fontbuffer=font.buffer)
        cache[spec] = {"xref": xref, "used": {}}
    return cache[spec]["xref"]


def _subset_tag(seed: str) -> str:
    import hashlib

    h = hashlib.sha1(seed.encode()).digest()
    return "".join(chr(65 + b % 26) for b in h[:6])


def finalize_fonts(doc: pymupdf.Document, cache: dict) -> None:
    """Subset embedded fallback fonts to the glyphs actually used (glyph ids kept),
    give them regular subset names and compact ToUnicode/W tables, so the
    result looks like any other professionally produced PDF."""
    try:
        import logging

        logging.getLogger("fontTools").setLevel(logging.ERROR)
        from fontTools import subset as ft_subset
        from fontTools.ttLib import TTFont
    except ImportError:
        return
    import io

    for spec, info in cache.items():
        used: dict[int, str] = info["used"]
        xref = info["xref"]
        if not used:
            continue
        try:
            kind, desc = doc.xref_get_key(xref, "DescendantFonts")
            dxref = int(re.findall(r"(\d+)\s+0\s+R", desc)[0])
            fd = int(doc.xref_get_key(dxref, "FontDescriptor")[1].split()[0])
            ff_kind, ff = doc.xref_get_key(fd, "FontFile2")
            if ff_kind != "xref":
                continue
            ffx = int(ff.split()[0])
            tt = TTFont(io.BytesIO(load_font(spec).buffer))
            ps_name = (tt["name"].getDebugName(6) or "Font").replace(" ", "")
            glyph_order = tt.getGlyphOrder()
            opts = ft_subset.Options()
            opts.retain_gids = True
            opts.notdef_outline = True
            opts.name_IDs = ["*"]
            opts.layout_features = []
            opts.hinting = True
            sub = ft_subset.Subsetter(options=opts)
            sub.populate(glyphs=[glyph_order[g] for g in used if g < len(glyph_order)])
            sub.subset(tt)
            out = io.BytesIO()
            tt.save(out)
            data = out.getvalue()
            doc.update_stream(ffx, data)
            doc.xref_set_key(ffx, "Length1", str(len(data)))
            name = f"{_subset_tag(spec + ''.join(sorted(used.values())))}+{ps_name}"
            for x in (xref, dxref):
                doc.xref_set_key(x, "BaseFont", f"/{name}")
            doc.xref_set_key(fd, "FontName", f"/{name}")
            # compact W array and ToUnicode
            font = load_font(spec)
            widths = " ".join(f"{g} [{round(font.glyph_advance(ord(c)) * 1000)}]" for g, c in sorted(used.items()))
            doc.xref_set_key(dxref, "W", f"[{widths}]")
            tu_kind, tu = doc.xref_get_key(xref, "ToUnicode")
            if tu_kind == "xref":
                entries = "\n".join(f"<{g:04x}> <{c.encode('utf-16-be').hex()}>" for g, c in sorted(used.items()))
                cmap = (
                    "/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
                    "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
                    "/CMapName /Adobe-Identity-UCS def\n/CMapType 2 def\n"
                    "1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
                    f"{len(used)} beginbfchar\n{entries}\nendbfchar\n"
                    "endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
                )
                doc.update_stream(int(tu.split()[0]), cmap.encode())
        except Exception:
            continue


def write_text(
    doc: pymupdf.Document,
    page: pymupdf.Page,
    text: str,
    origin: tuple[float, float],
    direction: tuple[float, float],
    primary: DocFont | None,
    fb_spec: str,
    style: TextStyle,
    align: str = "left",
    anchor_width: float | None = None,
    fixed: list[float] | None = None,
    fb_fonts: dict | None = None,
) -> float:
    """Write one line of text as a single BT/ET block, glyphs in reading order.
    Returns the advance width."""
    if align != "left":
        fixed = None
    runs, total = layout_runs(text, primary, fb_spec, style, fixed)
    if not runs:
        return total
    fb_fonts = {} if fb_fonts is None else fb_fonts
    dx, dy = direction
    shift = 0.0
    if anchor_width is not None:
        if align == "right":
            shift = anchor_width - total
        elif align == "center":
            shift = (anchor_width - total) / 2
    ox, oy = origin
    r, g, b = style.color
    to_pdf = _fitz_to_pdf(page)

    gs = ""
    if style.opacity < 0.999:
        gs = _ensure_alpha_gs(doc, page, style.opacity) + " gs "
    stroke = ""
    if style.render_mode in (1, 2):
        sr, sg, sb = style.stroke_color or style.color
        stroke = f"{_f(style.stroke_width)} w {_f(sr)} {_f(sg)} {_f(sb)} RG "
    parts = [f"q {gs}{stroke}BT {_f(style.hscale * 100)} Tz {_f(style.char_space)} Tc 0 Tw {style.render_mode} Tr {_f(r)} {_f(g)} {_f(b)} rg"]
    current = None
    for kind, chunk, x, _w, spec in runs:
        if kind == "doc":
            name = ensure_font_resource(doc, page, primary.xref)  # type: ignore[union-attr]
            hexstr = primary.encode_codes(chunk).hex()  # type: ignore[union-attr]
        else:
            fx = _fallback_font_xref(doc, page, spec, fb_fonts)
            name = ensure_font_resource(doc, page, fx)
            font = load_font(spec)
            gids = [font.has_glyph(ord(c)) for c in chunk]
            fb_fonts[spec]["used"].update(zip(gids, chunk))
            hexstr = "".join(f"{g:04x}" for g in gids)
        if name != current:
            parts.append(f"/{name} {_f(style.size)} Tf")
            current = name
        px, py = ox + (x + shift) * dx, oy + (x + shift) * dy
        m = pymupdf.Matrix(dx, dy, dy, -dx, px, py) * to_pdf
        parts.append(f"{_f(m.a)} {_f(m.b)} {_f(m.c)} {_f(m.d)} {_f(m.e)} {_f(m.f)} Tm <{hexstr}> Tj")
    parts.append("ET Q\n")
    append_content(doc, page, " ".join(parts).encode("latin-1"))
    return total


def _ensure_alpha_gs(doc: pymupdf.Document, page: pymupdf.Page, alpha: float) -> str:
    name = f"PEA{int(round(alpha * 100))}"
    target, prefix = _resources_target(doc, page)
    gk, gv = doc.xref_get_key(target, prefix + "ExtGState")
    obj = f"<</Type/ExtGState/ca {_f(alpha)}/CA {_f(alpha)}>>"
    if gk == "xref":
        doc.xref_set_key(int(gv.split()[0]), name, obj)
    else:
        doc.xref_set_key(target, f"{prefix}ExtGState/{name}", obj)
    return f"/{name}"


# --------------------------------------------------------------------------
# applying edits
# --------------------------------------------------------------------------


class EditContext:
    def __init__(self, doc: pymupdf.Document, fm: FontManager, spans_by_page, images):
        self.doc = doc
        self.fm = fm
        self.spans_by_page = spans_by_page  # callable(pno) -> dict[id, Span]
        self.images = images                # callable(image_id) -> bytes | None
        self.fb_fonts: dict[str, dict] = {}  # fallback font spec -> {xref, used gids}
        self.boxes: dict[str, tuple] = {}    # edit id -> resulting text bbox


def _redact_rect(span: Span) -> pymupdf.Rect | pymupdf.Quad:
    x0, y0, x1, y1 = span.bbox
    if span.dir == (1.0, 0.0):
        oy = span.origin[1]
        # a thin band around the x-height: hits every glyph of this span, never
        # glyphs of the lines above/below even with tight leading.
        top = oy - 0.55 * span.size
        bot = oy - 0.12 * span.size
        return pymupdf.Rect(span.chars[0]["bbox"][0] + 0.2, top, span.chars[-1]["bbox"][2] - 0.2, bot)
    return pymupdf.Rect(x0, y0, x1, y1)


def resolve_font(ctx: EditContext, font_key: str | None, base_name: str, bold: bool, italic: bool,
                 original: DocFont | None, orig_style: tuple[bool, bool], flags: int = 0) -> tuple[DocFont | None, str]:
    """Pick (primary doc font or None, fallback spec)."""
    primary: DocFont | None = None
    name = base_name
    if font_key and font_key.startswith("doc:"):
        try:
            primary = ctx.fm.font(int(font_key[4:]))
        except ValueError:
            primary = None
        if primary is not None:
            name = primary.name
            if primary.bold_italic != (bold, italic):
                sib = ctx.fm.sibling(primary, bold, italic)
                primary = sib
                if sib is not None:
                    name = sib.name
    elif font_key and font_key.startswith("sys:"):
        family = font_key[4:]
        path = fc_match(family, bold, italic)
        return None, f"file:{path}" if path else fallback_spec(family, bold, italic)
    elif font_key and font_key.startswith("b14:"):
        families = {"he": ("helv", "hebo", "heit", "hebi"), "ti": ("tiro", "tibo", "tiit", "tibi"),
                    "co": ("cour", "cobo", "coit", "cobi")}
        codes = families.get(font_key[4:6], families["he"])
        return None, f"b14:{codes[(1 if bold else 0) + (2 if italic else 0)]}"
    else:
        primary = original
        if original is not None and orig_style != (bold, italic):
            primary = ctx.fm.sibling(original, bold, italic)
    if primary is not None and not primary.usable:
        primary = None
    return primary, fallback_spec(name, bold, italic, flags)


def apply_page_edits(ctx: EditContext, pno: int, edits: list[dict]) -> None:
    doc = ctx.doc
    page = doc[pno]
    spans = ctx.spans_by_page(pno)

    # one edit per span: the last one wins
    by_span: dict[str, dict] = {}
    for e in edits:
        if e.get("type") == "text_edit" and e.get("span") in spans:
            by_span[e["span"]] = e
    # paragraph edits: every original line of the paragraph is removed and the
    # new text is re-wrapped in the same column (see _write_paragraph)
    para_edits: list[tuple[Paragraph, dict]] = []
    if any(e.get("type") == "para_edit" for e in edits):
        paras = {p.id: p for p in detect_paragraphs(spans)}
        last: dict[str, dict] = {}
        for e in edits:
            if e.get("type") == "para_edit" and e.get("para") in paras:
                last[e["para"]] = e
        for pid, e in last.items():
            para = paras[pid]
            k, _rest = kept_prefix(para, str(e.get("text", para.text)))
            style_changed = any(e.get(f) not in (None, "") for f in ("font", "size", "color", "bold", "italic", "lineHeight", "width", "dx", "dy")) \
                or (e.get("align") not in (None, "", para.align))
            if style_changed:
                k = 0  # the whole paragraph is restyled
            para_edits.append((para, {**e, "_keep": k}))
            for line in para.lines[k:]:
                for sid in line:
                    by_span[sid] = {"type": "text_edit", "page": pno, "span": sid, "text": "", "reflow": False}
    plans = {sid: _plan_text_edit(ctx, spans[sid], e) for sid, e in by_span.items()}
    shifts = _reflow_shifts(ctx, spans, by_span, plans)
    # untouched spans that must move because of reflow are rewritten unchanged;
    # untouched words of a scan are moved as pixels (never re-typeset)
    moved_pixels: list[tuple[Span, float]] = []
    for sid, sh in shifts.items():
        if sid not in by_span and spans[sid].ocr:
            moved_pixels.append((spans[sid], sh))
        elif sid not in by_span:
            by_span[sid] = {"type": "text_edit", "page": pno, "span": sid, "text": spans[sid].text}
            plans[sid] = _plan_text_edit(ctx, spans[sid], by_span[sid])
    text_edits = list(by_span.values())
    erases = [e for e in edits if e.get("type") == "erase"]

    # 1) remove original text that is edited/deleted/erased. Our own
    #    content-stream remover leaves all other text untouched; MuPDF redaction
    #    is only a fallback (e.g. text living inside form XObjects).
    if text_edits or erases:
        to_pdf = _fitz_to_pdf(page)
        span_targets = []
        for e in text_edits:
            sp = spans[e["span"]]
            if sp.ocr:
                continue  # scanned text lives in an image: it is patched over below
            r = pymupdf.Rect(sp.bbox)
            span_targets.append((sp, Target(rect=r * to_pdf, font_xref=sp.font_xref)))
        erase_targets = [(_rect(e.get("rect")), Target(rect=_rect(e.get("rect")) * to_pdf)) for e in erases]
        try:
            remove_glyphs(doc, page, ctx.fm, [t for _, t in span_targets] + [t for _, t in erase_targets])
        except Exception:
            for _, t in span_targets + erase_targets:
                t.removed = 0
        fallback = False
        for sp, t in span_targets:
            needed = sum(1 for c in sp.chars if c["c"] != " " and not c.get("synthetic"))
            if t.removed < needed:
                page.add_redact_annot(_redact_rect(sp), fill=False, cross_out=False)
                fallback = True
        for r, t in erase_targets:
            if t.removed == 0:
                page.add_redact_annot(r, fill=False, cross_out=False)
                fallback = True
        if fallback:
            page.apply_redactions(
                images=pymupdf.PDF_REDACT_IMAGE_NONE,
                graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                text=pymupdf.PDF_REDACT_TEXT_REMOVE,
            )

    # 2) scanned text being edited: cover the old word with the paper colour.
    #    Words that only move (reflow) are cut out of the scan and pasted at
    #    their new place, so they stay pixel-identical.
    def _ocr_areas(sp: Span) -> list:
        pad = 0.12 * sp.size
        return sp.patches or [tuple(pymupdf.Rect(sp.bbox) + (-pad, -pad, pad, pad))]

    cutouts = []
    for sp, dx in moved_pixels:
        for area in _ocr_areas(sp):
            r = pymupdf.Rect(area)
            pix = page.get_pixmap(clip=r * page.rotation_matrix, matrix=pymupdf.Matrix(4, 4), alpha=False)
            cutouts.append((r + (dx, 0, dx, 0), pix))
    for sp in [spans[e["span"]] for e in text_edits] + [sp for sp, _ in moved_pixels]:
        if sp.ocr:
            for area in _ocr_areas(sp):
                page.draw_rect(pymupdf.Rect(area), color=None, fill=hex_to_rgb(sp.paper, (1, 1, 1)),
                               width=0, overlay=True)
    for r, pix in cutouts:
        page.insert_image(r, pixmap=pix, overlay=True, rotate=(-page.rotation) % 360)

    # 3) shapes / whiteout (below new text)
    for e in edits:
        if e.get("type") == "rect":
            rect = _rect(e.get("rect"))
            fill = hex_to_rgb(e.get("fill"), (1, 1, 1)) if e.get("fill") else None
            stroke = hex_to_rgb(e.get("stroke")) if e.get("stroke") else None
            page.draw_rect(
                rect,
                color=stroke,
                fill=fill,
                width=_num(e.get("width"), 1.0) if stroke else 0,
                fill_opacity=_num(e.get("opacity"), 1.0),
                stroke_opacity=_num(e.get("opacity"), 1.0),
                overlay=True,
            )

    # 3) images
    for e in edits:
        if e.get("type") == "image":
            data = ctx.images(e.get("image"))
            if data:
                page.insert_image(_rect(e.get("rect")), stream=data, keep_proportion=bool(e.get("keepRatio", True)),
                                  overlay=True, rotate=(-page.rotation) % 360)

    # 4) text
    for sid, e in by_span.items():
        _write_text_edit(ctx, page, spans[sid], e, plans.get(sid), shifts.get(sid, 0.0))
    for para, e in para_edits:
        _write_paragraph(ctx, page, spans, para, e)
    for e in edits:
        t = e.get("type")
        if t == "add_text":
            _write_add_text(ctx, page, e)

    # 5) annotations
    for e in edits:
        t = e.get("type")
        if t == "highlight":
            q = e.get("_quad")
            try:
                target = pymupdf.Quad(*[pymupdf.Point(float(a), float(b)) for a, b in q]) if q else _rect(e.get("rect"))
            except (TypeError, ValueError):
                target = _rect(e.get("rect"))
            annot = page.add_highlight_annot(target)
            annot.set_colors(stroke=hex_to_rgb(e.get("color"), (1, 0.92, 0.23)))
            annot.update(opacity=_num(e.get("opacity"), 1.0))
        elif t == "note":
            annot = page.add_text_annot(pymupdf.Point(_num(e.get("x"), 0), _num(e.get("y"), 0)), str(e.get("text", "")))
            annot.set_colors(stroke=hex_to_rgb(e.get("color"), (1, 0.85, 0.2)))
            annot.update()


def _rect(v) -> pymupdf.Rect:
    try:
        x0, y0, x1, y1 = (float(a) for a in v)
    except (TypeError, ValueError):
        return pymupdf.Rect(0, 0, 0, 0)
    return pymupdf.Rect(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def _span_advance(span: Span) -> float:
    """Distance along the baseline from the span origin to its right edge."""
    if not span.chars:
        return 0.0
    dx, dy = span.dir
    last = span.chars[-1]["bbox"]
    if abs(dy) < 1e-6:
        return last[2] - span.origin[0]
    return (last[2] - span.origin[0]) * dx + (last[3] - span.origin[1]) * dy


def _plan_text_edit(ctx: EditContext, span: Span, e: dict) -> dict | None:
    """Resolve fonts/style/positions for an edited span; None = deletion."""
    text = str(e.get("text", span.text)).replace("\n", " ")
    if not text.strip():
        return None
    orig_bold, orig_italic = style_from_name(span.font, span.flags)
    bold = bool(e.get("bold", orig_bold))
    italic = bool(e.get("italic", orig_italic))
    size = _num(e.get("size"), span.size)
    if size <= 0:
        size = span.size
    original = ctx.fm.font(span.font_xref) if span.font_xref else None
    primary, fb_spec = resolve_font(ctx, e.get("font"), span.font, bold, italic, original, (orig_bold, orig_italic), span.flags)
    scale = size / span.size if span.size else 1.0
    font_changed = e.get("font") not in (None, "", f"doc:{span.font_xref}") or (bold, italic) != (orig_bold, orig_italic)
    style = TextStyle(
        size=size,
        color=hex_to_rgb(e.get("color"), hex_to_rgb(int_to_hex(span.color))),
        hscale=_num(e.get("hscale"), span.hscale),
        char_space=0.0 if font_changed else span.char_space * scale,
        word_extra=0.0 if font_changed else span.word_extra * scale,
        opacity=_num(e.get("opacity"), span.alpha / 255),
        render_mode=span.render_mode,
        stroke_width=span.stroke_width * scale,
        stroke_color=span.stroke_color,
    )
    dx, dy = span.dir
    fixed = None
    same_metrics = (
        not font_changed
        and abs(size - span.size) < 1e-3
        and abs(style.hscale - span.hscale) < 1e-4
        and primary is not None
        and primary.xref == span.font_xref
    )
    if same_metrics:
        fixed = []
        for ch_new, c in zip(text, span.chars):
            if ch_new != c["c"]:
                break
            fixed.append((c["origin"][0] - span.origin[0]) * dx + (c["origin"][1] - span.origin[1]) * dy)
    align = str(e.get("align", "left"))
    _, total = layout_runs(text, primary, fb_spec, style, fixed if align == "left" else None)
    if fixed is not None and len(fixed) == len(text) == len(span.chars):
        total = _span_advance(span)  # unchanged text: exact original extent
    return {
        "text": text, "primary": primary, "fb_spec": fb_spec, "style": style,
        "align": align, "fixed": fixed, "width": total,
    }


def _write_text_edit(ctx: EditContext, page: pymupdf.Page, span: Span, e: dict,
                     plan: dict | None, shift: float = 0.0) -> None:
    if plan is None:
        return
    dx, dy = span.dir
    ddx = _num(e.get("dx"), 0.0) + shift * dx
    ddy = _num(e.get("dy"), 0.0) + shift * dy
    origin = (span.origin[0] + ddx, span.origin[1] + ddy)
    total = write_text(ctx.doc, page, plan["text"], origin, span.dir, plan["primary"], plan["fb_spec"], plan["style"],
                       align=plan["align"], anchor_width=_span_advance(span), fixed=plan["fixed"],
                       fb_fonts=ctx.fb_fonts)
    if e.get("id"):
        anchor = _span_advance(span)
        start = 0.0
        if plan["align"] == "right":
            start = anchor - total
        elif plan["align"] == "center":
            start = (anchor - total) / 2
        size = plan["style"].size
        ctx.boxes[str(e["id"])] = _text_box(origin, span.dir, start, start + total,
                                             span.ascender * size, -span.descender * size)


def _write_paragraph(ctx: EditContext, page: pymupdf.Page, spans: dict[str, Span], para: Paragraph, e: dict) -> None:
    text = str(e.get("text", para.text))
    keep = int(e.get("_keep", 0))
    if keep:
        _, text = kept_prefix(para, text)
    if not text.strip():
        return
    main = spans[para.main_span]
    plan = _plan_text_edit(ctx, main, {**e, "text": "x", "align": "left"})
    if plan is None:
        return
    primary, fb_spec, style = plan["primary"], plan["fb_spec"], plan["style"]
    scale = style.size / main.size if main.size else 1.0
    gap = para.line_gap * scale * _num(e.get("lineHeight"), 1.0)
    width = max(10.0, _num(e.get("width"), para.width))
    align = str(e.get("align") or para.align)
    if align not in ("left", "right", "center", "justify"):
        align = "left"
    x = para.x + _num(e.get("dx"), 0.0)
    if keep < len(para.baselines):
        y = para.baselines[keep]
    else:
        y = para.baselines[-1] + gap * (keep - len(para.baselines) + 1)
    y += _num(e.get("dy"), 0.0)
    indent0 = para.first_indent if align in ("left", "justify") and keep == 0 else 0.0

    def measure(t: str) -> float:
        return layout_runs(t, primary, fb_spec, style)[1]

    box = None
    keep_lines = para.line_texts[keep:] if keep == 0 else None
    for i, (line, end) in enumerate(wrap_words(text, width, measure, indent0, keep_lines)):
        indent = indent0 if i == 0 else 0.0
        if line:
            avail = width - indent
            st, a = style, align
            if align == "justify":
                st = style if end else justify_style(style, line, measure(line), avail)
                a = "left"
            total = write_text(ctx.doc, page, line, (x + indent, y), (1.0, 0.0), primary, fb_spec, st,
                               align=a, anchor_width=avail if a in ("right", "center") else None,
                               fb_fonts=ctx.fb_fonts)
            start = indent + (avail - total if a == "right" else (avail - total) / 2 if a == "center" else 0.0)
            r = _text_box((x, y), (1.0, 0.0), start, start + (avail if align == "justify" and not end else total),
                          main.ascender * style.size, -main.descender * style.size)
            box = r if box is None else (min(box[0], r[0]), min(box[1], r[1]), max(box[2], r[2]), max(box[3], r[3]))
        y += gap
    if e.get("id") and box:
        ctx.boxes[str(e["id"])] = box


def _text_box(origin, direction, start: float, end: float, asc: float, desc: float) -> tuple:
    ox, oy = origin
    dx, dy = direction
    ux, uy = dy, -dx  # "up" in page coordinates
    pts = []
    for t in (start, end):
        for h in (asc, -desc):
            pts.append((ox + t * dx + h * ux, oy + t * dy + h * uy))
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _line_key(span_id: str) -> tuple[str, int]:
    pno, b, l, g = span_id.split("-")
    return f"{pno}-{b}-{l}", int(g)


def _reflow_shifts(ctx: EditContext, spans: dict[str, Span], edits: dict[str, dict],
                   plans: dict[str, dict | None]) -> dict[str, float]:
    """When an edited span gets wider/narrower, move the text that follows it
    on the same line (contiguous running text only, not table columns)."""
    lines: dict[str, list[Span]] = {}
    for sp in spans.values():
        key, _ = _line_key(sp.id)
        lines.setdefault(key, []).append(sp)
    shifts: dict[str, float] = {}
    for key, members in lines.items():
        members.sort(key=lambda sp: _line_key(sp.id)[1])
        carry = 0.0
        prev: Span | None = None
        for sp in members:
            if prev is not None:
                gap = sp.bbox[0] - prev.bbox[2] if sp.dir == (1.0, 0.0) else 0.0
                if gap > 0.8 * max(sp.size, prev.size):
                    carry = 0.0  # separate column / tab stop: stop reflowing
            if carry and sp.id not in edits:
                shifts[sp.id] = carry
            elif sp.id in edits:
                shifts[sp.id] = carry
            e = edits.get(sp.id)
            if e is not None and e.get("reflow", True) and str(e.get("align", "left")) == "left":
                plan = plans.get(sp.id)
                new_w = plan["width"] if plan else 0.0
                old_w = _span_advance(sp)
                if sp.ocr:
                    # OCR char boxes are estimates: compare like with like
                    same = _plan_text_edit(ctx, sp, {"text": sp.text})
                    old_w = same["width"] if same else sp.bbox[2] - sp.bbox[0]
                if plan is None:
                    # deleted: following text closes the gap only up to the next word
                    new_w = 0.0
                if not (_num(e.get("dx"), 0) or _num(e.get("dy"), 0)):
                    carry += new_w - old_w
            prev = sp
    return {k: v for k, v in shifts.items() if abs(v) > 1e-3}


def _write_add_text(ctx: EditContext, page: pymupdf.Page, e: dict) -> None:
    text = str(e.get("text", ""))
    if not text.strip():
        return
    bold, italic = bool(e.get("bold")), bool(e.get("italic"))
    font_key = e.get("font") or "b14:helv"
    base = "Helvetica"
    if font_key.startswith("doc:"):
        try:
            base = ctx.fm.font(int(font_key[4:])).name
        except ValueError:
            pass
    primary, fb_spec = resolve_font(ctx, font_key, base, bold, italic, None, (bold, italic))
    if font_key.startswith("doc:") and primary is None:
        # requested style not present in document: keep family via fontconfig
        fb_spec = fallback_spec(base, bold, italic)
    size = _num(e.get("size"), 12.0)
    style = TextStyle(
        size=size,
        color=hex_to_rgb(e.get("color")),
        hscale=_num(e.get("hscale"), 1.0),
        opacity=_num(e.get("opacity"), 1.0),
    )
    lines = text.split("\n")
    lh = _num(e.get("lineHeight"), 1.2) * size
    x0, y0 = _num(e.get("x"), 0), _num(e.get("y"), 0)
    d = e.get("_dir") or (1.0, 0.0)
    direction = (_num(d[0], 1.0), _num(d[1], 0.0))
    ux, uy = -direction[1], direction[0]  # next line goes "down" in reading direction
    box = None
    for i, line in enumerate(lines):
        total = 0.0
        if line.strip():
            total = write_text(ctx.doc, page, line, (x0 + i * lh * ux, y0 + i * lh * uy), direction,
                               primary, fb_spec, style, fb_fonts=ctx.fb_fonts)
        r = _text_box((x0 + i * lh * ux, y0 + i * lh * uy), direction, 0.0, max(total, size * 0.3), 0.9 * size, 0.25 * size)
        box = r if box is None else (min(box[0], r[0]), min(box[1], r[1]), max(box[2], r[2]), max(box[3], r[3]))
    if e.get("id") and box:
        ctx.boxes[str(e["id"])] = box


def apply_document_edits(ctx: EditContext, edits: list[dict], pages: list[int] | None = None) -> None:
    doc = ctx.doc
    by_page: dict[int, list[dict]] = {}
    for e in edits:
        p = e.get("page")
        if isinstance(p, int) and 0 <= p < doc.page_count:
            by_page.setdefault(p, []).append(e)
    for pno, items in by_page.items():
        if pages is None or pno in pages:
            apply_page_edits(ctx, pno, items)
    # page-level operations last, so indices above stay those of the original
    for pno, items in by_page.items():
        for e in items:
            if e.get("type") == "page_rotate":
                doc[pno].set_rotation((doc[pno].rotation + int(_num(e.get("angle"), 90))) % 360)
    deleted = sorted({e["page"] for items in by_page.values() for e in items if e.get("type") == "page_delete"}, reverse=True)
    if pages is None:
        finalize_fonts(doc, ctx.fb_fonts)
        for pno in deleted:
            if doc.page_count > 1:
                doc.delete_page(pno)


def font_catalog(fm: FontManager) -> list[dict]:
    out = []
    seen = set()
    for f in fm.all_fonts():
        if f.usable and f.name not in seen:
            seen.add(f.name)
            js = f.to_json()
            js["css"] = css_family(fallback_spec(f.name, js["bold"], js["italic"]))
            out.append(js)
    for fam in available_system_families():
        out.append({"key": f"sys:{fam}", "name": fam, "family": fam, "bold": False, "italic": False,
                    "system": True, "css": f"'{fam}', sans-serif"})
    for key, name in (("b14:helv", "Helvetica"), ("b14:tiro", "Times"), ("b14:cour", "Courier")):
        out.append({"key": key, "name": name, "family": name, "bold": False, "italic": False,
                    "system": True, "css": css_family(key)})
    return out


__all__ = [
    "EditContext",
    "Span",
    "apply_document_edits",
    "extract_page",
    "font_catalog",
    "strip_subset",
]
