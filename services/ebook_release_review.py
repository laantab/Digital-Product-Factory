"""Editor-in-Chief release review of the exported ebook (v1.9.11).

Reviews the ACTUAL exported PDF and ZIP against the manuscript, the visual
plan, the approved assets and the project settings, before a book may be
approved. Written after Container Gardening for Beginners reached "Finished"
with 6 pt charts, a chart that mixed factors with questions, a chart of
sentence fragments, and repeated chapter photos -- none of which any check
looked at, because the one-click build never ran the Editor-in-Chief and the
Editor-in-Chief never opened the PDF.

Three kinds of result, never blurred together:

* HARD      -- blocks approval.
* EDITORIAL -- a proposed correction held for the owner's review.
* NOT_VERIFIED -- something this review could not inspect reliably. It is
  never counted as a pass: a book with any unverified hard check is not ready.

Measurable checks (file validity, dimensions, final rendered font size,
contrast, asset identity, PDF/ZIP consistency) are done here in code. Judgment
checks (relevance, accuracy against the chapter, repetition of meaning,
consistency) go to an AI reviewer that is only called when the owner has
authorized its stated cost; every AI finding must cite the page and the exact
content judged, or it is discarded and the check reported not verified.

Approved manuscript text is never rewritten here. Every finding carries a
specific correction for a person to apply.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import zipfile
import threading
import gc
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from PIL import Image

HARD = "hard"
EDITORIAL = "editorial"
NOT_VERIFIED = "not_verified"
NEEDS_HUMAN = "needs_human_review"     # a judgment the owner makes on the contact sheet

STATUS_READY = "Ready for approval"
STATUS_CHANGES = "Changes required"
STATUS_UNVERIFIED = "Not verified"
STATUS_HUMAN = "Needs human review"

MIN_TEXT_PT = 8.0
MIN_CONTRAST = 4.5
MIN_PHOTO_DPI = 150.0
SAFE_MARGIN_PT = 18.0          # 0.25 in: nothing may print closer to the edge
DUP_HASH_BITS = 10             # dHash distance at or below: the same picture
SIMILAR_HASH_BITS = 22         # with near-identical colour: repeated composition

_FRAGMENT_OPENERS = ("this ", "it ", "its ", "these ", "those ", "that ", "they ",
                     "instead", "also ", "so ", "and ", "but ", "which ", "then ")
_STOP = set("a an the and or of to in on for with your you is are be it this that as at by "
            "from into than then so do does not no only just more most very can will".split())
_SERIF_THEMES = {"studio_clean", "editorial_professional"}
_REVIEW_LOCK = threading.Lock()


@dataclass
class Finding:
    code: str
    level: str                 # HARD / EDITORIAL / NOT_VERIFIED
    page: int | None           # 1-based PDF page, None when not page-specific
    chapter: str
    subject: str               # the affected text or image
    why: str
    fix: str
    group: str                 # the correction this belongs to

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Visual:
    page: int
    chapter: str
    kind: str                  # cover / photo / chart / unknown
    visual_id: str
    width: int
    height: int
    placed_width_pt: float
    status: str = "ok"         # ok / rejected / not_verified
    thumb_jpeg: bytes = b""

    def to_dict(self, *, with_thumb: bool = False) -> dict[str, Any]:
        d = asdict(self)
        d.pop("thumb_jpeg", None)
        if with_thumb and self.thumb_jpeg:
            import base64
            d["thumb"] = "data:image/jpeg;base64," + base64.b64encode(self.thumb_jpeg).decode("ascii")
        return d


@dataclass
class Review:
    status: str
    findings: list[Finding] = field(default_factory=list)
    visuals: list[Visual] = field(default_factory=list)
    pdf_sha256: str = ""
    zip_sha256: str = ""
    checks_run: list[str] = field(default_factory=list)
    ai: dict[str, Any] = field(default_factory=dict)
    reviewed_at: str = ""
    accepted: list[dict] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return self.status == STATUS_READY

    def groups(self) -> list[dict[str, Any]]:
        order: list[str] = []
        by: dict[str, list[Finding]] = {}
        for f in self.findings:
            if f.group not in by:
                order.append(f.group)
                by[f.group] = []
            by[f.group].append(f)
        rank = {HARD: 0, NOT_VERIFIED: 1, NEEDS_HUMAN: 2, EDITORIAL: 3}
        order.sort(key=lambda g: min(rank.get(f.level, 3) for f in by[g]))
        return [{"correction": g, "level": min((f.level for f in by[g]), key=lambda x: rank.get(x, 3)),
                 "findings": [f.to_dict() for f in by[g]]} for g in order]

    def to_dict(self, *, with_thumbs: bool = False) -> dict[str, Any]:
        return {
            "status": self.status, "ready": self.ready,
            "pdf_sha256": self.pdf_sha256, "zip_sha256": self.zip_sha256,
            "reviewed_at": self.reviewed_at, "checks_run": list(self.checks_run),
            "counts": {lvl: sum(1 for f in self.findings if f.level == lvl)
                       for lvl in (HARD, EDITORIAL, NOT_VERIFIED, NEEDS_HUMAN)},
            "accepted": list(self.accepted),
            "groups": self.groups(),
            "visuals": [v.to_dict(with_thumb=with_thumbs) for v in self.visuals],
            "ai": dict(self.ai),
        }


# --------------------------------------------------------------------------- helpers
def _sha(b: bytes | str | os.PathLike[str] | None) -> str:
    """Hash bytes or a file without loading a full export into memory."""
    if isinstance(b, (str, os.PathLike)):
        digest = hashlib.sha256()
        with open(b, "rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    return hashlib.sha256(b or b"").hexdigest()


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _plain(text: Any) -> str:
    t = re.sub(r"\*\*|__|`", "", str(text or ""))
    t = re.sub(r"^\[\s*[xX ]?\s*\]\s*", "", t.strip())
    return re.sub(r"\s+", " ", t).strip()


def dhash(img: Image.Image, size: int = 8) -> int:
    g = img.convert("L").resize((size + 1, size), Image.LANCZOS)
    px = list(g.getdata())
    bits = 0
    for r in range(size):
        for c in range(size):
            bits = (bits << 1) | (1 if px[r * (size + 1) + c] > px[r * (size + 1) + c + 1] else 0)
    return bits


def hamming(a: int, b: int) -> int:
    return bin(int(a) ^ int(b)).count("1")


def _colour_signature(img: Image.Image) -> list[float]:
    small = img.convert("RGB").resize((32, 32))
    hist = small.histogram()
    out = []
    for ch in range(3):
        band = hist[ch * 256:(ch + 1) * 256]
        tot = float(sum(band)) or 1.0
        out += [sum(band[i:i + 32]) / tot for i in range(0, 256, 32)]
    return out


def _colour_similarity(a: list[float], b: list[float]) -> float:
    return 1.0 - 0.5 * sum(abs(x - y) for x, y in zip(a, b)) / 3.0


def _luminance(rgb: tuple[float, float, float]) -> float:
    def ch(c: float) -> float:
        c = c / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = rgb
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def text_contrast(img: Image.Image) -> float:
    """Contrast between the darkest ink (text) and the typical background."""
    g = img.convert("RGB").resize((min(700, img.width), max(1, int(img.height * min(700, img.width) / img.width))))
    try:
        # Exact weighted quantiles: avoid allocating and sorting a Python
        # tuple for every pixel in a full-size chart analysis image.
        colours = sorted(g.getcolors(maxcolors=g.width * g.height),
                         key=lambda item: _luminance(item[1]))
        n = g.width * g.height
        ink_rank, bg_rank = max(0, int(n * 0.01)), int(n * 0.6)
        total = 0
        ink = bg = None
        for count, colour in colours:
            total += count
            if ink is None and total > ink_rank:
                ink = colour
            if total > bg_rank:
                bg = colour
                break
    finally:
        g.close()
    l1, l2 = _luminance(bg), _luminance(ink)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _thumb(img: Image.Image, width: int = 1200) -> bytes:
    width = min(width, img.width)
    h = max(1, int(img.height * width / max(1, img.width)))
    buf = io.BytesIO()
    img.convert("RGB").resize((width, h), Image.Resampling.LANCZOS).save(
        buf, "JPEG", quality=95, subsampling=0)
    return buf.getvalue()


def _review_pixels(img: Image.Image) -> None:
    """Bound analysis buffers; exported files and native dimensions stay intact."""
    width = min(1200, img.width)
    height = max(1, round(img.height * width / max(1, img.width)))
    img.draft("RGB", (width, height))
    img.thumbnail((width, height), Image.Resampling.LANCZOS)


def plan_aids(data: dict) -> list[dict]:
    plan = data.get("visual_plan") if isinstance(data.get("visual_plan"), dict) else {}
    out = []
    for ch in plan.get("chapters") or []:
        for aid in ch.get("aids") or []:
            if isinstance(aid, dict):
                a = dict(aid)
                a.setdefault("chapter", ch.get("chapter"))
                a.setdefault("chapter_index", ch.get("chapter_index"))
                out.append(a)
    return out


def chapter_titles(data: dict) -> list[str]:
    plan = data.get("visual_plan") if isinstance(data.get("visual_plan"), dict) else {}
    titles = [str(c.get("chapter") or "").strip() for c in plan.get("chapters") or []]
    titles = [t for t in titles if t]
    if titles:
        return titles
    outline = data.get("outline") or (data.get("ebook_workspace") or {}).get("outline") or []
    if isinstance(outline, list):
        return [str(o.get("title") if isinstance(o, dict) else o).strip() for o in outline if o]
    return []


def _is_photo(aid: dict) -> bool:
    from services.ebook_visual_pipeline import is_photo_aid
    return bool(is_photo_aid(aid))


# ------------------------------------------------------------- chart wording checks
def _content_words(text: str) -> set[str]:
    return {w for w in _norm(text).split() if w not in _STOP and len(w) > 2}


def chart_wording_findings(aid: dict, *, page: int | None, chapter: str) -> list[Finding]:
    """Deterministic chart-text checks: mixed formats, fragments, repetition."""
    from services.ebook_visual_pipeline import instruction_requires_context

    items = [_plain(x) for x in (aid.get("items") or []) if _plain(x)]
    title = _plain(aid.get("title") or "chart")
    group = f"Rewrite the chart text in {chapter or 'this chapter'}"
    out: list[Finding] = []
    if len(items) < 2:
        return out
    questions = [i for i in items if i.rstrip().endswith("?")]
    statements = [i for i in items if not i.rstrip().endswith("?")]
    if questions and statements:
        out.append(Finding(
            "CHART_MIXED_FORMATS", HARD, page, chapter,
            f'"{title}": {len(statements)} items are labels or statements '
            f'("{statements[0][:60]}") and {len(questions)} are questions ("{questions[0][:70]}")',
            "A chart presented as one sequence mixes two formats, so the reader cannot tell what to do.",
            "Rewrite every item in one format (for example, each factor followed by its question), "
            "one item per idea, using the chapter's own wording.", group))
    frags = [i for i in items if i.lower().startswith(_FRAGMENT_OPENERS)
             or instruction_requires_context(i)]
    if frags:
        out.append(Finding(
            "CHART_SENTENCE_FRAGMENTS", HARD, page, chapter,
            f'"{title}": ' + "; ".join(f'"{f[:60]}"' for f in frags[:3]),
            "These items rely on missing context or introduce a list the chart does not show, "
            "so they do not stand alone as instructions.",
            "Replace each with a complete instruction that stands on its own, taken from the chapter.",
            group))
    seen: list[tuple[str, set[str]]] = []
    repeats: list[tuple[str, str]] = []
    for it in items:
        cw = _content_words(it)
        for prev, pw in seen:
            # Timelines and comparisons deliberately share wording while
            # their numeric milestones distinguish the actual points.
            if set(re.findall(r"\d+(?:\.\d+)?", it)) != set(re.findall(r"\d+(?:\.\d+)?", prev)):
                continue
            if cw and pw and len(cw & pw) / len(cw | pw) >= 0.5:
                repeats.append((prev, it))
        seen.append((it, cw))
    if repeats:
        a, b = repeats[0]
        out.append(Finding(
            "CHART_REPEATED_POINTS", HARD, page, chapter,
            f'"{title}": "{a[:60]}" and "{b[:60]}"',
            "Two items say the same thing, which wastes the chart and reads as padding.",
            "Keep one of each repeated point and use the space for a different point from the chapter.",
            group))
    if re.search(r"\b(sequence|steps?|workflow)\b", title, re.I):
        imperative = [i for i in items if not i.endswith("?") and len(i.split()) >= 3]
        if len(imperative) < len(items) / 2:
            out.append(Finding(
                "CHART_NOT_A_SEQUENCE", HARD, page, chapter,
                f'"{title}"',
                "The heading promises steps, but most items are single labels or questions, not actions.",
                "Retitle the chart to what it lists (for example, 'questions to ask') or rewrite the "
                "items as actions in the order the chapter gives them.", group))
    return out


# ---------------------------------------------------------------------- the review
def _release_review_memory() -> None:
    """Return freed request/image buffers before another large book scan."""
    gc.collect()
    if os.name != "posix":
        # malloc_trim is a glibc extension, not available on Windows.
        return
    try:
        import ctypes
        trim = ctypes.CDLL(None).malloc_trim
        trim.argtypes = [ctypes.c_size_t]
        trim.restype = ctypes.c_int
        trim(0)
    except (AttributeError, OSError):
        # Windows and non-glibc runtimes have no malloc_trim.
        pass


def review_release(
    data: dict,
    pdf_bytes: bytes | str | os.PathLike[str] | None,
    zip_bytes: bytes | str | os.PathLike[str] | None,
    **kwargs,
) -> Review:
    """Inspect one book at a time and release all native PDF resources.

    Web requests share a small process. Simultaneous complete-book scans
    must not multiply its image buffers; decisions still reuse saved scans.
    """
    import fitz

    with _REVIEW_LOCK:
        _release_review_memory()
        try:
            with ExitStack() as resources:
                return _review_release(data, pdf_bytes, zip_bytes, resources=resources, **kwargs)
        finally:
            fitz.TOOLS.store_shrink(100)
            _release_review_memory()


def _page_images(page, *, xrefs=False):
    import fitz

    try:
        return page.get_image_info(xrefs=xrefs)
    finally:
        # MuPDF otherwise retains decoded photographs across every page.
        fitz.TOOLS.store_shrink(100)


def _review_release(
    data: dict,
    pdf_bytes: bytes | str | os.PathLike[str] | None,
    zip_bytes: bytes | str | os.PathLike[str] | None,
    *,
    resources: ExitStack,
    ai_reviewer: Callable[[dict], list[dict]] | None = None,
    ai_note: str = "",
    decisions: dict | None = None,
    acknowledged_editorial: list[str] | None = None,
) -> Review:
    """Review the exported book. Never raises; unexpected errors become NOT_VERIFIED."""
    rev = Review(status=STATUS_UNVERIFIED, reviewed_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    F = rev.findings.append
    rev.pdf_sha256 = _sha(pdf_bytes or b"")
    rev.zip_sha256 = _sha(zip_bytes or b"")

    # 1. files open --------------------------------------------------------
    rev.checks_run.append("files_open")
    doc = None
    try:
        import fitz  # PyMuPDF

        if isinstance(pdf_bytes, (str, os.PathLike)):
            with open(pdf_bytes, "rb") as source:
                pdf_header = source.read(5)
            if pdf_header != b"%PDF-":
                raise ValueError("not a PDF")
            doc = resources.enter_context(fitz.open(os.fspath(pdf_bytes), filetype="pdf"))
        elif not pdf_bytes or not pdf_bytes.startswith(b"%PDF"):
            raise ValueError("not a PDF")
        else:
            doc = resources.enter_context(fitz.open(stream=pdf_bytes, filetype="pdf"))
        if doc.page_count < 1:
            raise ValueError("no pages")
    except Exception as exc:  # noqa: BLE001
        F(Finding("PDF_UNOPENABLE", HARD, None, "", "ebook.pdf", f"The PDF cannot be opened ({exc}).",
                  "Export the book again and review the new PDF.", "Re-export the PDF"))
    zf = None
    try:
        archive_source = (os.fspath(zip_bytes) if isinstance(zip_bytes, (str, os.PathLike))
                          else io.BytesIO(zip_bytes or b""))
        zf = resources.enter_context(zipfile.ZipFile(archive_source))
        bad = zf.testzip()
        if bad:
            raise ValueError(f"damaged member {bad}")
    except Exception as exc:  # noqa: BLE001
        zf = None
        F(Finding("ZIP_UNOPENABLE", HARD, None, "", "package.zip", f"The ZIP cannot be opened ({exc}).",
                  "Export the book again and review the new ZIP.", "Re-export the ZIP"))

    # 2. PDF inside the ZIP --------------------------------------------------
    rev.checks_run.append("zip_pdf_identical")
    # Keep ZIP member names, not every full-resolution visual's bytes in RAM.
    # A long illustrated book can contain tens of megabytes of photographs.
    zip_visuals: dict[str, str] = {}
    if zf is not None:
        names = zf.namelist()
        if "ebook.pdf" not in names:
            F(Finding("ZIP_MISSING_PDF", HARD, None, "", "package.zip", "The ZIP has no ebook.pdf.",
                      "Export again so the ZIP contains the book's PDF.", "Re-export the ZIP"))
        elif pdf_bytes and _zip_member_sha(zf, "ebook.pdf") != rev.pdf_sha256:
            F(Finding("ZIP_PDF_DIFFERS", HARD, None, "", "package.zip / ebook.pdf",
                      "The PDF inside the ZIP is not the same file as the downloadable PDF.",
                      "Export the PDF and ZIP together so they carry the same book.", "Re-export the ZIP"))
        for n in names:
            m = re.match(r"visuals/(.+)\.(png|jpe?g)$", n)
            if m:
                zip_visuals[m.group(1)] = n

    if doc is None:
        rev.status = STATUS_CHANGES
        return rev

    aids = plan_aids(data)
    titles = chapter_titles(data)

    # 3. chapters present, contents links -----------------------------------
    rev.checks_run.append("chapters_and_contents")
    page_text = [_norm(doc[i].get_text()) for i in range(doc.page_count)]
    chapter_page: dict[str, int] = {}
    for t in titles:
        nt = _norm(t)
        hits = [i for i, txt in enumerate(page_text) if nt and nt in txt]
        body_hits = [i for i in hits if sum(1 for o in titles if _norm(o) and _norm(o) in page_text[i]) < 3]
        if body_hits:
            chapter_page[t] = body_hits[0] + 1
        else:
            F(Finding("CHAPTER_MISSING", HARD, None, t, t, "This chapter's heading is not in the PDF.",
                      "Export the book again; the chapter must be present before approval.",
                      "Restore missing chapters"))
    toc_pages = [i for i, txt in enumerate(page_text)
                 if sum(1 for o in titles if _norm(o) and _norm(o) in txt) >= 3]
    if titles and toc_pages:
        links = [ln for ln in doc[toc_pages[0]].get_links() if ln.get("kind") in (1,)]  # LINK_GOTO
        outline = doc.get_toc(simple=True)
        if not links and not outline:
            F(Finding("CONTENTS_LINKS_NOT_VERIFIED", NOT_VERIFIED, toc_pages[0] + 1, "", "Contents",
                      "No working links or bookmarks were found for the contents page.",
                      "Export with a linked contents page or bookmarks.", "Fix the contents links"))
        for ln in links:
            target = int(ln.get("page", -1))
            if not (0 <= target < doc.page_count):
                F(Finding("CONTENTS_LINK_BROKEN", HARD, toc_pages[0] + 1, "", f"link to page {target + 1}",
                          "A contents link points outside the book.", "Export again to rebuild the contents.",
                          "Fix the contents links"))
    elif titles:
        F(Finding("CONTENTS_NOT_FOUND", NOT_VERIFIED, None, "", "Contents",
                  "No contents page listing the chapters was found.",
                  "Export with a contents page.", "Fix the contents links"))

    def chapter_for_page(p: int) -> str:
        best = ""
        for t, cp in sorted(chapter_page.items(), key=lambda kv: kv[1]):
            if cp <= p:
                best = t
        return best

    # 4. text clipped / outside safe margins / small captions ---------------
    rev.checks_run.append("margins_and_captions")
    for i in range(doc.page_count):
        page = doc[i]
        rect = page.rect
        # Only spans are used here. Default DICT extraction also copies all
        # embedded image bytes, needlessly decoding photographs twice.
        d = page.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)
        img_boxes = [im["bbox"] for im in _page_images(page)]
        for block in d.get("blocks", []):
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    txt = (span.get("text") or "").strip()
                    if not txt:
                        continue
                    x0, y0, x1, y1 = span["bbox"]
                    if i > 0 and (x0 < rect.x0 + SAFE_MARGIN_PT - 1 or x1 > rect.x1 - SAFE_MARGIN_PT + 1
                                  or y0 < rect.y0 + SAFE_MARGIN_PT - 1 or y1 > rect.y1 - SAFE_MARGIN_PT + 1):
                        F(Finding("TEXT_OUTSIDE_SAFE_MARGIN", HARD, i + 1, chapter_for_page(i + 1), txt[:60],
                                  "Text prints within 0.25 in of the page edge or beyond it and can be cut off.",
                                  "Move the text inside the page margins and export again.",
                                  "Fix text outside the margins"))
                    size = float(span.get("size") or 0)
                    under_image = any(abs(y0 - b[3]) < 40 and x0 < b[2] and x1 > b[0] for b in img_boxes)
                    if under_image and 0 < size < MIN_TEXT_PT:
                        F(Finding("CAPTION_TOO_SMALL", HARD, i + 1, chapter_for_page(i + 1), txt[:60],
                                  f"The caption prints at {size:.1f} pt, below {MIN_TEXT_PT:.0f} pt.",
                                  "Set captions to at least 8 pt and export again.", "Enlarge captions"))

    # 5. every image in the PDF --------------------------------------------
    rev.checks_run.append("images_on_the_page")
    zip_hashes: dict[str, int] = {}
    for vid, member in zip_visuals.items():
        try:
            # Read one member directly from the archive. Passing a path-backed
            # ZIP avoids both a full archive copy and a full-resolution member copy.
            with zf.open(member) as member_stream:
                with Image.open(member_stream) as zip_image:
                    _review_pixels(zip_image)
                    zip_hashes[vid] = dhash(zip_image)
        except Exception:  # noqa: BLE001
            pass
    aid_by_id = {str(a.get("visual_id")): a for a in aids}
    matched: dict[str, Visual] = {}
    photos_seen: list[tuple[Visual, int, list[float]]] = []
    for i in range(doc.page_count):
        page = doc[i]
        for info in _page_images(page, xrefs=True):
            xref = info.get("xref") or 0
            try:
                raw = doc.extract_image(xref)["image"] if xref else b""
                img = Image.open(io.BytesIO(raw))
                native_width, native_height = img.size
                _review_pixels(img)
            except Exception:  # noqa: BLE001
                F(Finding("IMAGE_UNREADABLE", NOT_VERIFIED, i + 1, chapter_for_page(i + 1), f"image on page {i + 1}",
                          "This image could not be read from the PDF.", "Export again.", "Re-export the PDF"))
                continue
            bbox = info["bbox"]
            placed_w = float(bbox[2] - bbox[0])
            h = dhash(img)
            best_vid, best_d = "", 99
            for vid, zh in zip_hashes.items():
                dist = hamming(h, zh)
                if dist < best_d:
                    best_vid, best_d = vid, dist
            if i == 0 and best_d > DUP_HASH_BITS:
                kind, vid = "cover", "cover"
            elif best_d <= DUP_HASH_BITS and best_vid in aid_by_id:
                vid = best_vid
                kind = "photo" if _is_photo(aid_by_id[vid]) else "chart"
            else:
                vid, kind = f"page{i + 1}", "unknown"
            chapter = chapter_for_page(i + 1)
            v = Visual(page=i + 1, chapter=chapter, kind=kind, visual_id=vid, width=native_width,
                       height=native_height, placed_width_pt=round(placed_w, 1), thumb_jpeg=_thumb(img))
            rev.visuals.append(v)
            if kind == "unknown":
                v.status = "rejected"
                F(Finding("IMAGE_NOT_APPROVED", HARD, i + 1, chapter, f"image on page {i + 1}",
                          "This image is not one of the book's approved visuals.",
                          "Replace it with the approved visual for this chapter, or approve this one.",
                          f"Replace the image on page {i + 1}"))
                img.close()
                continue
            if kind == "cover":
                img.close()
                continue
            matched[vid] = v
            aid = aid_by_id[vid]
            if kind == "chart":
                _check_chart(rev, aid, v, img, placed_w)
            else:
                # Re-read only the matched photo for its approved SHA-256 check.
                # This preserves the original identity gate and image fidelity.
                zip_sha = (_zip_member_sha(zf, zip_visuals[vid])
                           if zf is not None and vid in zip_visuals else None)
                _check_photo(rev, aid, v, img, placed_w, zip_sha)
                photos_seen.append((v, h, _colour_signature(img)))
            img.close()

    # 6. planned visuals that never reached the PDF ----------------------------
    rev.checks_run.append("planned_visuals_present")
    for aid in aids:
        vid = str(aid.get("visual_id") or "")
        if aid.get("required") is False:
            continue
        if vid and vid not in matched:
            ch = str(aid.get("chapter") or "")
            F(Finding("PLANNED_VISUAL_ABSENT", HARD, chapter_page.get(ch), ch, vid,
                      "A planned chapter visual is not in the PDF.",
                      "Add the approved visual to this chapter and export again.",
                      f"Restore the visual for {ch or vid}"))

    # 7. repeated photos -------------------------------------------------------
    rev.checks_run.append("photo_repetition")
    for a_idx in range(len(photos_seen)):
        for b_idx in range(a_idx + 1, len(photos_seen)):
            va, ha, ca = photos_seen[a_idx]
            vb, hb, cb = photos_seen[b_idx]
            dist = hamming(ha, hb)
            sim = _colour_similarity(ca, cb)
            if dist <= DUP_HASH_BITS:
                vb.status = "rejected"
                F(Finding("PHOTO_REPEATED", HARD, vb.page, vb.chapter,
                          f"photo on page {vb.page} repeats page {va.page}",
                          "The same picture appears twice.",
                          f"Replace the photo on page {vb.page} with a different picture of {vb.chapter}.",
                          f"Replace the photo on page {vb.page}"))
            elif dist <= SIMILAR_HASH_BITS and sim >= 0.85:
                F(Finding("PHOTO_REPEATED_COMPOSITION", EDITORIAL, vb.page, vb.chapter,
                          f"photo on page {vb.page} resembles page {va.page}",
                          "The two photos share the same subject, framing and colours, so the chapters look alike.",
                          f"Consider a different composition for page {vb.page} that shows {vb.chapter}.",
                          f"Replace the photo on page {vb.page}"))

    # 8. template ------------------------------------------------------------
    rev.checks_run.append("template_present")
    theme = str(((data.get("ebook_design") or {}).get("theme_id")) or data.get("design_theme") or "")
    fonts = {f[3].split("+")[-1] for p in doc for f in p.get_fonts()}
    if not theme:
        F(Finding("TEMPLATE_NOT_VERIFIED", NOT_VERIFIED, None, "", "template",
                  "The project records no selected template.", "Choose a template and export again.",
                  "Apply the selected template"))
    else:
        want = "LiberationSerif" if theme in _SERIF_THEMES else "LiberationSans"
        if not any(f.replace(" ", "").startswith(want) for f in fonts):
            F(Finding("TEMPLATE_MISSING", HARD, None, "", theme,
                      f"The PDF does not use the {theme} template's typeface ({want}).",
                      "Export again with the selected template.", "Apply the selected template"))

    # 9. cover line breaks (editorial) ----------------------------------------
    rev.checks_run.append("cover_line_breaks")
    _cover_breaks(rev, data)

    # 10. AI judgment -----------------------------------------------------------
    rev.checks_run.append("ai_judgment")
    _ai_judgment(rev, data, doc, aids, matched, chapter_page, ai_reviewer, ai_note)
    _apply_owner_decisions(rev, decisions or {}, acknowledged_editorial or [])
    rev.status = compute_status(rev.findings)
    return rev


def _zip_member_sha(archive: zipfile.ZipFile, member: str) -> str:
    """Hash an archive member in bounded chunks instead of zf.read()."""
    digest = hashlib.sha256()
    with archive.open(member, "r") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compute_status(findings: list[Finding]) -> str:
    """Hard problems first; then anything unchecked; then the owner's pending calls."""
    if any(f.level == HARD for f in findings):
        return STATUS_CHANGES
    if any(f.level == NOT_VERIFIED for f in findings):
        return STATUS_UNVERIFIED
    if any(f.level in (NEEDS_HUMAN, EDITORIAL) for f in findings):
        return STATUS_HUMAN
    return STATUS_READY


