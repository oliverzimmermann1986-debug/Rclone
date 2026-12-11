"""Passkey and physical security-key registration and authentication."""

from __future__ import annotations

import hashlib
import base64
import logging
import re
import secrets
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from webauthn.helpers.exceptions import WebAuthnException

from .. import __version__
from ..auth import (
    SESSION_COOKIE,
    account_generation_guard,
    bump_session_version,
    clear_login_failures,
    clear_reauth_failures,
    client_host,
    create_session,
    issue_webauthn_reauth_token,
    login_key,
    login_retry_after,
    reauth_retry_after,
    record_login_failure,
    record_reauth_failure,
    require_auth,
    require_reauthentication,
    session_user,
    session_max_age,
)
from ..config_store import get_config
from ..db import get_db
from ..security import (
    CSRF_COOKIE,
    cookie_secure_for_request,
    new_csrf_token,
    require_csrf,
)
from ..static_assets import web_asset_cache_revision
from ..webauthn_service import (
    WebAuthnUnavailable,
    authentication_options,
    finish_authentication,
    finish_registration,
    registration_options,
    status,
)

router = APIRouter(tags=["webauthn"])
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
Method = Literal["passkey", "security_key"]
logger = logging.getLogger(__name__)


def _versioned_html(filename: str) -> str:
    html = (STATIC_DIR / filename).read_text(encoding="utf-8")
    revision = web_asset_cache_revision(STATIC_DIR, __version__)
    return html.replace("?v=__APP_VERSION__", f"?v={revision}")


def _audit_best_effort(
    event: str, *, actor: str, details: dict[str, Any], database=None
) -> None:
    # Authentication/registration may already be committed. A reporting fault
    # must not turn that successful security operation into an HTTP failure.
    try:
        (database or get_db()).audit_add(event, actor=actor, details=details)
    except Exception:
        logger.exception("WebAuthn-Audit %s konnte nicht gespeichert werden", event)


class AuthenticationOptionsRequest(BaseModel):
    method: Method
    native: bool = False
    native_challenge: str = Field(default="", max_length=128)


class CeremonyResponse(BaseModel):
    challenge_id: str = Field(min_length=20, max_length=128)
    credential: dict[str, Any]


class RegistrationOptionsRequest(BaseModel):
    method: Method
    label: str = Field(default="", max_length=80)
    current_password: str = Field(min_length=1, max_length=1024)


class DeleteCredentialRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=1024)


class ExchangeRequest(BaseModel):
    token: str = Field(min_length=32, max_length=256, pattern=r"^[A-Za-z0-9_-]+$")
    verifier: str = Field(min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]+$")


class NativeRegistrationTicketRequest(BaseModel):
    method: Method
    label: str = Field(default="", max_length=80)
    current_password: str = Field(min_length=1, max_length=1024)
    app_challenge: str = Field(
        min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]+$"
    )


class NativeRegistrationOptionsRequest(BaseModel):
    token: str = Field(min_length=32, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    verifier: str = Field(min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]+$")


def _cookie_secure(request: Request) -> bool:
    configured = get_config().get("web", "secure_cookie", default="auto")
    return cookie_secure_for_request(request, configured)


def _set_authenticated_session(
    response: JSONResponse, request: Request, username: str
) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        create_session(username),
        httponly=True,
        samesite="lax",
        max_age=session_max_age(),
        secure=_cookie_secure(request),
        path="/",
    )
    response.set_cookie(
        CSRF_COOKIE,
        new_csrf_token(),
        httponly=False,
        samesite="strict",
        max_age=session_max_age(),
        secure=_cookie_secure(request),
        path="/",
    )


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii", errors="ignore")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _ceremony_error(exc: Exception) -> HTTPException:
    if isinstance(exc, WebAuthnUnavailable):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, LookupError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, (ValueError, WebAuthnException)):
        return HTTPException(
            status_code=400,
            detail="Der Passkey oder Sicherheitsschlüssel konnte nicht geprüft werden.",
        )
    return HTTPException(
        status_code=500, detail="WebAuthn konnte nicht verarbeitet werden."
    )


@router.get("/api/webauthn/status")
def webauthn_status() -> dict[str, Any]:
    return status()


@router.post("/api/webauthn/authentication/options")
def begin_authentication(body: AuthenticationOptionsRequest, request: Request):
    configured_username = str(
        get_config().get("web", "username", default="admin") or "admin"
    )
    options_key = "webauthn-options:" + login_key(request, configured_username)
    retry_after = max(
        login_retry_after(options_key),
        login_retry_after(login_key(request, configured_username)),
    )
    if retry_after:
        response = JSONResponse(
            status_code=429,
            content={
                "detail": "Zu viele Anmeldeversuche.",
                "retry_after_seconds": retry_after,
            },
        )
        response.headers["Retry-After"] = str(retry_after)
        return response
    if body.native and not re.fullmatch(r"[A-Za-z0-9_-]{43}", body.native_challenge):
        raise HTTPException(status_code=422, detail="Ungültige App-Bindung")
    if not body.native and body.native_challenge:
        raise HTTPException(status_code=422, detail="App-Bindung ohne native Anmeldung")
    record_login_failure(options_key)
    try:
        return authentication_options(
            body.method,
            native=body.native,
            app_binding=body.native_challenge,
        )
    except Exception as exc:
        raise _ceremony_error(exc) from exc


