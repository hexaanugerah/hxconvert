"""Layout fidelity: PDF images into DOCX and DOCX layout into PDF."""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from docx.enum.text import WD_ALIGN_PARAGRAPH

from tests.conftest import upload


def _job(client, response, expected: str = "completed") -> dict:
    assert response.status_code == 202, response.text
    job_id = response.json()["id"]
    detail = client.get(f"/api/v1/conversions/{job_id}")
    assert detail.status_code == 200, detail.text
    data = detail.json()
    assert data["status"] == expected, data.get("error_message") or data
    return data


def _download(client, job: dict) -> bytes:
    assert job["download_url"]
    response = client.get(job["download_url"])
    assert response.status_code == 200, response.text
    return response.content


def _image_bytes(
    size: tuple[int, int],
    color: tuple[int, int, int],
    *,
    fmt: str = "PNG",
    text: str | None = None,
    alpha: bool = False,
) -> bytes:
    from PIL import Image, ImageDraw

    mode = "RGBA" if alpha else "RGB"
    fill = color + ((255,) if alpha else ())
    image = Image.new(mode, size, fill)
    draw = ImageDraw.Draw(image)
    if text:
        draw.rectangle([4, 4, size[0] - 4, size[1] - 4], outline=(255, 255, 255), width=4)
        draw.text((12, 12), text, fill=(255, 255, 255))
    buffer = io.BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


def _rich_pdf() -> bytes:
    """PDF with PNG, alpha PNG, JPEG2000, repeated images, table image and vector art."""
    import fitz

    logo = _image_bytes((300, 120), (20, 80, 200), text="LOGO")
    photo = _image_bytes((500, 320), (200, 60, 20), text="PHOTO")
    transparent = _image_bytes((240, 240), (30, 180, 80), alpha=True)
    jp2 = _image_bytes((400, 300), (120, 20, 160), fmt="JPEG2000", text="JPX")

    document = fitz.open()
    page = document.new_page(width=595, height=842)
    page.insert_text((50, 55), "Layout fidelity document", fontsize=18)
    page.insert_image(fitz.Rect(50, 70, 200, 130), stream=logo)
    page.insert_image(fitz.Rect(50, 140, 300, 300), stream=photo)
    page.insert_image(fitz.Rect(320, 140, 440, 260), stream=transparent)
    page.insert_image(fitz.Rect(320, 275, 520, 425), stream=jp2)
    page.insert_image(fitz.Rect(50, 320, 200, 380), stream=logo)  # repeated
    # vector chart (no raster image)
    page.draw_rect(fitz.Rect(60, 440, 520, 620), color=(0.2, 0.2, 0.2), width=2)
    for index, height in enumerate((60, 120, 90, 150)):
        page.draw_rect(
            fitz.Rect(90 + index * 100, 600 - height, 150 + index * 100, 600),
            color=(0.1, 0.2, 0.6),
            fill=(0.45, 0.65, 0.95),
        )
    page.insert_text((60, 650), "Vector chart above must stay visible.", fontsize=11)

    second = document.new_page(width=595, height=842)
    second.insert_text((50, 55), "Page with a table image", fontsize=15)
    x0, y0, x1 = 50, 90, 540
    rows = [y0, y0 + 40, y0 + 160]
    for y in rows:
        second.draw_line(fitz.Point(x0, y), fitz.Point(x1, y), color=(0, 0, 0))
    for x in (x0, x0 + 120, x1):
        second.draw_line(fitz.Point(x, rows[0]), fitz.Point(x, rows[-1]), color=(0, 0, 0))
    second.insert_text((x0 + 6, y0 + 25), "Item", fontsize=11)
    second.insert_text((x0 + 126, y0 + 25), "Preview", fontsize=11)
    second.insert_text((x0 + 6, y0 + 65), "Logo in cell", fontsize=11)
    second.insert_image(fitz.Rect(x0 + 130, y0 + 45, x0 + 300, y0 + 140), stream=photo)

    data = document.tobytes()
    document.close()
    return data


@pytest.fixture()
def rich_pdf_bytes() -> bytes:
    return _rich_pdf()


