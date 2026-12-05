# Accessible PDF Pipeline

Makes lecture PDFs (slide decks exported from PowerPoint, scanned pages, or a mix) easy for a **blind student** to use through a reader app such as ChatGPT or Gemini ("read from page N").

The script changes as little as possible. It adds **a page number at the top and at the bottom of every page, and nothing else**.

## What it does

| Step | Behaviour |
|------|-----------|
| 1. Page number | Adds the number once as the **first** text and once as the **last** text of each page, in reading order. Nothing is added in the middle of the page. |
| 2. Original numbers | Detects the slides' own page numbers with a strict rule and removes them, so the number is never read a third time (see below). |
| 3. Image-only pages | Runs OCR only on pages that have no real text (fewer than `MIN_TEXT_CHARS` characters and at least one image). Pages that already have text are never re-OCR'd. |
| 4. Language | English, Arabic or mixed text is detected automatically. There is no language setting. English and Arabic lines are written on separate rows so they never overlap or mix. |
| 5. Letter-spaced titles | Titles exported as `A S S AY O F ...` get an `/ActualText` so they are read as words. |
| 6. Visible number | A visible number is also drawn for sighted readers. It is drawn as a vector shape (not text), so no reader or text extractor reads it twice. |
| 7. Verify | Checks that every page starts and ends with its number and that the number appears exactly twice. |

Tagged PDFs are supported: the new numbers are added to the structure tree, so screen readers that follow tags read them in the right place.

## How original page numbers are detected

A number is deleted **only if every condition holds**. If anything is doubtful it is kept, and the reason is printed.

1. The line contains nothing but 1–4 digits (no word, no punctuation: `3.` or `Page 3` are never touched).
2. It sits in the outer band of the page (bottom 20% or top 12%) and is small (at most 14 pt and 3.5% of the page height).
3. It belongs to a template: the same position on at least `MIN_CLUSTER_PAGES` (3) pages.
4. The values count up with the pages. A new counting run may start anywhere (numbering restarted for a new chapter, or continues from another number), but every run must cover at least 2 pages. One odd value rejects the whole template.
5. No other text touches the number.

Underlines that belong to the number (a thin line inside the number's own box) are removed with it. After each removal the script compares the page's words and drawings before and after, and **stops without writing a file** if anything other than the page number changed.

To switch this off, set `REMOVE_ORIGINAL_NUMBERS = False` (defined just above `find_original_numbers`).

### Known limitation

If the lecture's own text contains the page number as content, for example a list item `3-Moistening agent` on page 3, that is real content and is read as written. The script never edits lecture text.

## Requirements

- Python 3.9+
- `pip install -r requirements.txt` (PyMuPDF and fontTools)
- [Tesseract OCR](https://github.com/tesseract-ocr/tesseract) with the `eng` and `ara` language data, needed only for image-only pages
  - Linux: `sudo apt install tesseract-ocr tesseract-ocr-ara`
  - Windows: https://github.com/UB-Mannheim/tesseract/wiki

Without fontTools the script still numbers the pages correctly; it only skips the visible numbers.

## Usage

```bash
python ocr_to_selected.py lecture.pdf
```

or edit `INPUT_FILE` at the bottom of the script and run `python ocr_to_selected.py`.

The output is `lecture_numbered.pdf`, next to the input.

## Settings (constants in `ocr_to_selected.py`)

| Setting | Default | Meaning |
|---------|---------|---------|
| `MIN_TEXT_CHARS` | 20 | Below this a page counts as image-only |
| `NUM_SIZE` | 11 | Size of the page number |
| `NUM_ALIGN` | `"center"` | `left`, `center` or `right` |
| `MARGIN` | 10 | Distance from the page edge (pt) |
| `REMOVE_ORIGINAL_NUMBERS` | `True` | Remove the slides' own numbers |
| `MIN_CLUSTER_PAGES` | 3 | Pages needed to accept a number template |
| `POS_TOL` | 3.0 | Position tolerance for a template (pt) |
| `FONT_CANDIDATES` | Arial / DejaVu / Noto | Unicode font for the OCR text only |

## Verified behaviour

Tested on a 20-slide pharmacy lecture. Each page reads as `N`, content, `N` in PyMuPDF, pdftotext (default, raw and layout), pypdf, pdfminer, pdfplumber, and in the tag-tree order used by pdf.js. The only content removed from the file was the slides' own page numbers. The detector was also tested on synthetic files: plain numbering, numbering that starts at 5, chapters that restart at 1, unnumbered gaps (all removed), and a lone odd value, random digits, one repeated digit, too few pages, digits mid-page, large digits, `3.` and `Page 3` text (none removed).

## Other limitations

- Some extractors ignore `/ActualText`, so letter-spaced titles may still appear spaced there.
- OCR text is stacked in rows, not aligned with the words on screen, so mouse selection will not match the picture. This does not affect a screen reader.
- Image quality limits OCR accuracy, and images get no alt text.
- Spaced text in Identity-H (hex string) fonts is not detected.
- Extractors that sort lines by position (pdfminer, for example) may place the title above the top number.

Input PDFs and generated output are not tracked in git (see `.gitignore`).

## License

See `LICENSE`.