@router.post("/api/webauthn/authentication/verify")
def complete_authentication(body: CeremonyResponse, request: Request):
    configured_username = str(
        get_config().get("web", "username", default="admin") or "admin"
    )
    key = login_key(request, configured_username)
    retry_after = login_retry_after(key)
    if retry_after:
        response = JSONResponse(
            status_code=429,
            content={
                "detail": "Zu viele Anmeldeversuche.",
                "retry_after_seconds": retry_after,
            },
        )
        response.headers["Retry-After"] = str(retry_after)
        return response
    try:
        result = finish_authentication(body.challenge_id, body.credential)
    except Exception as exc:
        retry_after = record_login_failure(key)
        error = _ceremony_error(exc)
        if retry_after:
            error.headers = {"Retry-After": str(retry_after)}
        raise error from exc
    clear_login_failures(key)
    clear_login_failures("webauthn-options:" + key)
    database = get_db()
    if result["native"]:
        token = secrets.token_urlsafe(48)
        try:
            with account_generation_guard(result["account_generation"]) as generation:
                created = database.native_auth_exchange_create(
                    hashlib.sha256(token.encode("ascii")).hexdigest(),
                    result["app_binding"],
                    result["username"],
                    account_generation=generation,
                    credential_id=result["credential_id"],
                    credential_generation=result["credential_generation"],
                )
                if not created:
                    raise ValueError("Dieser Schlüssel wurde inzwischen widerrufen.")
        except ValueError as exc:
            raise _ceremony_error(exc) from exc
        _audit_best_effort(
            "webauthn_login",
            actor=result["username"],
            details={"method": result["method"], "native": True},
            database=database,
        )
        return {"ok": True, "native_exchange_token": token}
    response = JSONResponse(content={"ok": True})
    try:
        with account_generation_guard(result["account_generation"]):
            if not database.webauthn_credential_matches(
                result["credential_id"], result["credential_generation"]
            ):
                raise ValueError("Dieser Schlüssel wurde inzwischen widerrufen.")
            _set_authenticated_session(response, request, result["username"])
    except ValueError as exc:
        raise _ceremony_error(exc) from exc
    _audit_best_effort(
        "webauthn_login",
        actor=result["username"],
        details={"method": result["method"], "native": False},
        database=database,
    )
    return response


@router.post("/api/webauthn/native/exchange")
def exchange_native_session(body: ExchangeRequest, request: Request):
    token_hash = hashlib.sha256(body.token.encode("ascii", errors="ignore")).hexdigest()
    if not get_db().native_auth_exchange_pending(
        token_hash, _pkce_challenge(body.verifier)
    ):
        raise HTTPException(
            401, "Der einmalige Anmeldecode ist abgelaufen oder ungültig."
        )
    with account_generation_guard() as generation:
        username = get_db().native_auth_exchange_consume(
            token_hash,
            _pkce_challenge(body.verifier),
            account_generation=generation,
        )
        if not username:
            raise HTTPException(
                status_code=401,
                detail="Der einmalige Anmeldecode ist abgelaufen oder ungültig.",
            )
        response = JSONResponse(content={"status": "success"})
        _set_authenticated_session(response, request, username)
    return response


@router.post(
    "/api/webauthn/native/registration/ticket",
    dependencies=[Depends(require_auth), Depends(require_csrf)],
)
def create_native_registration_ticket(
    body: NativeRegistrationTicketRequest,
    request: Request,
    user: str = Depends(require_auth),
) -> dict[str, Any]:
    if not status().get("enabled"):
        raise HTTPException(
            status_code=503,
            detail="Passkeys sind auf diesem Server noch nicht konfiguriert.",
        )
    generation = require_reauthentication(request, user, body.current_password)
    token = secrets.token_urlsafe(48)
    database = get_db()
    try:
        with account_generation_guard(generation):
            if session_user(request.cookies.get(SESSION_COOKIE, "")) != user:
                raise HTTPException(
                    status_code=401, detail="Die Sitzung wurde widerrufen."
                )
            database.native_webauthn_registration_create(
                hashlib.sha256(token.encode("ascii")).hexdigest(),
                body.app_challenge,
                user,
                body.method,
                body.label.strip(),
                account_generation=generation,
                ttl_seconds=300,
            )
    except ValueError as exc:
        raise HTTPException(
            status_code=401, detail="Die Freigabe wurde widerrufen."
        ) from exc
    _audit_best_effort(
        "webauthn_native_registration_started",
        actor=user,
        details={"method": body.method},
        database=database,
    )
    return {"registration_token": token, "expires_in_seconds": 300}