def test_layout_mode_keeps_raster_jpx_and_vector_visuals(client, rich_pdf_bytes):
    job = _job(
        client,
        upload(
            client,
            "pdf-to-word",
            [("rich.pdf", rich_pdf_bytes)],
            options={"mode": "layout", "ocr": "never"},
        ),
    )
    content = _download(client, job)

    from docx import Document

    document = Document(io.BytesIO(content))
    text = "\n".join(paragraph.text for paragraph in document.paragraphs)
    assert "Layout fidelity document" in text
    assert "Page with a table image" in text

    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        media = [name for name in archive.namelist() if name.startswith("word/media/")]
    assert len(document.inline_shapes) >= 6
    assert len(media) >= 4
    assert abs(document.sections[0].page_width.inches - 595 / 72) < 0.06
    assert abs(document.sections[0].page_height.inches - 842 / 72) < 0.06

    # Round-trip through the reference Word renderer: images must actually be
    # visible in the produced PDF, not merely present in the DOCX package.
    from app.services.capabilities import libreoffice_available, word_available

    if not (word_available() or libreoffice_available()):
        pytest.skip("No reference DOCX renderer is installed for the visual round trip.")

    pdf_job = _job(client, upload(client, "docx-to-pdf", [("rich.docx", content)]))
    pdf_bytes = _download(client, pdf_job)
    import fitz

    pdf = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        assert pdf.page_count >= 2
        images = [info for page in pdf for info in page.get_image_info()]
        assert len(images) >= 4
        pdf_text = "".join(page.get_text() for page in pdf)
        assert "Layout fidelity document" in pdf_text
        assert "Vector chart" in pdf_text
    finally:
        pdf.close()


def _positioned_pdf() -> bytes:
    """A4 page whose text sits at deliberate positions: centred title,
    right-aligned date, an indented block and a paragraph after a large gap."""
    import fitz

    document = fitz.open()
    page = document.new_page(width=595, height=842)
    left, right = 56, 539
    title = "Laporan Bulanan"
    title_width = fitz.get_text_length(title, fontname="helv", fontsize=18)
    page.insert_text(
        ((left + right) / 2 - title_width / 2, 80), title, fontsize=18
    )
    date = "9 Desember 2026"
    date_width = fitz.get_text_length(date, fontname="helv", fontsize=11)
    page.insert_text((right - date_width, 110), date, fontsize=11)
    page.insert_text((left, 150), "Paragraf pada margin kiri dokumen.", fontsize=11)
    page.insert_text((left + 36, 200), "Butir menjorok tiga puluh enam poin.", fontsize=11)
    page.insert_text((left + 36, 225), "Butir kedua dengan indentasi sama.", fontsize=11)
    page.insert_text((left, 400), "Paragraf setelah jeda vertikal besar.", fontsize=11)
    data = document.tobytes()
    document.close()
    return data


def test_editable_mode_keeps_block_positions(client):
    """Editable mode rebuilds paragraphs but must keep where they sat.

    Before this, every block became a left-aligned paragraph six points below
    the previous one: the centred title and right-aligned date jumped to the
    left margin, indented text lost its indent, and the 175-point gap before
    the last paragraph collapsed, so the whole page looked shifted.
    """
    from docx import Document

    job = _job(
        client,
        upload(
            client,
            "pdf-to-word",
            [("positioned.pdf", _positioned_pdf())],
            options={"mode": "auto", "ocr": "never"},
        ),
    )
    document = Document(io.BytesIO(_download(client, job)))
    paragraphs = {paragraph.text.strip(): paragraph for paragraph in document.paragraphs}

    title = paragraphs["Laporan Bulanan"]
    assert title.alignment == WD_ALIGN_PARAGRAPH.CENTER
    # A regular 18 pt PDF title must not become bold just because it is a
    # heading: Arial bold is wider, so every word after the first slides right.
    assert title.runs[0].bold is not True

    date = paragraphs["9 Desember 2026"]
    assert date.alignment == WD_ALIGN_PARAGRAPH.RIGHT

    body = paragraphs["Paragraf pada margin kiri dokumen."]
    assert body.paragraph_format.left_indent in (None, 0) or abs(
        body.paragraph_format.left_indent.pt
    ) < 2

    for text in (
        "Butir menjorok tiga puluh enam poin.",
        "Butir kedua dengan indentasi sama.",
    ):
        indent = paragraphs[text].paragraph_format.left_indent
        assert indent is not None and abs(indent.pt - 36) < 3, text

    # The source gap is roughly 175 pt; it must survive as paragraph spacing
    # instead of collapsing into the usual six-point paragraph gap.
    after_gap = paragraphs["Paragraf setelah jeda vertikal besar."]
    assert after_gap.paragraph_format.space_before is not None
    assert after_gap.paragraph_format.space_before.pt > 100


