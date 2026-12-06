from __future__ import annotations

import hashlib
import base64
from pathlib import Path
from types import SimpleNamespace

import bcrypt
import pytest
import yaml
from fastapi.testclient import TestClient

from app import auth, config_store, db, webauthn_service
from app.config_store import Config
from app.db import Database


@pytest.fixture(autouse=True)
def isolated_account_generation(tmp_path: Path, monkeypatch):
    path = tmp_path / "account-generation.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "web": {
                    "username": "admin",
                    "secret_key": "isolated-webauthn-account-secret-1234567890",
                    "session_version": 1,
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_store, "_config", Config(path))


def _exchange_credential(database: Database) -> dict:
    credential_id = (
        base64.urlsafe_b64encode(b"exchange-fixture-key").rstrip(b"=").decode()
    )
    database.webauthn_credential_add(
        credential_id=credential_id,
        method="security_key",
        public_key=b"fixture-public-key",
        sign_count=0,
        transports=[],
        device_type="single_device",
        backed_up=False,
        label="Exchange fixture",
    )
    return database.webauthn_credential_get(credential_id)


def test_webauthn_schema_and_one_time_challenges(tmp_path: Path):
    database = Database(tmp_path / "webauthn.db")
    database.webauthn_challenge_create(
        challenge_id="challenge-12345678901234567890",
        challenge=b"random-challenge",
        purpose="authenticate",
        method="passkey",
        native=True,
        account_generation=auth.account_generation(),
    )

    consumed = database.webauthn_challenge_consume(
        "challenge-12345678901234567890",
        purpose="authenticate",
        account_generation=auth.account_generation(),
    )
    assert consumed is not None
    assert bytes(consumed["challenge"]) == b"random-challenge"
    assert consumed["native"] is True
    assert (
        database.webauthn_challenge_consume(
            "challenge-12345678901234567890",
            purpose="authenticate",
            account_generation=auth.account_generation(),
        )
        is None
    )


def test_native_exchange_is_hashed_and_single_use(tmp_path: Path):
    database = Database(tmp_path / "exchange.db")
    token = "one-time-native-token"
    verifier = "A" * 43
    verifier_hash = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    generation = auth.account_generation()
    credential = _exchange_credential(database)
    database.native_auth_exchange_create(
        token_hash,
        verifier_hash,
        "admin",
        account_generation=generation,
        credential_id=credential["credential_id"],
        credential_generation=credential["generation"],
    )

    assert (
        database.native_auth_exchange_consume(
            token_hash, "wrong", account_generation=generation
        )
        is None
    )
    assert (
        database.native_auth_exchange_consume(
            token_hash, verifier_hash, account_generation=generation
        )
        == "admin"
    )
    assert (
        database.native_auth_exchange_consume(
            token_hash, verifier_hash, account_generation=generation
        )
        is None
    )


def test_native_registration_ticket_is_bound_and_single_use(tmp_path: Path):
    database = Database(tmp_path / "registration-ticket.db")
    token = "native-registration-token"
    verifier = "R" * 43
    verifier_hash = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    generation = auth.account_generation()
    database.native_webauthn_registration_create(
        token_hash,
        verifier_hash,
        "admin",
        "passkey",
        "Sicherpfad iPhone",
        account_generation=generation,
    )

    assert database.native_webauthn_registration_pending(token_hash, verifier_hash)
    assert not database.native_webauthn_registration_pending(token_hash, "wrong")

    assert (
        database.native_webauthn_registration_consume(
            token_hash, "wrong", account_generation=generation
        )
        is None
    )
    assert database.native_webauthn_registration_consume(
        token_hash, verifier_hash, account_generation=generation
    ) == {
        "username": "admin",
        "method": "passkey",
        "label": "Sicherpfad iPhone",
        "account_generation": generation,
    }
    assert (
        database.native_webauthn_registration_consume(
            token_hash, verifier_hash, account_generation=generation
        )
        is None
    )
    assert not database.native_webauthn_registration_pending(token_hash, verifier_hash)


def test_option_generation_uses_rp_and_separates_authenticator_types(
    tmp_path: Path, monkeypatch
):
    database = Database(tmp_path / "options.db")
    monkeypatch.setattr(
        webauthn_service,
        "settings",
        lambda: ("backup.example.de", "https://backup.example.de", "admin"),
    )
    monkeypatch.setattr(webauthn_service, "_user_handle", lambda: b"stable-user-handle")

    passkey = webauthn_service.registration_options(
        "passkey", "iPhone", database=database
    )
    security_key = webauthn_service.registration_options(
        "security_key", "YubiKey", database=database
    )

    assert passkey["publicKey"]["rp"]["id"] == "backup.example.de"
    assert (
        passkey["publicKey"]["authenticatorSelection"]["authenticatorAttachment"]
        == "platform"
    )
    assert (
        security_key["publicKey"]["authenticatorSelection"]["authenticatorAttachment"]
        == "cross-platform"
    )
    assert passkey["challenge_id"] != security_key["challenge_id"]


