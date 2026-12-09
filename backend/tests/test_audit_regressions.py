"""Regression coverage for the audit findings fixed in this change set."""
from __future__ import annotations

from datetime import timedelta
import zipfile

import fitz
import pytest
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.errors import ValidationAppError
from app.models.conversion import ConversionJob
from app.models.user import utcnow
from app.schemas.auth import ChangePasswordRequest, RegisterRequest
from app.services import batch_conversion
from app.services.base import ConversionContext
from app.services.docx_ops import docx_to_markdown
from app.services.job_creation import validate_options
from app.services.pdf_ops import _organize_int
from app.services.registry import get_tool
from app.workers.runner import (
    _discard_outputs_if_job_deleted,
    cleanup_expired_jobs,
)
from tests.conftest import make_pdf, unique_email, upload


def _job(client, response, expected: str = "completed") -> dict:
    assert response.status_code == 202, response.text
    detail = client.get(f"/api/v1/conversions/{response.json()['id']}")
    assert detail.status_code == 200, detail.text
    data = detail.json()
    assert data["status"] == expected, data.get("error_message") or data
    return data


def test_health_route_uses_the_configured_api_prefix(client):
    root = client.get("/").json()

    assert root["health"] == f"{settings.api_prefix}/health"
    assert client.get(root["health"]).status_code == 200


def test_organizer_error_shows_the_original_upload_name(client):
    job = _job(
        client,
        upload(
            client,
            "organize-pdf",
            [("laporan.pdf", make_pdf())],
            {"operations": {"pages": [{"source": 0, "page": 99}]}},
        ),
        expected="failed",
    )

    message = job.get("error_message") or ""
    assert "laporan.pdf" in message
    assert "di luar jangkauan" in message


