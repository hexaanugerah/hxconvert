"""Visual page organizer: delete, reorder, rotate, and insert pages."""
from __future__ import annotations

import fitz

from tests.conftest import make_pdf, make_png, upload


def _job(client, response, expected: str = "completed") -> dict:
    assert response.status_code == 202, response.text
    detail = client.get(f"/api/v1/conversions/{response.json()['id']}")
    assert detail.status_code == 200, detail.text
    data = detail.json()
    assert data["status"] == expected, data.get("error_message") or data
    return data


def _download(client, job: dict) -> bytes:
    response = client.get(job["download_url"])
    assert response.status_code == 200, response.text
    return response.content


def test_organize_pdf_reorders_rotates_and_adds_blank_page(client):
    job = _job(
        client,
        upload(
            client,
            "organize-pdf",
            [("source.pdf", make_pdf(pages=3))],
            {
                "operations": {
                    "pages": [
                        {"source": 0, "page": 2, "rotate": 90},
                        {"source": 0, "page": 3, "rotate": 0},
                        {"blank": True, "width": 300, "height": 400, "rotate": 180},
                        {"source": 0, "page": 1, "rotate": 0},
                    ]
                }
            },
        ),
    )

    document = fitz.open(stream=_download(client, job), filetype="pdf")
    try:
        assert document.page_count == 4
        assert document[0].rotation == 90
        assert document[0].rect.width > document[0].rect.height
        assert "Page 2 body text" in document[0].get_text()
        assert "Page 3 body text" in document[1].get_text()
        assert document[2].rotation == 180
        assert abs(document[2].rect.width - 300) < 1
        assert abs(document[2].rect.height - 400) < 1
        assert "Page 1 body text" in document[3].get_text()
    finally:
        document.close()


def test_organize_pdf_inserts_an_image_page(client):
    job = _job(
        client,
        upload(
            client,
            "organize-pdf",
            [("source.pdf", make_pdf()), ("scan.png", make_png())],
            {
                "operations": {
                    "pages": [
                        {"source": 0, "page": 1, "rotate": 0},
                        {"source": 1, "page": 1, "rotate": 90},
                    ]
                }
            },
        ),
    )

    document = fitz.open(stream=_download(client, job), filetype="pdf")
    try:
        assert document.page_count == 2
        assert "Page 1 body text" in document[0].get_text()
        assert len(document[1].get_images(full=True)) >= 1
        assert document[1].rotation == 90
        # The source image is landscape, so rotating it 90° yields a portrait page.
        assert document[1].rect.height > document[1].rect.width
    finally:
        document.close()
    assert any("A4" in warning for warning in job["warnings"])


def test_organize_pdf_rejects_an_empty_layout(client):
    job = _job(
        client,
        upload(
            client,
            "organize-pdf",
            [("source.pdf", make_pdf())],
            {"operations": {"pages": []}},
        ),
        expected="failed",
    )
    assert "Susunan halaman kosong" in (job.get("error_message") or "")


def test_organize_pdf_can_reuse_the_same_page(client):
    job = _job(
        client,
        upload(
            client,
            "organize-pdf",
            [("source.pdf", make_pdf(pages=2))],
            {
                "operations": {
                    "pages": [
                        {"source": 0, "page": 2, "rotate": 0},
                        {"source": 0, "page": 1, "rotate": 0},
                        {"source": 0, "page": 2, "rotate": 0},
                    ]
                }
            },
        ),
    )

    document = fitz.open(stream=_download(client, job), filetype="pdf")
    try:
        assert document.page_count == 3
        assert "Page 2 body text" in document[0].get_text()
        assert "Page 1 body text" in document[1].get_text()
        assert "Page 2 body text" in document[2].get_text()
    finally:
        document.close()


def test_organize_pdf_rejects_an_invalid_rotation(client):
    job = _job(
        client,
        upload(
            client,
            "organize-pdf",
            [("source.pdf", make_pdf())],
            {"operations": {"pages": [{"source": 0, "page": 1, "rotate": 45}]}},
        ),
        expected="failed",
    )
    assert "Rotasi halaman" in (job.get("error_message") or "")


def test_organize_pdf_requires_a_pdf_as_the_first_file(client):
    job = _job(
        client,
        upload(
            client,
            "organize-pdf",
            [("scan.png", make_png())],
            {"operations": {"pages": [{"source": 0, "page": 1, "rotate": 0}]}},
        ),
        expected="failed",
    )
    assert "Berkas pertama harus berupa PDF" in (job.get("error_message") or "")