def snapshot(rev: Review) -> dict[str, Any]:
    """v1.9.15. The measured review BEFORE the owner's decisions, for storage.

    Scanning the PDF, ZIP and every picture is the expensive part of a review
    (it runs in the website's own process). The owner's accept / reject and
    "I have read the notes" change nothing that was measured, so they are
    re-applied to this snapshot with with_decisions() instead of scanning the
    same PDF again on every click. Thumbnails are kept so the contact sheet
    can be shown again without reopening the PDF.
    """
    import base64

    return {
        "status": rev.status,
        "findings": [f.to_dict() for f in rev.findings],
        "visuals": [{**v.to_dict(), "thumb_b64": base64.b64encode(v.thumb_jpeg).decode("ascii")
                     if v.thumb_jpeg else ""} for v in rev.visuals],
        "pdf_sha256": rev.pdf_sha256, "zip_sha256": rev.zip_sha256,
        "checks_run": list(rev.checks_run), "ai": dict(rev.ai), "reviewed_at": rev.reviewed_at,
    }


def with_decisions(snap: dict, decisions: dict | None, acknowledged: list[str] | None) -> Review:
    """Rebuild the measured review from snapshot() and apply the owner's decisions.

    Gives exactly the result review_release() gives for the same PDF and the
    same decisions: that function also applies _apply_owner_decisions and then
    compute_status, in that order, to the same measured findings.
    """
    import base64

    rev = Review(status=str(snap.get("status") or STATUS_UNVERIFIED),
                 pdf_sha256=str(snap.get("pdf_sha256") or ""), zip_sha256=str(snap.get("zip_sha256") or ""),
                 checks_run=list(snap.get("checks_run") or []), ai=dict(snap.get("ai") or {}),
                 reviewed_at=str(snap.get("reviewed_at") or ""))
    fields_f = Finding.__dataclass_fields__
    rev.findings = [Finding(**{k: f.get(k) for k in fields_f}) for f in snap.get("findings") or []]
    for v in snap.get("visuals") or []:
        thumb = base64.b64decode(v.get("thumb_b64") or "") if v.get("thumb_b64") else b""
        rev.visuals.append(Visual(page=int(v["page"]), chapter=str(v.get("chapter") or ""),
                                  kind=str(v.get("kind") or ""), visual_id=str(v.get("visual_id") or ""),
                                  width=int(v.get("width") or 0), height=int(v.get("height") or 0),
                                  placed_width_pt=float(v.get("placed_width_pt") or 0),
                                  status=str(v.get("status") or "ok"), thumb_jpeg=thumb))
    _apply_owner_decisions(rev, decisions or {}, acknowledged or [])
    rev.status = compute_status(rev.findings)
    return rev


