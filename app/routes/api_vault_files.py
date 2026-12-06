"""Scoped HTTPS-only access for the read-only iPhone Files extension."""

from __future__ import annotations

import hashlib
import secrets
import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse

from ..auth import account_generation, request_is_https, require_auth, session_max_age
from ..config_store import get_config
from ..db import get_db
from ..device_vault import VaultError, download_blob, files_metadata, files_page
from ..lockdown import is_locked_down
from ..security import require_csrf

router = APIRouter(prefix="/api/vault-files", tags=["device-vault-files"])
_GRANTS_KEY = "vault_files_grants"
_MAX_GRANTS = 32
_MAX_GRANT_SECONDS = 7 * 24 * 3600


def _https(request: Request) -> None:
    if not request_is_https(request):
        raise HTTPException(403, "Der Standort in der Dateien-App benötigt HTTPS.")


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _active_grants(data: Any, now: int, generation: str) -> dict:
    return {
        key: value
        for key, value in (data.items() if isinstance(data, dict) else ())
        if isinstance(value, dict)
        and isinstance(value.get("expires_at"), int)
        and value["expires_at"] > now
        and value.get("generation") == generation
    }


@router.post(
    "/grant",
    dependencies=[Depends(require_auth), Depends(require_csrf), Depends(_https)],
)
def create_files_grant(response: Response) -> dict[str, Any]:
    now = int(time.time())
    expires = now + min(session_max_age(), _MAX_GRANT_SECONDS)
    generation = account_generation()
    token = secrets.token_urlsafe(32)
    digest = _digest(token)

    def update(data):
        grants = _active_grants(data, now, generation)
        if len(grants) >= _MAX_GRANTS:
            oldest = min(grants, key=lambda key: grants[key]["expires_at"])
            grants.pop(oldest)
        grants[digest] = {"generation": generation, "expires_at": expires}
        return grants

    get_db().runtime_update(_GRANTS_KEY, update)
    response.headers["Cache-Control"] = "no-store"
    return {"token": token, "expires_at": expires}


def _files_grant_digest(
    _: Annotated[None, Depends(_https)],
    authorization: Annotated[str | None, Header()] = None,
) -> str:
    scheme, _, token = (authorization or "").partition(" ")
    if (
        scheme.casefold() != "bearer"
        or len(token) != 43
        or not token.isascii()
        or any(not (char.isalnum() or char in "-_") for char in token)
    ):
        raise HTTPException(401, "Keine Dateien-Freigabe")
    return _digest(token)


def _require_grant(digest: Annotated[str, Depends(_files_grant_digest)]) -> None:
    if is_locked_down():
        raise HTTPException(423, "Lockdown aktiv")
    grants = get_db().runtime_get(_GRANTS_KEY)
    if digest not in _active_grants(grants, int(time.time()), account_generation()):
        raise HTTPException(401, "Die Dateien-Freigabe ist abgelaufen oder widerrufen")


@router.delete("/grant", status_code=204)
def revoke_files_grant(
    digest: Annotated[str, Depends(_files_grant_digest)],
) -> Response:
    database = get_db()
    stored = database.runtime_get(_GRANTS_KEY)
    if not isinstance(stored, dict) or digest not in stored:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    def update(data):
        grants = data if isinstance(data, dict) else {}
        grants.pop(digest, None)
        return grants

    database.runtime_update(_GRANTS_KEY, update)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.get("/items", dependencies=[Depends(_require_grant)])
def get_files_items(
    response: Response,
    after: str = Query(default="", max_length=80, pattern=r"^[a-z0-9-]*$"),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return files_page(get_config().snapshot(), after=after)


@router.get("/items/{upload_id}", dependencies=[Depends(_require_grant)])
def get_files_item(upload_id: str, response: Response) -> dict[str, Any]:
    item = files_metadata(get_config().snapshot(), upload_id)
    if item is None:
        raise HTTPException(404, "Datei nicht verfügbar")
    response.headers["Cache-Control"] = "no-store"
    return item


@router.get("/items/{upload_id}/content", dependencies=[Depends(_require_grant)])
def get_files_content(upload_id: str) -> FileResponse:
    config = get_config().snapshot()
    item = files_metadata(config, upload_id)
    if item is None:
        raise HTTPException(404, "Datei nicht verfügbar")
    try:
        blob, filename = download_blob(config, item["id"])
    except VaultError as exc:
        raise HTTPException(
            409, "Die verifizierte Kopie konnte nicht geladen werden"
        ) from exc
    return FileResponse(
        blob,
        media_type="application/octet-stream",
        filename=filename,
        headers={"Cache-Control": "no-store"},
    )
