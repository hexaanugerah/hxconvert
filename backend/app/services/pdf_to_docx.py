"""PDF -> DOCX with content-aware conversion.

Conversion rules:
- Scanned/image-only pages -> full-page images in Word (no OCR)
- Design/slide pages (text laid over artwork) -> full-page images, so the
  original composition is preserved exactly instead of being reflowed
- Digital text pages -> editable Word text
- Mixed pages -> layout preservation (pdf2docx)
- "Full Image" mode -> all pages as full-page images (300 DPI PNG)
- "Fast" mode -> all pages as lower-resolution JPEG images (no layout analysis)

Automatic OCR is DISABLED by default. OCR only runs when explicitly requested.

Performance notes:
- The document is analysed in ONE pass; per-page text blocks, image rects and
  vector-drawing statistics are cached and reused by every later stage.
- Full-image mode renders each page exactly once and embeds it immediately,
  avoiding intermediate PIL decode/re-encode/PNG-optimize roundtrips.
- pdfplumber (table detection) opens the file once per document, not once per page.
"""
from __future__ import annotations

import copy
import io
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import fitz
from docx import Document
from docx.enum.section import WD_ORIENT, WD_SECTION
from docx.enum.table import (
    WD_CELL_VERTICAL_ALIGNMENT,
    WD_ROW_HEIGHT_RULE,
    WD_TABLE_ALIGNMENT,
)
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK, WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Emu, Inches, Pt, RGBColor, Twips
from PIL import Image, ImageOps

from app.core.errors import ConversionError
from app.services.base import ConversionContext, ConversionResult
from app.services.capabilities import ocr_available
from app.services.docx_fonts import (
    FontMeasurer,
    PdfFontFamilies,
    embed_pdf_fonts,
    word_line_height,
)
from app.services.docx_speedups import install_table_cell_cache
from app.services.ocr import ocr_pdf_page
from app.services.pdf_ops import _open_pdf, MAX_PAGES

# pdf2docx rebuilds the full cell grid for every table.cell() lookup; caching it
# per table instance makes the layout engine about twice as fast on tables.
install_table_cell_cache()

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
logger = logging.getLogger(__name__)
logger.debug("pdf_to_docx layout detector v2 loaded")

BULLET_RE = re.compile(r"^(\s*)([•·▪‣⁃\-\*]\s+)(.*)$")
NUMBER_RE = re.compile(r"^(\s*)(\d+[\.\)]\s+)(.*)$")
# A form label ends with the colon; the value lives in the next table cell.
LABEL_COLON_RE = re.compile(r"^(?P<label>[^:]{1,40}?)\s*:\s*$")

HEADING_STYLE = {1: "Heading 1", 2: "Heading 2", 3: "Heading 3"}

# Fast mode: rasterising at 300 DPI (full-image mode) is what makes an
# image-heavy PDF cost several CPU-seconds per page. 72 DPI renders 17x fewer
# pixels than 300 DPI and still gives a readable screen preview; JPEG keeps the
# resulting DOCX small. Measured on 20 twelve-page photo PDFs: 26.8 s in auto
# mode vs 4.5 s in fast mode. ``fast_dpi`` raises the resolution when sharper
# output matters more than speed.
FAST_DEFAULT_DPI = 72
FAST_JPEG_QUALITY = 72


def _fast_dpi(ctx: ConversionContext) -> int:
    try:
        value = int(ctx.options.get("fast_dpi", FAST_DEFAULT_DPI) or FAST_DEFAULT_DPI)
    except (TypeError, ValueError):
        value = FAST_DEFAULT_DPI
    return max(72, min(200, value))


def _clean(text: str) -> str:
    """Normalize whitespace in text."""
    return re.sub(r"\s+", " ", text).strip()


def _line_text(line: dict) -> str:
    """Extract text from a line dict."""
    return "".join(span.get("text", "") for span in line.get("spans", []))


def _is_bold(span: dict) -> bool:
    flags = span.get("flags", 0)
    return bool(flags & 16)


# Family names that already describe a weight ("Source Sans Pro SemiBold").
# Adding w:b on top of such a face makes Word draw it heavier than the PDF.
_FAMILY_WEIGHT_RE = re.compile(
    r"(?:semi|demi|extra|ultra)?bold|black|heavy", re.IGNORECASE
)


def _family_carries_weight(family: str | None) -> bool:
    return bool(family and _FAMILY_WEIGHT_RE.search(family))


def _font_weight(font_name: str) -> str:
    """Classify a PDF font name as regular, semibold or bold."""
    lowered = font_name.lower()
    if "semi" in lowered or "demi" in lowered:
        return "semibold"
    if "bold" in lowered or "black" in lowered or "heavy" in lowered:
        return "bold"
    return "regular"


def _is_italic(span: dict) -> bool:
    flags = span.get("flags", 0)
    return bool(flags & 2)


def _is_superscript(span: dict) -> bool:
    flags = span.get("flags", 0)
    return bool(flags & 4)


# --------------------------------------------------------------------------
# One-pass page analysis
# --------------------------------------------------------------------------


@dataclass
class PageInfo:
    """Everything the later stages need about one page, gathered in one pass."""

    index: int
    width: float
    height: float
    text_length: int
    blocks: list[dict]
    image_count: int
    dominant_image: bool
    significant_vector: bool
    complex_table: bool = False
    design_page: bool = False
    # Whether the page draws any line or rectangle. pdfplumber only builds
    # tables out of ruling lines and rectangle edges, so a page without them
    # can be skipped by the table detector entirely (see _TableSource.collect).
    has_table_rules: bool = False
    cls: str = field(default="")


def _has_complex_table(
    page: fitz.Page,
    page_area: float,
    text_length: int,
    drawings: list[dict],
) -> bool:
    """Detect a form/table that needs layout preservation instead of table reflow.

    pdf2docx keeps the original geometry, while the editable mode rebuilds
    tables from detected cell text. Rebuilding works for simple tables, but a
    wide form with merged cells and many columns loses its column widths and
    can overflow onto extra pages. Only large, wide tables are treated as
    complex; ordinary document tables stay in editable mode.
    """
    if text_length < 80:
        return False

    # A form grid is made of long horizontal and vertical vector lines. This
    # cheap check works even when optional table-detection helpers are missing
    # in the runtime image.
    page_width = page.rect.width
    page_height = page.rect.height
    long_horizontal = 0
    long_vertical = 0
    vertical_positions: set[float] = set()
    for drawing in drawings:
        for item in drawing.get("items", []):
            if item[0] == "l":
                start, end = item[1], item[2]
                dx = abs(end.x - start.x)
                dy = abs(end.y - start.y)
                if dx >= page_width * 0.25 and dy <= 2:
                    long_horizontal += 1
                elif dy >= page_height * 0.15 and dx <= 2:
                    long_vertical += 1
                    vertical_positions.add(round(start.x, 1))
            elif item[0] == "re":
                # Many generators draw table rules as very thin filled
                # rectangles instead of stroked lines. Ignoring them sent the
                # page to PyMuPDF's ML table finder (0.3 s/page) even though
                # the grid was already visible in the vector data.
                rule = fitz.Rect(item[1])
                if rule.width >= page_width * 0.25 and rule.height <= 3:
                    long_horizontal += 1
                elif rule.height >= page_height * 0.15 and rule.width <= 3:
                    long_vertical += 1
                    vertical_positions.add(round(rule.x0, 1))
    # Four or more vertical rules mean a wide multi-column grid. A
    # two-column label/value form only has three and is better rebuilt as a
    # native Word table, where the label column can keep its real width.
    if long_horizontal >= 4 and len(vertical_positions) >= 5:
        logger.debug(
            "pdf_to_docx page=%s text=%s drawings=%s long_h=%s long_v=%s complex=True (grid)",
            page.number + 1,
            text_length,
            len(drawings),
            long_horizontal,
            long_vertical,
        )
        return True

    # Fallback for borderless tables: ask PyMuPDF, but only when there are
    # enough vector objects to suggest a structured page.
    if len(drawings) < 4:
        logger.debug(
            "pdf_to_docx page=%s text=%s drawings=%s long_h=%s long_v=%s complex=False (no grid)",
            page.number + 1,
            text_length,
            len(drawings),
            long_horizontal,
            long_vertical,
        )
        return False
    try:
        tables = page.find_tables()
    except Exception as exc:
        logger.debug(
            "pdf_to_docx page=%s find_tables failed: %s",
            page.number + 1,
            exc,
        )
        return False
    for table in tables.tables:
        columns = table.col_count or 0
        rows = table.row_count or 0
        area = fitz.Rect(table.bbox).get_area()
        # A two-column label/value form (the common SAP-style header) is
        # rebuilt more faithfully as a native Word table. Only wide forms with
        # several columns need pdf2docx's geometry-preserving layout engine.
        if area >= page_area * 0.30 and (
            columns >= 5 or (columns >= 3 and rows >= 6)
        ):
            logger.debug(
                "pdf_to_docx page=%s table=%sx%s area=%.2f complex=True (table)",
                page.number + 1,
                columns,
                rows,
                area / page_area,
            )
            return True
    logger.debug(
        "pdf_to_docx page=%s text=%s drawings=%s long_h=%s long_v=%s complex=False",
        page.number + 1,
        text_length,
        len(drawings),
        long_horizontal,
        long_vertical,
    )
    return False


def _is_design_page(
    page_area: float,
    text_length: int,
    blocks: list[dict],
    large_visual_rects: list[fitz.Rect],
) -> bool:
    """Detect slide/screenshot pages whose text is drawn on top of artwork.

    Canva/Figma exports, UI mockups and infographics place labels over photos
    and coloured panels. Rebuilding those layers as Word tables and floating
    text boxes moves every element, so the page must stay a single image to
    look the same. Ordinary documents, including form grids, have their text
    on the page background instead of inside large pictures or panels.
    """
    text_blocks = [block for block in blocks if block.get("type") == 0]
    if text_length < 15 or len(text_blocks) < 3 or not large_visual_rects:
        return False

    text_area = sum(
        fitz.Rect(block["bbox"]).get_area() for block in text_blocks
    )
    if text_area >= page_area * 0.35:
        return False

    inside = 0
    for block in text_blocks:
        rect = fitz.Rect(block["bbox"])
        if any(
            (rect & visual).get_area() > 0.5 * rect.get_area()
            for visual in large_visual_rects
        ):
            inside += 1
    return inside >= 3 and inside / len(text_blocks) >= 0.7


def _classify(
    page_area: float,
    meaningful_text: int,
    largest_image_area: float,
    images: list[tuple[int, Any]],
    significant_vector: bool,
    dominant_image: bool,
    complex_table: bool = False,
) -> str:
    """Classify a page's content type (identical rules to the previous
    ``_classify_page_content`` implementation):

    - "image-only": dominated by a large raster or has no meaningful content
    - "text-only": extractable digital text as the dominant content
    - "mixed": text plus real images/vector art
    - "vector": substantial filled vector art is the primary content
    """
    if dominant_image or (meaningful_text < 15 and not significant_vector and not images):
        return "image-only"
    # A large form table is "mixed": editable table reflow would destroy its
    # column geometry, so auto mode should use pdf2docx layout preservation.
    if complex_table:
        return "mixed"
    if meaningful_text > 80 and not dominant_image and not significant_vector:
        return "text-only"
    if significant_vector and meaningful_text < 60 and not dominant_image:
        return "vector"
    if meaningful_text > 15 and (images or significant_vector):
        return "mixed"
    if meaningful_text > 20 and not dominant_image:
        return "text-only"
    return "mixed"


def _analyze_pages(doc: fitz.Document) -> list[PageInfo]:
    """Read text blocks, image rectangles and vector statistics for every page
    exactly once. This replaces the previous repeated reads of the PDF
    (classification pass + body-font pass + header/footer pass + editable
    re-extraction each called ``get_text`` again)."""
    infos: list[PageInfo] = []
    for page_index in range(doc.page_count):
        page = doc[page_index]
        rect = page.rect
        page_area = max(rect.get_area(), 1.0)

        blocks = [
            block
            for block in page.get_text("dict").get("blocks", [])
            if block.get("type") in (0, 1)
        ]
        # One text extraction per page instead of two: the dict already holds
        # every span, so its character count is all the classifier needs.
        text_length = 0
        for block in blocks:
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    text_length += len(span.get("text", ""))
                text_length += 1  # newline between lines

        largest_image_area = 0.0
        large_visual_rects: list[fitz.Rect] = []
        images = page.get_images(full=True)
        for img in images:
            for image_rect in page.get_image_rects(img[0]):
                area = image_rect.get_area()
                if area > largest_image_area:
                    largest_image_area = area
                if area >= page_area * 0.10:
                    large_visual_rects.append(image_rect)
        dominant_image = largest_image_area >= page_area * 0.65 and largest_image_area > 0

        significant_vector = False
        has_table_rules = False
        drawings = page.get_drawings()
        for drawing in drawings:
            if not has_table_rules:
                for item in drawing.get("items", []):
                    if item and item[0] in ("l", "re"):
                        has_table_rules = True
                        break
            drawing_rect = fitz.Rect(drawing["rect"])
            if drawing_rect.width >= 24 and drawing_rect.height >= 24:
                fill = drawing.get("fill")
                if fill and any(channel < 0.95 for channel in fill):
                    if drawing_rect.get_area() > page_area * 0.15:
                        significant_vector = True
                    # A large coloured panel/photo frame is a visual layer that
                    # text can sit on. Near-white fills and full-page
                    # backgrounds are excluded so ordinary pages do not match.
                    if page_area * 0.03 <= drawing_rect.get_area() < page_area * 0.90:
                        large_visual_rects.append(drawing_rect)
        complex_table = _has_complex_table(page, page_area, text_length, drawings)
        design_page = _is_design_page(
            page_area, text_length, blocks, large_visual_rects
        )
        del drawings  # only the computed flags are needed later

        infos.append(
            PageInfo(
                index=page_index,
                width=float(rect.width),
                height=float(rect.height),
                text_length=text_length,
                blocks=blocks,
                image_count=len(images),
                dominant_image=dominant_image,
                significant_vector=significant_vector,
                complex_table=complex_table,
                design_page=design_page,
                has_table_rules=has_table_rules,
                cls=_classify(
                    page_area,
                    text_length,
                    largest_image_area,
                    images,
                    significant_vector,
                    dominant_image,
                    complex_table,
                ),
            )
        )
    return infos


def _pages_size(doc: fitz.Document) -> None:
    pass


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def convert(ctx: ConversionContext) -> ConversionResult:
    """Main entry point for PDF to Word conversion.

    Modes:
    - "auto" (default): classify each page and convert appropriately
    - "layout": pdf2docx for all pages (preserves layout)
    - "editable": extract text for all pages (no OCR unless explicitly requested)
    - "full-image": render all pages as full-page images (no text extraction, no OCR)
    - "fast": render every page as a compressed JPEG at a low DPI. It skips the
      pdf2docx layout analysis (the slowest stage) and trades editability and
      fine detail for speed, which is what large batches of image-heavy PDFs need.
    """
    mode = str(ctx.options.get("mode", "auto") or "auto").lower()
    ocr_mode = str(ctx.options.get("ocr", "never") or "never").lower()

    doc = _open_pdf(ctx.input)
    try:
        if mode in {"full-image", "fast"}:
            pages_info = [
                (index + 1, float(doc[index].rect.width), float(doc[index].rect.height))
                for index in range(doc.page_count)
            ]
            total = doc.page_count
            if mode == "fast":
                return _convert_image_only(
                    ctx,
                    doc,
                    pages_info,
                    total,
                    dpi=_fast_dpi(ctx),
                    jpeg_quality=FAST_JPEG_QUALITY,
                )
            return _convert_image_only(ctx, doc, pages_info, total)

        page_analysis = _analyze_pages(doc)
        page_classes = [info.cls for info in page_analysis]
        page_count = doc.page_count
        source_image_count = sum(info.image_count for info in page_analysis)

        force_ocr = ocr_mode == "always"

        if mode == "layout":
            result = _convert_layout_mode(ctx, [], page_count, source_image_count)
        elif mode == "editable":
            result = _convert_editable(
                ctx, doc, page_analysis, force_ocr=force_ocr
            )
        else:
            result = _convert_auto_mode(
                ctx,
                doc,
                page_analysis,
                page_classes,
                page_count,
                source_image_count,
                force_ocr,
            )
        return result
    finally:
        doc.close()


def _convert_auto_mode(
    ctx: ConversionContext,
    doc: fitz.Document,
    page_analysis: list[PageInfo],
    page_classes: list[str],
    page_count: int,
    source_image_count: int,
    force_ocr: bool,
) -> ConversionResult:
    """Smart per-page conversion:

    - image-only pages (no text layer) -> full-page images
    - text-only pages -> editable text extraction
    - design/slide, mixed or vector pages -> layout preservation via pdf2docx

    A page is only turned into a picture when it has no text layer at all. Design
    pages (labels drawn over artwork) used to be rasterised whole, which made
    the resulting Word file impossible to type into; the layout engine keeps the
    artwork and the text positions while the text itself stays editable.
    """
    # Mixed document with scanned pages: layout mode preserves everything visually.
    if "image-only" in page_classes and (
        "text-only" in page_classes or "mixed" in page_classes or "vector" in page_classes
    ):
        scanned_pages = [
            index + 1 for index, cls in enumerate(page_classes) if cls == "image-only"
        ]
        result = _convert_layout_mode(
            ctx, scanned_pages, page_count, source_image_count
        )
        _warn_complex_tables(result, page_analysis)
        _warn_design_pages(result, page_analysis)
        return result

    # All pages are image-only: reuse the already analysed document, don't re-read it.
    if all(cls == "image-only" for cls in page_classes):
        pages_info = [
            (index + 1, info.width, info.height) for index, info in enumerate(page_analysis)
        ]
        result = _convert_image_only(ctx, doc, pages_info, page_count)
        result.warnings.insert(
            0,
            "PDF ini tampak hasil pindai: setiap halaman disimpan sebagai gambar agar "
            "tampil sama seperti aslinya, sehingga teks tidak dapat diedit di Word. "
            + _ocr_advice(),
        )
        return result

    # All pages are text-only.
    if all(cls == "text-only" for cls in page_classes):
        return _convert_editable(ctx, doc, page_analysis, force_ocr=force_ocr)

    # Mixed text/mixed/vector (no image-only) - layout mode. Pages without any
    # meaningful text layer but with raster content are reported the same way
    # scanned pages are, because their text will not be editable without OCR.
    scanned_pages = [
        info.index + 1
        for info in page_analysis
        if info.text_length < 15 and info.image_count > 0
    ]
    result = _convert_layout_mode(ctx, scanned_pages, page_count, source_image_count)
    _warn_complex_tables(result, page_analysis)
    _warn_design_pages(result, page_analysis)
    return result