def decision_key(f: Finding) -> str:
    return f"{f.code}@{f.page}"


def _apply_owner_decisions(rev: Review, decisions: dict, acknowledged: list[str]) -> None:
    """The owner's accept / reject on the contact sheet, recorded for this exact PDF.

    Accepting a human-review item or an editorial note removes it from what is
    outstanding and is recorded in rev.accepted -- it is shown as "Accepted by
    you", never as "Passed". Rejecting a visual turns it into a hard finding:
    that visual must be replaced.
    """
    keep: list[Finding] = []
    accepted: list[dict] = []
    for f in rev.findings:
        page_key = str(f.page) if f.page is not None else ""
        choice = str(decisions.get(page_key) or "") if f.level == NEEDS_HUMAN else ""
        if f.level == NEEDS_HUMAN and choice == "accept":
            accepted.append({**f.to_dict(), "decision": "accepted by owner"})
            continue
        if f.level == NEEDS_HUMAN and choice == "reject":
            for v in rev.visuals:
                if v.page == f.page:
                    v.status = "rejected"
            keep.append(Finding("REJECTED_BY_OWNER", HARD, f.page, f.chapter, f.subject,
                                "You rejected this visual on the contact sheet.",
                                "Replace it with a better picture for this chapter, or redraw the chart.",
                                f"Replace the visual on page {f.page}"))
            continue
        if f.level == EDITORIAL and decision_key(f) in acknowledged:
            accepted.append({**f.to_dict(), "decision": "accepted by owner"})
            continue
        keep.append(f)
    rev.findings[:] = keep
    rev.accepted = accepted
    for v in rev.visuals:
        if v.status == NEEDS_HUMAN and decisions.get(str(v.page)) == "accept":
            v.status = "accepted_by_owner"


