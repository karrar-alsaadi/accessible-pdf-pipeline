#!/usr/bin/env python3
"""ocr_to_selected.py

Make a lecture PDF readable by a blind student through a reader app
(ChatGPT / Gemini "read from page N"):

  1. Adds ONLY a page number in the header and footer (reading order = stream order).
  2. Keeps all original content where it is.
  3. OCRs image-only pages only (never re-OCRs pages that already have real text).
  4. Fixes letter-spaced titles ("A S S AY O F ...") with /ActualText.
  5. Arabic / English / mixed text detected automatically (no language setting).

Requirements: pip install pymupdf ; Tesseract CLI with `eng` and `ara` data.
Output: <name>_numbered.pdf next to the input.
"""
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile

import pymupdf as fitz

# ------------------------------------------------------------------ settings
REGION_DPI = 450
MIN_TEXT_CHARS = 20      # below this the page counts as image-only
NUM_SIZE = 11            # size of the page number
NUM_ALIGN = "center"     # "left" | "center" | "right"
MARGIN = 10              # distance from the page edge (pt)
FONT_CANDIDATES = [
    r"C:\Windows\Fonts\arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/Library/Fonts/Arial.ttf",
]
AR_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]")
REF_RE = re.compile(r"(\d+)\s+(\d+)\s+0\s+R")


# ------------------------------------------------------------------ helpers
def _ref(x):
    return f"{x} 0 R"


def _new_stream(doc, data: bytes) -> int:
    x = doc.get_new_xref()
    doc.update_object(x, "<<>>")
    doc.update_stream(x, data)
    return x


def _set_contents(doc, page, xrefs):
    doc.xref_set_key(page.xref, "Contents", "[" + " ".join(_ref(x) for x in xrefs) + "]")


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _utf16_hex(text: str) -> str:
    return "FEFF" + text.encode("utf-16-be").hex().upper()


def setup_tesseract():
    if shutil.which("tesseract"):
        return True
    for p in (r"C:\Program Files\Tesseract-OCR", r"C:\Program Files (x86)\Tesseract-OCR"):
        if os.path.exists(os.path.join(p, "tesseract.exe")):
            os.environ["PATH"] = p + os.pathsep + os.environ["PATH"]
            return True
    print("WARNING: tesseract not found - image-only pages will not be OCR'd")
    return False