def test_editable_mode_keeps_colour_and_title_weight(client):
    """A black regular title must stay black and regular, not blue/bold."""
    import fitz

    document = fitz.open()
    page = document.new_page(width=595, height=842)
    page.insert_text((56, 80), "Judul Reguler", fontsize=18, color=(0, 0, 0))
    page.insert_text((56, 120), "Teks merah", fontsize=11, color=(1, 0, 0))
    page.insert_text((56, 150), "Teks biasa hitam.", fontsize=11, color=(0, 0, 0))
    pdf_bytes = document.tobytes()
    document.close()

    job = _job(
        client,
        upload(
            client,
            "pdf-to-word",
            [("colour.pdf", pdf_bytes)],
            options={"mode": "editable", "ocr": "never"},
        ),
    )
    content = _download(client, job)

    from docx import Document
    from docx.shared import RGBColor

    output = Document(io.BytesIO(content))
    paragraphs = {p.text.strip(): p for p in output.paragraphs}
    title = paragraphs["Judul Reguler"]
    assert title.runs[0].bold is not True
    assert title.runs[0].font.color.rgb == RGBColor(0, 0, 0)
    assert paragraphs["Teks merah"].runs[0].font.color.rgb == RGBColor(255, 0, 0)


def test_editable_mode_preserves_page_starts(client):
    """Page 2 must start a new page and keep its own top offset."""
    import fitz

    document = fitz.open()
    for page_no, top in ((1, 70), (2, 220)):
        page = document.new_page(width=595, height=842)
        page.insert_text((56, top), f"Halaman {page_no} judul", fontsize=18)
        page.insert_text((56, top + 40), f"Isi halaman {page_no}.", fontsize=11)
    pdf_bytes = document.tobytes()
    document.close()

    job = _job(
        client,
        upload(
            client,
            "pdf-to-word",
            [("pages.pdf", pdf_bytes)],
            options={"mode": "editable", "ocr": "never"},
        ),
    )
    content = _download(client, job)

    from docx import Document
    from docx.oxml.ns import qn

    output = Document(io.BytesIO(content))
    breaks = output.element.body.findall(".//" + qn("w:br"))
    assert sum(1 for node in breaks if node.get(qn("w:type")) == "page") == 1

    from app.services.capabilities import libreoffice_available, word_available

    if not (word_available() or libreoffice_available()):
        return
    pdf_job = _job(
        client, upload(client, "docx-to-pdf", [("pages.docx", content)])
    )
    rendered = fitz.open(stream=_download(client, pdf_job), filetype="pdf")
    try:
        assert rendered.page_count == 2
        for page_index, expected in ((0, 50.65), (1, 200.65)):
            words = [
                w
                for w in rendered[page_index].get_text("words")
                if w[4] == "Halaman"
            ]
            assert words, f"page {page_index + 1} lost its heading"
            assert abs(words[0][1] - expected) < 4.0, (
                page_index + 1,
                words[0][1],
            )
    finally:
        rendered.close()