@router.post("/api/webauthn/native/registration/options")
def begin_native_registration(body: NativeRegistrationOptionsRequest):
    token_hash = hashlib.sha256(body.token.encode("ascii", errors="ignore")).hexdigest()
    verifier_hash = _pkce_challenge(body.verifier)
    if not get_db().native_webauthn_registration_pending(token_hash, verifier_hash):
        raise HTTPException(
            status_code=401,
            detail="Die Freigabe ist abgelaufen oder ungültig. Starte die Passkey-Erstellung erneut in der App.",
        )
    with account_generation_guard() as generation:
        ticket = get_db().native_webauthn_registration_consume(
            token_hash,
            verifier_hash,
            account_generation=generation,
        )
    if not ticket:
        raise HTTPException(
            status_code=401,
            detail="Die Freigabe ist abgelaufen oder ungültig. Starte die Passkey-Erstellung erneut in der App.",
        )
    try:
        return registration_options(
            ticket["method"],
            ticket["label"],
            native=True,
            app_binding=ticket["username"],
            authorization_generation=ticket["account_generation"],
        )
    except Exception as exc:
        raise _ceremony_error(exc) from exc


@router.post("/api/webauthn/native/registration/verify")
def complete_native_registration(body: CeremonyResponse) -> dict[str, Any]:
    try:
        result = finish_registration(
            body.challenge_id, body.credential, expected_native=True
        )
    except Exception as exc:
        raise _ceremony_error(exc) from exc
    _audit_best_effort(
        "webauthn_credential_registered",
        actor=result["app_binding"],
        details={
            "method": result["method"],
            "credential_id": result["credential_id"],
            "native": True,
        },
    )
    return {"ok": True, "method": result["method"]}


