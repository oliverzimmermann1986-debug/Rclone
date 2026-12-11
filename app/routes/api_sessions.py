"""Gerätebezogene Sitzungsverwaltung (Anzeige und gezieltes Abmelden)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Cookie, Depends, HTTPException

from ..auth import (
    SESSION_COOKIE,
    list_active_sessions,
    require_auth,
    revoke_other_sessions,
    revoke_session,
    session_idle_timeout,
    session_max_age,
)
from ..db import get_db
from ..security import require_csrf

router = APIRouter(prefix="/api/sessions", tags=["sessions"])


@router.get("", dependencies=[Depends(require_auth)])
def get_sessions(
    session_cookie: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> dict[str, Any]:
    return {
        "sessions": list_active_sessions(session_cookie or ""),
        "idle_timeout_seconds": session_idle_timeout(),
        "session_max_age_seconds": session_max_age(),
    }


@router.delete("/{sid}", dependencies=[Depends(require_csrf)])
def delete_session(
    sid: str,
    user: str = Depends(require_auth),
) -> dict[str, Any]:
    if not sid or len(sid) > 64 or not sid.isalnum():
        raise HTTPException(400, "Ungültige Sitzungs-ID")
    removed = revoke_session(sid)
    try:
        get_db().audit_add("session_revoked", actor=user, details={"sid": sid[:8]})
    except Exception:
        pass
    return {"revoked": removed, "sid": sid}


@router.post("/revoke-others", dependencies=[Depends(require_csrf)])
def post_revoke_other_sessions(
    user: str = Depends(require_auth),
    session_cookie: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> dict[str, Any]:
    removed = revoke_other_sessions(session_cookie or "")
    try:
        get_db().audit_add(
            "sessions_revoked_others", actor=user, details={"count": removed}
        )
    except Exception:
        pass
    return {"revoked_count": removed}