def test_editable_mode_keeps_list_markers_and_table_columns(client):
    """Lists stay normal paragraphs and table text keeps its source column."""
    import fitz

    document = fitz.open()
    page = document.new_page(width=595, height=842)
    page.insert_text((56, 70), "Daftar dan tabel", fontsize=18)
    page.insert_text((56, 120), "1. Butir pertama", fontsize=11)
    page.insert_text((56, 145), "2. Butir kedua", fontsize=11)
    page.insert_text((56, 200), "Paragraf setelah daftar.", fontsize=11)
    x0, x1 = 56, 539
    for y in (260, 290, 320):
        page.draw_line(fitz.Point(x0, y), fitz.Point(x1, y), color=(0, 0, 0))
    for x in (x0, 296, x1):
        page.draw_line(fitz.Point(x, 260), fitz.Point(x, 320), color=(0, 0, 0))
    page.insert_text((62, 280), "Label", fontsize=10)
    page.insert_text((302, 280), "Nilai", fontsize=10)
    page.insert_text((62, 310), "Baris dua", fontsize=10)
    page.insert_text((302, 310), "Isi", fontsize=10)
    page.insert_text((56, 368), "Paragraf penutup.", fontsize=11)
    pdf_bytes = document.tobytes()
    document.close()

    job = _job(
        client,
        upload(
            client,
            "pdf-to-word",
            [("table.pdf", pdf_bytes)],
            options={"mode": "editable", "ocr": "never"},
        ),
    )
    content = _download(client, job)

    from docx import Document

    output = Document(io.BytesIO(content))
    paragraphs = {p.text.strip(): p for p in output.paragraphs}
    for text in ("1. Butir pertama", "2. Butir kedua"):
        paragraph = paragraphs[text]
        assert paragraph.style.name == "Normal"
        assert paragraph.paragraph_format.space_before is not None
    assert paragraphs["2. Butir kedua"].paragraph_format.space_before.pt > 5

    from app.services.capabilities import libreoffice_available, word_available

    if not (word_available() or libreoffice_available()):
        return
    pdf_job = _job(
        client, upload(client, "docx-to-pdf", [("table.docx", content)])
    )
    rendered = fitz.open(stream=_download(client, pdf_job), filetype="pdf")
    try:
        words = {w[4]: w for w in rendered[0].get_text("words")}
        assert abs(words["Label"][0] - 62.0) < 2.0
        assert abs(words["Nilai"][0] - 302.0) < 2.0
        assert abs(words["Label"][1] - 269.3) < 3.0
        assert abs(words["Paragraf"][1] - 356.2) < 3.0
    finally:
        rendered.close()


def test_editable_mode_keeps_side_by_side_images(client):
    """Two images on the same line must not stack and push the text down."""
    import fitz

    document = fitz.open()
    page = document.new_page(width=595, height=842)
    page.insert_text((56, 70), "Judul dengan gambar", fontsize=18)
    page.insert_image(
        fitz.Rect(56, 100, 256, 200),
        stream=_image_bytes((200, 100), (200, 60, 20)),
    )
    page.insert_image(
        fitz.Rect(400, 100, 539, 170),
        stream=_image_bytes((139, 70), (20, 80, 200)),
    )
    page.insert_text((56, 230), "Teks setelah gambar.", fontsize=11)
    pdf_bytes = document.tobytes()
    document.close()

    job = _job(
        client,
        upload(
            client,
            "pdf-to-word",
            [("images.pdf", pdf_bytes)],
            options={"mode": "editable", "ocr": "never"},
        ),
    )
    content = _download(client, job)

    from app.services.capabilities import libreoffice_available, word_available

    if not (word_available() or libreoffice_available()):
        return
    pdf_job = _job(
        client, upload(client, "docx-to-pdf", [("images.docx", content)])
    )
    rendered = fitz.open(stream=_download(client, pdf_job), filetype="pdf")
    try:
        expected = [(56.0, 100.0, 256.0, 200.0), (400.0, 100.0, 539.0, 170.0)]
        actual = sorted(
            (tuple(round(v, 1) for v in info["bbox"])
             for info in rendered[0].get_image_info()),
            key=lambda box: box[0],
        )
        assert len(actual) == 2, actual
        for want, got in zip(expected, actual):
            for left, right in zip(want, got):
                assert abs(left - right) < 2.5, (want, got)
        words = {w[4]: w for w in rendered[0].get_text("words")}
        assert abs(words["Teks"][1] - 218.2) < 3.0
    finally:
        rendered.close()