def _warn_design_pages(
    result: ConversionResult, page_analysis: list[PageInfo]
) -> None:
    """Explain how pages whose text sits on artwork are converted."""
    design_pages = [info.index + 1 for info in page_analysis if info.design_page]
    if not design_pages:
        return
    result.warnings.insert(
        0,
        "Halaman "
        + ", ".join(str(page) for page in design_pages[:15])
        + ("…" if len(design_pages) > 15 else "")
        + " berisi desain/visual (teks di atas gambar atau bidang warna). Mode "
        "Otomatis memakai mesin tata letak: gambar dan posisi asli dipertahankan, "
        "tetapi teksnya tetap berupa teks Word yang bisa Anda ubah.",
    )


def _ocr_advice() -> str:
    """Tell the user how to make scanned text editable, or why they cannot."""
    if ocr_available():
        return "Gunakan alat 'PDF Pindai ke Word (OCR)' bila teks perlu diedit."
    return (
        "Mesin OCR belum dipasang di server ini, jadi teks hasil pindai belum dapat "
        "diubah menjadi teks Word. Pasang Tesseract OCR atau rapidocr-onnxruntime "
        "agar alat OCR tersedia."
    )


def _warn_complex_tables(
    result: ConversionResult, page_analysis: list[PageInfo]
) -> None:
    """Explain why a form/table page was routed to the layout engine."""
    complex_pages = [info.index + 1 for info in page_analysis if info.complex_table]
    if not complex_pages:
        return
    result.warnings.insert(
        0,
        "Halaman "
        + ", ".join(str(page) for page in complex_pages[:15])
        + ("…" if len(complex_pages) > 15 else "")
        + " berisi tabel/form kompleks. Mode Otomatis memakai mesin tata letak "
        "agar posisi kolom dan ukuran halaman tetap sama seperti PDF asli.",
    )


def _convert_image_only(
    ctx: ConversionContext,
    doc: fitz.Document,
    pages_info: list[tuple[int, float, float]],
    total_pages: int,
    *,
    dpi: int = 300,
    jpeg_quality: int | None = None,
) -> ConversionResult:
    """Full-image / fast mode: render every PDF page as a full-page image in one
    Word document.

    This path is intentionally OCR-free and text-extraction-free. The PDF was
    opened once by the caller; pages are rendered one at a time, embedded into
    the document, and released from memory before the next page is rendered.

    ``dpi`` and ``jpeg_quality`` are the fast-mode knobs: a lower resolution and
    JPEG encoding avoid the PNG cost without any layout analysis. ``jpeg_quality
    = None`` keeps the lossless 300 DPI PNG behaviour of full-image mode.
    """
    import zipfile

    output = ctx.workdir / "converted.docx"
    warnings: list[str] = []

    pages_to_render = min(total_pages, MAX_PAGES)
    if total_pages > MAX_PAGES:
        warnings.append(
            f"Hanya {MAX_PAGES} halaman pertama yang dikonversi (batas keamanan)."
        )
    if jpeg_quality is not None:
        warnings.append(
            f"Mode cepat merender setiap halaman sebagai gambar JPEG {dpi} DPI. "
            "Konversi jauh lebih cepat, tetapi teks tidak dapat diedit dan detail "
            "kecil dapat berkurang; pilih mode tata letak atau edit bila teks perlu diedit."
        )
    pages_info = pages_info[:pages_to_render]

    document = Document()
    # python-docx starts from a template without body paragraphs, so the first
    # picture paragraph is created explicitly. A leading empty paragraph would
    # push the first full-page image past the bottom of a zero-margin page and
    # add a blank page before every image.
    paragraph = document.add_paragraph()
    paragraph.paragraph_format.space_before = Pt(0)
    paragraph.paragraph_format.space_after = Pt(0)
    paragraph.paragraph_format.line_spacing = 1.0
    run = paragraph.add_run()

    current_width = current_height = 0.0
    embedded = 0

    for index, (_number, w, h) in enumerate(pages_info):
        if index == 0:
            _apply_page_geometry(
                document.sections[0], w, h, (0.0, 0.0, 0.0, 0.0)
            )
            current_width, current_height = w, h
        elif abs(w - current_width) > 0.5 or abs(h - current_height) > 0.5:
            # Page size changed: start a new section with the new geometry.
            section = document.add_section(WD_SECTION.NEW_PAGE)
            _apply_page_geometry(section, w, h, (0.0, 0.0, 0.0, 0.0))
            paragraph = document.add_paragraph()
            paragraph.paragraph_format.space_before = Pt(0)
            paragraph.paragraph_format.space_after = Pt(0)
            paragraph.paragraph_format.line_spacing = 1.0
            run = paragraph.add_run()
            current_width, current_height = w, h
        else:
            # A page break inside the same run keeps the next image on a fresh
            # page without introducing an empty paragraph or section.
            run.add_break(WD_BREAK.PAGE)

        page = doc[_number - 1]
        try:
            scale = dpi / 72
            pixmap = page.get_pixmap(
                matrix=fitz.Matrix(scale, scale), alpha=False
            )
            # Word accepts PNG and JPEG bytes produced by PyMuPDF directly: skip
            # the PIL decode -> re-encode -> optimize roundtrip, which tripled
            # the CPU cost of every page.
            if jpeg_quality is None:
                image_bytes = pixmap.tobytes("png")
            else:
                image_bytes = pixmap.tobytes("jpg", jpg_quality=jpeg_quality)
            del pixmap
        except Exception as exc:
            warnings.append(f"Halaman {_number} gagal dirender: {exc}")
            continue
        try:
            # The section has zero margins, so the page box is exactly the
            # original page size. The image keeps the PDF aspect ratio.
            run.add_picture(
                io.BytesIO(image_bytes),
                width=Inches(w / 72),
                height=Inches(h / 72),
            )
            embedded += 1
        except Exception as exc:
            warnings.append(
                f"Gambar halaman {_number} tidak dapat disisipkan ke DOCX: {exc}"
            )
        finally:
            del image_bytes  # release the rendered page before the next one

    if not embedded:
        raise ConversionError(
            "Tidak dapat merender halaman PDF menjadi gambar."
        )

    document.save(output)

    media_in_docx = 0
    try:
        with zipfile.ZipFile(output) as archive:
            media_in_docx = len(
                [name for name in archive.namelist() if name.startswith("word/media/")]
            )
    except Exception:
        pass

    if media_in_docx < embedded:
        warnings.append(
            f"Hanya {media_in_docx} dari {embedded} halaman yang berhasil disematkan "
            "sebagai gambar dalam DOCX."
        )

    return ConversionResult(
        output,
        f"{Path(ctx.original_name).stem or 'document'}.docx",
        DOCX_MIME,
        warnings,
    )


def _unique_table_cells(table):
    """Yield every cell once; python-docx repeats merged cells per grid column."""
    seen: set[int] = set()
    for row in table.rows:
        for cell in row.cells:
            key = id(cell._tc)
            if key in seen:
                continue
            seen.add(key)
            yield cell
            for nested in cell.tables:
                yield from _unique_table_cells(nested)


def _layout_paragraphs(document):
    yield from document.paragraphs
    for table in document.tables:
        for cell in _unique_table_cells(table):
            yield from cell.paragraphs


# pdf2docx maps Calibri text to Carlito, its metric-compatible clone. Carlito
# is often missing on Windows, where Word then substitutes Cambria: every run
# becomes wider and labels that used to fit before a tab stop overflow.
# Calibri is the safer Windows name; LibreOffice maps it back to Carlito.
LAYOUT_FONT_ALIASES = {"Carlito": "Calibri"}


def _apply_layout_font_aliases(document) -> bool:
    changed = False
    for paragraph in _layout_paragraphs(document):
        for run in paragraph.runs:
            properties = run._r.rPr
            if properties is None:
                continue
            fonts = properties.find(qn("w:rFonts"))
            if fonts is None:
                continue
            for attribute in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
                value = fonts.get(qn(attribute))
                replacement = LAYOUT_FONT_ALIASES.get(value)
                if replacement and value != replacement:
                    fonts.set(qn(attribute), replacement)
                    changed = True
    return changed


def _colon_line(paragraph) -> tuple[int, int, bool] | None:
    """Return (colon index, label end, has tab) for a ``Label: value`` line.

    Only short labels qualify, so ordinary prose containing a colon is left
    alone. ``label_end`` points past the last label character; spaces and tabs
    used to pad the colon are excluded.
    """
    text = paragraph.text
    if not text or "\n" in text:
        return None
    colon = text.find(":")
    if colon < 1 or colon > 40:
        return None
    label = text[:colon]
    value = text[colon + 1 :].strip()
    if not label.strip():
        return None
    if not value and not text.rstrip().endswith(":"):
        return None
    stripped = label.strip()
    if not stripped[0].isalnum() or "://" in text:
        return None
    if colon > 0 and colon + 1 < len(text):
        if text[colon - 1].isdigit() and text[colon + 1].isdigit():
            return None  # time such as 08:00
    label_end = colon
    while label_end > 0 and text[label_end - 1] in " \t":
        label_end -= 1
    if label_end == 0:
        return None
    return colon, label_end, "\t" in label


def _colon_groups(paragraphs) -> list[list[tuple[object, tuple[int, int, bool]]]]:
    """Group consecutive ``Label: value`` paragraphs inside one container."""
    groups: list[list[tuple[object, tuple[int, int, bool]]]] = []
    current: list[tuple[object, tuple[int, int, bool]]] = []
    for paragraph in paragraphs:
        info = _colon_line(paragraph)
        if info is None:
            if len(current) >= 2:
                groups.append(current)
            current = []
        else:
            current.append((paragraph, info))
    if len(current) >= 2:
        groups.append(current)
    return groups


def _append_run_copy(paragraph, source_run, text: str) -> None:
    run = paragraph.add_run()
    if source_run._r.rPr is not None:
        run._r.insert(0, copy.deepcopy(source_run._r.rPr))
    run.text = text


def _rewrite_colon_paragraph(paragraph, colon: int, label_end: int) -> bool:
    """Replace the padding before a colon with one tab and keep the formatting."""
    if paragraph._p.xpath(
        ".//w:hyperlink | .//w:fldSimple | .//w:drawing | .//w:object | .//w:instrText"
    ):
        return False
    text = paragraph.text
    runs = paragraph.runs
    ranges: list[tuple[int, int, object]] = []
    offset = 0
    for run in runs:
        value = run.text
        ranges.append((offset, offset + len(value), run))
        offset += len(value)
    if offset != len(text):
        return False
    colon_run = next(
        (run for start, end, run in ranges if start <= colon < end), None
    )
    if colon_run is None:
        return False

    for run in list(runs):
        run._r.getparent().remove(run._r)

    for start, end, run in ranges:
        left, right = max(start, 0), min(end, label_end)
        if left < right:
            _append_run_copy(paragraph, run, text[left:right])

    _append_run_copy(paragraph, colon_run, "\t")

    raw_after = text[colon:]
    needs_space = len(raw_after) > 1 and not raw_after[1].isspace()
    first = True
    for start, end, run in ranges:
        left, right = max(start, colon), min(end, len(text))
        if left >= right:
            continue
        chunk = text[left:right]
        if first:
            if needs_space:
                chunk = chunk[:1] + " " + chunk[1:]
            first = False
        _append_run_copy(paragraph, run, chunk)
    return True


def _has_tab_stop(paragraph, position: int) -> bool:
    for stop in paragraph.paragraph_format.tab_stops:
        if stop.position is not None and abs(int(stop.position) - position) <= 635:
            return True
    return False


def _set_tab_stop(paragraph, position: int) -> None:
    paragraph.paragraph_format.tab_stops.clear_all()
    paragraph.paragraph_format.tab_stops.add_tab_stop(Emu(position))


# pdf2docx creates table cells with zero margins. A value cell whose text
# begins with ':' can therefore be drawn on top of the cell border. Keep that
# text just inside the border; the shift is under two points wide.
BORDER_TEXT_INSET = Emu(45720)  # 0.05 inch

# A label that ends exactly at its tab stop is enough for Word to skip the stop
# and jump to its next 0.5-inch default tab. PDF forms frequently place the
# colon column right after the longest label (the source font fits with no
# spare space), so re-rendering in a substituted font pushes that one colon a
# few points right. Give the shared label tab stop a little headroom.
COLON_TAB_HEADROOM = Emu(45720)  # 0.05 inch, only when text cannot be measured
COLON_TAB_EPSILON = Emu(6350)  # 0.5 point of breathing room past the label
UNSAFE_TAB_RESERVE = Emu(109728)  # 0.12 inch


def _cell_text_width(paragraph) -> int | None:
    """Width of the table cell holding ``paragraph``, in EMU, if known."""
    element = paragraph._p.getparent()
    while element is not None and element.tag != qn("w:tc"):
        element = element.getparent()
    if element is None:
        return None
    properties = element.find(qn("w:tcPr"))
    if properties is None:
        return None
    width = properties.find(qn("w:tcW"))
    if width is None or width.get(qn("w:type")) not in (None, "dxa"):
        return None
    try:
        twips = int(width.get(qn("w:w")) or 0)
    except (TypeError, ValueError):
        return None
    if twips <= 0:
        return None
    # One twip is 635 EMU.
    return twips * 635


def _inset_border_colon_text(document) -> bool:
    """Move value cells that start with ':' away from the cell border."""
    changed = False
    for table in document.tables:
        for cell in _unique_table_cells(table):
            for paragraph in cell.paragraphs:
                if not paragraph.text.lstrip().startswith(":"):
                    continue
                current = paragraph.paragraph_format.left_indent
                current_emu = int(current) if current is not None else 0
                if current_emu < BORDER_TEXT_INSET:
                    paragraph.paragraph_format.left_indent = BORDER_TEXT_INSET
                    changed = True
    return changed


def _measured_label_width_emu(paragraph, measurer: FontMeasurer) -> int | None:
    """Width of the label before the colon tab, in EMU, if it can be measured."""
    label = paragraph.text.split("\t", 1)[0]
    if not label.strip():
        return None
    run = next((item for item in paragraph.runs if item.text.strip()), None)
    if run is None or not run.font.name:
        return None
    size = run.font.size.pt if run.font.size is not None else 10.0
    width = measurer.width(run.font.name, size, label)
    if width is None:
        return None
    scaling = 100.0
    properties = run._r.rPr
    if properties is not None:
        node = properties.find(qn("w:w"))
        if node is not None:
            try:
                scaling = float(node.get(qn("w:val"))) / 100.0
            except (TypeError, ValueError):
                pass
    return int(width * scaling * 12700)


def _align_colon_columns(document, pdf_path: Path | None = None) -> bool:
    """Keep label/value colons in one vertical column.

    pdf2docx inserts a tab stop when a PDF stores the label and its value as
    separate text blocks. When both are one text line (common in generated
    forms), the colon is left in the text flow and Word renders it a few points
    away from the neighbouring rows. In a container that already has at least
    one tab-aligned ``Label: value`` line, every other such line is moved onto
    the same tab stop.

    The stop is the source colon column unless the longest label, measured with
    the PDF's own font, would reach it: then it moves just past the text. That
    keeps the colon next to its label (as in the PDF) without letting a wider
    substituted font push it to the next default tab.
    """
    measurer = FontMeasurer(pdf_path) if pdf_path is not None else None
    containers = [document.paragraphs]
    for table in document.tables:
        for cell in _unique_table_cells(table):
            containers.append(cell.paragraphs)

    changed = False
    for paragraphs in containers:
        for group in _colon_groups(paragraphs):
            positions = [
                int(stop.position)
                for paragraph, _info in group
                for stop in paragraph.paragraph_format.tab_stops
                if stop.position is not None
            ]
            if not positions:
                continue
            target = Counter(positions).most_common(1)[0][0]
            needed = None
            if measurer is not None:
                measured = [
                    _measured_label_width_emu(paragraph, measurer)
                    for paragraph, _info in group
                ]
                if all(value is not None for value in measured):
                    needed = max(int(value) for value in measured) + int(
                        COLON_TAB_EPSILON
                    )
            if needed is None:
                target += COLON_TAB_HEADROOM
            else:
                target = max(target, needed)
            unsafe = False
            for paragraph, _info in group:
                width = _cell_text_width(paragraph)
                if width is not None and target > width - UNSAFE_TAB_RESERVE:
                    # The tab would land on the cell border; leave the row alone.
                    unsafe = True
                    break
            if unsafe:
                continue
            for paragraph, (colon, label_end, has_tab) in group:
                if has_tab:
                    if not _has_tab_stop(paragraph, target):
                        _set_tab_stop(paragraph, target)
                        changed = True
                    continue
                if _rewrite_colon_paragraph(paragraph, colon, label_end):
                    _set_tab_stop(paragraph, target)
                    changed = True
    return changed


# A cell holding only a number (thousand separators, decimal marks, sign or
# parentheses). Used to keep amounts on one line instead of wrapping them.
NUMBER_CELL_RE = re.compile(r"^[-(]?[\d][\d.,\s]*[)]?$")
# Preferred/never-exceeded shrink limits for an amount cell that does not fit
# its column. Below the first limit the column is widened instead, below the
# second the value is still shrunk rather than wrapping.
MIN_NUMBER_SCALE = 0.8
LAST_RESORT_NUMBER_SCALE = 0.6


def _cell_side_margins_pt(cell) -> tuple[float, float]:
    """Left/right cell margins in points (pdf2docx writes them as tcMar)."""
    left = right = 0.0
    properties = cell._tc.tcPr
    if properties is None:
        return left, right
    for margin in properties.findall(qn("w:tcMar")):
        for node in margin:
            side = node.tag.rsplit("}", 1)[-1]
            if side not in ("start", "left", "end", "right"):
                continue
            try:
                value = float(node.get(qn("w:w")) or 0) / 20.0
            except (TypeError, ValueError):
                continue
            if side in ("start", "left"):
                left = max(left, value)
            else:
                right = max(right, value)
    return left, right