def test_word_save_ignores_empty_added_paragraphs(client):
    document = Document()
    document.add_paragraph("Paragraf asli")
    from io import BytesIO

    source = BytesIO()
    document.save(source)

    response = client.post(
        "/api/v1/word/save",
        files={
            "file": (
                "form.docx",
                source.getvalue(),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
        data={"changes": "[]", "additions": '["", "   "]'},
    )
    assert response.status_code == 200, response.text

    saved = Document(BytesIO(response.content))
    assert [paragraph.text for paragraph in saved.paragraphs] == ["Paragraf asli"]


def test_pdf_drawings_decodes_each_page_once(client, monkeypatch):
    calls: list[int] = []
    original = fitz.Page.get_drawings

    def counting(page, *args, **kwargs):
        calls.append(page.number)
        return original(page, *args, **kwargs)

    monkeypatch.setattr(fitz.Page, "get_drawings", counting)

    response = client.post(
        "/api/v1/pdf/drawings",
        files=[("files", ("drawing.pdf", make_pdf(), "application/pdf"))],
    )

    assert response.status_code == 200, response.text
    assert response.json()["page_count"] == 1
    assert calls == [0]


def test_expired_job_clears_file_metadata(client):
    created = upload(client, "extract-text", [("report.pdf", make_pdf())])
    job_id = created.json()["id"]

    with SessionLocal() as db:
        job = db.get(ConversionJob, job_id)
        assert job is not None
        job.status = "completed"
        job.expires_at = utcnow() - timedelta(hours=1)
        job.output_filename = "report.txt"
        job.output_path = "stale/report.txt"
        job.output_size = 123
        job.zip_path = "stale/report.zip"
        job.zip_filename = "report.zip"
        job.batch_results_json = "[]"
        job.pages_json = '[{"page_number": 1}]'
        job.page_count = 1
        job.warnings_json = '["lama"]'
        db.commit()

    cleanup_expired_jobs()

    with SessionLocal() as db:
        job = db.get(ConversionJob, job_id)
        assert job is not None
        assert job.status == "expired"
        for field in (
            "output_filename",
            "output_path",
            "output_size",
            "zip_path",
            "zip_filename",
            "batch_results_json",
            "pages_json",
            "page_count",
            "warnings_json",
            "cache_key",
        ):
            assert getattr(job, field) is None, field

    detail = client.get(f"/api/v1/conversions/{job_id}").json()
    assert detail["status"] == "expired"
    assert detail["has_zip"] is False
    assert detail["batch_results"] == []
    assert detail["pages"] == []


def test_large_inner_zip_member_is_streamed(tmp_path, monkeypatch):
    inner_path = tmp_path / "inner.zip"
    payload = b"x" * 4096
    with zipfile.ZipFile(inner_path, "w") as inner:
        inner.writestr("big.bin", payload)

    outer_path = tmp_path / "outer.zip"
    # Force the streaming branch even for this small test payload.
    monkeypatch.setattr(batch_conversion, "ZIP_BUFFER_MEMBER_MB", 0.000001)

    def forbidden_read(*_args, **_kwargs):
        raise AssertionError("large inner member must not be read into memory")

    monkeypatch.setattr(zipfile.ZipFile, "read", forbidden_read)

    with zipfile.ZipFile(outer_path, "w") as outer:
        batch_conversion._write_inner_zip(outer, inner_path, "folder")

    with zipfile.ZipFile(outer_path) as outer:
        with outer.open("folder/big.bin") as member:
            assert member.read() == payload


def test_name_is_validated_after_whitespace_is_cleaned():
    with pytest.raises(ValidationError):
        RegisterRequest(name=" a", email="user@example.com", password="Password123")

    response = RegisterRequest(
        name="  Rina   Putri  ", email="user@example.com", password="Password123"
    )
    assert response.name == "Rina Putri"


def test_password_requires_letters_and_numbers_in_both_flows():
    with pytest.raises(ValidationError):
        RegisterRequest(name="Rina Putri", email="user@example.com", password="!!!!!!!!")
    with pytest.raises(ValidationError):
        ChangePasswordRequest(
            current_password="Password123", new_password="!!!!!!!!"
        )
    with pytest.raises(ValidationError):
        ChangePasswordRequest(
            current_password="Password123", new_password=" Password456 "
        )


def test_logout_and_password_change_revoke_old_tokens(client):
    email = unique_email()
    response = client.post(
        "/api/v1/auth/register",
        json={"name": "Token User", "email": email, "password": "Password123"},
    )
    assert response.status_code == 201, response.text
    first_token = response.json()["access_token"]

    client.post("/api/v1/auth/logout")
    assert (
        client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {first_token}"}
        ).status_code
        == 401
    )

    login = client.post(
        "/api/v1/auth/login", json={"email": email, "password": "Password123"}
    )
    assert login.status_code == 200, login.text
    second_token = login.json()["access_token"]

    changed = client.post(
        "/api/v1/auth/change-password",
        json={"current_password": "Password123", "new_password": "Password456"},
    )
    assert changed.status_code == 204, changed.text
    assert client.get("/api/v1/auth/me").status_code == 200
    assert (
        client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {second_token}"}
        ).status_code
        == 401
    )


def test_register_commit_conflict_returns_409_instead_of_500(client, monkeypatch):
    def exploding_commit(_session):
        raise IntegrityError("INSERT INTO users", {}, Exception("unique constraint"))

    monkeypatch.setattr(Session, "commit", exploding_commit)

    response = client.post(
        "/api/v1/auth/register",
        json={
            "name": "Race User",
            "email": unique_email(),
            "password": "Password123",
        },
    )

    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "conflict"


def test_checkbox_strings_are_parsed_as_booleans():
    tool = get_tool("protect-pdf")
    options = validate_options(
        tool,
        {"password": "abcd", "allow_printing": "false", "allow_copying": "false"},
    )

    assert options["allow_printing"] is False
    assert options["allow_copying"] is False
    assert validate_options(
        tool, {"password": "abcd", "allow_printing": "true"}
    )["allow_printing"] is True


def test_unhashable_select_value_falls_back_to_the_default():
    tool = get_tool("rotate-pdf")

    assert validate_options(tool, {"angle": ["90"]})["angle"] == "90"
    assert validate_options(tool, {"angle": {"value": "90"}})["angle"] == "90"