# ------------------------------------------------------------------ tag tree
class Tags:
    """StructTreeRoot / ParentTree access: find the per-page array, add elements."""

    def __init__(self, doc):
        self.doc = doc
        self.ok = False
        self.maps = []
        t, v = doc.xref_get_key(doc.pdf_catalog(), "StructTreeRoot")
        if t != "xref":
            return
        self.root = int(v.split()[0])
        t, v = doc.xref_get_key(self.root, "ParentTree")
        if t != "xref":
            return
        self.pt = int(v.split()[0])
        leaves = self._leaves(self.pt)
        if leaves is None:
            return
        self.maps = leaves
        self.ok = True

    def _nums(self, node):
        t, v = self.doc.xref_get_key(node, "Nums")
        if t == "xref":
            v = self.doc.xref_object(int(v.split()[0]))
        elif t != "array":
            return None
        body = v.strip()[1:-1]
        m = {}
        pos = 0
        for mm in REF_RE.finditer(body):
            if body[pos:mm.start()].strip():
                return None          # something that is not "key N 0 R"
            m[int(mm.group(1))] = int(mm.group(2))
            pos = mm.end()
        if body[pos:].strip():
            return None
        return m

    def _leaves(self, node, depth=0):
        if depth > 8:
            return None
        t, _ = self.doc.xref_get_key(node, "Nums")
        if t != "null":
            m = self._nums(node)
            return None if m is None else [m]
        t, v = self.doc.xref_get_key(node, "Kids")
        if t == "xref":
            v = self.doc.xref_object(int(v.split()[0]))
        elif t != "array":
            return None
        out = []
        for mm in re.finditer(r"(\d+)\s+0\s+R", v):
            sub = self._leaves(int(mm.group(1)), depth + 1)
            if sub is None:
                return None
            out += sub
        return out

    def struct_parents(self, page):
        t, v = self.doc.xref_get_key(page.xref, "StructParents")
        return int(v) if t == "int" else None

    def array_xref(self, page):
        sp = self.struct_parents(page)
        if sp is None:
            return None
        for m in self.maps:
            if sp in m:
                return m[sp]
        return None

    def usable(self, doc):
        """Every page with StructParents must resolve to an indirect array."""
        if not self.ok:
            return False
        for p in doc:
            if self.struct_parents(p) is not None and self.array_xref(p) is None:
                return False
        return True

    def _items(self, arr):
        s = self.doc.xref_object(arr).strip()
        return re.findall(r"\d+\s+0\s+R|null", s)

    def tagged(self, page):
        return self.ok and self.array_xref(page) is not None

    def next_mcid(self, page):
        arr = self.array_xref(page)
        n = len(self._items(arr))
        top = -1
        for x in page.get_contents():
            for mm in re.finditer(rb"/MCID\s+(\d+)", self.doc.xref_stream(x) or b""):
                top = max(top, int(mm.group(1)))
        return max(n, top + 1)

    def elem_for_mcid(self, page, mcid, is_blank):
        arr = self.array_xref(page)
        items = self._items(arr)
        if mcid >= len(items) or items[mcid] == "null":
            return None
        el = int(items[mcid].split()[0])
        return el if is_blank(el) else None

    def is_blank(self, mcid):
        """Element that holds only this MCID (not shared with other content)."""
        def f(el):
            t, v = self.doc.xref_get_key(el, "K")
            return t == "int" and int(v) == mcid
        return f

    def add(self, page, specs):
        """specs: [(mcid, 'first'|'last')]. Header goes first, footer/OCR last."""
        doc = self.doc
        arr = self.array_xref(page)
        items = self._items(arr)
        parent = None
        for it in items:
            if it != "null":
                t, v = doc.xref_get_key(int(it.split()[0]), "P")
                if t == "xref":
                    parent = int(v.split()[0])
                    break
        if parent is None:
            return False
        firsts, lasts = [], []
        for mcid, where in specs:
            x = doc.get_new_xref()
            doc.update_object(
                x, f"<</Type/StructElem/S/P/P {_ref(parent)}/Pg {_ref(page.xref)}/K {mcid}>>")
            (firsts if where == "first" else lasts).append((mcid, x))
            while len(items) <= mcid:
                items.append("null")
            items[mcid] = _ref(x)
        t, v = doc.xref_get_key(parent, "K")
        if t == "array":
            kids = v.strip()[1:-1].strip()
        elif t == "xref":
            kids = v.strip()
        elif t == "int":
            kids = v.strip()    # a bare MCID: keep as is
        else:
            kids = ""
        new_k = " ".join([_ref(x) for _, x in firsts] + [kids] + [_ref(x) for _, x in lasts])
        doc.xref_set_key(parent, "K", "[" + new_k + "]")
        doc.update_object(arr, "[" + " ".join(items) + "]")
        return True


def strip_tags(doc):
    """Fallback for unusual tag trees: drop the tag tree completely."""
    cat = doc.pdf_catalog()
    for k in ("StructTreeRoot", "MarkInfo"):
        doc.xref_set_key(cat, k, "null")
    for p in doc:
        doc.xref_set_key(p.xref, "StructParents", "null")


# ------------------------------------------------------------------ OCR
def _installed_langs():
    try:
        out = subprocess.run(["tesseract", "--list-langs"], capture_output=True,
                             text=True, timeout=30)
        return set(out.stdout.split()[1:]) | set(out.stderr.split())
    except Exception:
        return set()


def _tsv(png, lang):
    r = subprocess.run(["tesseract", png, "stdout", "-l", lang, "--psm", "11", "tsv"],
                       capture_output=True, text=True, timeout=300)
    words = []
    for ln in r.stdout.splitlines()[1:]:
        c = ln.split("\t")
        if len(c) < 12 or not c[11].strip():
            continue
        try:
            words.append((int(c[6]), int(c[7]), int(c[8]), int(c[9]), float(c[10]), c[11].strip()))
        except ValueError:
            pass
    return words