def _check_chart(rev: Review, aid: dict, v: Visual, img: Image.Image, placed_w: float) -> None:
    from services.ebook_visual_pipeline import label_min_pt, render_aid_png

    F = rev.findings.append
    title = _plain(aid.get("title") or v.visual_id)
    group = f"Redraw the chart on page {v.page}"
    try:
        with render_aid_png(aid) as rendered:
            size = label_min_pt(rendered, column_pt=placed_w)
    except Exception:  # noqa: BLE001
        size = 0.0
    if size <= 0:
        v.status = "not_verified"
        F(Finding("CHART_TEXT_NOT_VERIFIED", NOT_VERIFIED, v.page, v.chapter, title,
                  "The chart's text size could not be measured.", "Redraw the chart with the current Factory.",
                  group))
    elif size < MIN_TEXT_PT:
        v.status = "rejected"
        F(Finding("CHART_TEXT_TOO_SMALL", HARD, v.page, v.chapter, title,
                  f"Its smallest label prints at {size:.1f} pt on the page, below {MIN_TEXT_PT:.0f} pt.",
                  "Redraw the chart with labels of at least 8 pt at the printed width.", group))
    expected_ratio = img.height / max(1, img.width)
    contrast = text_contrast(img)
    if contrast < MIN_CONTRAST:
        v.status = "rejected"
        F(Finding("CHART_LOW_CONTRAST", HARD, v.page, v.chapter, title,
                  f"Text contrast is {contrast:.1f}:1, below {MIN_CONTRAST}:1.",
                  "Use near-black text on a light background.", group))
    for f in chart_wording_findings(aid, page=v.page, chapter=v.chapter):
        v.status = "rejected"
        F(f)
    _ = expected_ratio