def _table_grid_widths_pt(table) -> list[float] | None:
    """Column widths in points, or ``None`` when the grid cannot be resized."""
    grid = table._tbl.tblGrid
    if grid is None:
        return None
    columns = grid.findall(qn("w:gridCol"))
    if not columns or len(columns) != len(table.columns):
        return None
    widths: list[float] = []
    for column in columns:
        try:
            widths.append(float(column.get(qn("w:w")) or 0) / 20.0)
        except (TypeError, ValueError):
            return None
    # A merged cell spans several grid columns; resizing them would change
    # widths the cell does not own consistently, so leave those tables alone.
    try:
        if any(cell._tc.grid_span != 1 for row in table.rows for cell in row.cells):
            return None
    except AttributeError:
        return None
    return widths if all(width > 0 for width in widths) else None


def _set_table_grid_widths(table, widths: list[float]) -> None:
    for column, width in zip(table._tbl.tblGrid.findall(qn("w:gridCol")), widths):
        column.set(qn("w:w"), str(max(1, round(width * 20))))
    for row in table.rows:
        for cell, width in zip(row.cells, widths):
            cell.width = Pt(width)


def _amount_cell_metrics(cell, measurer):
    """Return ``(sized_runs, measured_pt, available_pt)`` for an amount cell."""
    text = cell.text.strip()
    if not text or "\n" in text or not NUMBER_CELL_RE.match(text):
        return None
    if sum(character.isdigit() for character in text) < 5:
        return None
    if len(cell.paragraphs) != 1:
        return None
    width = cell.width.pt if cell.width is not None else None
    if not width:
        return None
    paragraph = cell.paragraphs[0]
    runs = [run for run in paragraph.runs if run.text]
    if not runs:
        return None
    margin_left, margin_right = _cell_side_margins_pt(cell)
    indent_left = (paragraph.paragraph_format.left_indent or 0) / 12700
    indent_right = (paragraph.paragraph_format.right_indent or 0) / 12700
    available = width - margin_left - margin_right - indent_left - indent_right - 0.5
    if available <= 8:
        return None

    sized: list[tuple[object, float, str]] = []
    measured = 0.0
    for run in runs:
        size = (
            run.font.size.pt
            if run.font.size is not None
            else (
                paragraph.style.font.size.pt
                if paragraph.style is not None and paragraph.style.font.size
                else None
            )
        )
        family = run.font.name or (
            paragraph.style.font.name if paragraph.style is not None else None
        )
        if not size or not family:
            return None
        run_width = measurer.width(family, size, run.text)
        if run_width is None:
            return None
        measured += run_width
        sized.append((run, size, family))
    return sized, measured, available


def _number_scale(measurer, sized, available: float, min_scale: float) -> float | None:
    """Largest scale >= ``min_scale`` whose measured width fits, else ``None``."""

    def width_at(scale: float) -> float | None:
        total = 0.0
        for run, size, family in sized:
            value = measurer.width(family, size * scale, run.text)
            if value is None:
                return None
            total += value
        return total

    measured = width_at(1.0)
    if measured is None:
        return None
    if measured <= available:
        return 1.0
    # FreeType rounds glyph advances, so scaling is not perfectly linear:
    # step down until the real measured width fits.
    scale = available / measured
    while scale >= min_scale:
        fitted = width_at(scale)
        if fitted is not None and fitted <= available:
            return scale
        scale -= 0.01
    return None


def _apply_number_scale(sized, scale: float) -> None:
    for run, size, _family in sized:
        run.font.size = Pt(max(6.0, math.floor(size * scale * 10) / 10))


def _fit_table_numbers(document, pdf_path: Path) -> bool:
    """Keep amount cells on one line inside their column.

    A long amount such as ``11,364,000,000`` only just fits its PDF column at
    the source font size. Word/LibreOffice convert the column to twips and add
    tiny rounding slack, so the value wraps after a comma and looks broken.
    Measuring the string with the PDF's own face lets us either reduce that
    one cell by a fraction of a point, or borrow a few points from the
    neighbouring column when the shortfall is bigger. Renderers treat
    ``w:noWrap`` and ``w:fitText`` differently, a size or width change is
    honoured by both.
    """
    measurer = FontMeasurer(pdf_path)
    pending: list[tuple[object, list[tuple[int, object, list, float, float]]]] = []
    for table in document.tables:
        items = []
        for row in table.rows:
            for column_index, cell in enumerate(row.cells):
                metrics = _amount_cell_metrics(cell, measurer)
                if metrics is None:
                    continue
                sized, measured, available = metrics
                if measured > available:
                    items.append((column_index, cell, sized, measured, available))
        if items:
            pending.append((table, items))
    if not pending:
        return False

    changed = False
    for table, items in pending:
        unshrinkable = []
        for column_index, cell, sized, measured, available in items:
            scale = _number_scale(measurer, sized, available, MIN_NUMBER_SCALE)
            if scale is None:
                unshrinkable.append((column_index, cell, sized, measured, available))
            elif scale < 1.0:
                _apply_number_scale(sized, scale)
                changed = True

        gains: dict[int, float] = {}
        widths = _table_grid_widths_pt(table)
        if unshrinkable and widths is not None:
            deficits: dict[int, float] = {}
            for column_index, _cell, _sized, measured, available in unshrinkable:
                deficits[column_index] = max(
                    deficits.get(column_index, 0.0), measured - available
                )
            for column_index, deficit in deficits.items():
                if column_index >= len(widths):
                    continue
                donors = [
                    index
                    for index in (column_index - 1, column_index + 1)
                    if 0 <= index < len(widths)
                ]
                if not donors:
                    continue
                donor = max(donors, key=lambda index: widths[index])
                # Give the amount column what it needs, but never take more
                # than a quarter of the donor or leave it thinner than 54 pt.
                give = min(deficit, widths[donor] * 0.25, widths[donor] - 54.0)
                give = math.floor(give * 20) / 20
                if give <= 0:
                    continue
                widths[donor] -= give
                widths[column_index] += give
                gains[column_index] = gains.get(column_index, 0.0) + give
            if gains:
                _set_table_grid_widths(table, widths)
                changed = True

        for column_index, _cell, sized, _measured, available in unshrinkable:
            gain = gains.get(column_index, 0.0)
            scale = _number_scale(
                measurer, sized, available + gain, LAST_RESORT_NUMBER_SCALE
            )
            if scale is None or scale >= 1.0:
                continue
            _apply_number_scale(sized, scale)
            changed = True
    return changed


def _relax_layout_row_heights(document) -> bool:
    """Let table rows from the layout engine grow instead of clipping text.

    pdf2docx pins every row to the exact height measured with the PDF's own
    font. When that font is not installed, Word/LibreOffice substitute a font
    with wider glyphs; the extra lines are then cropped or spill over the
    neighbouring row, which makes the page look scrambled (Jumlah, Cost Center
    and signature cells are typical victims). ``atLeast`` keeps the measured
    height as a minimum and only grows the row when the text needs more room.
    """
    changed = False
    for element in document.element.body.iter(qn("w:trHeight")):
        if element.get(qn("w:hRule")) != "exact":
            continue
        element.set(qn("w:hRule"), "atLeast")
        changed = True
    return changed


def _rule_segments(
    page: fitz.Page,
) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
    """Collect long horizontal and vertical rules drawn on a page.

    Returns ``(horizontal, vertical)`` where a horizontal rule is
    ``(x0, x1, y)`` and a vertical rule is ``(x, y0, y1)``.
    """
    horizontal: list[tuple[float, float, float]] = []
    vertical: list[tuple[float, float, float]] = []
    for drawing in page.get_drawings():
        for item in drawing.get("items", []):
            if item[0] == "l":
                start, end = item[1], item[2]
                dx = abs(end.x - start.x)
                dy = abs(end.y - start.y)
                if dy <= 1 and dx >= 20:
                    horizontal.append(
                        (float(min(start.x, end.x)), float(max(start.x, end.x)),
                         float((start.y + end.y) / 2))
                    )
                elif dx <= 1 and dy >= 8:
                    vertical.append(
                        (float((start.x + end.x) / 2), float(min(start.y, end.y)),
                         float(max(start.y, end.y)))
                    )
            elif item[0] == "re":
                # Many HTML-to-PDF exporters draw rules as hairline rectangles.
                rect = fitz.Rect(item[1])
                if rect.height <= 2.5 and rect.width >= 20:
                    horizontal.append(
                        (float(rect.x0), float(rect.x1), float((rect.y0 + rect.y1) / 2))
                    )
                elif rect.width <= 2.5 and rect.height >= 8:
                    vertical.append(
                        (float((rect.x0 + rect.x1) / 2), float(rect.y0), float(rect.y1))
                    )
    return horizontal, vertical


def _coverage(
    horizontal: list[tuple[float, float, float]], y: float, x0: float, x1: float
) -> float:
    """Fraction of ``[x0, x1]`` covered by horizontal rules at ``y``."""
    intervals = sorted(
        (max(x0, left), min(x1, right))
        for left, right, line_y in horizontal
        if abs(line_y - y) <= 0.8 and right > x0 and left < x1
    )
    covered = 0.0
    cursor = x0
    for left, right in intervals:
        if right <= cursor:
            continue
        covered += right - max(left, cursor)
        cursor = max(cursor, right)
    width = x1 - x0
    return covered / width if width > 0 else 0.0


# pdf2docx renders the near-white repair rule (0.99 gray) as #FCFCFC.
_REPAIR_BORDER_COLOR = "FCFCFC"


def _repair_collapsed_table_rows(doc: fitz.Document) -> int:
    """Add invisible row separators where a collapsed table border is missing.

    HTML/CSS tables with ``border-collapse`` sometimes share the top border of
    a row with the row above, so a row (typically a merged TERBILANG/total
    band) has vertical rules but no horizontal rule of its own. pdf2docx then
    treats the band as part of the row above and redistributes its text over
    the column cells, which cuts words like "TERBILANG" into fragments.

    Drawing a near-white rule at the point where the new row's vertical rules
    start restores the row for the layout engine. Near-white separates the row
    for pdf2docx without being visible on the page; the leftover border is
    cleared again in :func:`_hide_repair_borders`.
    """
    repaired = 0
    for page in doc:
        horizontal, vertical = _rule_segments(page)
        if len(vertical) < 3:
            continue
        # Group vertical rules by the y coordinate where they start (the top
        # of a row). A cluster of at least three rules across a wide span is a
        # strong sign of a row boundary; a chart axis or a lone divider is not.
        starts: list[list[tuple[float, float, float]]] = []
        for rule in sorted(vertical, key=lambda item: item[1]):
            if starts and abs(rule[1] - starts[-1][0][1]) <= 0.8:
                starts[-1].append(rule)
            else:
                starts.append([rule])
        minimum_width = page.rect.width * 0.25
        candidates: list[tuple[float, float, float]] = []
        for group in starts:
            y = group[0][1]
            xs = sorted({round(rule[0], 1) for rule in group})
            if len(xs) < 3:
                continue
            x0, x1 = xs[0], xs[-1]
            if x1 - x0 < minimum_width:
                continue
            # Only a completely absent border is repaired. A partially drawn
            # border is intentional (e.g. the sub-header row that only spans
            # the KODE columns) and must be left alone.
            if _coverage(horizontal, y, x0, x1) > 0.1:
                continue
            # A full closing rule below proves this is a table row, not a
            # stray group of lines in a diagram.
            if not any(
                line_y > y + 3
                and line_y - y <= 40
                and _coverage(horizontal, line_y, x0, x1) >= 0.8
                for _left, _right, line_y in horizontal
            ):
                continue
            candidates.append((y, x0, x1))

        # A merged band may expose several consecutive vertical starts (e.g.
        # the Catatan strip and then the TERBILANG strip). The real row starts
        # at the last one, immediately above the closing rule; adding a line
        # for every intermediate start would draw borders that the PDF does
        # not have.
        for y, x0, x1 in candidates:
            if any(
                other_y > y
                and other_y - y <= 40
                and min(x1, other_x1) - max(x0, other_x0) > 0.8 * (x1 - x0)
                for other_y, other_x0, other_x1 in candidates
            ):
                continue
            page.draw_line(
                fitz.Point(x0, y),
                fitz.Point(x1, y),
                color=(0.99, 0.99, 0.99),
                width=0.5,
                overlay=False,
            )
            repaired += 1
            logger.debug(
                "pdf_to_docx page=%s added collapsed-row border at y=%.1f (x %.1f-%.1f)",
                page.number + 1,
                y,
                x0,
                x1,
            )
    return repaired


def _cell_border(cell, edge: str):
    """Return the ``w:tcBorders`` child for ``edge``, if the cell declares it."""
    properties = next(
        (child for child in cell if _xml_local_name(child.tag) == "tcPr"), None
    )
    if properties is None:
        return None
    borders = next(
        (child for child in properties if _xml_local_name(child.tag) == "tcBorders"),
        None,
    )
    if borders is None:
        return None
    return next(
        (child for child in borders if _xml_local_name(child.tag) == edge), None
    )


def _style_cell_border(cell, edge: str, style: str) -> bool:
    border = _cell_border(cell, edge)
    if border is None or border.get(qn("w:val")) == style:
        return False
    border.set(qn("w:val"), style)
    return True


def _hide_repair_borders(document) -> bool:
    """Clear the fake rule that :func:`_repair_collapsed_table_rows` added.

    The near-white marker gives pdf2docx the row boundary it was missing, but
    pdf2docx then also draws a black border on the shared edge (usually the
    bottom border of the row above the marker). The original PDF has no rule
    there, so the marker row's top and the previous row's bottom are switched
    off while the rows themselves stay separate.
    """
    changed = False
    for table in document.element.body.iter(qn("w:tbl")):
        rows = [child for child in table if _xml_local_name(child.tag) == "tr"]
        for index, row in enumerate(rows):
            cells = [
                child for child in row if _xml_local_name(child.tag) == "tc"
            ]
            marker = False
            for cell in cells:
                border = _cell_border(cell, "top")
                if border is None:
                    continue
                if (border.get(qn("w:val")) or "") in ("nil", "none"):
                    continue
                color = (border.get(qn("w:color")) or "").lstrip("#").upper()
                if color == _REPAIR_BORDER_COLOR:
                    marker = True
                    break
            if not marker:
                continue
            for cell in cells:
                if _style_cell_border(cell, "top", "nil"):
                    changed = True
            if index == 0:
                continue
            previous = rows[index - 1]
            for cell in previous:
                if _xml_local_name(cell.tag) != "tc":
                    continue
                if _style_cell_border(cell, "bottom", "nil"):
                    changed = True
    return changed


def _convert_layout_mode(
    ctx: ConversionContext,
    scanned_pages: list[int],
    page_count: int,
    source_image_count: int,
) -> ConversionResult:
    """Convert with pdf2docx, which preserves page geometry and visual objects."""
    from pdf2docx import Converter

    # Repair tables whose row border is missing from the PDF vector data before
    # layout analysis. The original file is still used for number fitting and
    # font embedding below.
    layout_source = ctx.input
    try:
        repair_doc = fitz.open(ctx.input)
        try:
            if _repair_collapsed_table_rows(repair_doc):
                layout_source = ctx.workdir / "layout-source.pdf"
                repair_doc.save(
                    layout_source, garbage=3, deflate=True, clean=True
                )
        finally:
            repair_doc.close()
    except Exception as exc:
        logger.warning("pdf_to_docx collapsed-row repair skipped: %s", exc)
        layout_source = ctx.input

    output = ctx.workdir / "converted.docx"
    converter = Converter(str(layout_source))
    try:
        converter.convert(str(output))
    finally:
        converter.close()

    if not output.is_file() or output.stat().st_size < 1000:
        raise ConversionError("The layout engine produced an empty Word file.")
    try:
        document = Document(str(output))
    except Exception as exc:
        raise ConversionError(
            "The layout engine produced an unreadable Word file."
        ) from exc

    text = "".join(paragraph.text for paragraph in document.paragraphs).strip()
    if not text and not document.tables and not document.inline_shapes:
        raise ConversionError("The layout engine did not preserve any readable content.")

    # pdf2docx sets page dimensions but leaves the orientation flag at portrait.
    changed = False
    for section in document.sections:
        desired = (
            WD_ORIENT.LANDSCAPE
            if section.page_width > section.page_height
            else WD_ORIENT.PORTRAIT
        )
        if section.orientation != desired:
            section.orientation = desired
            changed = True
    if _hide_repair_borders(document):
        changed = True
    numbers_fitted = _fit_table_numbers(document, ctx.input)
    if numbers_fitted:
        changed = True
    if _apply_layout_font_aliases(document):
        changed = True
    if _align_colon_columns(document, ctx.input):
        changed = True
    if _inset_border_colon_text(document):
        changed = True
    if _relax_layout_row_heights(document):
        changed = True
    if _normalise_table_ooxml(document):
        changed = True
    if changed:
        document.save(output)

    # Keep the PDF's own fonts inside the DOCX. Without them Word/LibreOffice
    # substitute wider faces, and the tab stops, column widths and row heights
    # measured from the PDF no longer fit the text.
    embedded_fonts = embed_pdf_fonts(output, ctx.input)

    import zipfile

    media: list[str] = []
    try:
        with zipfile.ZipFile(output) as archive:
            media = [
                name for name in archive.namelist() if name.startswith("word/media/")
            ]
    except Exception:
        pass

    warnings = [
        "Mode tata letak memakai pdf2docx: ukuran halaman, posisi teks, tabel, dan "
        "gambar dipertahankan. Teks tetap dapat diedit, tetapi disusun dalam kotak teks "
        "mengambang sehingga alur paragraf dapat berbeda dari mode edit.",
    ]
    _append_embedded_font_warning(warnings, embedded_fonts)
    if numbers_fitted:
        warnings.append(
            "Beberapa angka panjang disesuaikan agar tetap muat dalam satu baris di "
            "kolomnya: ukuran font diperkecil sedikit dan/atau lebar kolom digeser "
            "beberapa poin dari kolom sebelahnya."
        )
    if scanned_pages:
        warnings.append(
            "Halaman "
            + ", ".join(str(page) for page in scanned_pages[:15])
            + ("…" if len(scanned_pages) > 15 else "")
            + " tidak memiliki lapisan teks yang memadai. Halaman tersebut dipertahankan "
            "secara visual; "
            + _ocr_advice()
        )
    if source_image_count and not media:
        warnings.append(
            "PDF sumber berisi gambar, tetapi tidak ada gambar yang tersimpan di DOCX hasil "
            "mesin tata letak. Gunakan alat 'PDF Pindai ke Word (OCR)' sebagai alternatif."
        )
    if len(scanned_pages) == page_count:
        warnings.append(
            "Seluruh dokumen tampak hasil pindai. Untuk Word yang dapat diedit "
            "sepenuhnya, " + _ocr_advice()
        )
    return ConversionResult(
        output,
        f"{Path(ctx.original_name).stem or 'document'}.docx",
        DOCX_MIME,
        warnings,
    )