@router.get("/webauthn/native", response_class=HTMLResponse)
def native_authentication_page(method: Method, app_challenge: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", app_challenge):
        raise HTTPException(status_code=422, detail="Ungültige App-Bindung")
    html = _versioned_html("webauthn-native.html")
    return HTMLResponse(
        html.replace("<!--WEBAUTHN_METHOD-->", method).replace(
            "<!--WEBAUTHN_APP_CHALLENGE-->", app_challenge
        )
    )


@router.get("/webauthn/native/register", response_class=HTMLResponse)
def native_registration_page(method: Method, token: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
        raise HTTPException(status_code=422, detail="Ungültige App-Freigabe")
    html = _versioned_html("webauthn-native-register.html")
    response = HTMLResponse(
        html.replace("<!--WEBAUTHN_METHOD-->", method).replace(
            "<!--WEBAUTHN_REGISTRATION_TOKEN-->", token
        )
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@router.get("/security", response_class=HTMLResponse)
def security_page(request: Request):
    if not session_user(request.cookies.get(SESSION_COOKIE, "")):
        return RedirectResponse("/login?next=/security", status_code=303)
    return HTMLResponse(_versioned_html("security.html"))


@router.get(
    "/api/webauthn/credentials",
    dependencies=[Depends(require_auth), Depends(require_csrf)],
)
def list_credentials() -> dict[str, Any]:
    credentials = get_db().webauthn_credentials()
    return {
        "credentials": [
            {
                "id": item["credential_id"],
                "method": item["method"],
                "label": item["label"],
                "created_at": item["created_at"],
                "last_used_at": item["last_used_at"],
                "backed_up": item["backed_up"],
            }
            for item in credentials
        ]
    }


@router.post(
    "/api/webauthn/registration/options",
    dependencies=[Depends(require_auth), Depends(require_csrf)],
)
def begin_registration(
    body: RegistrationOptionsRequest,
    request: Request,
    user: str = Depends(require_auth),
):
    generation = require_reauthentication(request, user, body.current_password)
    try:
        return registration_options(
            body.method, body.label.strip(), authorization_generation=generation
        )
    except Exception as exc:
        raise _ceremony_error(exc) from exc


@router.post(
    "/api/webauthn/registration/verify",
    dependencies=[Depends(require_auth), Depends(require_csrf)],
)
def complete_registration(
    body: CeremonyResponse, user: str = Depends(require_auth)
) -> dict[str, Any]:
    try:
        result = finish_registration(
            body.challenge_id, body.credential, expected_native=False
        )
    except Exception as exc:
        raise _ceremony_error(exc) from exc
    _audit_best_effort(
        "webauthn_credential_registered",
        actor=user,
        details={"method": result["method"], "credential_id": result["credential_id"]},
    )
    return {"ok": True, **result}


@router.delete(
    "/api/webauthn/credentials/{credential_id}",
    dependencies=[Depends(require_auth), Depends(require_csrf)],
)
def delete_credential(
    credential_id: str,
    body: DeleteCredentialRequest,
    request: Request,
    user: str = Depends(require_auth),
) -> dict[str, bool]:
    generation = require_reauthentication(request, user, body.current_password)
    try:
        with account_generation_guard(generation, exclusive=True):
            database = get_db()
            existing = database.webauthn_credential_get(credential_id)
            if not existing:
                raise HTTPException(status_code=404, detail="Schlüssel nicht gefunden")
            database.webauthn_credential_delete(credential_id)
            _audit_best_effort(
                "webauthn_credential_deleted",
                actor=user,
                details={"method": existing["method"], "credential_id": credential_id},
                database=database,
            )
    except ValueError as exc:
        raise HTTPException(
            status_code=401, detail="Die Passwortbestätigung wurde widerrufen."
        ) from exc
    return {"ok": True}


class ReauthOptionsRequest(BaseModel):
    method: Method | None = None


@router.post(
    "/api/webauthn/reauth/options",
    dependencies=[Depends(require_auth), Depends(require_csrf)],
)
def begin_reauth(
    request: Request,
    body: ReauthOptionsRequest | None = None,
    user: str = Depends(require_auth),
) -> dict[str, Any]:
    del user
    retry_after = reauth_retry_after(request)
    if retry_after:
        raise HTTPException(
            429,
            {
                "message": "Zu viele falsche Bestätigungen",
                "reauth_required": True,
                "retry_after_seconds": retry_after,
            },
            headers={"Retry-After": str(retry_after)},
        )
    st = status()
    selected_method: Method = "passkey"
    if body and body.method:
        selected_method = body.method
    elif st.get("passkey"):
        selected_method = "passkey"
    elif st.get("security_key"):
        selected_method = "security_key"
    try:
        return authentication_options(selected_method, native=False)
    except Exception as exc:
        raise _ceremony_error(exc) from exc


@router.post(
    "/api/webauthn/reauth/verify",
    dependencies=[Depends(require_auth), Depends(require_csrf)],
)
def complete_reauth(
    body: CeremonyResponse,
    request: Request,
    user: str = Depends(require_auth),
) -> dict[str, Any]:
    retry_after = reauth_retry_after(request)
    if retry_after:
        raise HTTPException(
            429,
            {
                "message": "Zu viele falsche Bestätigungen",
                "reauth_required": True,
                "retry_after_seconds": retry_after,
            },
            headers={"Retry-After": str(retry_after)},
        )
    try:
        result = finish_authentication(body.challenge_id, body.credential)
    except Exception as exc:
        retry = record_reauth_failure(request)
        if retry > 0:
            raw_session = str(request.cookies.get(SESSION_COOKIE, "") or "")
            if raw_session and session_user(raw_session) is not None:
                try:
                    new_ver = bump_session_version()
                    _audit_best_effort(
                        "reauth_lockout_session_revoked",
                        actor=str(user or "admin"),
                        details={
                            "client": client_host(request),
                            "session_version": new_ver,
                            "retry_after_seconds": int(retry),
                            "via": "webauthn",
                        },
                    )
                except Exception:
                    logger.exception(
                        "Sitzungswiderruf nach WebAuthn-Reauth-Sperre fehlgeschlagen"
                    )
            retry_sec = max(1, int(retry))
            raise HTTPException(
                429,
                {
                    "message": "Zu viele falsche Bestätigungen",
                    "reauth_required": True,
                    "retry_after_seconds": retry_sec,
                },
                headers={"Retry-After": str(retry_sec)},
            ) from exc
        raise _ceremony_error(exc) from exc
    if result.get("native"):
        raise HTTPException(400, "Native Anmelde-Challenges sind hier nicht erlaubt.")
    try:
        with account_generation_guard(result["account_generation"]):
            if session_user(request.cookies.get(SESSION_COOKIE, "")) != user:
                raise ValueError("Die Sitzung wurde inzwischen widerrufen.")
            if not get_db().webauthn_credential_matches(
                result["credential_id"], result["credential_generation"]
            ):
                raise ValueError("Dieser Schlüssel wurde inzwischen widerrufen.")
            token = issue_webauthn_reauth_token(request, user)
    except ValueError as exc:
        raise _ceremony_error(exc) from exc
    clear_reauth_failures(request)
    _audit_best_effort(
        "webauthn_stepup_reauth",
        actor=user,
        details={"method": result["method"]},
    )
    return {
        "ok": True,
        "reauth_token": token,
        "method": result["method"],
        "expires_in_seconds": 90,
    }
