"""Font handling: re-use the PDF's own embedded fonts, fall back to metric-matched
system fonts for glyphs the embedded (usually subsetted) font does not contain.

The key idea: an embedded subset font normally has no usable Unicode cmap, so it
cannot be fed to a text-layout engine. But the PDF itself tells us which byte
code draws which character (ToUnicode CMap / Encoding). Writing those *codes*
with the *original font resource* reproduces the original glyphs and advance
widths exactly.
"""

from __future__ import annotations

import functools
import re
import subprocess
import unicodedata
from dataclasses import dataclass, field

import pymupdf

from .glyphs import glyph_to_unicode

_SUBSET_RE = re.compile(r"^[A-Z]{6}\+")
_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?|-?\.\d+")
_HEX_RE = re.compile(r"<([0-9A-Fa-f\s]*)>")


def strip_subset(name: str) -> str:
    return _SUBSET_RE.sub("", name or "")


# --------------------------------------------------------------------------
# small PDF object helpers
# --------------------------------------------------------------------------

def _resolve(doc: pymupdf.Document, xref: int, key: str) -> tuple[str, str]:
    """xref_get_key that follows one level of indirection."""
    kind, val = doc.xref_get_key(xref, key)
    if kind == "xref":
        ref = int(val.split()[0])
        return "obj", doc.xref_object(ref, compressed=True)
    return kind, val


def _numbers(text: str) -> list[float]:
    return [float(x) for x in _NUM_RE.findall(text)]


def _hex_to_int(h: str) -> int:
    h = re.sub(r"\s", "", h)
    return int(h, 16) if h else 0