def convert_ocr(ctx: ConversionContext) -> ConversionResult:
    doc = _open_pdf(ctx.input)
    try:
        analysis = _analyze_pages(doc)
        return _convert_editable(ctx, doc, analysis, force_ocr=True)
    finally:
        doc.close()


def _append_embedded_font_warning(
    warnings: list[str], embedded_fonts: list[str]
) -> None:
    """Explain whether the PDF's own fonts travelled with the DOCX."""
    if embedded_fonts:
        warnings.append(
            "Font asli dari PDF disematkan ke dalam DOCX ("
            + ", ".join(embedded_fonts[:6])
            + ("…" if len(embedded_fonts) > 6 else "")
            + "), sehingga Word dan LibreOffice memakai ukuran huruf yang sama dan "
            "teks tidak bergeser karena font pengganti. Font yang disematkan adalah "
            "potongan dari PDF, jadi karakter baru yang Anda ketik sendiri dapat "
            "memakai font pengganti."
        )
    else:
        warnings.append(
            "Font asli PDF tidak dapat disematkan; Word memakai font terdekat yang "
            "tersedia, sehingga posisi teks dapat sedikit bergeser."
        )


def _convert_editable(
    ctx: ConversionContext,
    doc: fitz.Document,
    page_analysis: list[PageInfo],
    *,
    force_ocr: bool,
) -> ConversionResult:
    warnings: list[str] = [
        "Mode edit: teks diekstrak menjadi paragraf Word yang dapat Anda ubah langsung; "
        "lebar kolom tabel dipertahankan dari PDF, tetapi pemenggalan baris dan posisi "
        "paragraf bisa sedikit berbeda dari tampilan aslinya."
    ]
    if doc.page_count > MAX_PAGES:
        page_limit = MAX_PAGES
        warnings.append(
            f"Hanya {page_limit} halaman pertama yang diproses (batas keamanan)."
        )
    else:
        page_limit = doc.page_count

    # OCR only runs when explicitly set to "always" or force_ocr=True
    ocr_mode = "always" if force_ocr else str(ctx.options.get("ocr", "never")).lower()
    language = str(ctx.options.get("language", "eng"))
    keep_tables = bool(ctx.options.get("tables", True)) and not force_ocr
    # Editable mode rebuilds every page from its own block positions. Letting
    # page 2 flow straight after page 1 moves all of its content up by the
    # unused space at the bottom of page 1, which is the most visible "geser"
    # in a multi-page PDF -> Word result. Keep the source page starts unless
    # the caller explicitly turns this off.
    page_breaks = bool(ctx.options.get("page_breaks", True))
    body_size = _body_font_size(page_analysis)
    headers = _header_footer_texts(page_analysis)
    # Name each run after the face recorded in the PDF (when that face can be
    # embedded), so the editable file keeps the original typography instead of
    # falling back to the Word template's Calibri. Table cells carry plain
    # strings, so the dominant face is also set on the document styles: every
    # run without an explicit font then inherits the PDF's own family.
    font_families = PdfFontFamilies(ctx.input)
    body_family = _body_font_family(page_analysis, font_families)
    used_ocr_pages: list[int] = []
    two_column_pages: list[int] = []
    copied_images = 0

    document = Document()
    if body_family:
        for style_name in ("Normal", "Heading 1", "Heading 2", "Heading 3"):
            try:
                document.styles[style_name].font.name = body_family
            except KeyError:  # pragma: no cover - template without the style
                continue
    section = document.sections[0]
    first = page_analysis[0]
    # Margins are shared by every page of a section, so they must cover the
    # union of those pages. Deriving them from page 1 alone pushed a page whose
    # first line sat higher than page 1's down to page 1's top margin.
    margins_by_page = _page_margins(page_analysis[:page_limit], font_families)
    _apply_page_geometry(section, first.width, first.height, margins_by_page[0])
    current_size = (first.width, first.height)
    document.core_properties.title = Path(ctx.original_name).stem

    tables_source = _TableSource(ctx.input, font_families, doc)

    try:
        for info in page_analysis[:page_limit]:
            page_index = info.index
            page = doc[page_index]
            width, height = info.width, info.height
            geometry_changed = (
                abs(width - current_size[0]) > 2 or abs(height - current_size[1]) > 2
            )
            # Vertical position of the last thing written, so every block can
            # carry the gap it had in the PDF instead of collapsing onto the
            # previous line.
            previous_bottom = section.top_margin.pt
            last_paragraph = None
            flow_extra_pt = 0.0
            if page_index > 0:
                if geometry_changed:
                    section = document.add_section(WD_SECTION.NEW_PAGE)
                    _apply_page_geometry(
                        section,
                        width,
                        height,
                        margins_by_page.get(
                            page_index, _detect_margins(info, font_families)
                        ),
                    )
                    current_size = (width, height)
                elif page_breaks:
                    _add_page_break(document)
                if page_breaks or geometry_changed:
                    # Every source page starts again from the top margin, so
                    # the first block's gap must be measured from there, not
                    # from the last block of the previous page.
                    previous_bottom = section.top_margin.pt
                    last_paragraph = None
                    flow_extra_pt = 0.0
            # Word ignores space-before on the first paragraph after a page
            # break, so a page whose content starts lower than the section
            # margin would jump to the top. The first flow item on pages 2+
            # gets an exact-height spacer instead. Without a page/section break
            # the content is still continuous, so no spacer is needed.
            page_started = page_index == 0 or not (
                page_breaks or geometry_changed
            )
            available_width_inches = max(
                1.0,
                (width - section.left_margin.pt - section.right_margin.pt) / 72,
            )
            available_height_inches = max(
                1.0,
                (height - section.top_margin.pt - section.bottom_margin.pt) / 72,
            )

            needs_ocr = force_ocr or ocr_mode == "always"
            if ocr_mode == "never" and not force_ocr:
                needs_ocr = False

            if needs_ocr:
                text = page.get_text("text").strip()
                if not (text or ocr_available()):
                    warnings.append(
                        f"Halaman {page_index + 1} tampaknya hasil pindai dan tidak "
                        "memiliki lapisan teks. OCR tidak tersedia, sehingga halaman "
                        "ini dilewati."
                    )
                    continue
                try:
                    text = ocr_pdf_page(page, language=language)
                except Exception as exc:
                    warnings.append(f"OCR gagal pada halaman {page_index + 1}: {exc}")
                    continue
                if not text:
                    warnings.append(
                        f"OCR tidak menemukan teks pada halaman {page_index + 1}."
                    )
                    continue
                used_ocr_pages.append(page_index + 1)
                for content, kind in _paragraphs_from_ocr(text):
                    if kind == "li":
                        match = BULLET_RE.match(content) or NUMBER_RE.match(content)
                        if match:
                            style = (
                                "List Number"
                                if NUMBER_RE.match(content)
                                else "List Bullet"
                            )
                            document.add_paragraph(match.group(2), style=style)
                        else:
                            document.add_paragraph(content, style="List Bullet")
                    else:
                        document.add_paragraph(content)
                continue

            blocks = info.blocks

            tables: list[DetectedTable] = []
            if keep_tables:
                try:
                    tables = tables_source.collect(
                        page_index, info.has_table_rules
                    )
                except Exception:
                    warnings.append(
                        f"Tabel pada halaman {page_index + 1} tidak dapat dianalisis."
                    )

            # Photos and logos inside a table cell are placed into that cell
            # when the table is written; otherwise they are appended after it
            # and can spill onto an extra page.
            table_images: dict[int, list[tuple[dict, object]]] = {}
            deferred_images: set[int] = set()
            image_blocks = [block for block in blocks if block.get("type") == 1]
            for table_index, table in enumerate(tables):
                table_rect = fitz.Rect(table.bbox)
                for block in image_blocks:
                    block_rect = fitz.Rect(block["bbox"])
                    center = fitz.Point(
                        (block_rect.x0 + block_rect.x1) / 2,
                        (block_rect.y0 + block_rect.y1) / 2,
                    )
                    if not table_rect.contains(center):
                        continue
                    stream = _prepare_image(
                        block.get("image"),
                        block,
                        page,
                        block_rect,
                        warnings,
                        page_index + 1,
                    )
                    if stream is None:
                        continue
                    table_images.setdefault(table_index, []).append((block, stream))
                    deferred_images.add(id(block))

            text_blocks = [block for block in blocks if block.get("type") == 0]
            left = [
                block
                for block in text_blocks
                if fitz.Rect(block["bbox"]).x1 <= width / 2 + 4
            ]
            right = [
                block
                for block in text_blocks
                if fitz.Rect(block["bbox"]).x0 >= width / 2 - 4
            ]
            two_column = len(left) >= 2 and len(right) >= 2 and not tables
            if two_column:
                two_column_pages.append(page_index + 1)

            if two_column:
                ordered = sorted(left, key=lambda b: b["bbox"][1]) + sorted(
                    right, key=lambda b: b["bbox"][1]
                )
            else:
                ordered = sorted(blocks, key=lambda b: b["bbox"][1])

            table_rects = [fitz.Rect(table.bbox) for table in tables]
            emitted: set[int] = set()

            # Pictures that share a vertical band with other content (a logo
            # beside the title, two images side by side) cannot be laid out one
            # after another: the second one would move below the first and push
            # every following paragraph down. They are anchored to the page
            # instead, so the flow keeps the PDF's coordinates.
            floating_images: set[int] = set()
            if not two_column:
                content_rects = [
                    (id(block), fitz.Rect(block["bbox"])) for block in blocks
                ]
                content_rects.extend(
                    (None, fitz.Rect(table.bbox)) for table in tables
                )
                for block in blocks:
                    if block.get("type") != 1:
                        continue
                    rect = fitz.Rect(block["bbox"])
                    for other_id, other in content_rects:
                        if other_id == id(block):
                            continue
                        if min(rect.y1, other.y1) - max(rect.y0, other.y0) > 2.0:
                            floating_images.add(id(block))
                            break

            if not two_column:
                interleaved: list[tuple[float, str, object]] = []
                for block in ordered:
                    interleaved.append(
                        (block["bbox"][1], block.get("type", 0), block)
                    )
                for index, table in enumerate(tables):
                    interleaved.append((table.bbox[1], 2, (index, table)))
                interleaved.sort(key=lambda item: item[0])
                ordered = [item[2] for item in interleaved]

            for item in ordered:
                if isinstance(item, tuple):
                    index, table = item
                    if index in emitted:
                        continue
                    emitted.add(index)
                    gap = max(
                        0.0,
                        float(table.bbox[1]) - previous_bottom - flow_extra_pt,
                    )
                    if not page_started:
                        if gap > 0.5:
                            _add_spacer(document, gap, limit=height)
                            previous_bottom += gap
                            gap = 0.0
                        page_started = True
                    if last_paragraph is not None:
                        last_paragraph.paragraph_format.space_after = Pt(
                            min(gap, MAX_BLOCK_GAP_PT)
                        )
                    elif gap > 0.5:
                        # First item on a page: a table cannot carry its own
                        # space-before, so insert exact-height blank space.
                        _add_spacer(document, gap)
                    # Never let a table run past the page edge: Word then
                    # squeezes every column until the text wraps per character
                    # and the table grows onto an extra page. The source table
                    # itself already fits, so its own widths are kept whenever
                    # they are narrower than the page.
                    table_indent_in = max(
                        0.0, (table.bbox[0] - section.left_margin.pt) / 72
                    )
                    page_width_in = max(1.0, (width - 2.0) / 72)
                    _add_table(
                        document,
                        table,
                        max(1.0, page_width_in - table_indent_in),
                        table_indent_in,
                        table_images.get(index, []),
                    )
                    border_sides = (
                        table.borders if table.borders else TABLE_BORDER_SIDES
                    )
                    horizontal_borders = sum(
                        side in border_sides
                        for side in ("top", "bottom", "insideH")
                    )
                    previous_bottom = float(table.bbox[3]) + (
                        TABLE_BORDER_PT * horizontal_borders
                    )
                    last_paragraph = None
                    flow_extra_pt = TABLE_SEPARATOR_PT
                    continue

                block = item
                if id(block) in deferred_images:
                    continue
                block_rect = fitz.Rect(block["bbox"])
                gap = max(
                    0.0,
                    block_rect.y0 - previous_bottom - flow_extra_pt,
                )
                floating = (
                    block.get("type") == 1 and id(block) in floating_images
                )
                if not page_started and not floating:
                    if gap > 0.5:
                        _add_spacer(document, gap, limit=height)
                        previous_bottom += gap
                        gap = 0.0
                    page_started = True
                placement = None
                if not two_column:
                    placement = _TextPlacement(
                        left_pt=section.left_margin.pt,
                        width_pt=max(
                            1.0,
                            width - section.left_margin.pt - section.right_margin.pt,
                        ),
                        gap_pt=gap,
                    )
                if block.get("type") == 1:
                    if floating:
                        if _add_floating_image(
                            document,
                            block,
                            width,
                            height,
                            page,
                            page_index + 1,
                            warnings,
                        ):
                            copied_images += 1
                        # The anchor is a one-point paragraph in the flow; the
                        # next block's gap compensates for it. Keep it as the
                        # last paragraph so a following table's space-after is
                        # applied after every anchor.
                        flow_extra_pt += TABLE_SEPARATOR_PT
                        last_paragraph = document.paragraphs[-1]
                        continue
                    if _add_image(
                        document,
                        block,
                        available_width_inches,
                        available_height_inches,
                        page,
                        page_index + 1,
                        warnings,
                        placement=placement,
                    ):
                        copied_images += 1
                        last_paragraph = document.paragraphs[-1]
                    else:
                        last_paragraph = None
                    previous_bottom = (
                        block_rect.y1 + IMAGE_BOTTOM_LEADING_PT
                    )
                    flow_extra_pt = 0.0
                    continue

                if table_rects and any(
                    (block_rect & rect).get_area()
                    > 0.5 * max(block_rect.get_area(), 1)
                    for rect in table_rects
                ):
                    continue
                before = len(document.paragraphs)
                block_bottom = _add_text_block(
                    document,
                    block,
                    body_size,
                    headers,
                    warnings,
                    font_families,
                    placement=placement,
                )
                if len(document.paragraphs) > before:
                    last_paragraph = document.paragraphs[-1]
                    # Measure the next gap from the Word line box this block
                    # actually ends on, not from the taller PDF glyph box.
                    previous_bottom = (
                        block_bottom if block_bottom is not None else block_rect.y1
                    )
                    flow_extra_pt = 0.0
    finally:
        tables_source.close()

    if used_ocr_pages:
        warnings.insert(
            0,
            "Teks pada halaman "
            + ", ".join(str(page) for page in used_ocr_pages[:20])
            + " dihasilkan melalui OCR sehingga mungkin memiliki kesalahan pengenalan.",
        )
    if two_column_pages:
        warnings.append(
            "Halaman "
            + ", ".join(str(page) for page in two_column_pages[:15])
            + " terdeteksi sebagai dua kolom; urutan bacaan mungkin tidak sempurna."
        )

    _normalise_table_ooxml(document)
    output = ctx.workdir / "converted.docx"
    document.save(output)

    # Keep the PDF's own fonts inside the DOCX, exactly as the layout mode does:
    # the runs above are named after those faces, and without embedding them a
    # machine that lacks the font substitutes a wider one and the text reflows.
    embedded_fonts = embed_pdf_fonts(output, ctx.input)
    if embedded_fonts:
        warnings.append(
            "Jenis huruf asli PDF dipakai untuk setiap paragraf dan disematkan ke "
            "dalam DOCX ("
            + ", ".join(embedded_fonts[:6])
            + ("…" if len(embedded_fonts) > 6 else "")
            + "), jadi tampilan huruf tetap sama di komputer lain."
        )
    elif body_family:
        # Only warn when the PDF actually has a usable face that failed to
        # travel: a scanned page has no source font to preserve.
        warnings.append(
            "Font asli PDF tidak dapat disematkan, sehingga teks memakai jenis huruf "
            "bawaan Word; tampilan dapat sedikit berbeda dari PDF."
        )

    return ConversionResult(
        output,
        f"{Path(ctx.original_name).stem or 'document'}.docx",
        DOCX_MIME,
        warnings,
    )


def _line_runs(
    line: dict, families: PdfFontFamilies | None = None
) -> list[tuple[str, bool, bool, float, bool, str | None, str | None]]:
    runs: list[
        tuple[str, bool, bool, float, bool, str | None, str | None]
    ] = []
    for span in line.get("spans", []):
        text = span.get("text", "")
        if not text:
            continue
        family = families.family(str(span.get("font", ""))) if families else None
        runs.append(
            (
                text,
                _is_bold(span),
                _is_italic(span),
                float(span.get("size", 11)),
                _is_superscript(span),
                family,
                _span_color(span),
            )
        )
    return runs


def _join_line_texts(lines: list[str]) -> str:
    result = ""
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if not result:
            result = line
        elif result.endswith("-") and not result.endswith("--"):
            result = result[:-1] + line
        else:
            result = f"{result} {line}"
    return _clean(result)


def _body_font_family(
    page_analysis: list[PageInfo], families: PdfFontFamilies
) -> str | None:
    """Most used embeddable font family in the document, by character count."""
    counts: Counter[str] = Counter()
    for info in page_analysis:
        for block in info.blocks:
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    text = span.get("text", "").strip()
                    if len(text) < 12:
                        continue
                    family = families.family(str(span.get("font", "")))
                    if family:
                        counts[family] += len(text)
    return counts.most_common(1)[0][0] if counts else None