def test_editable_mode_embeds_jpeg_source_unchanged(client):
    """A JPEG in the PDF goes into the DOCX byte for byte.

    Re-encoding it as PNG kept the pixels but made the file several times
    larger and cost ~115 ms per image, so the editable path now passes the
    stream through. Normalisation still applies to formats Word cannot read.
    """
    import fitz

    photo = _image_bytes((500, 320), (200, 60, 20), fmt="JPEG", text="PHOTO")
    document = fitz.open()
    page = document.new_page(width=595, height=842)
    page.insert_text((50, 55), "JPEG photo document", fontsize=16)
    page.insert_image(fitz.Rect(50, 80, 350, 272), stream=photo)
    pdf_bytes = document.tobytes()
    document.close()

    job = _job(
        client,
        upload(
            client,
            "pdf-to-word",
            [("photo.pdf", pdf_bytes)],
            options={"mode": "editable", "ocr": "never"},
        ),
    )
    content = _download(client, job)

    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        media = [name for name in archive.namelist() if name.startswith("word/media/")]
        assert len(media) == 1
        assert media[0].endswith(".jpe") or media[0].endswith(".jpg")
        assert archive.read(media[0]) == photo

    from docx import Document

    output = Document(io.BytesIO(content))
    text = "\n".join(paragraph.text for paragraph in output.paragraphs)
    assert "JPEG photo document" in text


def test_page_analysis_flags_table_rules_only_when_lines_exist():
    """Only pages that draw lines/rectangles can contain a pdfplumber table."""
    import fitz

    from app.services import pdf_to_docx

    document = fitz.open()
    photo_page = document.new_page(width=595, height=842)
    photo_page.insert_image(
        fitz.Rect(50, 80, 350, 272),
        stream=_image_bytes((500, 320), (30, 120, 60), fmt="JPEG", text="PHOTO"),
    )
    table_page = document.new_page(width=595, height=842)
    table_page.insert_text((50, 55), "Form", fontsize=14)
    for y in (90, 130, 170):
        table_page.draw_line(fitz.Point(50, y), fitz.Point(540, y))
    for x in (50, 300, 540):
        table_page.draw_line(fitz.Point(x, 90), fitz.Point(x, 170))
    table_page.insert_text((60, 115), "Label", fontsize=11)
    table_page.insert_text((310, 115), "Value", fontsize=11)

    infos = pdf_to_docx._analyze_pages(document)
    document.close()

    assert infos[0].has_table_rules is False
    assert infos[1].has_table_rules is True
    # The photo page is still analysed, it just skips the table parser.
    source = pdf_to_docx._TableSource(Path("unused.pdf"))
    try:
        assert source.collect(0, has_table_rules=False) == []
    finally:
        if source._pdf is not None:
            source._pdf.close()


def test_editable_mode_transcodes_jpx_image(client):
    import fitz

    document = fitz.open()
    page = document.new_page(width=595, height=842)
    page.insert_text((50, 55), "JPEG2000 image document", fontsize=16)
    page.insert_image(
        fitz.Rect(50, 80, 350, 305),
        stream=_image_bytes((400, 300), (100, 30, 170), fmt="JPEG2000", text="JPX"),
    )
    pdf_bytes = document.tobytes()
    document.close()

    job = _job(
        client,
        upload(
            client,
            "pdf-to-word",
            [("jpx.pdf", pdf_bytes)],
            options={"mode": "editable", "ocr": "never"},
        ),
    )
    content = _download(client, job)

    from docx import Document

    output = Document(io.BytesIO(content))
    assert len(output.inline_shapes) == 1
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        media = [name for name in archive.namelist() if name.startswith("word/media/")]
    assert len(media) == 1
    assert media[0].endswith(".png")
    assert not any("tidak dapat disalin" in warning for warning in job["warnings"])


