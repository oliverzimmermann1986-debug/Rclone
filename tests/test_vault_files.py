"""Security and pagination for the iPhone Files location."""

import hashlib

import pytest
import yaml
from fastapi.testclient import TestClient

from app import auth, config_store, db, device_vault, main
from app.routes import api_vault_files
from app.security import CSRF_COOKIE


@pytest.fixture
def environment(tmp_path, monkeypatch):
    config_file = tmp_path / "config.yml"
    config_file.write_text(
        yaml.safe_dump(
            {
                "web": {
                    "username": "admin",
                    "secret_key": "files-feature-test-secret-at-least-32-isolated-chars",
                    "allowed_hosts": ["testserver"],
                },
                "paths": {"data_dir": str(tmp_path)},
                "backup": {"pairs": []},
            }
        ),
        encoding="utf-8",
    )
    config = config_store.Config(config_file)
    database = db.Database(tmp_path / "database.sqlite")
    monkeypatch.setattr(config_store, "_config", config)
    monkeypatch.setattr(db, "_db", database)
    return config.snapshot(), database


def _authenticated_client(base_url="https://testserver"):
    client = TestClient(main.app, base_url=base_url)
    client.cookies.set(auth.SESSION_COOKIE, auth.create_session("admin"))
    client.cookies.set(CSRF_COOKIE, "test-csrf-token")
    return client


def _grant(client):
    response = client.post(
        "/api/vault-files/grant", headers={"X-CSRF-Token": "test-csrf-token"}
    )
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()["token"]


def test_files_grant_requires_https_session_and_csrf(environment):
    assert (
        TestClient(main.app, base_url="https://testserver")
        .post("/api/vault-files/grant")
        .status_code
        == 401
    )
    assert _authenticated_client().post("/api/vault-files/grant").status_code == 403
    plain = _authenticated_client("http://testserver")
    response = plain.post(
        "/api/vault-files/grant",
        headers={"X-CSRF-Token": "test-csrf-token", "X-Forwarded-Proto": "https"},
    )
    assert response.status_code == 403


def test_files_grant_reads_only_verified_content_and_can_be_revoked(environment):
    config, database = environment
    granted = _grant(_authenticated_client())
    stored = database.runtime_get(api_vault_files._GRANTS_KEY)
    assert set(stored) == {hashlib.sha256(granted.encode("ascii")).hexdigest()}

    root = device_vault.vault_root(config)
    payload = b"verified PDF bytes"
    digest = hashlib.sha256(payload).hexdigest()
    for upload_id, status in (("a-ready", "ready"), ("b-unfinished", "receiving")):
        device_vault._save_record(
            root,
            {
                "id": upload_id,
                "filename": "Dokument.pdf",
                "size": len(payload),
                "sha256": digest,
                "status": status,
                "verified": status == "ready",
            },
        )
    target = device_vault._blob_path(root, digest)
    target.parent.mkdir()
    target.write_bytes(payload)

    extension = TestClient(main.app, base_url="https://testserver")
    headers = {"Authorization": f"Bearer {granted}"}
    assert extension.get("/api/config", headers=headers).status_code == 401
    assert extension.get("/api/vault/library", headers=headers).status_code == 401
    response = extension.get("/api/vault-files/items", headers=headers)
    assert response.json() == {
        "items": [
            {
                "id": "a-ready",
                "filename": "Dokument.pdf",
                "size": len(payload),
                "sha256": digest,
            }
        ],
        "next": None,
    }
    assert (
        extension.get(
            "/api/vault-files/items/b-unfinished", headers=headers
        ).status_code
        == 404
    )
    assert (
        extension.get(
            "/api/vault-files/items/b-unfinished/content", headers=headers
        ).status_code
        == 404
    )
    content = extension.get("/api/vault-files/items/a-ready/content", headers=headers)
    assert content.content == payload
    assert content.headers["cache-control"] == "no-store"
    assert (
        extension.delete("/api/vault-files/items/a-ready", headers=headers).status_code
        == 405
    )
    assert (
        extension.delete("/api/vault-files/grant", headers=headers).status_code == 204
    )
    assert extension.get("/api/vault-files/items", headers=headers).status_code == 401
    assert target.read_bytes() == payload


def test_files_grant_is_blocked_by_lockdown_and_session_rotation(
    environment, monkeypatch
):
    granted = _grant(_authenticated_client())
    extension = TestClient(main.app, base_url="https://testserver")
    headers = {"Authorization": f"Bearer {granted}"}
    with monkeypatch.context() as secure:
        secure.setattr(api_vault_files, "is_locked_down", lambda: True)
        assert (
            extension.get("/api/vault-files/items", headers=headers).status_code == 423
        )
    assert extension.get("/api/vault-files/items", headers=headers).status_code == 200
    auth.bump_session_version()
    assert extension.get("/api/vault-files/items", headers=headers).status_code == 401


def test_files_pagination_skips_ineligible_records(environment):
    config, _ = environment
    root = device_vault.vault_root(config)
    for upload_id, verified in (("a", True), ("b", False), ("c", True)):
        device_vault._save_record(
            root,
            {
                "id": upload_id,
                "filename": "datei.txt",
                "size": 1,
                "sha256": "a" * 64,
                "status": "ready",
                "verified": verified,
            },
        )
    first = device_vault.files_page(config, limit=1)
    second = device_vault.files_page(config, after=first["next"], limit=1)
    assert [item["id"] for item in first["items"]] == ["a"]
    assert [item["id"] for item in second["items"]] == ["c"]
    assert second["next"] is None
