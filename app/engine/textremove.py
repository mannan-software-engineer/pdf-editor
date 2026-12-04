"""Surgical glyph removal from page content streams.

Removing text with MuPDF's redaction re-serialises the whole content stream,
and in some files that changes the layout of text that was *not* removed
(e.g. it turns `Td` into `TD`, which silently resets the leading used by later
`'` / `T*` operators). This module instead walks the content stream, tracks
the graphics/text state to locate every glyph, and rewrites only the text
showing operators that contain glyphs to delete: each removed glyph is replaced
by a TJ position adjustment of exactly its advance, so every other glyph on
the page stays where it was, byte-for-byte.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import pymupdf

from .fonts import DocFont, FontManager

WS = b" \t\r\n\f\x00"
DELIM = b"()<>[]{}/%"


# --------------------------------------------------------------------------
# tokenizer
# --------------------------------------------------------------------------


@dataclass
class Tok:
    kind: str      # num, str, hex, name, op, arr_open, arr_close, dict, other
    value: object
    start: int
    end: int


def _read_string(data: bytes, i: int) -> tuple[bytes, int]:
    """data[i] == '('; returns (decoded bytes, index after closing paren)."""
    out = bytearray()
    depth = 1
    i += 1
    n = len(data)
    while i < n:
        c = data[i]
        if c == 0x5C:  # backslash
            i += 1
            if i >= n:
                break
            e = data[i]
            mapping = {0x6E: 10, 0x72: 13, 0x74: 9, 0x62: 8, 0x66: 12, 0x28: 0x28, 0x29: 0x29, 0x5C: 0x5C}
            if e in mapping:
                out.append(mapping[e])
                i += 1
            elif 0x30 <= e <= 0x37:
                j = i
                while j < n and j < i + 3 and 0x30 <= data[j] <= 0x37:
                    j += 1
                out.append(int(data[i:j], 8) & 0xFF)
                i = j
            elif e in (0x0D, 0x0A):  # line continuation
                i += 1
                if e == 0x0D and i < n and data[i] == 0x0A:
                    i += 1
            else:
                out.append(e)
                i += 1
            continue
        if c == 0x28:
            depth += 1
        elif c == 0x29:
            depth -= 1
            if depth == 0:
                return bytes(out), i + 1
        out.append(c)
        i += 1
    return bytes(out), i


def tokenize(data: bytes):
    i, n = 0, len(data)
    while i < n:
        c = data[i]
        if c in WS:
            i += 1
            continue
        if c == 0x25:  # % comment
            while i < n and data[i] not in b"\r\n":
                i += 1
            continue
        start = i
        if c == 0x28:
            s, i = _read_string(data, i)
            yield Tok("str", s, start, i)
        elif c == 0x3C:
            if i + 1 < n and data[i + 1] == 0x3C:
                # dictionary (inline image params / BDC properties): skip balanced
                depth, i = 0, i
                while i < n:
                    if data[i:i + 2] == b"<<":
                        depth += 1
                        i += 2
                    elif data[i:i + 2] == b">>":
                        depth -= 1
                        i += 2
                        if depth == 0:
                            break
                    elif data[i] == 0x28:
                        _, i = _read_string(data, i)
                    else:
                        i += 1
                yield Tok("dict", data[start:i], start, i)
            else:
                j = data.find(b">", i)
                j = n if j < 0 else j
                hx = re.sub(rb"[^0-9A-Fa-f]", b"", data[i + 1:j])
                if len(hx) % 2:
                    hx += b"0"
                i = j + 1
                yield Tok("hex", bytes.fromhex(hx.decode()), start, i)
        elif c == 0x5B:
            i += 1
            yield Tok("arr_open", None, start, i)
        elif c == 0x5D:
            i += 1
            yield Tok("arr_close", None, start, i)
        elif c == 0x2F:
            i += 1
            while i < n and data[i] not in WS and data[i] not in DELIM:
                i += 1
            yield Tok("name", data[start + 1:i].decode("latin-1"), start, i)
        else:
            while i < n and data[i] not in WS and data[i] not in DELIM:
                i += 1
            if i == start:
                i += 1
                yield Tok("other", data[start:i], start, i)
                continue
            word = data[start:i]
            try:
                yield Tok("num", float(word), start, i)
            except ValueError:
                op = word.decode("latin-1")
                yield Tok("op", op, start, i)
                if op == "ID":
                    # inline image data: skip to whitespace + EI + whitespace/end
                    k = i + 1
                    while True:
                        m = data.find(b"EI", k)
                        if m < 0:
                            k = n
                            break
                        before = data[m - 1] if m > 0 else 0x20
                        after = data[m + 2] if m + 2 < n else 0x20
                        if before in WS and (after in WS or after in DELIM):
                            k = m
                            break
                        k = m + 2
                    i = k


# --------------------------------------------------------------------------
# state machine
# --------------------------------------------------------------------------


@dataclass
class GState:
    ctm: pymupdf.Matrix = field(default_factory=lambda: pymupdf.Matrix(1, 0, 0, 1, 0, 0))
    font: str | None = None
    size: float = 0.0
    tc: float = 0.0
    tw: float = 0.0
    tz: float = 1.0
    tl: float = 0.0
    rise: float = 0.0

    def copy(self) -> "GState":
        return GState(pymupdf.Matrix(self.ctm), self.font, self.size, self.tc, self.tw, self.tz, self.tl, self.rise)


@dataclass
class Target:
    rect: pymupdf.Rect            # PDF user space (y up)
    font_xref: int | None = None  # restrict to glyphs of this font
    removed: int = 0


def _font_resources(doc: pymupdf.Document, page: pymupdf.Page) -> dict[str, int]:
    out: dict[str, int] = {}
    kind, val = doc.xref_get_key(page.xref, "Resources")
    node = page.xref
    if kind == "null":
        for _ in range(32):
            pk, pv = doc.xref_get_key(node, "Parent")
            if pk != "xref":
                break
            node = int(pv.split()[0])
            kind, val = doc.xref_get_key(node, "Resources")
            if kind != "null":
                break
    if kind == "xref":
        res_xref, prefix = int(val.split()[0]), ""
    elif kind == "dict":
        res_xref, prefix = node, "Resources/"
    else:
        return out
    fk, fv = doc.xref_get_key(res_xref, prefix + "Font")
    text = doc.xref_object(int(fv.split()[0])) if fk == "xref" else fv if fk == "dict" else ""
    for name, xref in re.findall(r"/([^\s/<>\[\]()]+)\s+(\d+)\s+0\s+R", text):
        out[name] = int(xref)
    return out


def _content_xrefs(doc: pymupdf.Document, page: pymupdf.Page) -> list[int]:
    kind, val = doc.xref_get_key(page.xref, "Contents")
    if kind == "xref":
        ref = int(val.split()[0])
        if doc.xref_is_stream(ref):
            return [ref]
        return [int(x) for x in re.findall(r"(\d+)\s+0\s+R", doc.xref_object(ref))]
    if kind == "array":
        return [int(x) for x in re.findall(r"(\d+)\s+0\s+R", val)]
    return []


def _fmt(v: float) -> str:
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def remove_glyphs(doc: pymupdf.Document, page: pymupdf.Page, fm: FontManager, targets: list[Target]) -> None:
    """Remove every glyph whose centre lies in one of the target rects."""
    if not targets:
        return
    fonts_by_name = _font_resources(doc, page)
    xrefs = _content_xrefs(doc, page)

    gs = GState()
    stack: list[GState] = []
    tm = pymupdf.Matrix(1, 0, 0, 1, 0, 0)
    tlm = pymupdf.Matrix(1, 0, 0, 1, 0, 0)

    def font_obj() -> DocFont | None:
        x = fonts_by_name.get(gs.font or "")
        return fm.font(x) if x else None

    def codes_of(df: DocFont | None, raw: bytes) -> list[int]:
        if df is not None and df.two_byte:
            return [int.from_bytes(raw[k:k + 2], "big") for k in range(0, len(raw) - 1, 2)]
        return list(raw)

    def show(raw: bytes, out_items: list, edited: list[bool]) -> None:
        """Advance tm over `raw`, appending kept bytes / adjustments to out_items."""
        nonlocal tm
        df = font_obj()
        fx = fonts_by_name.get(gs.font or "")
        nbytes = 2 if (df is not None and df.two_byte) else 1
        for code in codes_of(df, raw):
            w = df.width(code) if df is not None else 0.5
            if df is not None and df.subtype == "Type3":
                w = df.width(code)
            tx = (w * gs.size + gs.tc + (gs.tw if (nbytes == 1 and code == 32) else 0.0)) * gs.tz
            trm = pymupdf.Matrix(gs.size * gs.tz, 0, 0, gs.size, 0, gs.rise) * tm * gs.ctm
            # glyph centre: half the advance along x, ~0.3 em above the baseline
            cx = pymupdf.Point(w * 0.5 if w else 0.25, 0.3) * trm
            hit = None
            for t in targets:
                if (t.font_xref is None or t.font_xref == fx) and t.rect.contains(cx):
                    hit = t
                    break
            if hit is not None and code != 32:
                hit.removed += 1
                edited[0] = True
                if gs.size and gs.tz:
                    out_items.append(-tx / (gs.size * gs.tz) * 1000)
            else:
                out_items.append(code.to_bytes(nbytes, "big"))
            tm = pymupdf.Matrix(1, 0, 0, 1, tx, 0) * tm

    for cx in xrefs:
        data = doc.xref_stream(cx) or b""
        operands: list[Tok] = []
        arr: list[Tok] | None = None
        replacements: list[tuple[int, int, bytes]] = []
        operand_start = None
        for tok in tokenize(data):
            if tok.kind == "arr_open":
                if operand_start is None:
                    operand_start = tok.start
                arr = []
                continue
            if tok.kind == "arr_close":
                operands.append(Tok("arr", arr or [], tok.start, tok.end))
                arr = None
                continue
            if arr is not None:
                arr.append(tok)
                continue
            if tok.kind != "op":
                if operand_start is None:
                    operand_start = tok.start
                operands.append(tok)
                continue

            op = tok.value
            nums = [o.value for o in operands if o.kind == "num"]
            try:
                if op == "q":
                    stack.append(gs.copy())
                elif op == "Q":
                    if stack:
                        gs = stack.pop()
                elif op == "cm" and len(nums) >= 6:
                    gs.ctm = pymupdf.Matrix(*nums[-6:]) * gs.ctm
                elif op == "BT":
                    tm = pymupdf.Matrix(1, 0, 0, 1, 0, 0)
                    tlm = pymupdf.Matrix(1, 0, 0, 1, 0, 0)
                elif op == "Tf" and operands:
                    names = [o.value for o in operands if o.kind == "name"]
                    if names:
                        gs.font = names[-1]
                    if nums:
                        gs.size = nums[-1]
                elif op == "Tc" and nums:
                    gs.tc = nums[-1]
                elif op == "Tw" and nums:
                    gs.tw = nums[-1]
                elif op == "Tz" and nums:
                    gs.tz = nums[-1] / 100.0
                elif op == "TL" and nums:
                    gs.tl = nums[-1]
                elif op == "Ts" and nums:
                    gs.rise = nums[-1]
                elif op in ("Td", "TD") and len(nums) >= 2:
                    if op == "TD":
                        gs.tl = -nums[-1]
                    tlm = pymupdf.Matrix(1, 0, 0, 1, nums[-2], nums[-1]) * tlm
                    tm = pymupdf.Matrix(tlm)
                elif op == "Tm" and len(nums) >= 6:
                    tlm = pymupdf.Matrix(*nums[-6:])
                    tm = pymupdf.Matrix(tlm)
                elif op == "T*":
                    tlm = pymupdf.Matrix(1, 0, 0, 1, 0, -gs.tl) * tlm
                    tm = pymupdf.Matrix(tlm)
                elif op in ("Tj", "'", '"', "TJ"):
                    prefix = ""
                    if op in ("'", '"'):
                        if op == '"' and len(nums) >= 2:
                            gs.tw, gs.tc = nums[0], nums[1]
                            prefix = f"{_fmt(nums[0])} Tw {_fmt(nums[1])} Tc "
                        tlm = pymupdf.Matrix(1, 0, 0, 1, 0, -gs.tl) * tlm
                        tm = pymupdf.Matrix(tlm)
                        prefix += "T* "
                    items: list = []
                    edited = [False]
                    if op == "TJ":
                        arrs = [o for o in operands if o.kind == "arr"]
                        for el in (arrs[-1].value if arrs else []):
                            if el.kind in ("str", "hex"):
                                show(el.value, items, edited)
                            elif el.kind == "num":
                                adj = el.value
                                items.append(adj)
                                tm = pymupdf.Matrix(1, 0, 0, 1, -adj / 1000 * gs.size * gs.tz, 0) * tm
                    else:
                        strs = [o for o in operands if o.kind in ("str", "hex")]
                        if strs:
                            show(strs[-1].value, items, edited)
                    if edited[0] and operand_start is not None:
                        replacements.append((operand_start, tok.end, (prefix + _tj(items)).encode("latin-1")))
            except Exception:
                pass
            operands = []
            operand_start = None

        if replacements:
            out = bytearray()
            pos = 0
            for s, e, rep in replacements:
                out += data[pos:s] + rep
                pos = e
            out += data[pos:]
            doc.update_stream(cx, bytes(out))


def _tj(items: list) -> str:
    """Build a TJ operator from kept code bytes and numeric adjustments."""
    parts: list[str] = []
    buf = bytearray()
    pending = 0.0
    for it in items:
        if isinstance(it, bytes):
            if pending:
                if buf:
                    parts.append(f"<{buf.hex()}>")
                    buf = bytearray()
                parts.append(_fmt(pending))
                pending = 0.0
            buf += it
        else:
            if buf and not pending:
                parts.append(f"<{buf.hex()}>")
                buf = bytearray()
            pending += float(it)
    if buf:
        parts.append(f"<{buf.hex()}>")
    if pending:
        parts.append(_fmt(pending))
    return "[" + " ".join(parts) + "] TJ"