def test_authentication_is_bound_to_selected_method(tmp_path: Path, monkeypatch):
    database = Database(tmp_path / "method.db")
    database.webauthn_credential_add(
        credential_id="credential-id",
        method="security_key",
        public_key=b"public-key",
        sign_count=0,
        transports=["usb"],
        device_type="single_device",
        backed_up=False,
        label="USB key",
    )
    database.webauthn_challenge_create(
        challenge_id="challenge-12345678901234567890",
        challenge=b"challenge",
        purpose="authenticate",
        method="passkey",
        account_generation=auth.account_generation(),
    )
    monkeypatch.setattr(
        webauthn_service,
        "settings",
        lambda: ("backup.example.de", "https://backup.example.de", "admin"),
    )

    with pytest.raises(ValueError, match="gewählte Anmeldeart"):
        webauthn_service.finish_authentication(
            "challenge-12345678901234567890",
            {"id": "credential-id"},
            database=database,
        )


def test_verified_registration_persists_only_public_credential_data(
    tmp_path: Path, monkeypatch
):
    database = Database(tmp_path / "registration.db")
    database.webauthn_challenge_create(
        challenge_id="challenge-12345678901234567890",
        challenge=b"challenge",
        purpose="register",
        method="passkey",
        label="Mein iPhone",
        account_generation=auth.account_generation(),
    )
    monkeypatch.setattr(
        webauthn_service,
        "settings",
        lambda: ("backup.example.de", "https://backup.example.de", "admin"),
    )
    monkeypatch.setattr(
        webauthn_service,
        "verify_registration_response",
        lambda **_kwargs: SimpleNamespace(
            credential_id=b"credential-id",
            credential_public_key=b"cose-public-key",
            sign_count=0,
            credential_device_type=SimpleNamespace(value="multi_device"),
            credential_backed_up=True,
        ),
    )

    result = webauthn_service.finish_registration(
        "challenge-12345678901234567890",
        {"id": "ignored", "response": {"transports": ["internal"]}},
        database=database,
    )

    stored = database.webauthn_credential_get(result["credential_id"])
    assert stored is not None
    assert stored["label"] == "Mein iPhone"
    assert stored["method"] == "passkey"
    assert bytes(stored["public_key"]) == b"cose-public-key"
    assert stored["transports"] == ["internal"]
    assert stored["backed_up"] is True
    assert result["native"] is False
    assert result["app_binding"] == ""


def test_native_exchange_endpoint_sets_session_once_and_security_page_redirects(
    tmp_path: Path, monkeypatch
):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "web": {
                    "username": "admin",
                    "password_hash": bcrypt.hashpw(
                        b"very-secure-password", bcrypt.gensalt(rounds=4)
                    ).decode(),
                    "secret_key": "test-secret-which-is-long-enough-123456789",
                    "session_version": 1,
                    "secure_cookie": True,
                    "allowed_hosts": ["backup.example.de"],
                    "webauthn_rp_id": "backup.example.de",
                    "webauthn_origin": "https://backup.example.de",
                },
                "paths": {
                    "data_dir": str(tmp_path),
                    "logs_dir": str(tmp_path),
                    "temp_dir": str(tmp_path),
                },
                "backup": {"enabled": True, "pairs": []},
            }
        ),
        encoding="utf-8",
    )
    database = Database(tmp_path / "api.db")
    monkeypatch.setattr(config_store, "_config", Config(config_path))
    monkeypatch.setattr(db, "_db", database)
    from app import main

    token = "native-exchange-token-with-enough-random-looking-characters"
    verifier = "A" * 43
    verifier_hash = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    credential = _exchange_credential(database)
    database.native_auth_exchange_create(
        hashlib.sha256(token.encode()).hexdigest(),
        verifier_hash,
        "admin",
        account_generation=auth.account_generation(),
        credential_id=credential["credential_id"],
        credential_generation=credential["generation"],
    )
    with TestClient(main.app, base_url="https://backup.example.de") as client:
        redirect = client.get("/security", follow_redirects=False)
        assert redirect.status_code == 303
        assert redirect.headers["location"] == "/login?next=/security"

        exchanged = client.post(
            "/api/webauthn/native/exchange",
            json={"token": token, "verifier": verifier},
            headers={"Origin": "https://backup.example.de"},
        )
        assert exchanged.status_code == 200
        assert exchanged.json() == {"status": "success"}
        assert client.cookies.get("rclone_sync_session")
        assert client.cookies.get("rclone_sync_csrf")

        replay = client.post(
            "/api/webauthn/native/exchange",
            json={"token": token, "verifier": verifier},
            headers={"Origin": "https://backup.example.de"},
        )
        assert replay.status_code == 401