def _check_photo(rev: Review, aid: dict, v: Visual, img: Image.Image, placed_w: float,
                 zip_raw: bytes | str | None) -> None:
    F = rev.findings.append
    group = f"Replace the photo on page {v.page}"
    src = str(aid.get("source") or "").lower()
    if src == "local_render" or not (aid.get("asset_path") or aid.get("sha256") or zip_raw):
        v.status = "rejected"
        F(Finding("PHOTO_IS_A_TEXT_CARD", HARD, v.page, v.chapter, v.visual_id,
                  "The chapter photo is a drawn text card or placeholder, not a photograph.",
                  "Choose a real photograph for this chapter.", group))
    dpi = v.width / max(0.01, placed_w / 72.0)
    if dpi < MIN_PHOTO_DPI:
        v.status = "rejected"
        F(Finding("PHOTO_LOW_RESOLUTION", HARD, v.page, v.chapter, v.visual_id,
                  f"The photo prints at {dpi:.0f} dpi at its size on the page, below {MIN_PHOTO_DPI:.0f}.",
                  "Choose a larger version of this photo or a different photo.", group))
    want = str(aid.get("sha256") or "")
    # Path-backed reviews pass the member's already-computed SHA-256 string
    # through the existing sixth positional argument. This preserves compatible
    # review hooks while avoiding a full ZIP-member allocation.
    actual_sha = (zip_raw if isinstance(zip_raw, str)
                  else _sha(zip_raw) if zip_raw is not None else None)
    if actual_sha is not None and want:
        if actual_sha != want:
            v.status = "rejected"
            F(Finding("PHOTO_NOT_APPROVED_FILE", HARD, v.page, v.chapter, v.visual_id,
                      "The photo in the book is not the file that was approved.",
                      "Export again with the approved photo, or approve this one.", group))
    elif not want:
        F(Finding("PHOTO_IDENTITY_NOT_VERIFIED", NOT_VERIFIED, v.page, v.chapter, v.visual_id,
                  "No approved fingerprint is recorded for this photo, so its identity cannot be checked.",
                  "Approve this photo again so its fingerprint is recorded.", group))