def _hex_to_str(h: str) -> str:
    h = re.sub(r"\s", "", h)
    if len(h) % 4:
        h = h.ljust((len(h) // 4 + 1) * 4, "0")
    units = [int(h[i:i + 4], 16) for i in range(0, len(h), 4)]
    return bytes(b for u in units for b in u.to_bytes(2, "big")).decode("utf-16-be", "replace")


def parse_tounicode(data: bytes) -> dict[int, str]:
    """Parse a ToUnicode CMap stream: code -> unicode string."""
    text = data.decode("latin-1")
    out: dict[int, str] = {}
    for block in re.findall(r"beginbfchar(.*?)endbfchar", text, re.S):
        hexes = _HEX_RE.findall(block)
        for i in range(0, len(hexes) - 1, 2):
            out[_hex_to_int(hexes[i])] = _hex_to_str(hexes[i + 1])
    for block in re.findall(r"beginbfrange(.*?)endbfrange", text, re.S):
        # entries: <lo> <hi> <dst>   or   <lo> <hi> [<d1> <d2> ...]
        for m in re.finditer(r"<([0-9A-Fa-f\s]+)>\s*<([0-9A-Fa-f\s]+)>\s*(\[[^\]]*\]|<[0-9A-Fa-f\s]*>)", block):
            lo, hi = _hex_to_int(m.group(1)), _hex_to_int(m.group(2))
            dst = m.group(3)
            if hi - lo > 0xFFFF:
                continue
            if dst.startswith("["):
                for i, h in enumerate(_HEX_RE.findall(dst)):
                    if lo + i > hi:
                        break
                    out[lo + i] = _hex_to_str(h)
            else:
                base = _hex_to_str(dst[1:-1])
                if not base:
                    continue
                for i in range(hi - lo + 1):
                    out[lo + i] = base[:-1] + chr(ord(base[-1]) + i)
    return out


def _base_encoding(name: str) -> dict[int, str]:
    codec = {"WinAnsiEncoding": "cp1252", "MacRomanEncoding": "mac_roman"}.get(name, "latin-1")
    table = {}
    for code in range(32, 256):
        try:
            ch = bytes([code]).decode(codec)
        except UnicodeDecodeError:
            continue
        if ch.isprintable() or ch == " ":
            table[code] = ch
    if name == "StandardEncoding":
        table[0x27], table[0x60] = "’", "‘"
    return table


def _parse_differences(arr: str) -> dict[int, str]:
    out: dict[int, str] = {}
    code = 0
    for tok in re.findall(r"/[^\s/\[\]]+|-?\d+", arr):
        if tok.startswith("/"):
            uni = glyph_to_unicode(tok[1:])
            if uni:
                out[code] = uni
            code += 1
        else:
            code = int(tok)
    return out


# --------------------------------------------------------------------------
# style helpers
# --------------------------------------------------------------------------

def style_from_name(name: str, flags: int = 0) -> tuple[bool, bool]:
    low = name.lower()
    bold = bool(flags & 16) or any(k in low for k in ("bold", "black", "heavy", "semibold", "demi"))
    italic = bool(flags & 2) or any(k in low for k in ("italic", "oblique", "-it", "kursiv"))
    return bold, italic


def family_from_name(name: str) -> str:
    """'TimesNewRomanPS-BoldItalicMT' -> 'Times New Roman'."""
    base = strip_subset(name)
    base = re.split(r"[-,]", base)[0]
    base = re.sub(r"(PSMT|PS|MT|Std|Pro|LT)$", "", base)
    base = re.sub(r"(Bold|Italic|Oblique|Regular|Light|Medium|Semibold|Black)+$", "", base)
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", base)
    return spaced.strip() or name


_BASE14 = {
    "helvetica": ("helv", "hebo", "heit", "hebi"),
    "arial": ("helv", "hebo", "heit", "hebi"),
    "times": ("tiro", "tibo", "tiit", "tibi"),
    "courier": ("cour", "cobo", "coit", "cobi"),
}


def base14_code(name: str, bold: bool, italic: bool) -> str | None:
    low = strip_subset(name).lower().replace(" ", "")
    if low.startswith("symbol"):
        return "symb"
    if low.startswith("zapfdingbats"):
        return "zadb"
    for key, codes in _BASE14.items():
        if low.startswith(key) and (key != "times" or "newroman" in low or low in ("times-roman", "times-bold", "times-italic", "times-bolditalic", "times")):
            return codes[(1 if bold else 0) + (2 if italic else 0)]
    return None


@functools.lru_cache(maxsize=512)
def fc_match(family: str, bold: bool, italic: bool) -> str | None:
    style = []
    if bold:
        style.append("weight=bold")
    if italic:
        style.append("slant=italic")
    pattern = family + (":" + ":".join(style) if style else "")
    try:
        res = subprocess.run(["fc-match", "-f", "%{file}", pattern], capture_output=True, text=True, timeout=5)
        path = res.stdout.strip()
        return path if path.lower().endswith((".ttf", ".otf", ".ttc")) else None
    except (OSError, subprocess.SubprocessError):
        return None


@functools.lru_cache(maxsize=256)
def load_font(spec: str) -> pymupdf.Font:
    """spec: 'b14:helv' or 'file:/path/to/font.ttf'."""
    kind, _, val = spec.partition(":")
    if kind == "b14":
        return pymupdf.Font(val)
    return pymupdf.Font(fontfile=val)


# Families whose metric-compatible stand-ins are known.
_ALIASES = [
    ("nimbusrom", "times"), ("nimbussan", "helvetica"), ("nimbusmon", "courier"),
    ("timesnewroman", "times"), ("times", "times"), ("arial", "helvetica"), ("helvetica", "helvetica"),
    ("couriernew", "courier"), ("courier", "courier"), ("liberationserif", "times"),
    ("liberationsans", "helvetica"), ("liberationmono", "courier"),
    ("calibri", "Carlito"), ("cambria", "Caladea"),
]


def _compact(name: str) -> str:
    return re.sub(r"[^a-z]", "", strip_subset(name).lower())


def _family_found(requested: str, path: str | None) -> bool:
    """Did fontconfig return the requested family (not just a default)?"""
    if not path:
        return False
    try:
        res = subprocess.run(["fc-query", "-f", "%{family}|%{postscriptname}", path], capture_output=True, text=True, timeout=5)
        got = _compact(res.stdout)
    except (OSError, subprocess.SubprocessError):
        return False
    want = _compact(requested)
    return bool(want) and (want[:6] in got)


def fallback_spec(name: str, bold: bool, italic: bool, flags: int = 0) -> str:
    """Best installed font for a PDF font name (metric-compatible when possible).

    flags are PyMuPDF span flags (4 = serif, 8 = monospaced) and decide the
    generic stand-in when the family itself is not installed."""
    return _fallback_spec(strip_subset(name), bool(bold), bool(italic), int(flags) & 12)


@functools.lru_cache(maxsize=512)
def _fallback_spec(name: str, bold: bool, italic: bool, flags: int) -> str:
    variant = (1 if bold else 0) + (2 if italic else 0)
    b14 = {"times": ("tiro", "tibo", "tiit", "tibi"), "helvetica": ("helv", "hebo", "heit", "hebi"),
           "courier": ("cour", "cobo", "coit", "cobi")}
    low = _compact(name)
    if low.startswith("symbol"):
        return "b14:symb"
    if low.startswith("zapfdingbats"):
        return "b14:zadb"
    family = family_from_name(name)
    path = fc_match(family, bold, italic)
    if _family_found(family, path):
        return f"file:{path}"  # the very same family is installed
    for prefix, target in _ALIASES:
        if low.startswith(prefix):
            if target in b14:
                return f"b14:{b14[target][variant]}"
            path = fc_match(target, bold, italic)
            if _family_found(target, path):
                return f"file:{path}"
            break
    # family not installed: generic stand-in of the same kind
    if flags & 8 or "mono" in low or "courier" in low:
        return f"b14:{b14['courier'][variant]}"
    if flags & 4 or any(k in low for k in ("serif", "roman", "times", "garamond", "georgia", "book", "minion", "cambria")):
        if "sans" not in low:
            return f"b14:{b14['times'][variant]}"
    return f"b14:{b14['helvetica'][variant]}"


_CSS_B14 = {
    "he": "'Liberation Sans', Arial, Helvetica, sans-serif",
    "ti": "'Liberation Serif', 'Times New Roman', Times, serif",
    "co": "'Liberation Mono', 'Courier New', Courier, monospace",
}


@functools.lru_cache(maxsize=256)
def css_family(spec: str) -> str:
    """CSS font-family that renders like a fallback spec (for in-place typing)."""
    kind, _, val = spec.partition(":")
    if kind == "b14":
        return _CSS_B14.get(val[:2], "sans-serif")
    try:
        res = subprocess.run(["fc-query", "-f", "%{family[0]}", val], capture_output=True, text=True, timeout=5)
        fam = res.stdout.strip().splitlines()[0] if res.stdout.strip() else ""
    except (OSError, subprocess.SubprocessError, IndexError):
        fam = ""
    generic = "serif" if "serif" in fam.lower() and "sans" not in fam.lower() else "monospace" if "mono" in fam.lower() else "sans-serif"
    return f"'{fam}', {generic}" if fam else "sans-serif"


SYSTEM_FAMILIES = [
    "Liberation Sans", "Liberation Serif", "Liberation Mono", "Liberation Sans Narrow",
    "Carlito", "Caladea", "DejaVu Sans", "DejaVu Serif", "DejaVu Sans Mono",
    "Noto Sans", "Noto Serif", "Nimbus Sans", "Nimbus Roman", "FreeSans", "FreeSerif",
]


@functools.lru_cache(maxsize=1)
def available_system_families() -> list[str]:
    try:
        res = subprocess.run(["fc-list", ":", "family"], capture_output=True, text=True, timeout=10)
        have = {f.split(",")[0].strip() for f in res.stdout.splitlines()}
    except (OSError, subprocess.SubprocessError):
        have = set()
    return [f for f in SYSTEM_FAMILIES if f in have]


# --------------------------------------------------------------------------
# document fonts
# --------------------------------------------------------------------------

@dataclass
class DocFont:
    xref: int
    basefont: str
    subtype: str
    embedded: bool
    two_byte: bool = False
    usable: bool = False          # can we write codes with it?
    code_of: dict[str, int] = field(default_factory=dict)   # unicode char -> code
    ligatures: dict[str, int] = field(default_factory=dict)  # "fi" -> code
    seen_ligatures: set[str] = field(default_factory=set)     # ligatures the document really draws
    drawn: set[str] | None = None  # characters the document really draws with this font
    widths: dict[int, float] = field(default_factory=dict)  # code -> width (1/1000 em)
    default_width: float = 0.0
    metrics_font: str | None = None  # load_font spec for codes lacking widths

    @property
    def name(self) -> str:
        return strip_subset(self.basefont)

    @property
    def bold_italic(self) -> tuple[bool, bool]:
        return style_from_name(self.name)

    def width(self, code: int) -> float:
        """Advance of `code` in text space units per 1pt font size."""
        w = self.widths.get(code)
        if w is None:
            w = self.default_width
        return w / 1000.0

    @property
    def is_subset(self) -> bool:
        return bool(_SUBSET_RE.match(self.basefont))

    def has(self, ch: str) -> bool:
        """Can `ch` be drawn with this font? A subset font's encoding often
        lists every letter while only the glyphs the document used were
        embedded; writing a missing one shows an empty box. So for subsets
        only characters the document actually draws with it count."""
        if not self.usable or ch not in self.code_of:
            return False
        if self.drawn is not None and self.embedded and self.is_subset:
            return ch in self.drawn or ch == " "
        return True

    def encode_codes(self, codes: list[int]) -> bytes:
        n = 2 if self.two_byte else 1
        return b"".join(c.to_bytes(n, "big") for c in codes)

    def text_width(self, text: str, size: float) -> float:
        return sum(self.width(self.code_of[c]) for c in text) * size

    def to_json(self) -> dict:
        bold, italic = self.bold_italic
        return {
            "key": f"doc:{self.xref}",
            "name": self.name,
            "family": family_from_name(self.name),
            "bold": bold,
            "italic": italic,
            "embedded": self.embedded,
            "usable": self.usable,
            "chars": "".join(sorted(c for c in self.code_of if self.has(c))) if self.usable else "",
        }


def analyse_font(doc: pymupdf.Document, xref: int) -> DocFont:
    obj = doc.xref_object(xref, compressed=True)
    subtype = (re.search(r"/Subtype\s*/(\w+)", obj) or [None, ""])[1]
    basefont = (re.search(r"/BaseFont\s*/([^\s/<>\[\]]+)", obj) or [None, f"F{xref}"])[1]
    info = DocFont(xref=xref, basefont=basefont, subtype=subtype, embedded=False)

    if subtype == "Type3":
        # glyph procedures: not reused for writing, but widths are needed to
        # locate glyphs when removing text.
        fm_kind, fmx = doc.xref_get_key(xref, "FontMatrix")
        scale = 1.0
        if fm_kind == "array":
            vals = _numbers(fmx)
            if vals:
                scale = vals[0] * 1000
        fc_kind, fc = doc.xref_get_key(xref, "FirstChar")
        first = int(fc) if fc_kind == "int" else 0
        w_kind, w = _resolve(doc, xref, "Widths")
        if w_kind in ("array", "obj"):
            for i, v in enumerate(_numbers(w)):
                info.widths[first + i] = v * scale
        return info

    code_to_uni: dict[int, str] = {}
    kind, tu = doc.xref_get_key(xref, "ToUnicode")
    if kind == "xref":
        try:
            code_to_uni = parse_tounicode(doc.xref_stream(int(tu.split()[0])) or b"")
        except Exception:
            code_to_uni = {}

    if subtype == "Type0":
        enc_kind, enc = doc.xref_get_key(xref, "Encoding")
        info.two_byte = True
        if enc_kind != "name" or enc not in ("/Identity-H",):
            return info  # vertical or non-identity CMaps: do not reuse
        kind, desc = doc.xref_get_key(xref, "DescendantFonts")
        refs = re.findall(r"(\d+)\s+0\s+R", desc)
        if kind == "xref":
            refs = re.findall(r"(\d+)\s+0\s+R", doc.xref_object(int(desc.split()[0])))
        if not refs:
            return info
        dxref = int(refs[0])
        dw_kind, dw = doc.xref_get_key(dxref, "DW")
        info.default_width = float(dw) if dw_kind == "int" or dw_kind == "real" else 1000.0
        w_kind, w = _resolve(doc, dxref, "W")
        if w_kind in ("array", "obj"):
            toks = re.findall(r"\[|\]|-?\d+(?:\.\d+)?", w)
            i = 1 if toks and toks[0] == "[" else 0
            while i < len(toks):
                if toks[i] == "]":
                    break
                first = int(float(toks[i]))
                if i + 1 < len(toks) and toks[i + 1] == "[":
                    j = i + 2
                    c = first
                    while toks[j] != "]":
                        info.widths[c] = float(toks[j])
                        c += 1
                        j += 1
                    i = j + 1
                else:
                    last, wv = int(float(toks[i + 1])), float(toks[i + 2])
                    if last - first < 70000:
                        for c in range(first, last + 1):
                            info.widths[c] = wv
                    i += 3
        fd_kind, fd = doc.xref_get_key(dxref, "FontDescriptor")
    else:
        fc_kind, fc = doc.xref_get_key(xref, "FirstChar")
        first = int(fc) if fc_kind == "int" else 0
        w_kind, w = _resolve(doc, xref, "Widths")
        if w_kind in ("array", "obj"):
            for i, v in enumerate(_numbers(w)):
                info.widths[first + i] = v
        enc_map: dict[int, str] = {}
        enc_kind, enc = doc.xref_get_key(xref, "Encoding")
        if enc_kind == "name":
            enc_map = _base_encoding(enc.lstrip("/"))
        elif enc_kind in ("dict", "xref"):
            enc_obj = enc if enc_kind == "dict" else doc.xref_object(int(enc.split()[0]))
            be = re.search(r"/BaseEncoding\s*/(\w+)", enc_obj)
            enc_map = _base_encoding(be.group(1) if be else "StandardEncoding")
            diff = re.search(r"/Differences\s*\[(.*?)\]", enc_obj, re.S)
            if diff:
                enc_map.update(_parse_differences(diff.group(1)))
        elif not code_to_uni and subtype in ("Type1", "TrueType", "MMType1"):
            enc_map = _base_encoding("StandardEncoding")
        for code, uni in enc_map.items():
            code_to_uni.setdefault(code, uni)
        fd_kind, fd = doc.xref_get_key(xref, "FontDescriptor")
        if fd_kind == "xref":
            mw_kind, mw = doc.xref_get_key(int(fd.split()[0]), "MissingWidth")
            if mw_kind in ("int", "real"):
                info.default_width = float(mw)

    if fd_kind == "xref":
        fdx = int(fd.split()[0])
        info.embedded = any(
            doc.xref_get_key(fdx, k)[0] == "xref" for k in ("FontFile", "FontFile2", "FontFile3")
        )

    # Non-embedded standard fonts have no /Widths: take metrics from base14.
    if not info.widths:
        bold, italic = style_from_name(info.name)
        b14 = base14_code(info.name, bold, italic)
        if b14:
            info.metrics_font = f"b14:{b14}"
            f = load_font(info.metrics_font)
            for code, uni in code_to_uni.items():
                if len(uni) == 1:
                    info.widths[code] = f.glyph_advance(ord(uni)) * 1000

    for code in sorted(code_to_uni):
        uni = code_to_uni[code]
        if not info.widths or code in info.widths or info.default_width:
            if len(uni) == 1 and uni not in info.code_of and (uni.isprintable() or uni == " "):
                info.code_of[uni] = code
            elif 2 <= len(uni) <= 3 and uni.isalpha() and uni not in info.ligatures:
                info.ligatures[uni] = code
            if len(uni) == 1 and "\ufb00" <= uni <= "\ufb06":
                decomposed = unicodedata.normalize("NFKC", uni)
                info.ligatures.setdefault(decomposed, code)
    # An embedded font is reusable; a non-embedded one only if it is a standard
    # font the viewer will substitute identically.
    info.usable = bool(info.code_of) and (info.embedded or info.metrics_font is not None)
    return info


class FontManager:
    """Per-document font registry."""

    def __init__(self, doc: pymupdf.Document):
        self.doc = doc
        self._fonts: dict[int, DocFont] = {}
        self._page_fonts: dict[int, list[tuple[int, str, str]]] = {}
        self._observed = False

    def font(self, xref: int) -> DocFont:
        if xref not in self._fonts:
            try:
                f = analyse_font(self.doc, xref)
            except Exception:
                f = DocFont(xref=xref, basefont=f"F{xref}", subtype="?", embedded=False)
            self._fonts[xref] = f
            if f.is_subset:
                self._observe_all()
                if f.drawn is None:
                    f.drawn = set()
        return self._fonts[xref]

    def _observe_all(self) -> None:
        """Record, for every font, the characters the document draws with it."""
        if self._observed:
            return
        self._observed = True
        drawn: dict[int, set[str]] = {}
        for pno in range(self.doc.page_count):
            fonts = self.page_fonts(pno)
            try:
                traces = self.doc[pno].get_texttrace()
            except Exception:
                continue
            for t in traces:
                name = strip_subset(t.get("font") or "")
                xs = [x for x, bf, _ in fonts if strip_subset(bf) == name]
                chars = {chr(c[0]) for c in t.get("chars", ()) if c[0] > 0}
                for x in xs:
                    drawn.setdefault(x, set()).update(chars)
        for x, chars in drawn.items():
            f = self.font(x)
            f.drawn = (f.drawn or set()) | chars

    def page_fonts(self, pno: int) -> list[tuple[int, str, str]]:
        """[(xref, basefont, resource_name)] for a page (incl. XObject fonts)."""
        if pno not in self._page_fonts:
            seen = []
            for f in self.doc[pno].get_fonts(full=True):
                xref, basefont, refname = f[0], f[3], f[4]
                if xref:
                    seen.append((xref, basefont, refname))
            self._page_fonts[pno] = seen
        return self._page_fonts[pno]

    def for_span(self, pno: int, span_font: str, text: str) -> DocFont | None:
        name = strip_subset(span_font)
        candidates = [x for x, bf, _ in self.page_fonts(pno) if strip_subset(bf) == name]
        if not candidates:
            candidates = [x for x, bf, _ in self.page_fonts(pno) if strip_subset(bf).startswith(name)]
        best, best_score = None, -1
        for x in dict.fromkeys(candidates):
            f = self.font(x)
            score = sum(1 for c in text if c in f.code_of)
            if score > best_score:
                best, best_score = f, score
        return best

    def all_fonts(self) -> list[DocFont]:
        for pno in range(self.doc.page_count):
            for x, _, _ in self.page_fonts(pno):
                self.font(x)
        return list(self._fonts.values())

    def sibling(self, base: DocFont, bold: bool, italic: bool) -> DocFont | None:
        """Same family, different style, if the document has it."""
        fam = family_from_name(base.name)
        for f in self.all_fonts():
            if f.usable and family_from_name(f.name) == fam and f.bold_italic == (bold, italic):
                return f
        return None