def test_authenticated_app_can_register_passkey_through_one_time_browser_ticket(
    tmp_path: Path, monkeypatch
):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "web": {
                    "username": "admin",
                    "password_hash": bcrypt.hashpw(
                        b"very-secure-password", bcrypt.gensalt(rounds=4)
                    ).decode(),
                    "secret_key": "test-secret-which-is-long-enough-123456789",
                    "session_version": 1,
                    "secure_cookie": True,
                    "allowed_hosts": ["backup.example.de"],
                    "webauthn_rp_id": "backup.example.de",
                    "webauthn_origin": "https://backup.example.de",
                },
                "paths": {
                    "data_dir": str(tmp_path),
                    "logs_dir": str(tmp_path),
                    "temp_dir": str(tmp_path),
                },
                "backup": {"enabled": True, "pairs": []},
            }
        ),
        encoding="utf-8",
    )
    database = Database(tmp_path / "native-registration-api.db")
    monkeypatch.setattr(config_store, "_config", Config(config_path))
    monkeypatch.setattr(db, "_db", database)
    monkeypatch.setattr(
        webauthn_service,
        "verify_registration_response",
        lambda **_kwargs: SimpleNamespace(
            credential_id=b"native-passkey-id",
            credential_public_key=b"native-public-key",
            sign_count=0,
            credential_device_type=SimpleNamespace(value="multi_device"),
            credential_backed_up=True,
        ),
    )
    from app import main

    login_token = "native-exchange-token-for-registration-session"
    login_verifier = "L" * 43
    login_verifier_hash = (
        base64.urlsafe_b64encode(hashlib.sha256(login_verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    credential = _exchange_credential(database)
    database.native_auth_exchange_create(
        hashlib.sha256(login_token.encode()).hexdigest(),
        login_verifier_hash,
        "admin",
        account_generation=auth.account_generation(),
        credential_id=credential["credential_id"],
        credential_generation=credential["generation"],
    )
    registration_verifier = "R" * 43
    registration_challenge = (
        base64.urlsafe_b64encode(
            hashlib.sha256(registration_verifier.encode()).digest()
        )
        .rstrip(b"=")
        .decode()
    )

    with TestClient(main.app, base_url="https://backup.example.de") as client:
        exchanged = client.post(
            "/api/webauthn/native/exchange",
            json={"token": login_token, "verifier": login_verifier},
            headers={"Origin": "https://backup.example.de"},
        )
        assert exchanged.status_code == 200
        csrf = client.cookies.get("rclone_sync_csrf")
        assert csrf

        missing_csrf = client.post(
            "/api/webauthn/native/registration/ticket",
            json={
                "method": "passkey",
                "label": "Sicherpfad iPhone",
                "app_challenge": registration_challenge,
                "current_password": "very-secure-password",
            },
            headers={"Origin": "https://backup.example.de"},
        )
        assert missing_csrf.status_code == 403

        for password, expected_status in ((None, 422), ("wrong-password", 403)):
            candidate = {
                "method": "passkey",
                "label": "Sicherpfad iPhone",
                "app_challenge": registration_challenge,
            }
            if password is not None:
                candidate["current_password"] = password
            rejected = client.post(
                "/api/webauthn/native/registration/ticket",
                json=candidate,
                headers={
                    "Origin": "https://backup.example.de",
                    "X-CSRF-Token": csrf,
                },
            )
            assert rejected.status_code == expected_status

        issued = client.post(
            "/api/webauthn/native/registration/ticket",
            json={
                "method": "passkey",
                "label": "Sicherpfad iPhone",
                "app_challenge": registration_challenge,
                "current_password": "very-secure-password",
            },
            headers={
                "Origin": "https://backup.example.de",
                "X-CSRF-Token": csrf,
            },
        )
        assert issued.status_code == 200
        registration_token = issued.json()["registration_token"]
        assert issued.json()["expires_in_seconds"] == 300

        page = client.get(
            "/webauthn/native/register",
            params={"method": "passkey", "token": registration_token},
        )
        assert page.status_code == 200
        assert page.headers["cache-control"] == "no-store"
        assert page.headers["referrer-policy"] == "no-referrer"
        assert 'data-webauthn-action="native-register"' in page.text

        wrong_binding = client.post(
            "/api/webauthn/native/registration/options",
            json={"token": registration_token, "verifier": "W" * 43},
        )
        assert wrong_binding.status_code == 401

        options = client.post(
            "/api/webauthn/native/registration/options",
            json={"token": registration_token, "verifier": registration_verifier},
        )
        assert options.status_code == 200
        assert options.json()["publicKey"]["rp"]["id"] == "backup.example.de"

        replay = client.post(
            "/api/webauthn/native/registration/options",
            json={"token": registration_token, "verifier": registration_verifier},
        )
        assert replay.status_code == 401

        client.cookies.clear()
        verified = client.post(
            "/api/webauthn/native/registration/verify",
            json={
                "challenge_id": options.json()["challenge_id"],
                "credential": {
                    "id": "ignored-by-test-verifier",
                    "response": {"transports": ["internal"]},
                },
            },
        )
        assert verified.status_code == 200
        assert verified.json() == {"ok": True, "method": "passkey"}

    stored = database.webauthn_credential_get(
        base64.urlsafe_b64encode(b"native-passkey-id").rstrip(b"=").decode()
    )
    assert stored is not None
    assert stored["label"] == "Sicherpfad iPhone"
    assert stored["backed_up"] is True