def test_layout_mode_preserves_mixed_page_sizes(client):
    import fitz

    sizes = [(595.0, 842.0), (792.0, 612.0), (500.0, 700.0)]
    document = fitz.open()
    for index, (width, height) in enumerate(sizes):
        page = document.new_page(width=width, height=height)
        page.insert_text((40, 100), f"Mixed page {index + 1}", fontsize=16)
    pdf_bytes = document.tobytes()
    document.close()

    job = _job(
        client,
        upload(
            client,
            "pdf-to-word",
            [("mixed.pdf", pdf_bytes)],
            options={"mode": "layout", "ocr": "never"},
        ),
    )
    from docx import Document

    output = Document(io.BytesIO(_download(client, job)))
    assert len(output.sections) == 3
    for section, (width, height) in zip(output.sections, sizes):
        assert abs(section.page_width.inches - width / 72) < 0.06
        assert abs(section.page_height.inches - height / 72) < 0.06
        expected = "LANDSCAPE" if width > height else "PORTRAIT"
        assert expected in str(section.orientation)


def _rich_docx() -> bytes:
    from docx import Document
    from docx.enum.text import WD_BREAK
    from docx.shared import Inches, Pt

    document = Document()
    section = document.sections[0]
    section.page_width = Inches(8.27)
    section.page_height = Inches(11.69)
    section.left_margin = section.right_margin = Inches(0.8)
    section.top_margin = section.bottom_margin = Inches(0.8)

    header = section.header.paragraphs[0]
    header.text = "DOCUCONVERT CONFIDENTIAL HEADER"
    footer = section.footer.paragraphs[0]
    footer.text = "DocuConvert footer - internal"

    title = document.add_heading("Layout fidelity source", level=1)
    title.runs[0].font.name = "Arial"
    paragraph = document.add_paragraph("Body paragraph in Arial. ")
    paragraph.add_run("Bold run").bold = True
    paragraph.add_run(" and normal text.")

    document.add_picture(
        io.BytesIO(_image_bytes((400, 200), (180, 40, 40), text="PICTURE")),
        width=Inches(2),
    )
    table = document.add_table(rows=3, cols=3)
    table.style = "Table Grid"
    for row_index in range(3):
        for column_index in range(3):
            table.cell(row_index, column_index).text = f"R{row_index + 1}C{column_index + 1}"
    document.add_paragraph("End of first page.")

    document.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
    second = document.add_paragraph("Second page text stays on page two.")
    second.add_run().font.size = Pt(11)

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def test_word_to_pdf_matches_word_layout(client):
    from app.services.capabilities import word_available

    if not word_available():
        pytest.skip("Microsoft Word is required for the reference-layout test.")

    source = _rich_docx()
    # This test measures the Word reference renderer specifically. Auto also
    # prefers Word when it is installed, but pinning the engine keeps this test
    # meaningful on machines where Word is missing.
    job = _job(
        client,
        upload(
            client,
            "docx-to-pdf",
            [("source.docx", source)],
            options={"engine": "word"},
        ),
    )
    pdf_bytes = _download(client, job)

    import fitz

    pdf = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        assert pdf.page_count == 2, [page.get_text()[:80] for page in pdf]
        first = pdf[0]
        assert abs(first.rect.width - 595.4) < 2
        assert abs(first.rect.height - 841.9) < 2

        first_text = first.get_text()
        assert "DOCUCONVERT CONFIDENTIAL HEADER" in first_text
        assert "DocuConvert footer - internal" in first_text
        assert "Layout fidelity source" in first_text
        assert "R2C2" in first_text
        assert "End of first page." in first_text
        assert "Second page text" not in first_text

        second_text = pdf[1].get_text()
        assert "Second page text" in second_text
        assert "DOCUCONVERT CONFIDENTIAL HEADER" in second_text
        assert "DocuConvert footer - internal" in second_text

        # The inline picture is 2 x 1 inch and starts at the left margin.
        image_rects = first.get_image_rects(first.get_images(full=True)[0][0])
        assert image_rects
        rect = image_rects[0]
        assert abs(rect.width - 144) < 8
        assert abs(rect.height - 72) < 8
        assert abs(rect.x0 - 57.6) < 8

        assert first.get_fonts(), "fonts must be embedded by the Word export"
    finally:
        pdf.close()
    assert not any("tidak dapat mengekspor" in warning for warning in job["warnings"])