def _body_font_size(page_analysis: list[PageInfo]) -> float:
    sizes: Counter[float] = Counter()
    for info in page_analysis:
        for block in info.blocks:
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    text = span.get("text", "").strip()
                    if len(text) >= 12:
                        sizes[round(float(span.get("size", 11)) * 2) / 2] += len(text)
    if not sizes:
        return 11.0
    return sizes.most_common(1)[0][0]


def _header_footer_texts(page_analysis: list[PageInfo]) -> set[str]:
    """Find recurring running headers/footers so they are not duplicated."""
    occurrences: Counter[str] = Counter()
    sampled = 0
    for info in page_analysis:
        height = info.height
        candidates: set[str] = set()
        for block in info.blocks:
            if block.get("type") != 0:
                continue
            rect = fitz.Rect(block["bbox"])
            text = _clean(" ".join(_line_text(line) for line in block.get("lines", [])))
            if not text or len(text) > 120:
                continue
            if rect.y1 < height * 0.075 or rect.y0 > height * 0.925:
                candidates.add(text)
        for text in candidates:
            occurrences[text] += 1
        sampled += 1
    if sampled < 3:
        return set()
    threshold = max(3, int(sampled * 0.6))
    return {text for text, count in occurrences.items() if count >= threshold}


# Borders that can appear on a detected table. An empty ``DetectedTable.borders``
# tuple means the source grid could not be inspected and a full grid is used.
TABLE_BORDER_SIDES = ("top", "left", "bottom", "right", "insideH", "insideV")


@dataclass
class DetectedTable:
    """A table found by pdfplumber, with the geometry Word needs to keep it."""

    bbox: tuple[float, float, float, float]
    rows: list[list[str]]
    # Source column widths in PDF points, left to right. Empty when the
    # detector could not provide a usable grid.
    column_widths: list[float] = field(default_factory=list)
    # Source row heights in points, top to bottom. Empty when unknown.
    row_heights: list[float] = field(default_factory=list)
    # Borders that actually exist in the PDF. This keeps a form box with one
    # vertical divider from gaining a full grid of extra row lines.
    borders: tuple[str, ...] = ()
    # Cells that cover more than one column, as (row, start column, span).
    # pdfplumber reports a form box and the table inside it as two nested
    # grids; representing the union as one grid with spans keeps both the
    # header block and the body columns at their original widths.
    merges: list[tuple[int, int, int]] = field(default_factory=list)
    # Colour of the source rules as a plain OOXML hex value (no '#').
    border_color: str = "000000"
    # Runs per cell line, keyed by (row, start column). Each line is a list of
    # (text, bold, family, colour, size) so the label stays bold while its value
    # keeps the source's SemiBold cut, and so blue headings stay blue instead of
    # turning black.
    cell_runs: dict[
        tuple[int, int],
        list[list[tuple[str, bool, str | None, str | None, float | None]]],
    ] = field(default_factory=dict)
    # Distance from the table's left border to where its cell text starts.
    # Word's w:tblInd positions the text, not the border, so the indent and
    # the cell margin both need this value to keep the grid and the text at
    # their source coordinates. None means the detector could not measure it.
    cell_padding_pt: float | None = None
    # Most used text size in the table, in PDF points. Word stores sizes in
    # half-points, so 10.12pt becomes 10pt (the closest representable value).
    font_size: float | None = None


class _TableSource:
    """pdfplumber opened once per document.

    The previous implementation opened the whole PDF for every page to look
    for tables, which multiplied I/O the longer the document was.
    """

    def __init__(
        self,
        path: Path,
        families: PdfFontFamilies | None = None,
        document=None,
    ) -> None:
        self.path = path
        self.families = families
        self._pdf = None
        self._fitz = document
        self._owns_fitz = document is None

    def collect(
        self, page_index: int, has_table_rules: bool = True
    ) -> list[DetectedTable]:
        import pdfplumber

        if not has_table_rules:
            # pdfplumber's default ("lines") strategy finds tables only between
            # ruling lines and rectangle edges. Parsing a page that draws none
            # returns nothing but still costs ~170 ms per page, which dominated
            # the editable path for photo/scan pages.
            return []
        if self._pdf is None:
            self._pdf = pdfplumber.open(str(self.path))
        if page_index >= len(self._pdf.pages):
            return []
        page = self._pdf.pages[page_index]
        fitz_page = None
        try:
            if self._fitz is None:
                self._fitz = fitz.open(str(self.path))
            fitz_page = self._fitz[page_index]
        except Exception:
            fitz_page = None
        tables: list[DetectedTable] = []
        found = list(page.find_tables())
        cell_boxes = [_table_cell_boxes(table) for table in found]
        for position, table in enumerate(found):
            if _is_nested_table(position, found, cell_boxes):
                # Its text already lives in the enclosing table's cell. Emitting
                # it again duplicates the form below the table and pushes the
                # page over its height.
                continue
            raw_rows = table.extract()
            cleaned_rows: list[list[str]] = []
            kept_indices: list[int] = []
            for row_index, row in enumerate(raw_rows):
                values = ["" if cell is None else str(cell).strip() for cell in row]
                if any(values):
                    cleaned_rows.append(values)
                    kept_indices.append(row_index)
            if not cleaned_rows:
                continue
            columns = max(len(row) for row in cleaned_rows)
            if columns < 2:
                continue

            row_heights: list[float] = []
            if len(kept_indices) == len(raw_rows):
                try:
                    row_heights = [
                        max(0.0, float(row.bbox[3]) - float(row.bbox[1]))
                        for row in table.rows
                    ]
                except (AttributeError, IndexError, TypeError, ValueError):
                    row_heights = []

            # A form box with one vertical divider but no row rules is read by
            # pdfplumber as a single tall row with multi-line cells. Rebuild
            # the logical rows from the text positions so the form stays a
            # table instead of collapsing into loose paragraphs.
            rebuilt = None
            if len(cleaned_rows) == 1:
                rebuilt = _split_merged_table_row(page, table)
                if rebuilt is not None:
                    cleaned_rows, row_heights = rebuilt
            if len(cleaned_rows) < 2:
                continue

            widths: list[float] = []
            merges: list[tuple[int, int, int]] = []
            cell_runs: dict[
                tuple[int, int],
                list[list[tuple[str, bool, str | None, str | None, float | None]]],
            ] = {}
            grid = (
                None
                if rebuilt is not None
                else _grid_table(page, table, self.families, fitz_page)
            )
            cell_padding: float | None = None
            if grid is not None:
                # Rebuild rows, widths and merges from the real cell geometry.
                # ``table.columns`` gives the union bounding box of every cell
                # in a column, which is wrong as soon as a row has merged
                # cells: the widths then add up to several times the page and
                # the scaled-down columns collapse to a few points wide.
                (
                    cleaned_rows,
                    row_heights,
                    widths,
                    merges,
                    cell_runs,
                    padding,
                ) = grid
                if padding is not None:
                    cell_padding = max(0.0, min(float(padding), 15.0))
            else:
                try:
                    widths = [
                        max(0.0, float(column.bbox[2]) - float(column.bbox[0]))
                        for column in table.columns
                    ]
                except (AttributeError, IndexError, TypeError, ValueError):
                    widths = []
            if len(widths) != len(cleaned_rows[0]) or sum(widths) <= 0:
                widths = []
            sides, border_color = _detect_table_ruling(page, table.bbox)
            sizes: Counter[float] = Counter()
            for run_lines in cell_runs.values():
                for line in run_lines:
                    for part in line:
                        if part[4]:
                            sizes[part[4]] += len(part[0])
            tables.append(
                DetectedTable(
                    bbox=tuple(table.bbox),
                    rows=cleaned_rows,
                    column_widths=widths,
                    row_heights=row_heights,
                    borders=sides,
                    merges=merges,
                    border_color=border_color,
                    cell_runs=cell_runs,
                    cell_padding_pt=cell_padding,
                    font_size=(
                        max(sizes, key=lambda value: sizes[value]) if sizes else None
                    ),
                )
            )
        return tables

    def close(self) -> None:
        if self._pdf is not None:
            try:
                self._pdf.close()
            except Exception:  # pragma: no cover - defensive
                pass
            self._pdf = None
        if self._owns_fitz and self._fitz is not None:
            try:
                self._fitz.close()
            except Exception:  # pragma: no cover - defensive
                pass
            self._fitz = None


def _table_cell_boxes(table) -> list[tuple[float, float, float, float]]:
    """Unique cell rectangles of a pdfplumber table, in page coordinates."""
    boxes: list[tuple[float, float, float, float]] = []
    seen: set[tuple[float, float, float, float]] = set()
    try:
        rows = table.rows
    except AttributeError:
        return boxes
    for row in rows:
        for cell in row.cells:
            if cell is None:
                continue
            try:
                box = tuple(round(float(value), 1) for value in cell)
            except (TypeError, ValueError):
                continue
            if len(box) != 4 or box in seen:
                continue
            seen.add(box)
            boxes.append((float(cell[0]), float(cell[1]), float(cell[2]), float(cell[3])))
    return boxes


def _contains_box(
    outer: tuple[float, float, float, float],
    inner: tuple[float, float, float, float],
    tolerance: float = 1.0,
) -> bool:
    return (
        outer[0] <= inner[0] + tolerance
        and outer[1] <= inner[1] + tolerance
        and outer[2] >= inner[2] - tolerance
        and outer[3] >= inner[3] - tolerance
    )


def _is_nested_table(position: int, tables, cell_boxes) -> bool:
    """True when a table is drawn inside one cell of a larger table."""
    if len(tables) < 2:
        return False
    bbox = tuple(float(value) for value in tables[position].bbox)
    area = max(0.0, bbox[2] - bbox[0]) * max(0.0, bbox[3] - bbox[1])
    for other_index, cells in enumerate(cell_boxes):
        if other_index == position:
            continue
        other = tables[other_index]
        other_bbox = tuple(float(value) for value in other.bbox)
        other_area = max(0.0, other_bbox[2] - other_bbox[0]) * max(
            0.0, other_bbox[3] - other_bbox[1]
        )
        if other_area <= area:
            continue
        if any(_contains_box(cell, bbox) for cell in cells):
            return True
    return False