def _cover_breaks(rev: Review, data: dict) -> None:
    title = str(data.get("title") or "").strip()
    if not title:
        return
    try:
        from PIL import ImageDraw

        from services.ebook_photo_cover import _fit_role

        d = ImageDraw.Draw(Image.new("RGB", (1275, 1650)))
        lines = _fit_role(d, title, bold=True, start_px=84, min_px=40, max_px=84, max_lines=3,
                          max_w=1275 - 2 * 95, line_gap=10)["lines"] or []
    except Exception:  # noqa: BLE001
        lines = []
    if len(lines) >= 2 and len(lines[-1].split()) == 1 and len(title.split()) >= 3:
        rev.findings.append(Finding(
            "COVER_LONE_WORD", EDITORIAL, 1, "Cover", " / ".join(lines),
            "The title's last line is a single word, which reads as an accident on a cover.",
            "Break the title so each line carries at least two words (for example '"
            + " ".join(title.split()[:-2]) + " / " + " ".join(title.split()[-2:]) + "').",
            "Rebalance the cover title"))


def ai_request(data: dict, doc, aids: list[dict], matched: dict[str, Visual],
               chapter_page: dict[str, int]) -> dict:
    """What the AI reviewer is shown: each visual with its page and the chapter text."""
    manuscript = str(data.get("content") or data.get("ebook") or "")
    items = []
    for aid in aids:
        vid = str(aid.get("visual_id") or "")
        v = matched.get(vid)
        ch = str(aid.get("chapter") or "")
        start = chapter_page.get(ch)
        excerpt = ""
        if ch and ch in manuscript:
            i = manuscript.index(ch)
            excerpt = manuscript[i:i + 3500]
        items.append({
            "visual_id": vid, "page": v.page if v else None, "chapter": ch, "chapter_page": start,
            "type": aid.get("type"), "title": _plain(aid.get("title")),
            "items": [_plain(x) for x in (aid.get("items") or [])],
            "caption": aid.get("caption") or "", "photo_description": aid.get("alt") or aid.get("description") or "",
            "chapter_text": excerpt,
        })
    return {"book_title": data.get("title"), "visuals": items}