def test_table_grid_is_rebuilt_from_cell_widths():
    from docx import Document
    from docx.oxml.ns import qn
    from docx.shared import Pt

    from app.services.pdf_to_docx import _align_table_grids

    document = Document()
    table = document.add_table(rows=2, cols=3)
    table.cell(0, 0).merge(table.cell(0, 1))
    table.cell(0, 0).width = Pt(300)
    table.cell(0, 2).width = Pt(100)
    for column, width in enumerate((Pt(150), Pt(150), Pt(100))):
        table.cell(1, column).width = width

    assert _align_table_grids(document) is True
    columns = table._tbl.tblGrid.findall(qn("w:gridCol"))
    assert [int(column.get(qn("w:w"))) for column in columns] == [3000, 3000, 2000]
    declared = table._tbl.tblPr.find(qn("w:tblW"))
    assert declared is not None
    assert declared.get(qn("w:type")) == "dxa"
    assert declared.get(qn("w:w")) == "8000"
    assert _align_table_grids(document) is False


def test_table_grid_falls_back_to_a_row_without_merged_cells():
    from docx import Document
    from docx.oxml.ns import qn
    from docx.shared import Pt

    from app.services.pdf_to_docx import _align_table_grids

    document = Document()
    table = document.add_table(rows=2, cols=3)
    for column, width in enumerate((Pt(150), Pt(150), Pt(100))):
        table.cell(0, column).width = width
    for column, width in enumerate((Pt(100), Pt(150), Pt(150))):
        table.cell(1, column).width = width

    assert _align_table_grids(document) is True
    columns = [
        int(column.get(qn("w:w")))
        for column in table._tbl.tblGrid.findall(qn("w:gridCol"))
    ]
    assert columns == [3000, 3000, 2000]
    assert _align_table_grids(document) is False


def _assert_table_grids_match_cells(document) -> None:
    """Every table must declare a grid its own cell widths agree with."""
    from docx.oxml.ns import qn

    for table in document.tables:
        grid = [
            int(column.get(qn("w:w")))
            for column in table._tbl.tblGrid.findall(qn("w:gridCol"))
        ]
        assert grid and all(width > 0 for width in grid)
        declared = table._tbl.tblPr.find(qn("w:tblW"))
        assert declared is not None
        assert declared.get(qn("w:type")) == "dxa"
        assert int(declared.get(qn("w:w"))) == sum(grid)
        for row in table._tbl.tr_lst:
            position = 0
            for cell in row.tc_lst:
                span = cell.grid_span
                width = int(cell.tcPr.tcW.w)
                assert width == sum(grid[position : position + span]), (
                    "cell width must match the grid columns it covers"
                )
                position += span
            assert position == len(grid)


@pytest.mark.parametrize("mode", ["editable", "layout"])
def test_both_modes_write_a_grid_matching_cell_widths(client, pdf_bytes, mode):
    from docx import Document

    job = _job(
        client,
        upload(
            client,
            "pdf-to-word",
            [("table.pdf", pdf_bytes)],
            options={"mode": mode, "ocr": "never"},
        ),
    )
    document = Document(io.BytesIO(_download(client, job)))
    assert document.tables
    _assert_table_grids_match_cells(document)


def test_word_to_pdf_warns_about_missing_font(client):
    from app.services.capabilities import word_available

    if not word_available():
        pytest.skip("Microsoft Word is required for font substitution detection.")

    from docx import Document

    document = Document()
    document.add_paragraph("Text with a font that does not exist.")
    document.paragraphs[0].runs[0].font.name = "DocuConvert Missing Font 123"
    buffer = io.BytesIO()
    document.save(buffer)

    job = _job(
        client,
        upload(
            client,
            "docx-to-pdf",
            [("missing-font.docx", buffer.getvalue())],
            options={"engine": "word"},
        ),
    )
    assert _download(client, job).startswith(b"%PDF")
    assert any("DocuConvert Missing Font 123" in warning for warning in job["warnings"])