def _cluster_positions(values, tolerance: float = 1.5) -> list[float]:
    """Collapse near-identical coordinates into one grid line."""
    ordered = sorted(float(value) for value in values)
    clusters: list[list[float]] = []
    for value in ordered:
        if clusters and abs(value - clusters[-1][-1]) <= tolerance:
            clusters[-1].append(value)
        else:
            clusters.append([value])
    return [sorted(group)[len(group) // 2] for group in clusters]


def _nearest_position(positions: list[float], value: float, tolerance: float = 2.0) -> int | None:
    if not positions:
        return None
    index = min(range(len(positions)), key=lambda i: abs(positions[i] - value))
    return index if abs(positions[index] - value) <= tolerance else None


def _span_color(span: dict) -> str | None:
    """sRGB colour of a PDF span as an OOXML hex value, or None for black."""
    try:
        value = int(span.get("color", 0)) & 0xFFFFFF
    except (TypeError, ValueError):
        return None
    return None if value == 0 else f"{value:06X}"


def _cell_text_runs(
    fitz_page, box, families: PdfFontFamilies | None
) -> tuple[
    str,
    list[list[tuple[str, bool, str | None, str | None, float | None]]],
    float | None,
]:
    """Text and per-span runs of one cell, read with the PDF's own fonts.

    Spans are grouped by baseline, so a bold label and the SemiBold value next
    to it stay separate runs on one line instead of turning into one bold run.
    Each run keeps its weight, family, colour and size so the editable file
    reproduces the source's blue headings and 10.12pt table text.
    """
    try:
        data = fitz_page.get_text("dict", clip=fitz.Rect(box))
    except Exception:
        return "", [], None
    spans: list[tuple[float, float, float, float, str, str, str | None, float | None]] = []
    for block in data.get("blocks", []):
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                text = span.get("text") or ""
                if not text.strip():
                    continue
                try:
                    x0, y0, x1, y1 = (float(value) for value in span["bbox"])
                except (KeyError, TypeError, ValueError):
                    continue
                try:
                    size = float(span.get("size")) or None
                except (TypeError, ValueError):
                    size = None
                spans.append(
                    (
                        x0,
                        y0,
                        x1,
                        y1,
                        text,
                        str(span.get("font") or ""),
                        _span_color(span),
                        size,
                    )
                )
    if not spans:
        return "", [], None
    text_left = min(span[0] for span in spans)
    spans.sort(key=lambda item: ((item[1] + item[3]) / 2, item[0]))

    grouped: list[
        tuple[
            float,
            list[tuple[float, float, float, float, str, str, str | None, float | None]],
        ]
    ] = []
    for span in spans:
        center = (span[1] + span[3]) / 2
        if grouped and abs(center - grouped[-1][0]) <= 2.5:
            grouped[-1][1].append(span)
        else:
            grouped.append((center, [span]))

    text_lines: list[str] = []
    run_lines: list[list[tuple[str, bool, str | None, str | None, float | None]]] = []
    for _center, line_spans in grouped:
        line_spans.sort(key=lambda item: item[0])
        runs: list[tuple[str, bool, str | None, str | None, float | None]] = []
        line_text = ""
        previous_x1 = None
        for x0, _y0, x1, _y1, text, name, color, size in line_spans:
            if (
                previous_x1 is not None
                and x0 - previous_x1 > 1.0
                and runs
                and not runs[-1][0].endswith(" ")
                and not text.startswith(" ")
            ):
                runs[-1] = (runs[-1][0] + " ",) + runs[-1][1:]
                line_text += " "
            weight = _font_weight(name)
            family = families.family(name) if families is not None else None
            carries = _family_carries_weight(family)
            bold = weight in ("bold", "semibold") and not carries
            if (
                runs
                and runs[-1][1:] == (bold, family, color, size)
            ):
                runs[-1] = (runs[-1][0] + text,) + runs[-1][1:]
            else:
                runs.append((text, bold, family, color, size))
            line_text += text
            previous_x1 = x1
        text_lines.append(line_text)
        run_lines.append(runs)
    return "\n".join(text_lines).strip("\n"), run_lines, text_left


def _grid_table(
    page, table, families: PdfFontFamilies | None = None, fitz_page=None
) -> (
    tuple[
        list[list[str]],
        list[float],
        list[float],
        list[tuple[int, int, int]],
        dict[
            tuple[int, int],
            list[list[tuple[str, bool, str | None, str | None, float | None]]],
        ],
        float | None,
    ]
    | None
):
    """Rebuild a table as one rectangular grid that fits Word.

    Every distinct cell edge becomes a grid line, so the union of a form box
    and the table inside it is one grid. Cells that cover several columns are
    recorded as merges instead of being squashed into one column, which keeps
    the original column widths (and therefore the page count) intact.
    """
    try:
        row_boxes = [tuple(float(value) for value in row.bbox) for row in table.rows]
        row_cells = [
            [
                tuple(float(value) for value in cell)
                for cell in row.cells
                if cell is not None
            ]
            for row in table.rows
        ]
    except (AttributeError, TypeError, ValueError):
        return None
    if len(row_boxes) < 2 or not row_cells:
        return None

    xs = _cluster_positions(
        [value for cells in row_cells for box in cells for value in (box[0], box[2])]
    )
    if len(xs) < 3:
        return None
    columns = len(xs) - 1

    rows = [[""] * columns for _ in row_boxes]
    merges: list[tuple[int, int, int]] = []
    cell_runs: dict[
        tuple[int, int],
        list[list[tuple[str, bool, str | None, str | None, float | None]]],
    ] = {}
    text_lefts: list[float] = []
    for row_index, cells in enumerate(row_cells):
        starts: set[int] = set()
        for box in cells:
            start = _nearest_position(xs, box[0])
            end = _nearest_position(xs, box[2])
            if start is None or end is None or end <= start:
                continue
            if start in starts:
                continue
            starts.add(start)
            run_lines: (
                list[
                    list[tuple[str, bool, str | None, str | None, float | None]]
                ]
                | None
            ) = None
            if fitz_page is not None:
                text, run_lines, text_left = _cell_text_runs(
                    fitz_page, box, families
                )
                if text_left is not None:
                    text_lefts.append(text_left)
            else:
                try:
                    text = (
                        page.crop(box, strict=False).extract_text() or ""
                    ).replace("\r", "").strip("\n")
                except Exception:
                    text = ""
            text = text.replace("\r", "").strip("\n")
            if text:
                if rows[row_index][start]:
                    rows[row_index][start] += "\n" + text
                    run_lines = None
                else:
                    rows[row_index][start] = text
                    if run_lines is not None:
                        cell_runs[(row_index, start)] = run_lines
            if end - start > 1:
                merges.append((row_index, start, end - start))

    widths = [xs[index + 1] - xs[index] for index in range(columns)]
    if any(width <= 0 for width in widths):
        return None
    heights = [max(0.0, box[3] - box[1]) for box in row_boxes]
    padding = min(text_lefts) - xs[0] if text_lefts else None
    return rows, heights, widths, merges, cell_runs, padding


def _split_merged_table_row(
    page, table
) -> tuple[list[list[str]], list[float]] | None:
    """Rebuild rows for a table pdfplumber merged into one tall row.

    Form boxes often have an outer border and a single vertical divider but no
    horizontal rules. pdfplumber then returns one row whose cells contain every
    label or value on separate lines. Grouping the words by their vertical
    position recovers the real rows, including rows whose value is empty.
    """
    if len(table.rows) != 1:
        return None
    cell_boxes = list(table.rows[0].cells)
    # Only two-column label/value forms are safe to split this way; a wide
    # merged table may legitimately contain multi-line cells in one row.
    if len(cell_boxes) != 2 or len(table.columns) != 2:
        return None

    entries: list[tuple[float, int, str]] = []
    for column_index, cell_bbox in enumerate(cell_boxes):
        try:
            words = page.crop(cell_bbox, strict=False).extract_words()
        except Exception:
            return None
        lines: list[tuple[float, list[dict]]] = []
        for word in sorted(words, key=lambda w: (float(w["top"]), float(w["x0"]))):
            top = float(word["top"])
            if lines and abs(top - lines[-1][0]) <= 3:
                lines[-1][1].append(word)
            else:
                lines.append((top, [word]))
        for top, line_words in lines:
            text = " ".join(
                word["text"]
                for word in sorted(line_words, key=lambda w: float(w["x0"]))
            ).strip()
            if text:
                entries.append((top, column_index, text))

    if len(entries) < 4:
        return None
    entries.sort(key=lambda entry: (entry[0], entry[1]))

    logical: list[tuple[float, dict[int, str]]] = []
    for top, column_index, text in entries:
        if logical and abs(top - logical[-1][0]) <= 4:
            row = logical[-1][1]
            row[column_index] = (row.get(column_index, "") + " " + text).strip()
        else:
            logical.append((top, {column_index: text}))
    if len(logical) < 2:
        return None

    rows: list[list[str]] = []
    heights: list[float] = []
    table_bottom = float(table.bbox[3])
    for index, (top, values) in enumerate(logical):
        rows.append([values.get(column, "") for column in range(len(cell_boxes))])
        if index + 1 < len(logical):
            height = logical[index + 1][0] - top
        else:
            height = table_bottom - top
        heights.append(max(10.0, min(height, 96.0)))
    return rows, heights


def _edge_color_hex(edge) -> str | None:
    """Rule colour of one pdfplumber edge as ``RRGGBB``.

    Returns an empty string when the edge carries no colour information (a
    plain stroked line, which is black), and None for an invisible white fill.
    """
    values = edge.get("non_stroking_color")
    if values is None:
        values = edge.get("stroking_color")
    if values is None:
        return ""
    if isinstance(values, (int, float)):
        components = [float(values)]
    else:
        try:
            components = [float(value) for value in values]
        except (TypeError, ValueError):
            return ""
    if len(components) == 1:
        components = components * 3
    elif len(components) == 4:  # CMYK
        cyan, magenta, yellow, black = components
        components = [
            (1 - cyan) * (1 - black),
            (1 - magenta) * (1 - black),
            (1 - yellow) * (1 - black),
        ]
    if len(components) < 3:
        return None
    channels = [max(0, min(255, round(value * 255))) for value in components[:3]]
    if min(channels) >= 247:  # white background, not a visible rule
        return None
    return "".join(f"{channel:02X}" for channel in channels)


def _detect_table_ruling(page, bbox) -> tuple[tuple[str, ...], str]:
    """Return the source borders inside ``bbox`` and their dominant colour.

    Forms print each cell side as its own short segment, so a border is only
    recognised by how much of the table edge it covers, never by a single
    full-width line. Invisible (white) fills are ignored.
    """
    try:
        x0, top, x1, bottom = (float(value) for value in bbox)
        edges = list(page.edges)
    except (AttributeError, TypeError, ValueError):
        return TABLE_BORDER_SIDES, "000000"
    if x1 <= x0 or bottom <= top or not edges:
        return TABLE_BORDER_SIDES, "000000"

    tolerance = 3.0
    width = x1 - x0
    height = bottom - top
    coverage = {side: 0.0 for side in TABLE_BORDER_SIDES}
    colour_weight: dict[str, float] = {}
    for edge in edges:
        try:
            ex0 = float(edge["x0"])
            ex1 = float(edge["x1"])
            etop = float(edge["top"])
            ebottom = float(edge["bottom"])
        except (KeyError, TypeError, ValueError):
            continue
        colour = _edge_color_hex(edge)
        if colour is None:
            continue
        colour = colour or "000000"
        side = None
        overlap = 0.0
        if abs(ebottom - etop) <= tolerance:  # horizontal rule
            overlap = max(0.0, min(x1, ex1) - max(x0, ex0))
            if overlap <= 0:
                continue
            if abs(etop - top) <= tolerance:
                side = "top"
            elif abs(etop - bottom) <= tolerance:
                side = "bottom"
            elif top + tolerance < etop < bottom - tolerance:
                side = "insideH"
        elif abs(ex1 - ex0) <= tolerance:  # vertical rule
            overlap = max(0.0, min(bottom, ebottom) - max(top, etop))
            if overlap <= 0:
                continue
            if abs(ex0 - x0) <= tolerance:
                side = "left"
            elif abs(ex0 - x1) <= tolerance:
                side = "right"
            elif x0 + tolerance < ex0 < x1 - tolerance:
                side = "insideV"
        if side is None:
            continue
        coverage[side] += overlap
        colour_weight[colour] = colour_weight.get(colour, 0.0) + overlap

    sides = tuple(
        side
        for side in TABLE_BORDER_SIDES
        if coverage[side] >= 0.5 * (width if side in ("top", "bottom", "insideH") else height)
    )
    if not sides:
        return TABLE_BORDER_SIDES, "000000"
    colour = max(colour_weight, key=colour_weight.get) if colour_weight else "000000"
    return sides, colour


def _detect_table_borders(page, bbox) -> tuple[str, ...]:
    return _detect_table_ruling(page, bbox)[0]


def _block_text(
    block: dict, families: PdfFontFamilies | None = None
) -> tuple[
    str,
    list[tuple[str, bool, bool, float, bool, str | None, str | None]],
]:
    lines = []
    runs: list[
        tuple[str, bool, bool, float, bool, str | None, str | None]
    ] = []
    for line in block.get("lines", []):
        text = _line_text(line)
        if text:
            lines.append(text)
            runs.extend(_line_runs(line, families))
    return _join_line_texts(lines), runs


def _classify_text_block_for_heading(
    text: str,
    max_size: float,
    body_size: float,
    bold: bool,
    line_count: int,
) -> tuple[str, int | None]:
    """Return ('p' | 'h' | 'li', level) for a block of text."""
    bullet = BULLET_RE.match(text)
    numbered = NUMBER_RE.match(text)
    if bullet or numbered:
        return "li", 1 if numbered else 0
    if line_count <= 3 and len(text) <= 120:
        ratio = max_size / body_size if body_size else 1
        if ratio >= 1.45:
            return "h", 1
        if ratio >= 1.24:
            return "h", 2
        if ratio >= 1.1 and bold:
            return "h", 3
        if ratio >= 1.6:
            return "h", 1
    return "p", None


def _add_runs(
    paragraph,
    runs: list[tuple[str, bool, bool, float, bool, str | None, str | None]],
    *,
    bold_all: bool = False,
    color_all: bool = False,
) -> None:
    for text, bold, italic, size, superscript, family, color in runs:
        if not text:
            continue
        run = paragraph.add_run(text)
        # The face itself may already be a SemiBold/Bold cut; marking the run
        # bold would stack synthetic weight on top of it.
        if _family_carries_weight(family):
            run.bold = False
        else:
            run.bold = True if bold_all else bold
        run.italic = italic
        if color:
            run.font.color.rgb = RGBColor.from_string(color)
        elif color_all:
            # A Heading style would otherwise recolour black source text.
            run.font.color.rgb = RGBColor.from_string("000000")
        if superscript:
            run.font.superscript = True
        if size and 6 <= size <= 48:
            run.font.size = Pt(round(size * 2) / 2)
        if family:
            run.font.name = family


# Word's built-in table grid adds a wide default padding. These values keep
# text close to the source position while still leaving the cell border clear.
TABLE_LEFT_MARGIN_TWIPS = 60
TABLE_RIGHT_MARGIN_TWIPS = 40


def _table_column_widths(
    detected: DetectedTable, columns: int, max_width_inches: float
) -> list[float]:
    """Column widths in points, taken from the PDF unless they do not fit."""
    max_width_pt = max(36.0, max_width_inches * 72)
    widths = [float(width) for width in detected.column_widths]
    if len(widths) != columns or sum(widths) <= 0:
        fallback = float(detected.bbox[2]) - float(detected.bbox[0])
        if fallback <= 0:
            fallback = max_width_pt
        fallback = min(fallback, max_width_pt)
        return [fallback / columns] * columns
    widths = [max(18.0, width) for width in widths]
    total = sum(widths)
    if total > max_width_pt:
        scale = max_width_pt / total
        widths = [width * scale for width in widths]
    return widths


def _is_label_value_table(rows: list[list[str]]) -> bool:
    """True when the first column holds labels for the second column.

    Some PDFs keep the colon in the label cell (``Label :``), others draw the
    colon as the first character of the value cell (``: value``). Both are the
    same form layout and should be rebuilt the same way.
    """
    value_lines = [
        line.strip()
        for row in rows
        for line in (row[1] if len(row) > 1 else "").splitlines()
        if line.strip()
    ]
    values_have_colons = len(value_lines) >= 2 and sum(
        1 for line in value_lines if line.startswith(":")
    ) >= math.ceil(len(value_lines) * 0.6)

    lines = 0
    labels = 0
    for row in rows:
        value = row[0] if row else ""
        for line in value.splitlines():
            line = line.strip()
            if not line:
                continue
            lines += 1
            if LABEL_COLON_RE.match(line) or values_have_colons:
                labels += 1
    return labels >= 2 and labels >= math.ceil(lines * 0.6)


def _set_table_layout(table, total_width_pt: float, indent_pt: float) -> None:
    """Pin the table to the source width and position (fixed layout)."""
    tbl_pr = table._tbl.tblPr
    tbl_width = tbl_pr.find(qn("w:tblW"))
    if tbl_width is not None:
        tbl_width.set(qn("w:type"), "dxa")
        tbl_width.set(qn("w:w"), str(int(total_width_pt * 20)))
    tbl_indent = OxmlElement("w:tblInd")
    tbl_indent.set(qn("w:w"), str(round(indent_pt * 20)))
    tbl_indent.set(qn("w:type"), "dxa")
    tbl_pr.insert_element_before(
        tbl_indent,
        "w:tblBorders",
        "w:shd",
        "w:tblLayout",
        "w:tblCellMar",
        "w:tblLook",
        "w:tblCaption",
        "w:tblDescription",
        "w:tblPrChange",
    )


def _set_table_cell_margins(
    table, left_twips: int = TABLE_LEFT_MARGIN_TWIPS
) -> None:
    tbl_pr = table._tbl.tblPr
    existing = tbl_pr.find(qn("w:tblCellMar"))
    if existing is not None:
        tbl_pr.remove(existing)
    margins = OxmlElement("w:tblCellMar")
    for side, value in (
        ("top", 0),
        ("left", max(0, int(left_twips))),
        ("bottom", 0),
        ("right", TABLE_RIGHT_MARGIN_TWIPS),
    ):
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), str(value))
        node.set(qn("w:type"), "dxa")
        margins.append(node)
    tbl_pr.insert_element_before(
        margins,
        "w:tblLook",
        "w:tblCaption",
        "w:tblDescription",
        "w:tblPrChange",
    )


BORDER_CONTAINERS = {"tblBorders", "tcBorders", "pBdr"}
# Cell margins also accept the newer start/end names; older suites only know
# left/right.
MARGIN_CONTAINERS = {"tcMar", "tblCellMar"}
_BORDER_CHILD_ORDER = (
    "top",
    "start",
    "left",
    "bottom",
    "end",
    "right",
    "insideH",
    "insideV",
    "tl2br",
    "tr2bl",
    "between",
    "bar",
)


def _xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _table_cell_width(cell) -> tuple[int, int] | None:
    """Return ``(grid_span, width_twips)`` for a table cell, or ``None``."""
    properties = next(
        (child for child in cell if _xml_local_name(child.tag) == "tcPr"), None
    )
    if properties is None:
        return None
    span = 1
    width: int | None = None
    for child in properties:
        local = _xml_local_name(child.tag)
        if local == "gridSpan":
            try:
                span = max(1, int(child.get(qn("w:val")) or 1))
            except (TypeError, ValueError):
                return None
        elif local == "tcW":
            if (child.get(qn("w:type")) or "dxa") != "dxa":
                return None
            try:
                width = int(round(float(child.get(qn("w:w")) or 0)))
            except (TypeError, ValueError):
                return None
    if width is None or width <= 0:
        return None
    return span, width


def _write_table_grid(table, widths: list[int]) -> bool:
    """Write ``w:tblGrid`` with one ``w:gridCol`` per real column width.

    ``widths`` are in twips and must describe the same columns the cells use.
    Word lays a table out from its cells and ignores a wrong grid, but
    LibreOffice and WPS follow the grid, so every table builder here writes it
    explicitly instead of leaving whatever default the library produced.
    """
    element = getattr(table, "_tbl", table)
    grid = element.tblGrid
    if grid is None:
        grid = OxmlElement("w:tblGrid")
        properties = element.tblPr
        if properties is not None:
            properties.addnext(grid)
        else:
            element.insert(0, grid)
    columns = [
        child for child in grid if _xml_local_name(child.tag) == "gridCol"
    ]
    changed = False
    for index, width in enumerate(widths):
        if index < len(columns):
            column = columns[index]
        else:
            column = OxmlElement("w:gridCol")
            grid.append(column)
            columns.append(column)
        if column.get(qn("w:w")) != str(width):
            column.set(qn("w:w"), str(width))
            changed = True
    for extra in columns[len(widths) :]:
        grid.remove(extra)
        changed = True

    total = sum(widths)
    properties = element.tblPr
    declared = properties.find(qn("w:tblW"))
    if declared is None:
        declared = OxmlElement("w:tblW")
        properties.insert_element_before(
            declared,
            "w:jc",
            "w:tblCellSpacing",
            "w:tblInd",
            "w:tblBorders",
            "w:shd",
            "w:tblLayout",
            "w:tblCellMar",
            "w:tblLook",
            "w:tblCaption",
            "w:tblDescription",
            "w:tblPrChange",
        )
    if (
        (declared.get(qn("w:type")) or "") != "dxa"
        or (declared.get(qn("w:w")) or "") != str(total)
    ):
        declared.set(qn("w:type"), "dxa")
        declared.set(qn("w:w"), str(total))
        changed = True
    return changed


def _align_table_grids(document) -> bool:
    """Rebuild ``w:tblGrid`` from the widths the cells already declare.

    pdf2docx gives every table a grid of equal-width columns while each cell
    keeps the width measured in the PDF. Word lays such a table out from the
    cell widths, but LibreOffice and WPS follow the grid, so columns collapse
    and long amounts wrap on the server even though the same DOCX looks
    correct in Word. The cell widths are consistent (rows share one total and
    their boundaries line up), so the real grid can be recovered as the union
    of every row's cumulative boundaries. When the rows disagree, the widths of
    a row without merged cells are used instead, so the grid still matches the
    columns the cells declare. Only tables whose cells expose no usable widths
    are left untouched.
    """
    changed = False
    for table in document.element.body.iter(qn("w:tbl")):
        grid = next(
            (child for child in table if _xml_local_name(child.tag) == "tblGrid"),
            None,
        )
        if grid is None:
            continue
        columns = [
            child for child in grid if _xml_local_name(child.tag) == "gridCol"
        ]
        if not columns:
            continue
        rows = [child for child in table if _xml_local_name(child.tag) == "tr"]
        if not rows:
            continue
        row_boundaries: list[list[int]] = []
        row_spans: list[list[int]] = []
        aligned = True
        usable = True
        total: int | None = None
        for row in rows:
            cells = [
                child for child in row if _xml_local_name(child.tag) == "tc"
            ]
            if not cells:
                usable = False
                break
            boundaries = [0]
            spans: list[int] = []
            for cell in cells:
                info = _table_cell_width(cell)
                if info is None:
                    usable = False
                    break
                span, width = info
                spans.append(span)
                boundaries.append(boundaries[-1] + width)
            if not usable:
                break
            if total is None:
                total = boundaries[-1]
            elif boundaries[-1] != total:
                # Keep collecting rows: a later row may still describe the
                # real column widths even though this one is a placeholder.
                aligned = False
            row_boundaries.append(boundaries)
            row_spans.append(spans)
        if not usable or not row_boundaries or not total:
            continue

        widths: list[int] | None = None
        if aligned:
            boundaries = sorted(
                {value for current in row_boundaries for value in current}
            )
            candidate = [
                right - left for left, right in zip(boundaries, boundaries[1:])
            ]
            index = {value: position for position, value in enumerate(boundaries)}
            if (
                len(candidate) == len(columns)
                and all(width > 0 for width in candidate)
                and not any(
                    index[end] - index[start] != span
                    for current, spans in zip(row_boundaries, row_spans)
                    for start, end, span in zip(current, current[1:], spans)
                )
            ):
                widths = candidate
        if widths is None:
            # Rows disagree: a row without merged cells still spells out every
            # column width exactly, so use it rather than keeping a uniform
            # default grid that LibreOffice would follow. Such a row must also
            # span the table's full width: pdf2docx often adds placeholder
            # cells to the continuation of a vertically merged header, and
            # those cells are narrower than the cells they continue. Using
            # them would shrink the URAIAN/Jumlah columns and wrap long
            # amounts onto a second page.
            for boundaries, spans in zip(row_boundaries, row_spans):
                if (
                    len(spans) == len(columns)
                    and all(span == 1 for span in spans)
                    and boundaries[-1] == total
                ):
                    widths = [
                        right - left
                        for left, right in zip(boundaries, boundaries[1:])
                    ]
                    break
        if widths is None:
            continue

        if _write_table_grid(table, widths):
            changed = True
    return changed


def _normalise_table_ooxml(document) -> bool:
    """Make the converted table XML valid for Word, WPS and LibreOffice alike.

    pdf2docx writes ``w:sz`` as a float (``5.5999...``), puts a ``#`` in
    ``w:color`` and repeats ``w:tcMar`` once per cell edge. Word is forgiving,
    the other suites are not. Values are rounded/clamped to the schema and
    ``w:start``/``w:end`` are renamed to the older ``w:left``/``w:right`` names
    every suite understands.
    """
    changed = False
    body = document.element.body

    def rename_start_end(parent) -> bool:
        renamed = False
        for old, new in (("start", "left"), ("end", "right")):
            for node in list(parent):
                if _xml_local_name(node.tag) != old:
                    continue
                twin = next(
                    (
                        sibling
                        for sibling in parent
                        if _xml_local_name(sibling.tag) == new
                    ),
                    None,
                )
                if twin is not None:
                    parent.remove(node)
                else:
                    node.tag = qn(f"w:{new}")
                renamed = True
        return renamed

    for parent in body.iter():
        local = _xml_local_name(parent.tag)
        if local in MARGIN_CONTAINERS:
            if rename_start_end(parent):
                changed = True
            continue
        if local not in BORDER_CONTAINERS:
            continue
        if rename_start_end(parent):
            changed = True
        for node in list(parent):
            if _xml_local_name(node.tag) not in _BORDER_CHILD_ORDER:
                continue
            size = node.get(qn("w:sz"))
            if size is not None:
                try:
                    rounded = max(2, min(96, int(round(float(size)))))
                except (TypeError, ValueError):
                    rounded = 6
                if str(rounded) != size:
                    node.set(qn("w:sz"), str(rounded))
                    changed = True
            space = node.get(qn("w:space"))
            if space is not None:
                try:
                    rounded = max(0, min(31, int(round(float(space)))))
                except (TypeError, ValueError):
                    rounded = 0
                if str(rounded) != space:
                    node.set(qn("w:space"), str(rounded))
                    changed = True

    # A colour is a six-digit hex value, never a CSS colour.
    for element in body.iter():
        for attribute in ("color", "fill"):
            value = element.get(qn(f"w:{attribute}"))
            if not value or not value.startswith("#"):
                continue
            cleaned = value.lstrip("#")
            if re.fullmatch(r"[0-9A-Fa-f]{6}", cleaned):
                element.set(qn(f"w:{attribute}"), cleaned.upper())
            else:
                element.set(qn(f"w:{attribute}"), "auto")
            changed = True

    # Only one set of cell margins is allowed per cell.
    for properties in body.iter():
        if _xml_local_name(properties.tag) != "tcPr":
            continue
        margins = [
            child
            for child in list(properties)
            if _xml_local_name(child.tag) == "tcMar"
        ]
        for duplicate in margins[1:]:
            properties.remove(duplicate)
            changed = True

    if _align_table_grids(document):
        changed = True

    return changed