def _group_lines(words, rtl):
    """words: [(x0,y0,x1,y1,text)] -> list of joined line strings, top to bottom."""
    lines = []
    for w in sorted(words, key=lambda w: (w[1] + w[3]) / 2):
        cy, h = (w[1] + w[3]) / 2, w[3] - w[1]
        for ln in lines:
            if abs(ln["cy"] - cy) <= 0.6 * max(ln["h"], h):
                ln["w"].append(w)
                n = len(ln["w"])
                ln["cy"] += (cy - ln["cy"]) / n
                ln["h"] = max(ln["h"], h)
                break
        else:
            lines.append({"cy": cy, "h": h, "w": [w]})
    lines.sort(key=lambda l: l["cy"])
    out = []
    for ln in lines:
        ws = sorted(ln["w"], key=(lambda w: -w[2]) if rtl else (lambda w: w[0]))
        out.append((" ".join(w[4] for w in ws), rtl))
    return out


def _ocr_region(page, clip, langs):
    scale = 72.0 / REGION_DPI
    with tempfile.TemporaryDirectory() as td:
        png = os.path.join(td, "r.png")
        page.get_pixmap(clip=clip, dpi=REGION_DPI).save(png)
        result = []
        for lang, min_conf, rtl in (("eng", 80, False), ("ara", 60, True)):
            if lang not in langs:
                continue
            words = []
            for (l, t, w, h, conf, text) in _tsv(png, lang):
                if conf < min_conf:
                    continue
                has_ar = bool(AR_RE.search(text))
                if lang == "eng" and (has_ar or sum(c.isalnum() for c in text) < 2):
                    continue
                if lang == "ara" and len(AR_RE.findall(text)) < 2:
                    continue
                words.append((clip.x0 + l * scale, clip.y0 + t * scale,
                              clip.x0 + (l + w) * scale, clip.y0 + (t + h) * scale, text))
            result += _group_lines(words, rtl)
        return result          # English lines first, then Arabic lines


