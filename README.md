# SuperPDF

A local web editor that changes the text in a PDF so the result is hard to tell
apart from the original.

## Run

```bash
./run.sh              # http://127.0.0.1:8000  (PORT=8811 ./run.sh for another port)
```

Open the page, drop a PDF in, click any text and edit it in the right-hand panel.
**Download PDF** writes a file with the same name.

## How it matches the original

| Problem | What the engine does |
|---|---|
| Embedded fonts are subsets with no Unicode map | Reads each font's `ToUnicode` / `Encoding` / `Differences` and writes the **original font's own glyph codes** with the original font resource, so the edit uses the same glyphs and widths. |
| New characters aren't in the subset | Only those characters use the closest installed font (`fc-match` on the same family, e.g. Arial → Liberation Sans). That font is subset-embedded and named `ABCDEF+Font`, like any other PDF font. |
| Letter spacing / horizontal scaling / word spacing | Recovered from measured glyph positions (fits `Tz`, `Tc` and word spacing) and re-applied. The unchanged part of a line keeps its exact original glyph positions. |
| Removing the old text | A custom content-stream rewriter removes only the edited glyphs and replaces each with a position adjustment, so no other text moves. (MuPDF redaction is only a fallback; it can shift unrelated lines.) |
| Ligatures (fi, fl), stroked/outlined text, rotated pages | Handled. |
| Line reflow | If the edited text is wider or narrower, the rest of the same line moves with it (not across table columns). |
| Copy/paste in the output | New text goes into a single stream in reading order with correct `ToUnicode`, so extraction reads naturally. |

`tools/fidelity_check.py` rewrites every span with its own text and diffs the
result against the original rendering (0 % on generated test PDFs, and the
remainder on others is anti-aliasing).

## Paragraphs, typing on the page, scanned PDFs

- **Paragraph editing:** select a line, then *Edit whole paragraph*. The text re-wraps
  inside the original column with the original line spacing and alignment
  (left, right, centre or justified). Lines before your first change are left
  untouched in the PDF (same glyphs, positions and inline bold/italic). Only the
  changed part is laid out again.
- **Type on the page:** double-click text (or press Enter on a selection) to type
  in place. The field uses the matching installed font (metric-compatible
  stand-ins such as Liberation Serif for Times) over the page's own background
  colour. The real result, in the PDF's embedded font, appears when you finish.
  Enter finishes, Shift+Enter adds a new line, Esc cancels.
- **Scanned PDFs (OCR):** pages that are images get a *Recognise text* banner.
  Needs Tesseract: `sudo apt install tesseract-ocr tesseract-ocr-eng` (add e.g.
  `tesseract-ocr-urd` / `tesseract-ocr-hin` for other languages). Recognised lines
  are editable. Each line is measured from the scan itself: the typeface
  (regular / bold / italic of Times, Helvetica or Courier, chosen by rendering
  each candidate and comparing glyph shapes), size, baseline, ink and paper
  colour. Lines are split at table rules (OCR's stray `|` / `(` from rules are
  dropped) and where a line mixes regular and bold words. An edit covers the
  old word with the paper colour (never over a table rule) and writes the new
  text; words after it on the same line move as original scan pixels.

## Tools

Edit text (font, size, colour, bold/italic, anchor, move by exact pt), add text
(defaults to the style of the last text you clicked, or use *Copy style from
text*), whiteout (picks the page's background colour), erase (actually removes
text), highlight, shapes, images, sticky notes, find & replace, rotate/delete
pages, undo/redo. Edits are saved in the browser until you download.

Keys: `V T W E H R I N` tools · `Del` delete · arrows nudge 0.5 pt (Shift 5 pt) ·
`Ctrl+Z` / `Ctrl+Shift+Z` · `Ctrl+F` · `Ctrl+S` download.

## Layout

- `app/engine/fonts.py`: font analysis (ToUnicode/encodings/widths), fallback matching
- `app/engine/textremove.py`: glyph-exact text removal from content streams
- `app/engine/editor.py`: span extraction, spacing recovery, layout, writing, edits
- `app/engine/paragraphs.py`: paragraph detection and re-wrapping
- `app/engine/ocr.py`: OCR for scanned pages
- `app/main.py`: FastAPI API; `app/static/`: the editor UI (no build step)

Uploads are stored in `data/docs/` (git-ignored); the original file is never modified.
