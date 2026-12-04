"""Glyph-name → Unicode resolution (subset of the Adobe Glyph List).

PyMuPDF's own glyph_name_to_unicode() is unreliable in some builds, so the
names that matter for real-world simple-font /Differences arrays are resolved
here. Accented Latin letters are derived from their Unicode character names.
"""

from __future__ import annotations

import re
import unicodedata

_NAMED = {
    "space": " ", "exclam": "!", "quotedbl": '"', "numbersign": "#", "dollar": "$",
    "percent": "%", "ampersand": "&", "quotesingle": "'", "parenleft": "(",
    "parenright": ")", "asterisk": "*", "plus": "+", "comma": ",", "hyphen": "-",
    "period": ".", "slash": "/", "colon": ":", "semicolon": ";", "less": "<",
    "equal": "=", "greater": ">", "question": "?", "at": "@", "bracketleft": "[",
    "backslash": "\\", "bracketright": "]", "asciicircum": "^", "underscore": "_",
    "grave": "`", "braceleft": "{", "bar": "|", "braceright": "}", "asciitilde": "~",
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
    "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "quoteleft": "‘", "quoteright": "’", "quotedblleft": "“",
    "quotedblright": "”", "quotesinglbase": "‚", "quotedblbase": "„",
    "endash": "–", "emdash": "—", "bullet": "•", "ellipsis": "…",
    "dagger": "†", "daggerdbl": "‡", "perthousand": "‰",
    "guilsinglleft": "‹", "guilsinglright": "›", "guillemotleft": "«",
    "guillemotright": "»", "trademark": "™", "copyright": "©",
    "registered": "®", "degree": "°", "plusminus": "±",
    "multiply": "×", "divide": "÷", "section": "§", "paragraph": "¶",
    "cent": "¢", "sterling": "£", "yen": "¥", "Euro": "€",
    "euro": "€", "currency": "¤", "florin": "ƒ", "brokenbar": "¦",
    "dieresis": "¨", "acute": "´", "cedilla": "¸", "macron": "¯",
    "ordfeminine": "ª", "ordmasculine": "º", "logicalnot": "¬",
    "mu": "µ", "periodcentered": "·", "middot": "·",
    "onesuperior": "¹", "twosuperior": "²", "threesuperior": "³",
    "onequarter": "¼", "onehalf": "½", "threequarters": "¾",
    "exclamdown": "¡", "questiondown": "¿", "germandbls": "ß",
    "AE": "Æ", "ae": "æ", "OE": "Œ", "oe": "œ", "Eth": "Ð",
    "eth": "ð", "Thorn": "Þ", "thorn": "þ", "dotlessi": "ı",
    "Lslash": "Ł", "lslash": "ł", "Oslash": "Ø", "oslash": "ø",
    "fi": "fi", "fl": "fl", "ff": "ff", "ffi": "ffi", "ffl": "ffl",
    "circumflex": "ˆ", "tilde": "˜", "caron": "ˇ", "breve": "˘",
    "dotaccent": "˙", "ring": "˚", "ogonek": "˛",
    "hungarumlaut": "˝", "minus": "−", "fraction": "⁄",
    "nbspace": " ", "nonbreakingspace": " ", "sfthyphen": "­",
    "rupee": "₹", "rupeeindian": "₹", "arrowright": "→",
    "arrowleft": "←", "checkmark": "✓", "infinity": "∞",
    "lessequal": "≤", "greaterequal": "≥", "notequal": "≠",
}

_ACCENTS = {
    "dieresis": "DIAERESIS", "acute": "ACUTE", "grave": "GRAVE",
    "circumflex": "CIRCUMFLEX", "tilde": "TILDE", "ring": "RING ABOVE",
    "cedilla": "CEDILLA", "caron": "CARON", "macron": "MACRON", "breve": "BREVE",
    "ogonek": "OGONEK", "dotaccent": "DOT ABOVE", "hungarumlaut": "DOUBLE ACUTE",
    "commaaccent": "CEDILLA",
}

_UNI_RE = re.compile(r"^uni([0-9A-Fa-f]{4})+$")
_U_RE = re.compile(r"^u([0-9A-Fa-f]{4,6})$")


def glyph_to_unicode(name: str) -> str | None:
    if not name:
        return None
    name = name.split(".")[0]  # "a.sc", "one.oldstyle" -> base glyph
    if name in _NAMED:
        return _NAMED[name]
    if len(name) == 1 and name.isalpha():
        return name
    m = _UNI_RE.match(name)
    if m:
        hexes = name[3:]
        return "".join(chr(int(hexes[i:i + 4], 16)) for i in range(0, len(hexes), 4))
    m = _U_RE.match(name)
    if m:
        try:
            return chr(int(m.group(1), 16))
        except ValueError:
            return None
    if len(name) > 1 and name[0].isalpha():
        base, accent = name[0], name[1:]
        if accent in _ACCENTS:
            case = "CAPITAL" if base.isupper() else "SMALL"
            try:
                return unicodedata.lookup(
                    f"LATIN {case} LETTER {base.upper()} WITH {_ACCENTS[accent]}"
                )
            except KeyError:
                return None
    return None