def test_non_finite_numbers_are_rejected_or_defaulted():
    tool = get_tool("pdf-to-images")

    for value in ("inf", float("inf"), "1e400"):
        with pytest.raises(ValidationAppError):
            validate_options(tool, {"dpi": value})

    assert _organize_int("inf", -1) == -1
    assert _organize_int(float("inf"), 5) == 5
    assert _organize_int("1e400", 5) == 5


def test_cleanup_does_not_expire_queued_jobs(client):
    response = client.post(
        "/api/v1/auth/register",
        json={
            "name": "Queue User",
            "email": unique_email(),
            "password": "Password123",
        },
    )
    assert response.status_code == 201
    user_id = response.json()["user"]["id"]

    with SessionLocal() as db:
        job = ConversionJob(
            user_id=user_id,
            tool="extract-text",
            original_filename="queued.pdf",
            input_format="pdf",
            output_format="txt",
            status="queued",
            file_size=1,
            expires_at=utcnow() - timedelta(hours=1),
        )
        db.add(job)
        db.commit()
        job_id = job.id

    cleanup_expired_jobs()

    with SessionLocal() as db:
        job = db.get(ConversionJob, job_id)
        assert job is not None
        assert job.status == "queued"


def test_outputs_written_after_job_deletion_are_discarded(tmp_path):
    orphan_id = "deleted-job"
    output_dir = tmp_path / "outputs" / orphan_id
    output_dir.mkdir(parents=True)
    (output_dir / "result.pdf").write_bytes(b"%PDF-1.4 orphan")

    from app.core import storage

    original_output = storage.OUTPUT_DIR
    try:
        storage.OUTPUT_DIR = tmp_path / "outputs"
        _discard_outputs_if_job_deleted(orphan_id)
    finally:
        storage.OUTPUT_DIR = original_output

    assert not output_dir.exists()


def test_outputs_of_a_live_job_are_kept(client):
    created = upload(client, "extract-text", [("report.pdf", make_pdf())])
    job = _job(client, created)
    job_id = job["id"]

    from app.core.storage import job_output_dir

    output_dir = job_output_dir(job_id)
    assert output_dir.is_dir()

    _discard_outputs_if_job_deleted(job_id)

    assert output_dir.is_dir()


def test_docx_to_markdown_keeps_hyperlink_text(tmp_path):
    document = Document()
    paragraph = document.add_paragraph("Lihat ")
    relationship_id = paragraph.part.relate_to(
        "https://example.com", RT.HYPERLINK, is_external=True
    )
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), relationship_id)
    run = OxmlElement("w:r")
    text = OxmlElement("w:t")
    text.text = "tautan"
    run.append(text)
    hyperlink.append(run)
    paragraph._p.append(hyperlink)
    paragraph.add_run(" untuk detail.")
    source = tmp_path / "document.docx"
    document.save(source)

    result = docx_to_markdown(
        ConversionContext(
            inputs=[source],
            original_names=["document.docx"],
            options={},
            workdir=tmp_path,
        )
    )

    markdown = result.path.read_text(encoding="utf-8")
    assert "Lihat tautan untuk detail." in markdown


def test_html_renderer_refuses_remote_resources(tmp_path, monkeypatch):
    from xhtml2pdf.files import NetworkFileUri

    from app.services.html_ops import _resource_policy, render_html_to_pdf

    policy = _resource_policy(tmp_path)
    assert policy.allow_remote is False

    fetched = False

    def observe_fetch(_self, _uri):
        nonlocal fetched
        fetched = True
        return b"", False, None

    monkeypatch.setattr(NetworkFileUri, "_request", observe_fetch)
    html = "<p>Hello</p><img src='https://example.com/tracker.png'/>"
    output = render_html_to_pdf(html, tmp_path / "remote.pdf", tmp_path)

    assert output.exists()
    assert output.stat().st_size > 0
    assert fetched is False