def _set_table_borders(
    table, sides: tuple[str, ...], color: str = "000000"
) -> None:
    """Draw only the borders that exist in the source PDF.

    ``w:sz`` is an integer count of eighths of a point and ``w:color`` a plain
    six-digit hex value; Word tolerates anything else, WPS and LibreOffice do
    not, so both are normalised here.
    """
    tbl_pr = table._tbl.tblPr
    existing = tbl_pr.find(qn("w:tblBorders"))
    if existing is not None:
        tbl_pr.remove(existing)
    borders = OxmlElement("w:tblBorders")
    for side in TABLE_BORDER_SIDES:
        node = OxmlElement(f"w:{side}")
        if side in sides:
            node.set(qn("w:val"), "single")
            node.set(qn("w:sz"), "6")
            node.set(qn("w:space"), "0")
            node.set(qn("w:color"), color.lstrip("#").upper())
        else:
            node.set(qn("w:val"), "nil")
        borders.append(node)
    tbl_pr.insert_element_before(
        borders,
        "w:shd",
        "w:tblLayout",
        "w:tblCellMar",
        "w:tblLook",
        "w:tblCaption",
        "w:tblDescription",
        "w:tblPrChange",
    )


def _table_cell_for_point(
    detected: DetectedTable, widths: list[float], point: tuple[float, float]
) -> tuple[int, int] | None:
    """Find the merged cell that contains a PDF-space point."""
    x, y = point
    x0, y0, x1, y1 = detected.bbox
    if not (x0 - 1 <= x <= x1 + 1 and y0 - 1 <= y <= y1 + 1):
        return None

    row_index = len(detected.rows) - 1
    cursor = y0
    for index, height in enumerate(detected.row_heights[: len(detected.rows)]):
        if cursor <= y < cursor + height:
            row_index = index
            break
        cursor += height

    source = detected.column_widths
    if len(source) != len(widths) or sum(source) <= 0:
        source = widths
    column_index = len(widths) - 1
    cursor = x0
    for index, width in enumerate(source):
        if cursor <= x < cursor + width:
            column_index = index
            break
        cursor += width

    for row, start, span in detected.merges:
        if row == row_index and start <= column_index < start + span:
            return row_index, start
    return row_index, column_index


def _word_font_size(size: float | None, fallback: float) -> float:
    """Closest size Word can store (it uses half-points) to a PDF size."""
    value = size if size and 1.0 <= size <= 48.0 else fallback
    return round(value * 2) / 2


def _dominant_cell_style(
    run_lines: list[list[tuple[str, bool, str | None, str | None, float | None]]]
    | None,
) -> tuple[str | None, float | None]:
    """Most used colour and size of a cell, weighted by character count."""
    if not run_lines:
        return None, None
    colors: Counter[str] = Counter()
    sizes: Counter[float] = Counter()
    for line in run_lines:
        for text, _bold, _family, color, size in line:
            if color:
                colors[color] += len(text)
            if size:
                sizes[size] += len(text)
    color = max(colors, key=lambda value: colors[value]) if colors else None
    size = max(sizes, key=lambda value: sizes[value]) if sizes else None
    return color, size


def _add_table(
    document,
    detected: DetectedTable,
    max_width_inches: float,
    indent_inches: float = 0.0,
    images: list[tuple[dict, object]] | None = None,
):
    rows = detected.rows
    columns = max(len(row) for row in rows)
    # Work in whole twips: ``w:tblGrid``, ``w:tblW`` and every cell width are
    # written from this one list, so LibreOffice/WPS cannot disagree with Word
    # about where the column boundaries are because of rounding.
    grid_widths = [
        max(1, int(round(width * 20)))
        for width in _table_column_widths(detected, columns, max_width_inches)
    ]
    widths = [width / 20 for width in grid_widths]
    padding_pt = (
        float(TABLE_LEFT_MARGIN_TWIPS) / 20
        if detected.cell_padding_pt is None
        else max(0.0, min(float(detected.cell_padding_pt), 15.0))
    )
    table = document.add_table(rows=len(rows), cols=columns)
    table.style = "Table Grid"
    table.autofit = False
    table.alignment = WD_TABLE_ALIGNMENT.LEFT
    # Word measures w:tblInd from the margin to the cell *text*, not to the
    # table border. Adding the cell padding puts the border back on the PDF's
    # table edge and the text on the PDF's text edge at the same time.
    _set_table_layout(
        table, sum(widths), indent_inches * 72 + padding_pt
    )
    _set_table_cell_margins(table, round(padding_pt * 20))
    _set_table_borders(
        table,
        detected.borders if detected.borders else TABLE_BORDER_SIDES,
        detected.border_color,
    )
    _write_table_grid(table, grid_widths)
    for column_index, width in enumerate(grid_widths):
        table.columns[column_index].width = Twips(width)
    for row_index, height in enumerate(detected.row_heights[: len(rows)]):
        table_row = table.rows[row_index]
        table_row.height = Pt(max(10.0, min(float(height), 96.0)))
        table_row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST

    label_values = _is_label_value_table(rows)
    table_size = detected.font_size or 9.5

    # Apply the merged cells before filling them, so a header block that spans
    # several body columns is one cell again instead of text crammed into the
    # first column (and so its text is not written several times).
    merges: list[tuple[int, int, int]] = []
    for row_index, start, span in detected.merges:
        if row_index >= len(rows) or start < 0 or span < 2:
            continue
        end = start + span - 1
        if end >= columns:
            continue
        try:
            table.cell(row_index, start).merge(table.cell(row_index, end))
        except Exception:
            continue
        merges.append((row_index, start, span))
    merge_span = {(row_index, start): span for row_index, start, span in merges}
    covered = {
        (row_index, start + offset)
        for row_index, start, span in merges
        for offset in range(1, span)
    }

    # Pictures that sit inside a table cell (a logo in a form header) belong in
    # that cell. Appending them after the table instead leaves them on a page
    # of their own.
    picture_cells: set[tuple[int, int]] = set()
    for block, stream in images or []:
        bbox = block.get("bbox") or (0, 0, 0, 0)
        target = _table_cell_for_point(
            detected,
            widths,
            ((float(bbox[0]) + float(bbox[2])) / 2, (float(bbox[1]) + float(bbox[3])) / 2),
        )
        if target is None:
            continue
        cell = table.cell(*target)
        span = merge_span.get(target, 1)
        cell_width = sum(widths[target[1] : target[1] + span])
        picture_width = min(
            max(12.0, cell_width - 4.0), max(12.0, float(bbox[2]) - float(bbox[0]))
        )
        paragraph = cell.paragraphs[0]
        run = paragraph.add_run()
        try:
            run.add_picture(stream, width=Pt(picture_width))
        except Exception:
            continue
        run.add_break(WD_BREAK.LINE)
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        picture_cells.add(target)

    for row_index, row in enumerate(rows):
        for column_index in range(columns):
            if (row_index, column_index) in covered:
                continue
            value = row[column_index] if column_index < len(row) else ""
            cell = table.cell(row_index, column_index)
            span = merge_span.get((row_index, column_index), 1)
            column_width = sum(widths[column_index : column_index + span])
            cell.width = Twips(sum(grid_widths[column_index : column_index + span]))
            # PDF table text is normally centred in its row; top alignment
            # made every cell read a few points higher than the source.
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            lines = value.splitlines() or [""]
            styled_lines = (
                detected.cell_runs.get((row_index, column_index))
                if not label_values
                else None
            )
            for line_index, line in enumerate(lines):
                paragraph = (
                    cell.paragraphs[0]
                    if line_index == 0
                    else cell.add_paragraph()
                )
                paragraph.paragraph_format.space_before = Pt(0)
                paragraph.paragraph_format.space_after = Pt(0)

                styled = (
                    styled_lines[line_index]
                    if styled_lines is not None and line_index < len(styled_lines)
                    else None
                )
                if styled is not None and "".join(
                    part[0] for part in styled
                ) == line:
                    # Keep the PDF's own weight per word: a bold label followed
                    # by a SemiBold value stays two different runs instead of
                    # one bolded line. Colour and size travel with each run, so
                    # blue headings and the source font size survive as well.
                    for text, bold, family, color, size in styled:
                        if not text:
                            continue
                        run = paragraph.add_run(text)
                        run.bold = bold
                        if family:
                            run.font.name = family
                        if color:
                            run.font.color.rgb = RGBColor.from_string(color)
                        run.font.size = Pt(_word_font_size(size, table_size))
                    continue

                label = (
                    LABEL_COLON_RE.match(line.strip())
                    if label_values and column_index == 0
                    else None
                )
                if label:
                    label_text = label.group("label").rstrip()
                    # Keep the colon in a fixed column just before the value
                    # cell instead of letting Word place it after the label.
                    # A label too long for that stop would wrap, so leave it
                    # inline with its colon.
                    if len(label_text) * 5.0 + 8 <= column_width - 12:
                        paragraph.paragraph_format.tab_stops.clear_all()
                        paragraph.paragraph_format.tab_stops.add_tab_stop(
                            Pt(max(12.0, column_width - 6.0)),
                            WD_TAB_ALIGNMENT.RIGHT,
                        )
                        label_text += "\t:"
                    else:
                        label_text += " :"
                    run = paragraph.add_run(label_text)
                    run.bold = True
                else:
                    run = paragraph.add_run(line)
                    if label_values and column_index == 0 and line.strip():
                        run.bold = True
                    elif row_index == 0 and value and not label_values:
                        run.bold = True
                color, size = _dominant_cell_style(
                    detected.cell_runs.get((row_index, column_index))
                )
                if color:
                    run.font.color.rgb = RGBColor.from_string(color)
                run.font.size = Pt(_word_font_size(size, table_size))

    # A centred logo sits above centred text in the source.
    for row_index, column_index in picture_cells:
        for paragraph in table.cell(row_index, column_index).paragraphs:
            paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER

    # One-point separator: enough to keep two consecutive tables apart, small
    # enough not to push the next paragraph down by a whole line.
    _add_tiny_paragraph(document)
    return table


def _image_rotation(block: dict) -> int:
    """Rotation encoded by the image transform in multiples of 90 degrees."""
    transform = block.get("transform")
    if not transform:
        return 0
    try:
        a, b = float(transform[0]), float(transform[1])
    except (TypeError, ValueError, IndexError):
        return 0
    if abs(a) < 1e-9 and abs(b) < 1e-9:
        return 0
    angle = math.degrees(math.atan2(b, a))
    nearest = round(angle / 90) * 90
    if abs(angle - nearest) > 1.0:
        return 0
    return int(nearest % 360)


def _png_stream(image: Image.Image) -> io.BytesIO:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    buffer.seek(0)
    return buffer


def _jpeg_passthrough(data: bytes) -> io.BytesIO | None:
    """Return the original JPEG bytes when Word can embed them as they are.

    Decoding a page photo and re-encoding it as PNG costs ~115 ms per image and
    makes the DOCX several times larger, which also slows down the ZIP
download. Word reads JPEG natively and the decoded pixels are identical
    (nothing is re-compressed here), so the only thing that changes is the
    container. Images that need normalising — CMYK/YCCK, an EXIF rotation, or a
    soft mask — return None and keep the old PNG path.
    """
    try:
        with Image.open(io.BytesIO(data)) as probe:
            if probe.format != "JPEG" or probe.mode not in ("RGB", "L"):
                return None
            try:
                if probe.getexif().get(274, 1) != 1:
                    return None
            except Exception:
                return None
    except Exception:
        return None
    return io.BytesIO(data)


def _prepare_image(
    data: bytes,
    block: dict,
    page,
    rect: fitz.Rect,
    warnings: list[str],
    page_number: int,
) -> io.BytesIO | None:
    """Transcode any PDF image stream into a format Word really embeds.

    PDFs frequently store JPEG2000, JBIG2, CMYK JPEG or stencil masks. python-docx
    only accepts PNG/JPEG/GIF/BMP/TIFF, so those images are normalised here.
    """
    angle = _image_rotation(block)
    mask = block.get("mask") if isinstance(block, dict) else None
    if not angle and not mask:
        passthrough = _jpeg_passthrough(data)
        if passthrough is not None:
            return passthrough
    try:
        with Image.open(io.BytesIO(data)) as opened:
            opened.load()
            image = ImageOps.exif_transpose(opened)
            if angle:
                image = image.rotate(-angle, expand=True)
            if mask:
                # PDF transparency lives in a separate soft mask; without it
                # the transparent area renders as solid black.
                try:
                    with Image.open(io.BytesIO(mask)) as alpha_opened:
                        alpha = alpha_opened.convert("L")
                    if alpha.size != image.size:
                        alpha = alpha.resize(image.size)
                    image = image.convert("RGBA")
                    image.putalpha(alpha)
                except Exception:
                    pass
            if image.mode in ("RGBA", "LA") or (
                image.mode == "P" and "transparency" in image.info
            ):
                image = image.convert("RGBA")
            elif image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            return _png_stream(image)
    except Exception:
        pass

    if not angle:
        try:
            pixmap = fitz.Pixmap(data)
            if pixmap.colorspace is None or pixmap.colorspace.n not in (1, 3):
                pixmap = fitz.Pixmap(fitz.csRGB, pixmap)
            return io.BytesIO(pixmap.tobytes("png"))
        except Exception:
            pass

    # Last resort: render the region from the page so the visual is not lost.
    try:
        pixmap = page.get_pixmap(clip=rect, matrix=fitz.Matrix(2, 2), alpha=False)
        warnings.append(
            f"Gambar pada halaman {page_number} diekstrak sebagai render area halaman "
            "karena format aslinya tidak dapat dikonversi langsung."
        )
        return io.BytesIO(pixmap.tobytes("png"))
    except Exception:
        return None


def _add_image(
    document,
    block: dict,
    max_width_inches: float,
    max_height_inches: float,
    page,
    page_number: int,
    warnings: list[str],
    placement: _TextPlacement | None = None,
) -> bool:
    data = block.get("image")
    rect = fitz.Rect(block["bbox"])
    if not data:
        warnings.append(
            f"Gambar pada halaman {page_number} tidak memiliki data yang dapat dibaca."
        )
        return False

    stream = _prepare_image(data, block, page, rect, warnings, page_number)
    if stream is None:
        warnings.append(f"Gambar pada halaman {page_number} tidak dapat disalin ke Word.")
        return False

    width_pt = max(1.0, rect.width)
    height_pt = max(1.0, rect.height)
    left_indent = 0.0
    alignment = None
    available_pt = max_width_inches * 72
    if placement is not None:
        content_right = placement.left_pt + placement.width_pt
        if (
            abs(rect.x1 - content_right) <= PLACEMENT_EDGE_TOLERANCE
            and rect.x0 - placement.left_pt > placement.width_pt * 0.35
        ):
            alignment = WD_ALIGN_PARAGRAPH.RIGHT
        elif (
            abs(
                (rect.x0 + rect.x1) / 2
                - (placement.left_pt + placement.width_pt / 2)
            )
            <= PLACEMENT_EDGE_TOLERANCE
            and rect.x0 - placement.left_pt > 4
        ):
            alignment = WD_ALIGN_PARAGRAPH.CENTER
        else:
            left_indent = max(0.0, rect.x0 - placement.left_pt)
        if alignment is None:
            # A right-hand image cannot use the full content width.
            available_pt = max(1.0, content_right - max(rect.x0, placement.left_pt))
        else:
            available_pt = placement.width_pt
    scale = min(
        1.0,
        available_pt / width_pt if width_pt else 1.0,
        (max_height_inches * 72) / height_pt if height_pt else 1.0,
    )
    try:
        document.add_picture(
            stream,
            width=Inches(width_pt * scale / 72),
            height=Inches(height_pt * scale / 72),
        )
        # add_picture appends the drawing to a fresh paragraph. Give that
        # paragraph the vertical gap the image had in the PDF and keep its
        # horizontal position (the old code always left-aligned it).
        paragraph = document.paragraphs[-1]
        paragraph_format = paragraph.paragraph_format
        gap = placement.gap_pt if placement is not None else 0.0
        paragraph_format.space_before = Pt(
            max(0.0, min(gap, MAX_BLOCK_GAP_PT))
        )
        paragraph_format.space_after = Pt(0)
        if alignment is not None:
            paragraph.alignment = alignment
        elif left_indent > 2:
            paragraph_format.left_indent = Pt(left_indent)
        return True
    except (KeyError, ValueError, OSError):
        warnings.append(f"Gambar pada halaman {page_number} ditolak oleh penulis DOCX.")
        return False