def ocr_lines(page):
    langs = _installed_langs()
    pr = page.rect
    regions = []
    for info in page.get_image_info():
        r = fitz.Rect(info["bbox"]) & pr
        if r.width >= 60 and r.height >= 60:
            regions.append(r)
    if any(r.get_area() >= 0.8 * pr.get_area() for r in regions):
        regions = [pr]
    regions.sort(key=lambda r: (int(r.y0 // 150), r.x0))
    out = []
    for r in regions:
        lines = _ocr_region(page, r, langs)
        if lines:
            out.append((r, lines))
    return out


def _unicode_font():
    for p in FONT_CANDIDATES:
        if os.path.exists(p):
            try:
                return fitz.Font(fontfile=p)
            except Exception:
                pass
    return fitz.Font("helv")


def write_invisible(page, regions):
    """Invisible (render mode 3) selectable text; every line on its own row."""
    font = _unicode_font()
    tw = fitz.TextWriter(page.rect)
    band = MARGIN + NUM_SIZE + 4          # keep OCR rows clear of the header/footer numbers
    for rect, lines in regions:
        top = max(rect.y0, band)
        bottom = min(rect.y1, page.rect.height - band)
        pitch = min(12, max(bottom - top, 1) / (len(lines) + 1))
        size = max(pitch * 0.8, 2)
        for i, (text, rtl) in enumerate(lines):
            y = top + (i + 1) * pitch
            x = rect.x0 + 2
            if rtl:
                x = max(rect.x0 + 2, rect.x1 - 2 - font.text_length(text, fontsize=size))
            tw.append((x, y), text, font=font, fontsize=size, right_to_left=rtl)
    tw.write_text(page, render_mode=3, overlay=True)


# ------------------------------------------------------------------ letter-spacing
_STR = re.compile(r"\((?:\\.|[^\\()])*\)|<[0-9A-Fa-f\s]*>|-?\d*\.?\d+")


def _unescape(s):
    s = s[1:-1]
    s = re.sub(r"\\([0-7]{1,3})", lambda m: chr(int(m.group(1), 8)), s)
    return re.sub(r"\\(.)", r"\1", s, flags=re.S)


def _spaced_reading_text(block):
    m = re.search(r"/\S+\s+(-?[\d.]+)\s+Tf", block)
    size = abs(float(m.group(1))) if m else 0
    items = []
    for arr in re.findall(r"\[(.*?)\]\s*TJ", block, re.S):
        for tok in _STR.findall(arr):
            if tok.startswith("<"):
                return None                       # composite font (hex) - skipped
            items.append(_unescape(tok) if tok.startswith("(") else float(tok))
        items.append("\n")                        # TJ boundary
    if sum(len(i) for i in items if isinstance(i, str) and i != "\n") < 3:
        return None
    strs = [i for i in items if isinstance(i, str) and i.strip()]   # spaces are not letters
    singles = sum(1 for i in strs if len(i) == 1)
    gaps = [-i for k, i in enumerate(items)
            if isinstance(i, float) and i <= -100 and k and isinstance(items[k - 1], str)]
    kern = singles >= 3 and singles >= 0.5 * len(strs) and len(gaps) >= 0.6 * singles
    tcs = [float(x) for x in re.findall(r"(-?[\d.]+)\s+Tc", block)]
    tc = bool(tcs) and size > 0 and max(tcs) / size >= 0.12
    if not (kern or tc):
        return None
    word_gap = 1.8 * statistics.median(gaps) if gaps else None
    text = ""
    for i in items:
        if isinstance(i, str):
            text += "" if i == "\n" else i
        elif word_gap and -i >= word_gap:
            text += " "
    return re.sub(r"\s+", " ", text).strip() or None


def fix_letter_spacing(doc, page, tags):
    """Wrap letter-spaced BT..ET blocks in /Span <</ActualText>> and set it on the tag."""
    fixed = 0
    mcid_texts = {}                               # mcid -> list of text|None per BT
    for x in page.get_contents():
        raw = doc.xref_stream(x)
        if not raw:
            continue
        s = raw.decode("latin-1")
        out, pos, changed = [], 0, False
        markers = [(m.start(), int(m.group(1))) for m in re.finditer(r"/MCID\s+(\d+)", s)]
        for m in re.finditer(r"\bBT\b.*?\bET\b", s, re.S):
            t = _spaced_reading_text(m.group(0))
            mc = None
            for p, i in markers:
                if p < m.start():
                    mc = i
            mcid_texts.setdefault(mc, []).append(t)
            if t:
                out.append(s[pos:m.start()])
                out.append(f"/Span <</ActualText <{_utf16_hex(t)}>>> BDC {m.group(0)} EMC")
                pos = m.end()
                changed = True
                fixed += 1
        if changed:
            out.append(s[pos:])
            doc.update_stream(x, "".join(out).encode("latin-1"))
    if fixed and tags.ok and tags.tagged(page):
        for mc, texts in mcid_texts.items():
            if mc is None or not texts or not all(texts):
                continue
            el = tags.elem_for_mcid(page, mc, tags.is_blank(mc))
            if el:
                doc.xref_set_key(el, "ActualText", f"<{_utf16_hex(' '.join(texts))}>")
    return fixed


# ------------------------------------------------------------------ main pipeline
def _page_box(page):
    t, v = page.parent.xref_get_key(page.xref, "MediaBox")
    if t == "array":
        a = [float(n) for n in re.findall(r"-?[\d.]+", v)]
        if len(a) == 4:
            return a
    return [0.0, 0.0, page.rect.width, page.rect.height]


_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


REMOVE_ORIGINAL_NUMBERS = True
MIN_CLUSTER_PAGES = 3        # a page-number template must repeat on >= 3 pages
POS_TOL = 3.0                # pt, same template position (right edge / top edge)


def _digit_lines(page):
    """Lines that consist of exactly one run of 1-4 digits and nothing else.

    Returns [(rect_of_digits, value, font_size)]. Anything ambiguous (digits split over
    several spans, extra words on the line, punctuation) is simply not a candidate.
    """
    out = []
    for b in page.get_text("rawdict")["blocks"]:
        for l in b.get("lines", []):
            spans = [s for s in l["spans"] if "".join(c["c"] for c in s["chars"]).strip()]
            if len(spans) != 1:
                continue
            ch = [c for c in spans[0]["chars"] if c["c"].strip()]
            txt = "".join(c["c"] for c in ch).translate(_AR_DIGITS)
            if not (1 <= len(txt) <= 4 and txt.isascii() and txt.isdigit()):
                continue
            r = fitz.Rect(ch[0]["bbox"])
            for c in ch[1:]:
                r |= fitz.Rect(c["bbox"])
            out.append((r, int(txt), spans[0]["size"]))
    return out


def find_original_numbers(doc, verbose=True):
    """Find the slides' own page numbers - strictly. Returns {page_index: [Rect, ...]}.

    A candidate is deleted ONLY if ALL of these hold (otherwise it is kept, and reported):
      1. its line is nothing but 1-4 digits (no other word, no punctuation);
      2. it sits in the outer band of the page (bottom 20% or top 12%) and is small
         (<= 14 pt and <= 3.5% of the page height);
      3. it belongs to a template: >= MIN_CLUSTER_PAGES pages carry a digit line at the same
         position (same band, same top edge and right edge within POS_TOL pt);
      4. inside the template the values form RUNS: in each run the value minus the page
         number is constant (value = page + offset), so the number counts up exactly with
         the pages. A new run may start anywhere (numbering restarts at each chapter, or
         continues from a different number), but EVERY run must cover >= 2 pages. A value
         that does not continue a run (a lone odd value) rejects the whole template;
      5. nothing else of the page's text touches the number's rectangle.
    """
    cands = []                                   # (page_idx, rect, value, size)
    for p in doc:
        H = p.rect.height
        for r, v, sz in _digit_lines(p):
            band = "bottom" if r.y0 >= 0.80 * H else "top" if r.y1 <= 0.12 * H else None
            if band and sz <= 14 and sz <= 0.035 * H:
                cands.append((p.number, r, v, sz, band))
    clusters = []                                # greedy template clustering by position
    for c in cands:
        for cl in clusters:
            k = cl[0]
            if k[4] == c[4] and abs(k[1].y0 - c[1].y0) <= POS_TOL and abs(k[1].x1 - c[1].x1) <= POS_TOL:
                cl.append(c)
                break
        else:
            clusters.append([c])
    report, accepted = [], []
    for cl in clusters:
        cl.sort(key=lambda c: c[0])
        pages = {c[0] for c in cl}
        where = f"{cl[0][4]}, y={cl[0][1].y0:.0f}, right edge x={cl[0][1].x1:.0f}"
        runs = []                                # runs of constant offset, in page order
        for c in cl:
            off = c[2] - (c[0] + 1)
            if runs and runs[-1][0] == off:
                runs[-1][1].append(c)
            else:
                runs.append((off, [c]))
        desc = "; ".join(f"pages {r[1][0][0] + 1}-{r[1][-1][0] + 1} = {r[1][0][2]}..{r[1][-1][2]}"
                         for r in runs)
        if len(pages) != len(cl):
            report.append(f"REJECT template ({where}): two digit lines on one page")
        elif len(cl) < MIN_CLUSTER_PAGES:
            report.append(f"KEEP   template ({where}): only {len(cl)} page(s), pages {sorted(p + 1 for p in pages)}")
        elif any(len(r[1]) < 2 for r in runs):
            lone = [r[1][0][0] + 1 for r in runs if len(r[1]) < 2]
            report.append(f"REJECT template ({where}): value on page(s) {lone} does not continue "
                          f"a counting run [{desc}]")
        else:
            accepted.append((cl, desc, where))
    result = {}
    for cl, desc, where in accepted:
        ok = 0
        for pi, r, v, sz, band in cl:
            page = doc[pi]
            words = page.get_text("words", clip=fitz.Rect(r.x0 - 1, r.y0 - 1, r.x1 + 1, r.y1 + 1))
            if len(words) != 1:                  # rule 5
                report.append(f"KEEP   page {pi + 1}: other text touches the number")
                continue
            result.setdefault(pi, []).append(r)
            ok += 1
        report.append(f"REMOVE template ({where}): {ok} pages [{desc}]")
    if verbose:
        print("original page numbers:" if cands else "original page numbers: none found")
        for line in report:
            print("  " + line)
    return result


def _key(r):
    return tuple(round(v, 1) for v in r)


def _underlines(page, rects):
    """Thin horizontal lines that belong to the number itself (an underlined number).

    Strict: height <= 2pt, at least half the number's width, and entirely inside the
    number's own rectangle (+1pt). Anything else is not touched.
    """
    out = []
    for d in page.get_drawings():
        dr = fitz.Rect(d["rect"])
        for r in rects:
            box = fitz.Rect(r.x0 - 1, r.y0 - 1, r.x1 + 1, r.y1 + 1)
            if dr.height <= 2.0 and dr.width >= 0.5 * r.width and box.contains(dr):
                out.append(dr)
                break
    return out


def remove_original_number(page, rects):
    """Delete exactly the page numbers (and their underline, if any); prove nothing else changed."""
    from collections import Counter
    before = Counter(w[4] for w in page.get_text("words"))
    lines_before = Counter(_key(d["rect"]) for d in page.get_drawings())
    under_rects = _underlines(page, rects)
    under = [_key(u) for u in under_rects]
    for r in rects:
        box = fitz.Rect(r)
        for u in under_rects:                    # widen just enough to fully cover its underline
            if fitz.Rect(r.x0 - 1, r.y0 - 1, r.x1 + 1, r.y1 + 1).contains(u):
                box |= fitz.Rect(u.x0 - 0.3, u.y0 - 0.3, u.x1 + 0.3, u.y1 + 0.3)
        page.add_redact_annot(box, fill=False)
    page.apply_redactions(
        images=fitz.PDF_REDACT_IMAGE_NONE,
        graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED if under else fitz.PDF_REDACT_LINE_ART_NONE)
    after = Counter(w[4] for w in page.get_text("words"))
    lines_after = Counter(_key(d["rect"]) for d in page.get_drawings())
    gone = before - after
    gone_lines = lines_before - lines_after
    if (sum(gone.values()) != len(rects) or after - before
            or gone_lines != Counter(under) or lines_after - lines_before):
        raise RuntimeError(f"page {page.number + 1}: removal touched more than the page number "
                           f"(words {dict(gone)}, lines {dict(gone_lines)}) - aborted, no file written")
    return len(rects)


BOLD_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\arialbd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
]
_GLYPHS = {}


def _glyph_font():
    """Bold TTF whose digit outlines are drawn as vector paths (not text)."""
    if "f" not in _GLYPHS:
        _GLYPHS["f"] = None
        try:
            from fontTools.ttLib import TTFont
            for p in BOLD_FONT_CANDIDATES:
                if os.path.exists(p):
                    _GLYPHS["f"] = TTFont(p)
                    break
        except ImportError:
            print("WARNING: fonttools missing (pip install fonttools) - no visible numbers drawn")
    return _GLYPHS["f"]


def _digits_ops(label, size, x, y, align_w=None):
    """PDF path operators that draw `label` as filled outlines; returns (ops, width)."""
    from fontTools.pens.basePen import BasePen
    f = _glyph_font()
    gs, cmap, hmtx = f.getGlyphSet(), f.getBestCmap(), f["hmtx"]
    sc = size / f["head"].unitsPerEm
    width = sum(hmtx[cmap[ord(c)]][0] for c in label) * sc

    class Pen(BasePen):
        def __init__(self, ox):
            super().__init__(gs)
            self.o, self.ox = [], ox

        def _p(self, pt):
            return f"{self.ox + pt[0] * sc:.3f} {y + pt[1] * sc:.3f}"

        def _moveTo(self, pt): self.o.append(self._p(pt) + " m")
        def _lineTo(self, pt): self.o.append(self._p(pt) + " l")
        def _curveToOne(self, a, b, c): self.o.append(" ".join(map(self._p, (a, b, c))) + " c")
        def _closePath(self): self.o.append("h")

    ops, ox = [], x
    for c in label:
        g = cmap[ord(c)]
        pen = Pen(ox)
        gs[g].draw(pen)
        ops += pen.o
        ox += hmtx[g][0] * sc
    return " ".join(ops), width


def process(input_pdf):
    base, _ = os.path.splitext(input_pdf)
    output = base + "_numbered.pdf"
    setup_tesseract()
    doc = fitz.open(input_pdf)
    has_tree = doc.xref_get_key(doc.pdf_catalog(), "StructTreeRoot")[0] != "null"
    tags = Tags(doc)
    if has_tree and not tags.usable(doc):
        strip_tags(doc)                           # unusual tree
        tags = Tags(doc)
    ocr_pages = spaced_total = removed = 0
    orig_nums = find_original_numbers(doc) if REMOVE_ORIGINAL_NUMBERS else {}

    for page in doc:
        n = page.number + 1
        if page.number in orig_nums:
            removed += remove_original_number(page, orig_nums[page.number])
        spaced_total += fix_letter_spacing(doc, page, tags)
        page.wrap_contents()                      # q ... Q around the original
        page.insert_font(fontname="helv")
        page.insert_font(fontname="hebo")
        tagged = tags.tagged(page)

        # 1. OCR - image-only pages only
        ocr_streams = []
        if len(page.get_text().strip()) < MIN_TEXT_CHARS and page.get_images():
            regions = ocr_lines(page)
            if regions:
                before = set(page.get_contents())
                write_invisible(page, regions)
                ocr_streams = [x for x in page.get_contents() if x not in before]
                ocr_pages += 1
        original = [x for x in page.get_contents() if x not in ocr_streams]

        # 2. MCIDs (tagged pages only)
        h = o = f = None
        if tagged:
            mc = tags.next_mcid(page)
            h = mc
            o = mc + 1 if ocr_streams else None
            f = mc + 2 if ocr_streams else mc + 1

        # 3. streams
        x0, y0, x1, y1 = _page_box(page)
        W = x1 - x0
        label = str(n)
        tl = fitz.get_text_length(label, fontname="hebo", fontsize=NUM_SIZE)
        px = {"left": x0 + MARGIN, "center": x0 + (W - tl) / 2,
              "right": x1 - MARGIN - tl}[NUM_ALIGN]
        top_y, bot_y = y1 - MARGIN - NUM_SIZE, y0 + MARGIN

        def txt(y, mode, font):
            return f"q BT /{font} {NUM_SIZE} Tf {mode} Tr {px:.2f} {y:.2f} Td ({_esc(label)}) Tj ET Q"

        head_body = txt(top_y, 3, "helv")
        foot_body = txt(bot_y, 3, "helv")
        head = (f"/P <</MCID {h}>> BDC {head_body} EMC" if tagged else head_body).encode("latin-1")
        foot = (f"/P <</MCID {f}>> BDC {foot_body} EMC" if tagged else foot_body).encode("latin-1")

        # 4. final order
        order = [_new_stream(doc, head)] + original
        if ocr_streams:
            op = f"/P <</MCID {o}>> BDC".encode() if tagged else b"q"
            cl = b"EMC" if tagged else b"Q"
            order += [_new_stream(doc, op)] + ocr_streams + [_new_stream(doc, cl)]
        order += [_new_stream(doc, foot)]
        # Visible numbers for sighted readers: drawn LAST (never hidden under the page
        # image) as vector outlines inside /Artifact. They are not text, so no extractor
        # or reader reads them -> the number is read exactly twice (header, footer).
        if _glyph_font() is not None:
            o1, w1 = _digits_ops(label, NUM_SIZE, 0, 0)
            px2 = {"left": x0 + MARGIN, "center": x0 + (W - w1) / 2, "right": x1 - MARGIN - w1}[NUM_ALIGN]
            a, _ = _digits_ops(label, NUM_SIZE, px2, top_y)
            b, _ = _digits_ops(label, NUM_SIZE, px2, bot_y)
            vis = f"/Artifact BMC q 0 g {a} f {b} f Q EMC".encode("latin-1")
            order.append(_new_stream(doc, vis))
        _set_contents(doc, page, order)

        # 5. tag tree
        if tagged:
            specs = [(h, "first")]
            if o is not None:
                specs.append((o, "last"))
            specs.append((f, "last"))
            tags.add(page, specs)

    doc.save(output, garbage=3, deflate=True)
    doc.close()
    print(f"saved {output} | OCR'd pages: {ocr_pages} | letter-spaced blocks fixed: "
          f"{spaced_total} | original slide numbers removed: {removed}")
    return output


def verify(pdf):
    doc = fitz.open(pdf)
    bad = []
    for p in doc:
        lines = [l.strip() for l in p.get_text().splitlines() if l.strip()]
        n = str(p.number + 1)
        # number first, number last, and nowhere else as a standalone line
        if not (len(lines) >= 2 and lines[0] == n and lines[-1] == n and lines.count(n) == 2):
            bad.append(p.number + 1)
    print("verify:", "OK - all %d pages" % len(doc) if not bad else f"FAILED pages {bad}")
    return not bad


if __name__ == "__main__":
    INPUT_FILE = "dd.pdf"          # <- your PDF name here
    if len(sys.argv) > 1:
        INPUT_FILE = sys.argv[1]
    final = process(INPUT_FILE)    # numbers, OCR of image-only pages, spaced titles
    verify(final)