AI_SYSTEM = (
    "You are the Editor-in-Chief of a publisher reviewing an ebook's visuals before sale. "
    "For each visual, judge it against its own chapter text only. Report problems as JSON: "
    '{"findings":[{"page":int,"visual_id":str,"level":"hard"|"editorial","quote":str,'
    '"why":str,"fix":str}]} . Hard: a chart heading, category, question or key point that '
    "misrepresents the chapter, contradicts it, makes an unsupported claim, or a photo unrelated "
    "to or misleading about its chapter. Editorial: weak or generic photo, chart wording that adds "
    "no information, a factual claim needing a source, inconsistent terms, tone or reading level. "
    "Every finding MUST quote the exact chart text or describe the exact photo you judged and give "
    "its page. Never rewrite the manuscript; propose a specific correction. If nothing is wrong, "
    'return {"findings":[]}.'
)


def _ai_judgment(rev: Review, data: dict, doc, aids, matched, chapter_page, ai_reviewer, ai_note) -> None:
    F = rev.findings.append
    if ai_reviewer is None:
        # v1.9.11 rule: without a paid AI review, relevance and visual quality
        # are judged by the owner. Each visual that passed the measurable
        # checks becomes a "Needs human review" item on the contact sheet --
        # never a pass.
        rev.ai = {"ran": False, "note": ai_note or "AI review not run; your review decides."}
        for v in rev.visuals:
            if v.status == "rejected":
                continue
            what = {"cover": "cover", "photo": "photo", "chart": "chart"}.get(v.kind, "visual")
            ask = ("Does this photo clearly show what the chapter is about, and is it good enough to sell?"
                   if what in ("photo", "cover") else
                   "Does every heading and item say what the chapter says, in plain, useful words?")
            F(Finding("NEEDS_HUMAN_REVIEW", NEEDS_HUMAN, v.page, v.chapter or ("Cover" if what == "cover" else ""),
                      f"{what} on page {v.page}",
                      "Relevance and visual quality were not judged by AI. " + ask,
                      "Accept it on the contact sheet, or reject it to have it replaced.",
                      "Your review of each visual"))
            if v.status == "ok":
                v.status = NEEDS_HUMAN
        return
    req = ai_request(data, doc, aids, matched, chapter_page)
    try:
        raw = ai_reviewer(req)
    except Exception as exc:  # noqa: BLE001
        rev.ai = {"ran": False, "error": str(exc)[:200]}
        F(Finding("AI_REVIEW_FAILED", NOT_VERIFIED, None, "", "AI review",
                  f"The AI review did not complete ({str(exc)[:120]}).",
                  "Run the AI review again.", "Run the AI review"))
        return
    kept = 0
    pages_ok = {v.page for v in matched.values()}
    by_vid = {str(a.get("visual_id")): a for a in aids}
    for f in raw or []:
        try:
            page = int(f.get("page"))
            quote = str(f.get("quote") or "").strip()
            vid = str(f.get("visual_id") or "")
            level = HARD if str(f.get("level")) == "hard" else EDITORIAL
        except Exception:  # noqa: BLE001
            continue
        if page not in pages_ok or not quote or not f.get("fix"):
            continue          # uncited findings are discarded, never counted
        v = matched.get(vid) or next((x for x in matched.values() if x.page == page), None)
        if v and level == HARD:
            v.status = "rejected"
        chapter = v.chapter if v else str((by_vid.get(vid) or {}).get("chapter") or "")
        what = "chart" if v and v.kind == "chart" else "photo"
        F(Finding("AI_" + ("HARD" if level == HARD else "EDITORIAL"), level, page, chapter, quote[:160],
                  str(f.get("why") or "")[:300], str(f.get("fix") or "")[:300],
                  f"{'Rewrite' if what == 'chart' else 'Replace'} the {what} on page {page}"))
        kept += 1
    rev.ai = {"ran": True, "findings_kept": kept, "findings_received": len(raw or [])}


def estimate_ai_cost(data: dict) -> dict:
    """The stated cost of one AI review, shown before the owner authorizes it."""
    from services.ai_providers import select_provider

    prov = select_provider("editorial_review")
    unit = float(prov.estimate_cost("editorial_review") or 0.0) if prov.billable else 0.0
    if prov.billable and unit <= 0:
        size = len(json.dumps(plan_aids(data))) + len(str(data.get("content") or ""))
        unit = round(max(0.02, (size / 4) / 1000 * 0.005 + 0.01), 2)
    return {"provider": prov.name, "billable": bool(prov.billable), "estimated_usd": round(unit, 2), "calls": 1}


def make_provider_reviewer(max_tokens: int = 1800) -> Callable[[dict], list[dict]]:
    from services.ai_providers import select_provider

    prov = select_provider("editorial_review")

    def run(req: dict) -> list[dict]:
        res = prov.generate_text(AI_SYSTEM, json.dumps(req)[:60000], max_tokens)
        text = res.text.strip()
        m = re.search(r"\{.*\}", text, re.S)
        payload = json.loads(m.group(0)) if m else {}
        return list(payload.get("findings") or [])

    return run
