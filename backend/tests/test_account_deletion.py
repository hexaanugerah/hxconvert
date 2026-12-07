"""Deleting an account must take its conversions with it."""
from __future__ import annotations

from app.core.database import SessionLocal
from app.core.storage import INPUT_DIR
from app.models.conversion import ConversionJob
from app.models.user import User
from app.services import result_cache
from tests.conftest import make_pdf, unique_email, upload

PASSWORD = "Password123"


def _register(client) -> dict:
    email = unique_email()
    response = client.post(
        "/api/v1/auth/register",
        json={"name": "Delete Me", "email": email, "password": PASSWORD},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    return {"email": email, "id": body["user"]["id"], "token": body["access_token"]}


def _auth(account: dict) -> dict:
    return {"Authorization": f"Bearer {account['token']}"}


def _delete(client, account: dict, password: str = PASSWORD):
    # httpx has no body argument on delete(), so the request is built directly.
    return client.request(
        "DELETE", "/api/v1/auth/me", json={"password": password}, headers=_auth(account)
    )


def test_delete_account_removes_jobs_files_and_cached_results(client):
    owner = _register(client)
    created = upload(client, "extract-text", [("delete-me.pdf", make_pdf())])
    assert created.status_code == 202, created.text
    job_id = created.json()["id"]

    with SessionLocal() as db:
        cache_key = db.get(ConversionJob, job_id).cache_key
    assert cache_key, "a finished conversion should be cached"
    cache_dir = result_cache.cache_root() / cache_key
    assert (INPUT_DIR / job_id).is_dir()
    assert cache_dir.is_dir()

    # A second account proves the cleanup does not reach other users' data.
    other = _register(client)
    other_job = upload(client, "extract-text", [("keep-me.pdf", make_pdf())]).json()["id"]

    response = _delete(client, owner)
    assert response.status_code == 204, response.text

    with SessionLocal() as db:
        assert db.get(User, owner["id"]) is None
        assert db.get(User, other["id"]) is not None
        assert db.get(ConversionJob, job_id) is None
        assert db.get(ConversionJob, other_job) is not None
    assert not (INPUT_DIR / job_id).is_dir()
    assert not cache_dir.is_dir()
    assert (INPUT_DIR / other_job).is_dir()

    # The token of a deleted account no longer resolves to a user.
    assert client.get("/api/v1/auth/me", headers=_auth(owner)).status_code == 401


def test_delete_account_requires_the_password(client):
    account = _register(client)
    job_id = upload(client, "extract-text", [("still-here.pdf", make_pdf())]).json()["id"]

    response = _delete(client, account, password="WrongPassword123")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"

    with SessionLocal() as db:
        assert db.get(User, account["id"]) is not None
        assert db.get(ConversionJob, job_id) is not None
    assert (INPUT_DIR / job_id).is_dir()
