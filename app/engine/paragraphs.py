"""Paragraph detection and re-wrapping.

A paragraph is a text block with two or more horizontal lines. Editing it
removes every original line and re-wraps the new text inside the same column
width, keeping the original line spacing, alignment (left / right / centre /
justified) and the dominant font, size and colour.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from statistics import median

from .fonts import style_from_name


@dataclass
class Paragraph:
    id: str
    page: int
    span_ids: list[str]
    lines: list[list[str]]          # span ids per line, in order
    text: str
    bbox: tuple[float, float, float, float]
    x: float                        # left edge of the column (first-line origin x)
    width: float                    # column width
    first_baseline: float
    line_gap: float                 # baseline-to-baseline distance
    align: str                      # left | right | center | justify
    first_indent: float             # first line offset from x
    main_span: str                  # span id whose style is used
    mixed: bool = False             # more than one style inside
    line_texts: list[str] = field(default_factory=list)
    baselines: list[float] = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "spans": self.span_ids,
            "text": self.text,
            "bbox": [round(v, 3) for v in self.bbox],
            "x": round(self.x, 3),
            "width": round(self.width, 3),
            "firstBaseline": round(self.first_baseline, 3),
            "lineGap": round(self.line_gap, 3),
            "align": self.align,
            "mainSpan": self.main_span,
            "mixed": self.mixed,
            "lineCount": len(self.lines),
        }


def _join_lines(lines: list[str]) -> str:
    out = ""
    for ln in lines:
        ln = ln.strip()
        if not out:
            out = ln
        elif out.endswith("-") and len(out) > 1 and out[-2].isalpha() and ln[:1].islower():
            out = out[:-1] + ln          # re-join a word hyphenated at the line end
        elif out.endswith("­"):
            out = out[:-1] + ln          # soft hyphen
        else:
            out += " " + ln
    return out


def detect_paragraphs(spans: dict) -> list[Paragraph]:
    """spans: id -> Span (ids are 'page-block-line-group')."""
    blocks: dict[str, dict[int, list]] = {}
    for sp in spans.values():
        pno, b, l, g = sp.id.split("-")
        blocks.setdefault(f"{pno}-{b}", {}).setdefault(int(l), []).append(sp)
    paras: list[Paragraph] = []
    for bid, lines in blocks.items():
        if len(lines) < 2:
            continue
        ordered = [sorted(lines[k], key=lambda s: int(s.id.split("-")[3])) for k in sorted(lines)]
        allsp = [s for ln in ordered for s in ln]
        if any(s.dir != (1.0, 0.0) for s in allsp):
            continue
        baselines = [ln[0].origin[1] for ln in ordered]
        gaps = [b2 - b1 for b1, b2 in zip(baselines, baselines[1:])]
        if any(g < 0.6 * min(s.size for s in allsp) for g in gaps):
            continue  # not a top-to-bottom stack of lines (e.g. table row)
        sizes = [s.size for s in allsp]
        gap = median(gaps)
        if gap > 3.0 * max(sizes) or max(gaps) > 1.8 * min(gaps) + 0.5:
            continue  # irregular spacing: separate items, not one paragraph
        lefts = [ln[0].chars[0]["bbox"][0] for ln in ordered]
        rights = [ln[-1].chars[-1]["bbox"][2] for ln in ordered]
        size = median(sizes)
        tol = max(1.5, 0.25 * size)
        body_lefts = lefts[1:] if len(lefts) > 2 else lefts
        x = min(body_lefts)
        width = max(rights) - x
        left_al = max(body_lefts) - min(body_lefts) <= tol
        right_al = max(rights[:-1]) - min(rights[:-1]) <= tol if len(rights) > 2 else abs(rights[0] - rights[1]) <= tol
        centers = [(a + b) / 2 for a, b in zip(lefts, rights)]
        center_al = max(centers) - min(centers) <= tol
        if left_al and right_al and len(ordered) > 2:
            align = "justify"
        elif left_al:
            align = "left"
        elif center_al:
            align = "center"
        elif right_al:
            align = "right"
        else:
            align = "left"
        # dominant style = most characters
        weight: dict[tuple, int] = {}
        for s in allsp:
            key = (s.font, round(s.size, 2), s.color)
            weight[key] = weight.get(key, 0) + len(s.text)
        main_key = max(weight, key=weight.get)
        main = next(s for s in allsp if (s.font, round(s.size, 2), s.color) == main_key)
        bbox = (
            min(s.bbox[0] for s in allsp), min(s.bbox[1] for s in allsp),
            max(s.bbox[2] for s in allsp), max(s.bbox[3] for s in allsp),
        )
        texts = []
        for ln in ordered:
            parts = []
            prev = None
            for s in ln:
                if prev is not None and s.bbox[0] - prev.bbox[2] > 0.15 * s.size and not prev.text.endswith(" "):
                    parts.append(" ")
                parts.append(s.text)
                prev = s
            texts.append("".join(parts))
        paras.append(Paragraph(
            id=bid,
            page=allsp[0].page,
            span_ids=[s.id for s in allsp],
            lines=[[s.id for s in ln] for ln in ordered],
            text=_join_lines(texts),
            bbox=bbox,
            x=x,
            width=width,
            first_baseline=baselines[0],
            line_gap=gap,
            align=align,
            first_indent=lefts[0] - x if align in ("left", "justify") else 0.0,
            main_span=main.id,
            mixed=len(weight) > 1,
            line_texts=[t.strip() for t in texts],
            baselines=baselines,
        ))
    return paras


def kept_prefix(para: Paragraph, text: str) -> tuple[int, str]:
    """How many leading original lines are unchanged by `text`, and the text
    that remains to be laid out after them. Unchanged lines are left in the
    PDF untouched (exact glyphs, positions and inline bold/italic)."""
    first, sep, tail = text.partition("\n")
    words = first.split()
    pos = 0
    k = 0
    for i, orig in enumerate(para.line_texts):
        ow = orig.split()
        if not ow or words[pos:pos + len(ow)] != ow:
            break
        last_line = i == len(para.line_texts) - 1
        if not last_line and ow[-1].endswith(("-", "\u00ad")):
            break
        if last_line and (pos + len(ow) != len(words) or sep):
            break  # last line changed (text appended)
        pos += len(ow)
        k += 1
    rest = " ".join(words[pos:]) + (sep + tail if sep else "")
    return k, rest


def wrap_words(text: str, width: float, measure, first_indent: float = 0.0,
               keep_lines: list[str] | None = None) -> list[tuple[str, bool]]:
    """Greedy wrap. Returns [(line, is_paragraph_end)].

    Leading lines whose words are unchanged from `keep_lines` (the original
    lines) keep their original break points, so an edit near the end of a
    paragraph does not re-break the lines before it."""
    out: list[tuple[str, bool]] = []
    for bi, block in enumerate(text.split("\n")):
        words = block.split()
        if not words:
            out.append(("", True))
            continue
        pos = 0
        if bi == 0 and keep_lines:
            for orig in keep_lines[:-1]:
                ow = orig.split()
                if not ow or ow[-1].endswith(("-", "\u00ad")) or words[pos:pos + len(ow)] != ow:
                    break
                if pos + len(ow) >= len(words):
                    break
                out.append((" ".join(ow), False))
                pos += len(ow)
        line = ""
        avail = width - (first_indent if not out else 0.0)
        for w in words[pos:]:
            cand = w if not line else line + " " + w
            if line and measure(cand) > avail + 0.01:
                out.append((line, False))
                line = w
                avail = width
            else:
                line = cand
        out.append((line, True))
    return out


def justify_style(style, line: str, natural: float, width: float):
    """Copy of style whose spaces absorb the free width of a justified line."""
    spaces = line.count(" ")
    if spaces == 0 or natural >= width:
        return style
    extra = (width - natural) / spaces
    if extra > 0.6 * style.size:  # very short last-ish line: do not stretch it
        return style
    return replace(style, word_extra=style.word_extra + extra)


__all__ = ["Paragraph", "detect_paragraphs", "wrap_words", "justify_style", "style_from_name"]