def _float_drawing(run, x_pt: float, y_pt: float) -> bool:
    """Turn the run's inline picture into a page-anchored floating one.

    Flow layout stacks two images that sat side by side in the PDF, which moves
    one of them and everything below it. An anchored picture keeps the exact
    page position and does not take part in the text flow.
    """
    drawing = run._r.find(qn("w:drawing"))
    if drawing is None or not len(drawing):
        return False
    inline = drawing[0]
    if inline.tag != qn("wp:inline"):
        return False
    anchor = OxmlElement("wp:anchor")
    for name, value in (
        ("distT", "0"),
        ("distB", "0"),
        ("distL", "0"),
        ("distR", "0"),
        ("simplePos", "0"),
        ("relativeHeight", "0"),
        ("behindDoc", "1"),
        ("locked", "0"),
        ("layoutInCell", "1"),
        ("allowOverlap", "1"),
    ):
        anchor.set(name, value)
    simple = OxmlElement("wp:simplePos")
    simple.set("x", "0")
    simple.set("y", "0")
    anchor.append(simple)
    for axis, value in (("H", x_pt), ("V", y_pt)):
        position = OxmlElement(f"wp:position{axis}")
        position.set("relativeFrom", "page")
        offset = OxmlElement("wp:posOffset")
        offset.text = str(int(round(value * 12700)))
        position.append(offset)
        anchor.append(position)
    for tag in ("wp:extent", "wp:effectExtent"):
        child = inline.find(qn(tag))
        if child is not None:
            anchor.append(child)
    anchor.append(OxmlElement("wp:wrapNone"))
    for tag in ("wp:docPr", "wp:cNvGraphicFramePr", "a:graphic"):
        child = inline.find(qn(tag))
        if child is not None:
            anchor.append(child)
    drawing.replace(inline, anchor)
    return True


def _add_floating_image(
    document,
    block: dict,
    max_width_pt: float,
    max_height_pt: float,
    page,
    page_number: int,
    warnings: list[str],
) -> bool:
    """Place an image at its exact PDF page position, outside the text flow."""
    data = block.get("image")
    rect = fitz.Rect(block["bbox"])
    if not data:
        warnings.append(
            f"Gambar pada halaman {page_number} tidak memiliki data yang dapat dibaca."
        )
        return False
    stream = _prepare_image(data, block, page, rect, warnings, page_number)
    if stream is None:
        warnings.append(f"Gambar pada halaman {page_number} tidak dapat disalin ke Word.")
        return False
    width_pt = max(1.0, rect.width)
    height_pt = max(1.0, rect.height)
    scale = min(
        1.0,
        max_width_pt / width_pt if width_pt else 1.0,
        max_height_pt / height_pt if height_pt else 1.0,
    )
    paragraph = _add_tiny_paragraph(document)
    run = paragraph.add_run()
    try:
        run.add_picture(
            stream,
            width=Inches(width_pt * scale / 72),
            height=Inches(height_pt * scale / 72),
        )
    except (KeyError, ValueError, OSError):
        warnings.append(f"Gambar pada halaman {page_number} ditolak oleh penulis DOCX.")
        return False
    if not _float_drawing(run, rect.x0, rect.y0):
        return False
    return True


def _page_size(page) -> tuple[float, float]:
    """Page size in points, already accounting for the page rotation."""
    rect = page.rect
    return float(rect.width), float(rect.height)


def _line_glyph_bounds(line: dict) -> tuple[float, float] | None:
    """Top and bottom of the actual glyphs on a line, without Word's leading."""
    spans = [
        span
        for span in line.get("spans", [])
        if str(span.get("text", "")).strip()
    ]
    if not spans:
        return None
    try:
        top = min(float(span["bbox"][1]) for span in spans)
        bottom = max(float(span["bbox"][3]) for span in spans)
    except (KeyError, TypeError, ValueError):
        return None
    return top, bottom


def _page_top_margin(info: PageInfo, families: PdfFontFamilies | None) -> float | None:
    """Section top margin that lets the page's first line land on its glyph top.

    Word anchors an exact-height line at its baseline, so the line box starts a
    little above the glyph. Using the PDF block's bbox top (which already
    includes the source's leading) as the margin pushed the first line down by
    that leading on every page.
    """
    blocks = [block for block in info.blocks if block.get("bbox")]
    if not blocks:
        return None
    top_block = min(blocks, key=lambda block: block["bbox"][1])
    if top_block.get("type") != 0:
        return float(top_block["bbox"][1])
    lines = [
        line for line in top_block.get("lines", []) if _line_text(line).strip()
    ]
    if not lines:
        return float(top_block["bbox"][1])
    first = _line_glyph_bounds(lines[0])
    if first is None:
        return float(top_block["bbox"][1])
    glyph_top = first[0]
    spans = [
        span
        for span in lines[0].get("spans", [])
        if str(span.get("text", "")).strip()
    ]
    size = max((float(span.get("size", 11)) for span in spans), default=11.0)
    family = None
    if families is not None:
        for span in spans:
            family = families.family(str(span.get("font", "")))
            if family:
                break
    word_height = word_line_height(family, size) or (first[1] - first[0])
    line_height = word_height
    if len(lines) > 1:
        tops = [float(line["bbox"][1]) for line in lines]
        pitches = [
            lower - upper
            for upper, lower in zip(tops, tops[1:])
            if 0.5 <= lower - upper <= MAX_BLOCK_GAP_PT
        ]
        if pitches:
            pitches.sort()
            line_height = pitches[len(pitches) // 2]
    # Mirror _place_block: the first line box starts (line height - Word font
    # height) above the glyphs. Using the PDF span height here instead pushed
    # the first line down by the difference between the two.
    return max(0.0, glyph_top - (line_height - word_height))


def _page_margins(
    pages: list[PageInfo], families: PdfFontFamilies | None = None
) -> dict[int, tuple[float, float, float, float]]:
    """Margins for each page, shared by the contiguous same-size pages.

    A Word section has one set of margins. Deriving them from a single page
    made every other page of that section start at page 1's top/left margin,
    so content that sat 10-20 pt higher in the PDF was pushed down.
    """
    margins: dict[int, tuple[float, float, float, float]] = {}
    start = 0
    while start < len(pages):
        end = start + 1
        width, height = pages[start].width, pages[start].height
        while end < len(pages):
            candidate = pages[end]
            if (
                abs(candidate.width - width) > 2
                or abs(candidate.height - height) > 2
            ):
                break
            end += 1
        value = _detect_margins(pages[start:end], families)
        for page in pages[start:end]:
            margins[page.index] = value
        start = end
    return margins


def _detect_margins(
    pages: PageInfo | list[PageInfo],
    families: PdfFontFamilies | None = None,
) -> tuple[float, float, float, float]:
    """Approximate the source margins from the content bounding box (points)."""
    if isinstance(pages, PageInfo):
        pages = [pages]
    width, height = pages[0].width, pages[0].height
    default = 0.8 * 72
    blocks = [
        block
        for info in pages
        for block in info.blocks
        if block.get("bbox")
    ]
    if not blocks:
        return default, default, default, default
    x0 = min(block["bbox"][0] for block in blocks)
    y1 = max(block["bbox"][3] for block in blocks)
    top_candidates = [
        value
        for info in pages
        if (value := _page_top_margin(info, families)) is not None
    ]
    y0 = min(top_candidates) if top_candidates else min(
        block["bbox"][1] for block in blocks
    )
    x1 = max(block["bbox"][2] for block in blocks)
    # A block that touches the page edge is a full-bleed image or panel: the
    # margin there is zero, not the 18 pt safety value. Forcing 18 pt shifted
    # every full-page picture inwards.
    left = 0.0 if x0 <= 2 else min(max(x0, 0.0), width * 0.25)
    right = 0.0 if x1 >= width - 2 else min(max(width - x1, 0.0), width * 0.25)
    top = 0.0 if y0 <= 2 else min(max(y0, 0.0), height * 0.25)
    bottom = 0.0 if y1 >= height - 2 else min(max(height - y1, 0.0), height * 0.25)
    if left + right > width * 0.8:
        left = right = default
    if top + bottom > height * 0.8:
        top = bottom = default
    return left, right, top, bottom


def _apply_page_geometry(
    section,
    width: float,
    height: float,
    margins: tuple[float, float, float, float],
) -> None:
    left, right, top, bottom = margins
    section.orientation = WD_ORIENT.LANDSCAPE if width > height else WD_ORIENT.PORTRAIT
    section.page_width = Inches(width / 72)
    section.page_height = Inches(height / 72)
    section.left_margin = Inches(left / 72)
    section.right_margin = Inches(right / 72)
    section.top_margin = Inches(top / 72)
    section.bottom_margin = Inches(bottom / 72)


def _paragraphs_from_ocr(text: str, style: str = "Normal") -> list[tuple[str, str]]:
    paragraphs: list[tuple[str, str]] = []
    for chunk in re.split(r"\n\s*\n", text):
        lines = [line.strip() for line in chunk.splitlines() if line.strip()]
        if not lines:
            continue
        current: list[str] = []
        for line in lines:
            if BULLET_RE.match(line) or NUMBER_RE.match(line):
                if current:
                    paragraphs.append((" ".join(current), style))
                    current = []
                paragraphs.append((line, "li"))
            else:
                current.append(line)
        if current:
            paragraphs.append((" ".join(current), style))
    return paragraphs


@dataclass
class _TextPlacement:
    """Where a PDF text block sits inside the Word content area (points)."""

    left_pt: float
    width_pt: float
    gap_pt: float = 0.0


# A centred or right-aligned block is only treated as such when its edge lands
# within this many points of the content edge. The slack absorbs the different
# glyph widths of the substituted face.
PLACEMENT_EDGE_TOLERANCE = 8.0
MAX_BLOCK_GAP_PT = 400.0
# Height of the empty paragraph _add_table leaves after a table. It only has
# to keep two consecutive tables from merging; one point is enough and keeps
# the next block at its PDF position.
TABLE_SEPARATOR_PT = 1.0
# Word draws a 0.75 pt border for the table grid and adds it on top of the row
# heights, so a two-row table ends ~2.25 pt below its PDF box. The gap after
# the table is reduced by this amount to keep the next paragraph in place.
TABLE_BORDER_PT = 0.75
# An inline picture sits on the text baseline, so Word's picture paragraph ends
# a little below the image. Measuring the next gap from the image bottom alone
# moved every following paragraph up by ~2 pt.
IMAGE_BOTTOM_LEADING_PT = 1.7


def _add_tiny_paragraph(document):
    """An empty paragraph that occupies one point instead of a full line."""
    paragraph = document.add_paragraph()
    paragraph_format = paragraph.paragraph_format
    paragraph_format.space_before = Pt(0)
    paragraph_format.space_after = Pt(0)
    paragraph_format.line_spacing = Pt(TABLE_SEPARATOR_PT)
    paragraph.add_run().font.size = Pt(1)
    return paragraph


def _add_page_break(document) -> None:
    """Start the next source page without adding a full empty line.

    ``add_break(WD_BREAK.PAGE)`` normally leaves the break paragraph's whole
    line on the previous page. At the bottom of a nearly full page that line
    can push the last block onto an extra page, which then shifts every later
    page. A one-point paragraph carries the break invisibly.
    """
    paragraph = _add_tiny_paragraph(document)
    paragraph.add_run().add_break(WD_BREAK.PAGE)


def _add_spacer(
    document, height_pt: float, limit: float = MAX_BLOCK_GAP_PT
) -> None:
    """Blank vertical space of an exact height (used before a table)."""
    if height_pt <= 0.5:
        return
    paragraph = document.add_paragraph()
    paragraph_format = paragraph.paragraph_format
    paragraph_format.space_before = Pt(0)
    paragraph_format.space_after = Pt(0)
    paragraph_format.line_spacing = Pt(
        max(1.0, min(float(height_pt), float(limit)))
    )
    paragraph.add_run().font.size = Pt(1)


def _place_block(
    paragraph,
    block: dict,
    placement: _TextPlacement | None,
    *,
    keep_alignment: bool,
    word_height_pt: float | None = None,
) -> float | None:
    """Keep a Word paragraph at the position its PDF block had.

    The editable path rebuilds paragraphs in reading order, so without this a
    centred title, a right-aligned date, an indented bullet and the gap before
    the next section all collapse to the left margin one line apart. That is
    the "everything moved" look of a PDF -> Word file. The block's own
    geometry restores those four properties.
    """
    if placement is None:
        return None
    paragraph_format = paragraph.paragraph_format
    rect = fitz.Rect(block["bbox"])
    lines = [
        line
        for line in block.get("lines", [])
        if _line_text(line).strip()
    ]
    first_height = 0.0
    first_glyph_top = rect.y0
    pitch = 0.0
    if lines:
        bounds = _line_glyph_bounds(lines[0])
        if bounds is not None:
            first_glyph_top = bounds[0]
            first_height = max(0.0, bounds[1] - bounds[0])
        else:
            first_height = max(
                0.0,
                float(lines[0]["bbox"][3]) - float(lines[0]["bbox"][1]),
            )
        if len(lines) > 1:
            tops = [float(line["bbox"][1]) for line in lines]
            pitches = [
                lower - upper
                for upper, lower in zip(tops, tops[1:])
                if 0.5 <= lower - upper <= MAX_BLOCK_GAP_PT
            ]
            if pitches:
                pitches.sort()
                pitch = pitches[len(pitches) // 2]
    # Word places the baseline at the bottom of an exact-height line box. The
    # glyph top therefore sits (line height - Word's own font height) below the
    # box top. Using the PDF's taller line box as the height pushed substituted
    # Arial/Times/Courier text down by 2-4 pt per paragraph; use the Word face's
    # height for a single line, and the PDF's baseline pitch for a paragraph.
    word_height = word_height_pt or first_height
    line_height = pitch if pitch > 0 else word_height

    width = placement.width_pt
    left = placement.left_pt
    right = left + width

    alignment = None
    if width > 4 and keep_alignment and rect.width <= width * 0.9:
        if (
            abs((rect.x0 + rect.x1) / 2 - (left + width / 2))
            <= PLACEMENT_EDGE_TOLERANCE
            and rect.x0 - left > 4
        ):
            alignment = WD_ALIGN_PARAGRAPH.CENTER
        elif (
            abs(rect.x1 - right) <= PLACEMENT_EDGE_TOLERANCE
            and rect.x0 - left > width * 0.35
        ):
            alignment = WD_ALIGN_PARAGRAPH.RIGHT

    left_indent = 0.0
    right_indent = 0.0
    if alignment is None and width > 4:
        indent = rect.x0 - left
        if 2 < indent < width - 12:
            left_indent = indent
        if len(lines) > 1:
            # Keep a multi-line block as wide as it was. Without this, a narrow
            # column or an indented quote re-wraps at the full page width,
            # changes its number of lines and moves everything below it.
            right_gap = right - rect.x1
            if 2 < right_gap < width - 12:
                right_indent = right_gap

    # A source line that runs past the content edge (clipped text, a long URL)
    # wraps into extra Word lines. Counting them keeps the next block at its
    # PDF position instead of pushing it down by one line per wrap.
    extra_lines = 0
    available = max(1.0, width - left_indent - right_indent)
    if alignment is None and lines:
        for line in lines:
            line_width = max(
                0.0, float(line["bbox"][2]) - float(line["bbox"][0])
            )
            if line_width > available + 1.0:
                extra_lines += max(0, math.ceil(line_width / available) - 1)

    correction = word_height - line_height
    gap = placement.gap_pt + (first_glyph_top - rect.y0)
    paragraph_format.space_before = Pt(
        max(
            0.0,
            min(gap + correction, MAX_BLOCK_GAP_PT),
        )
    )
    if line_height > 0:
        # A multiple line spacing (the Word default is 1.08) changes the pitch
        # of every line, so a 40-line paragraph drifts several points by its
        # end and pushes everything below it. Exact spacing keeps the PDF's
        # own line pitch.
        paragraph_format.line_spacing = Pt(round(line_height * 20) / 20)
    # Bottom of this paragraph's last line box in PDF coordinates. The next
    # block's gap must be measured from here, not from the PDF glyph bottom:
    # a Word line box is shorter than the PDF's ascender/descender box, and
    # using the PDF bottom moved every following paragraph up by 2-3 pt more
    # than the one before it.
    bottom = (
        first_glyph_top
        + (max(0, len(lines) - 1) + extra_lines) * line_height
        + word_height
        if lines
        else rect.y1
    )
    if alignment is not None:
        paragraph.alignment = alignment
        return bottom
    if left_indent > 0:
        paragraph_format.left_indent = Pt(left_indent)
    if right_indent > 0:
        paragraph_format.right_indent = Pt(right_indent)
    return bottom


def _add_text_block(
    document,
    block: dict,
    body_size: float,
    headers: set[str],
    warnings: list[str],
    families: PdfFontFamilies | None = None,
    placement: _TextPlacement | None = None,
) -> float | None:
    text, runs = _block_text(block, families)
    if not text or text in headers:
        return None
    max_size = max((run[3] for run in runs), default=body_size)
    family = next((run[5] for run in runs if run[0].strip() and run[5]), None)
    word_height = word_line_height(family, max_size)
    bold = bool(runs) and all(run[1] for run in runs if run[0].strip())
    kind, level = _classify_text_block_for_heading(
        text, max_size, body_size, bold, len(block.get("lines", []))
    )

    if kind == "li":
        # Keep the marker as text. Word's List Number/List Bullet styles add
        # their own 0.25" indent and their contextual spacing suppresses the
        # gap between items, so the first item moved right and every following
        # item moved up. Writing "1. ..." as a normal paragraph keeps both the
        # marker's position and the PDF's paragraph spacing.
        paragraph = document.add_paragraph()
        _add_runs(paragraph, runs)
        paragraph.paragraph_format.space_after = Pt(0)
        return _place_block(
            paragraph,
            block,
            placement,
            keep_alignment=False,
            word_height_pt=word_height,
        )

    if kind == "h" and level:
        paragraph = document.add_paragraph(style=HEADING_STYLE[level])
        # Keep the PDF's own weight and colour. Forcing bold on an 18 pt
        # regular title makes Arial about 8% wider, so every word after the
        # first one slides right; a heading style would also paint black source
        # text blue.
        _add_runs(paragraph, runs, color_all=True)
        paragraph.paragraph_format.space_after = Pt(0)
        return _place_block(
            paragraph,
            block,
            placement,
            keep_alignment=True,
            word_height_pt=word_height,
        )

    paragraph = document.add_paragraph()
    _add_runs(paragraph, runs)
    paragraph.paragraph_format.space_after = Pt(0)
    if text.endswith((".", "!", "?", ":", ";")) and len(text) > 60:
        paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
    return _place_block(
        paragraph,
        block,
        placement,
        keep_alignment=True,
        word_height_pt=word_height,
    )
