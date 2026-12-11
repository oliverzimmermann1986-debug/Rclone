"""FastAPI-App für den Sicherpfad Server."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import secrets
import socket
import threading
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from starlette.middleware.gzip import GZipMiddleware

from . import __version__
from .auth import (
    LOGIN_CSRF_COOKIE,
    bump_session_version,
    SESSION_COOKIE,
    account_generation,
    account_generation_guard,
    clear_login_failures,
    create_session,
    login_key,
    login_retry_after,
    record_login_failure,
    require_auth,
    request_is_https,
    session_max_age,
    session_user,
    verify_password_with_generation,
)
from .auth_contract import (
    NATIVE_LOGIN_PATH,
    NativeLoginChallenge,
    NativeLoginRequest,
    NativeLoginResponse,
)
from .config_store import get_config
from .db import check_database_readonly, database_path, get_db
from .lockdown import is_locked_down
from .rate_limit import check_rate_limit, policy_for_request
from .rclone_args import rclone_subprocess_env
from .security import (
    CSRF_COOKIE,
    cookie_secure_for_request,
    csrf_tokens_match,
    new_csrf_token,
    require_csrf,
)
from .static_assets import AllowlistedStaticFiles, web_asset_cache_revision
from .utils import bounded_number as _bounded_number
from .routes import (
    api_pbs,
    api_bandwidth,
    api_bitrot,
    api_boot_drill,
    api_browse,
    api_cloud_transfer,
    api_config,
    api_conflicts,
    api_crypt,
    api_diagnostics,
    api_jobs,
    api_lockdown,
    api_maintenance,
    api_object_lock,
    api_preflight,
    api_push,
    api_quota,
    api_ransomware,
    api_time_travel,
    api_recovery,
    api_recovery_diff,
    api_remotes,
    api_sessions,
    api_storage,
    api_test,
    api_vault,
    api_vault_files,
    api_versions,
    api_vpn,
    api_webauthn,
)
from .maintenance import run_automatic_maintenance
from .jobs import runtime_state
from .jobs.job_lifecycle import (
    BACKUP_KINDS,
    PBS_KINDS,
    reconcile_locked_scope,
)
from .jobs.locks import file_lock_or_none

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
logger = logging.getLogger(__name__)

MAX_API_BODY_BYTES = 2 * 1024 * 1024
MAX_QUERY_BYTES = 4096
MAX_REQUEST_PARAMETERS = 64
MAX_FORM_BODY_BYTES = 8192
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _sd_notify(message: str) -> None:
    socket_path = os.getenv("NOTIFY_SOCKET")
    if not socket_path:
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(
                "\0" + socket_path[1:] if socket_path.startswith("@") else socket_path
            )
            sock.sendall(message.encode("utf-8"))
    except Exception as exc:
        logger.warning("sd_notify fehlgeschlagen: %s", exc)


def _cookie_secure(request: Request) -> bool:
    configured = get_config().get("web", "secure_cookie", default="auto")
    return cookie_secure_for_request(request, configured)


def _set_csrf_cookie(response, request: Request, token: str) -> None:
    response.set_cookie(
        CSRF_COOKIE,
        token,
        httponly=False,
        secure=_cookie_secure(request),
        samesite="strict",
        max_age=session_max_age(),
        path="/",
    )


def _remove_initial_password_marker() -> None:
    try:
        data_dir = Path(
            get_config().get("paths", "data_dir", default="/opt/rclone-sync/data")
        )
        (data_dir / ".initial-password").unlink(missing_ok=True)
    except OSError:
        logger.exception(
            "Initialpasswort-Datei konnte nach dem Login nicht entfernt werden"
        )


def _authenticate_login(
    request: Request, username: str, password: str
) -> tuple[str, int]:
    """Run the shared lockout/password flow for browser and native logins."""
    request.state.login_generation = None
    key = login_key(request, username)
    retry_after = login_retry_after(key)
    if retry_after:
        return "rate_limited", retry_after
    # Resolve a legacy empty session secret before binding the password proof.
    account_generation()
    generation = verify_password_with_generation(username, password)
    if generation is None:
        return "invalid_credentials", record_login_failure(key)
    request.state.login_generation = generation
    clear_login_failures(key)
    return "success", 0


def _set_authenticated_session(response, request: Request, username: str) -> bool:
    generation = getattr(request.state, "login_generation", None)
    if not generation:
        return False
    try:
        with account_generation_guard(generation):
            response.set_cookie(
                SESSION_COOKIE,
                create_session(username, request=request),
                httponly=True,
                samesite="lax",
                max_age=session_max_age(),
                secure=_cookie_secure(request),
                path="/",
            )
            _set_csrf_cookie(response, request, new_csrf_token())
            _remove_initial_password_marker()
    except ValueError:
        return False
    return True


def _production_security_warnings() -> list[str]:
    """Erkennt riskante Web-Defaults, ohne lokale HTTP-Installationen zu blockieren."""
    web = get_config().get("web", default={}) or {}
    warnings: list[str] = []
    allowed_hosts = web.get("allowed_hosts", ["localhost", "127.0.0.1", "::1"]) or [
        "localhost",
        "127.0.0.1",
        "::1",
    ]
    if isinstance(allowed_hosts, str):
        allowed_hosts = [allowed_hosts]
    if "*" in {str(item).strip() for item in allowed_hosts}:
        warnings.append("web.allowed_hosts enthält den Wildcard-Eintrag '*'")
    if web.get("secure_cookie", "auto") is False:
        warnings.append("web.secure_cookie ist deaktiviert")
    try:
        hsts_seconds = int(web.get("hsts_seconds", 0) or 0)
    except (TypeError, ValueError):
        hsts_seconds = 0
    if hsts_seconds <= 0:
        warnings.append("web.hsts_seconds ist deaktiviert")
    return warnings


_MAINTENANCE_INTERVAL_SECONDS = 6 * 60 * 60
_OVERDUE_CHECK_INTERVAL_SECONDS = 15 * 60


def _run_overdue_check_once() -> None:
    from .overdue import check_and_notify as check_overdue

    try:
        snapshot = get_config().snapshot()
        backup = snapshot.get("backup") if isinstance(snapshot, dict) else {}
        if not bool((backup or {}).get("enabled", True)):
            return
        reported = check_overdue(snapshot, get_db())
        if reported:
            logger.warning(
                "Ausbleib-Alarm (Web-Hintergrundprüfung): %s", ", ".join(reported)
            )
    except Exception:
        logger.exception("Hintergrundprüfung überfälliger Datenwege fehlgeschlagen")


def _run_overdue_loop(
    stop_event: threading.Event,
    *,
    interval_seconds: float = _OVERDUE_CHECK_INTERVAL_SECONDS,
) -> None:
    while not stop_event.wait(max(1.0, float(interval_seconds))):
        _run_overdue_check_once()


def _run_automatic_maintenance_once() -> None:
    try:
        maintenance = run_automatic_maintenance()
        if maintenance.get("enabled"):
            logger.info("Automatische Wartung: %s", maintenance)
    except Exception:
        logger.exception("Automatische Wartung fehlgeschlagen")


def _run_maintenance_loop(
    stop_event: threading.Event,
    *,
    interval_seconds: float = _MAINTENANCE_INTERVAL_SECONDS,
) -> None:
    """Wartet zwischen vollständigen Läufen und kann daher nie überlappen."""

    if stop_event.is_set():
        return
    _run_automatic_maintenance_once()
    while not stop_event.wait(max(1.0, float(interval_seconds))):
        _run_automatic_maintenance_once()


def _run_push_dispatcher(stop_event: threading.Event) -> None:
    from .push_notifications import dispatch_pending_pushes

    while not stop_event.is_set():
        try:
            result = dispatch_pending_pushes()
            if result.get("sent") or result.get("retrying") or result.get("failed"):
                logger.info("APNs-Outbox verarbeitet: %s", result)
        except Exception:
            logger.exception("APNs-Outbox konnte nicht verarbeitet werden")
        stop_event.wait(30)


def _watchdog_interval_seconds() -> float | None:
    raw = os.getenv("WATCHDOG_USEC", "").strip()
    if not raw:
        return None
    try:
        usec = int(raw)
    except ValueError:
        return None
    if usec <= 0:
        return None
    return max(1.0, min(30.0, (usec / 1_000_000.0) / 2.0))


def _run_watchdog_loop(stop_event: threading.Event, interval_seconds: float) -> None:
    while not stop_event.wait(max(1.0, float(interval_seconds))):
        try:
            if check_database_readonly(database_path()):
                _sd_notify("WATCHDOG=1")
        except Exception:
            logger.exception("Systemd-Watchdog-Prüfung fehlgeschlagen")


@asynccontextmanager
async def _lifespan(_app):
    db = get_db()
    recover_terminal = getattr(db, "job_terminal_recover_pending", None)
    terminal_recovery = recover_terminal() if callable(recover_terminal) else {}
    if terminal_recovery.get("recovered"):
        logger.warning(
            "%d extern beendete(r) Job(s) terminal nachgetragen",
            terminal_recovery["recovered"],
        )
    if terminal_recovery.get("failed"):
        logger.error(
            "%d terminale(r) Jobabschluss/-abschluesse weiter ausstehend",
            terminal_recovery["failed"],
        )
    for recovered_job_id in terminal_recovery.get("recovered_job_ids") or []:
        state = runtime_state.load_run_state() or {}
        try:
            state_job_id = int(state.get("job_id") or -1)
        except (TypeError, ValueError):
            continue
        run_id = str(state.get("run_id") or "")
        if state.get("status") != "running" or state_job_id != recovered_job_id:
            continue
        recovered_job = db.job_get(recovered_job_id) or {}
        recovered_status = str(recovered_job.get("status") or "ok")
        if run_id:
            runtime_state.finish_run(run_id, recovered_status)
    recovered = 0
    for scope, kinds in (
        (runtime_state.DEFAULT_CANCEL_SCOPE, BACKUP_KINDS),
        ("pbs", PBS_KINDS),
    ):
        with file_lock_or_none(scope) as got_lock:
            if got_lock is None:
                logger.info(
                    "Startup-Recovery für %s übersprungen: Job-Lock belegt",
                    scope,
                )
                continue
            result = reconcile_locked_scope(db, scope=scope, kinds=kinds)
            if scope == runtime_state.DEFAULT_CANCEL_SCOPE and result.get("safe"):
                from .jobs.selective_restore import reconcile_staging
                from .recovery_snapshots import reconcile_snapshot_captures

                try:
                    config_snapshot = get_config().snapshot()
                    reconcile_staging(db, config_snapshot)
                    reconcile_snapshot_captures(config_snapshot)
                except (OSError, ValueError, RuntimeError):
                    logger.exception(
                        "Recovery-Teildaten konnten beim Start nicht sicher bereinigt werden"
                    )
            recovered += int(result.get("recovered_jobs") or 0)
            if not result.get("safe"):
                logger.error(
                    "Startup-Recovery für %s blockiert: %s aktiver "
                    "registrierter Unterprozess(e)",
                    scope,
                    result.get("active_processes", 0),
                )
    if recovered:
        logger.warning("%d verwaiste laufende Job(s) als stale markiert", recovered)
    resumed_batches = api_jobs.resume_pending_definition_batches()
    if resumed_batches:
        logger.warning(
            "%d persistierte(r) Jobdefinitions-Batch(es) wiederaufgenommen",
            resumed_batches,
        )
    security_warnings = _production_security_warnings()
    if security_warnings:
        logger.warning(
            "Unsichere Web-Defaults aktiv: %s. Bei externem Zugriff HTTPS, "
            "Secure-Cookies, HSTS und konkrete allowed_hosts konfigurieren.",
            "; ".join(security_warnings),
        )
    _sd_notify("READY=1")
    logger.info("Sicherpfad Server ready")
    maintenance_stop = threading.Event()
    maintenance_thread = threading.Thread(
        target=_run_maintenance_loop,
        args=(maintenance_stop,),
        name="automatic-maintenance",
        daemon=True,
    )
    maintenance_thread.start()
    push_stop = threading.Event()
    push_thread = threading.Thread(
        target=_run_push_dispatcher,
        args=(push_stop,),
        name="push-outbox",
        daemon=True,
    )
    push_thread.start()
    overdue_stop = threading.Event()
    overdue_thread = threading.Thread(
        target=_run_overdue_loop,
        args=(overdue_stop,),
        name="overdue-alerts",
        daemon=True,
    )
    overdue_thread.start()
    watchdog_stop = threading.Event()
    watchdog_interval = _watchdog_interval_seconds()
    watchdog_thread: threading.Thread | None = None
    if watchdog_interval is not None:
        watchdog_thread = threading.Thread(
            target=_run_watchdog_loop,
            args=(watchdog_stop, watchdog_interval),
            name="systemd-watchdog",
            daemon=True,
        )
        watchdog_thread.start()
    try:
        yield
    finally:
        await api_jobs.stop_progress_broadcaster()
        maintenance_stop.set()
        push_stop.set()
        overdue_stop.set()
        watchdog_stop.set()
        maintenance_thread.join(timeout=5)
        push_thread.join(timeout=2)
        overdue_thread.join(timeout=2)
        _sd_notify("STOPPING=1")


app = FastAPI(
    title="Sicherpfad Server",
    version=__version__,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=_lifespan,
)

# Als letzte add_middleware-Registrierung liegt GZip außen und komprimiert die
# fertige Antwort inklusive der zuvor gesetzten Security-Header-Responses.
# index.html (~106 KB, no-store) und die Statics schrumpfen damit auf ~20-25 %.
app.add_middleware(GZipMiddleware, minimum_size=1024)


def _host_allowed(request: Request) -> bool:
    # Lokale Healthchecks bleiben unabhängig von einer engen Host-Allowlist möglich.
    if request.url.path in {"/healthz", "/readyz"} and request.client:
        try:
            client_ip = ipaddress.ip_address(request.client.host.split("%", 1)[0])
            if client_ip.is_loopback and str(request.url.hostname or "").casefold() in {
                "localhost",
                "127.0.0.1",
                "::1",
            }:
                return True
        except ValueError:
            pass
    configured = get_config().get(
        "web", "allowed_hosts", default=["localhost", "127.0.0.1", "::1"]
    ) or ["localhost", "127.0.0.1", "::1"]
    if isinstance(configured, str):
        configured = [configured]
    allowed = {str(item).casefold().strip() for item in configured if str(item).strip()}
    if "*" in allowed:
        return True
    host = str(request.url.hostname or "").casefold()
    return host in allowed or any(
        rule.startswith("*.") and host.endswith(rule[1:]) for rule in allowed
    )


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return True
    # "Origin: null" senden sandboxed iframes und Redirect-Ketten — aber wegen
    # unserer Referrer-Policy "no-referrer" auch manche Browser (v. a. Firefox)
    # bei völlig normalen same-origin Formular-POSTs. Sec-Fetch-Site ist in dem
    # Fall die verlässlichere Angabe.
    if origin == "null":
        # Ablehnen nur bei ausdrücklich cross-origin gemeldeter Herkunft.
        # Fehlt Sec-Fetch-Site (ältere Browser, Webviews, Privacy-Extensions,
        # die Header strippen), bleibt der Double-Submit-CSRF-Schutz mit
        # SameSite=strict-Cookies die maßgebliche Verteidigung — wie vor 1.7.1.
        sec_fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
        if sec_fetch_site in {"cross-site", "same-site"}:
            logger.warning(
                "Origin-Prüfung: Origin=null abgelehnt (Sec-Fetch-Site=%r, path=%s)",
                sec_fetch_site,
                request.url.path,
            )
            return False
        return True
    try:
        from urllib.parse import urlsplit

        parsed = urlsplit(origin)
    except ValueError:
        return False
    if request_is_https(request) and parsed.scheme.lower() == "http":
        logger.warning(
            "Origin-Prüfung fehlgeschlagen: unverschlüsselte HTTP-Origin %r "
            "gegen HTTPS-Anfrage abgelehnt (path=%s)",
            origin,
            request.url.path,
        )
        return False
    # Nur der Host:Port zählt. Das Schema weicht legitim ab, wenn ein
    # TLS-Reverse-Proxy davor liegt, dessen X-Forwarded-Proto uvicorn nicht
    # vertraut (--forwarded-allow-ips) — der Browser sendet dann https, die
    # App sieht http. Ein Angreifer kann den Host im Origin nicht fälschen.
    if parsed.netloc.casefold() == request.url.netloc.casefold():
        return True
    # Proxys, die den Host-Header nicht durchreichen (z. B. auf die
    # Upstream-Adresse umschreiben), erzeugen einen Netloc-Mismatch. Explizit
    # konfigurierte allowed_hosts gelten dann als vertrauenswürdige Origins —
    # der Wildcard-Default "*" bewusst nicht.
    origin_host = str(parsed.hostname or "").casefold()
    configured = get_config().get(
        "web", "allowed_hosts", default=["localhost", "127.0.0.1", "::1"]
    ) or ["localhost", "127.0.0.1", "::1"]
    if isinstance(configured, str):
        configured = [configured]
    explicit = {
        str(item).casefold().strip()
        for item in configured
        if str(item).strip() and str(item).strip() != "*"
    }
    if origin_host and (
        origin_host in explicit
        or any(
            rule.startswith("*.") and origin_host.endswith(rule[1:])
            for rule in explicit
        )
    ):
        return True
    logger.warning(
        "Origin-Prüfung fehlgeschlagen: Origin=%r, erwartet Host=%r, path=%s "
        "(hinter einem Proxy: Host-Header durchreichen oder Host in "
        "web.allowed_hosts eintragen)",
        origin,
        request.url.netloc,
        request.url.path,
    )
    return False


def _apply_security_headers(response, request: Request, request_id: str):
    response.headers.setdefault("X-Request-ID", request_id)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    )
    hsts_seconds = int(
        _bounded_number(
            get_config().get("web", "hsts_seconds", default=0),
            default=0,
            minimum=0,
            maximum=63_072_000,
        )
    )
    if hsts_seconds > 0 and request_is_https(request):
        response.headers.setdefault(
            "Strict-Transport-Security", f"max-age={hsts_seconds}"
        )
    if (
        request.url.path.startswith("/api/")
        or request.url.path
        in {
            "/",
            "/login",
            "/logout",
            "/security",
        }
        or request.url.path.startswith("/webauthn/")
    ):
        response.headers.setdefault("Cache-Control", "no-store")
    elif request.url.path.startswith("/static/"):
        # Unversionierte Assets (z. B. per import geladene Module) per ETag revalidieren.
        response.headers.setdefault(
            "Cache-Control",
            "public, max-age=86400" if request.query_params.get("v") else "no-cache",
        )
    if "server" in response.headers:
        del response.headers["server"]
    return response


def _error_response(request: Request, request_id: str, status_code: int, detail: str):
    response = JSONResponse(
        status_code=status_code, content={"detail": detail, "request_id": request_id}
    )
    return _apply_security_headers(response, request, request_id)


class _RequestTooLarge(Exception):
    pass


# Bleiben im Lockdown offen, damit er per Passwort-Login aufgehoben werden kann.
_LOCKDOWN_OPEN_PATHS = frozenset(
    {"/api/lockdown", "/api/lockdown/release", NATIVE_LOGIN_PATH}
)


def _lockdown_blocks() -> bool:
    try:
        return is_locked_down()
    except Exception:
        logger.exception("Lockdown-Status nicht lesbar; Anfrage wird gesperrt")
        return True


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    request_id_header = request.headers.get("x-request-id", "")
    request_id = (
        request_id_header
        if _REQUEST_ID_RE.match(request_id_header)
        else uuid.uuid4().hex
    )
    request.state.request_id = request_id
    if not _host_allowed(request):
        return _error_response(request, request_id, 400, "Host nicht erlaubt")

    # Bound work before FastAPI extracts typed query/form parameters. Older
    # supported Python environments cannot yet consume the patched FastAPI.
    raw_query = request.scope.get("query_string", b"")
    if (
        len(raw_query) > MAX_QUERY_BYTES
        or raw_query.count(b"&") >= MAX_REQUEST_PARAMETERS
    ):
        return _error_response(request, request_id, 414, "Zu viele Anfrageparameter")
    raw_headers = request.scope.get("headers", ())
    if (
        len(raw_headers) > 128
        or sum(len(name) + len(value) for name, value in raw_headers) > 16384
    ):
        return _error_response(request, request_id, 431, "Zu viele Anfrage-Header")

    method = request.method.upper()
    rate_policy = policy_for_request(method, request.url.path)
    if rate_policy is not None:
        allowed, retry_after = check_rate_limit(request, rate_policy)
        if not allowed:
            response = _error_response(
                request,
                request_id,
                429,
                "Zu viele Anfragen. Bitte kurz warten.",
            )
            response.headers["Retry-After"] = str(retry_after)
            return response

    state_changing = method in {"POST", "PUT", "PATCH", "DELETE"}
    body_limit_exceeded = False
    if method in {"GET", "HEAD"} and request.url.path.startswith("/api/"):
        fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
        if fetch_site in {"cross-site", "same-site"} or (
            request.headers.get("origin") and not _same_origin(request)
        ):
            return _error_response(
                request, request_id, 403, "Origin-Prüfung fehlgeschlagen"
            )
    form_request = (
        request.headers.get("content-type", "")
        .lower()
        .startswith(("application/x-www-form-urlencoded", "multipart/form-data"))
    )
    body_limit = (
        min(MAX_API_BODY_BYTES, MAX_FORM_BODY_BYTES)
        if form_request
        else MAX_API_BODY_BYTES
    )
    form_separators = 0
    if state_changing and not _same_origin(request):
        if request.url.path == NATIVE_LOGIN_PATH:
            response = JSONResponse(
                status_code=403, content={"status": "origin_failed"}
            )
            return _apply_security_headers(response, request, request_id)
        return _error_response(
            request, request_id, 403, "Origin-Prüfung fehlgeschlagen"
        )

    if (
        method not in {"GET", "HEAD", "OPTIONS"}
        and request.url.path.startswith("/api/")
        and request.url.path not in _LOCKDOWN_OPEN_PATHS
        and await run_in_threadpool(_lockdown_blocks)
    ):
        return _error_response(request, request_id, 423, "Lockdown aktiv")

    if state_changing:
        length = request.headers.get("content-length")
        if length:
            try:
                parsed_length = int(length)
            except ValueError:
                return _error_response(
                    request, request_id, 400, "Ungültiger Content-Length-Header"
                )
            if parsed_length < 0:
                return _error_response(
                    request, request_id, 400, "Ungültiger Content-Length-Header"
                )
            if parsed_length > body_limit:
                return _error_response(request, request_id, 413, "Anfrage ist zu groß")

        # Content-Length ist bei chunked Requests optional und daher keine
        # ausreichende Begrenzung. Der Receive-Wrapper zählt die echten Bytes.
        original_receive = request._receive
        received = 0

        async def limited_receive():
            nonlocal received, body_limit_exceeded, form_separators
            message = await original_receive()
            if message.get("type") == "http.request":
                chunk = message.get("body", b"")
                received += len(chunk)
                if form_request:
                    form_separators += chunk.count(b"&")
                if received > body_limit or form_separators >= MAX_REQUEST_PARAMETERS:
                    body_limit_exceeded = True
                    raise _RequestTooLarge
            return message

        request._receive = limited_receive

    try:
        response = await call_next(request)
    except _RequestTooLarge:
        return _error_response(request, request_id, 413, "Anfrage ist zu groß")
    # Starlette/FastAPI kann Receive-Fehler beim Body-Parsing in eine eigene
    # 400-Antwort umwandeln. Der Zähler bleibt die maßgebliche Quelle und
    # ersetzt eine solche Antwort zuverlässig durch HTTP 413.
    if body_limit_exceeded:
        return _error_response(request, request_id, 413, "Anfrage ist zu groß")
    return _apply_security_headers(response, request, request_id)


app.include_router(api_config.router)
app.include_router(api_jobs.router)
app.include_router(api_test.router)
app.include_router(api_storage.router)
app.include_router(api_diagnostics.router)
app.include_router(api_maintenance.router)
app.include_router(api_browse.router)
app.include_router(api_cloud_transfer.router)
app.include_router(api_remotes.router)
app.include_router(api_pbs.router)
app.include_router(api_push.router)
app.include_router(api_webauthn.router)
app.include_router(api_sessions.router)
app.include_router(api_recovery.router)
app.include_router(api_vault.router)
app.include_router(api_vault_files.router)
app.include_router(api_lockdown.router)
app.include_router(api_object_lock.router)
app.include_router(api_vpn.router)
app.include_router(api_versions.router)
app.include_router(api_bitrot.router)
app.include_router(api_bandwidth.router)
app.include_router(api_conflicts.router)
app.include_router(api_preflight.router)
app.include_router(api_recovery_diff.router)
app.include_router(api_boot_drill.router)
app.include_router(api_crypt.router)
app.include_router(api_ransomware.router)
app.include_router(api_quota.router)
app.include_router(api_time_travel.router)

STATIC_DIR = Path(__file__).parent / "static"
STATIC_ASSET_ALLOWLIST = frozenset(
    {
        "alpine.min.js",
        "alpine-expressions.js",
        "app.js",
        "app-core.js",
        "app-dashboard.js",
        "app-pairs.js",
        "app-jobs.js",
        "app-system.js",
        "app-recovery.js",
        "app-settings.js",
        "ui-helpers.js",
        "style.css",
        "login.css",
        "security.css",
        "webauthn-native.css",
        "workspace.js",
        "workspace.css",
        "glass.css",
        "manifest.json",
        "sw.js",
        "app-icon-192.png",
        "app-icon-512.png",
        "app-icon-1024.png",
        "webauthn.js",
    }
)
app.mount(
    "/static",
    AllowlistedStaticFiles(
        directory=STATIC_DIR,
        allowed_files=STATIC_ASSET_ALLOWLIST,
    ),
    name="static",
)


_html_template_cache: dict[str, tuple[int, int, str]] = {}
_html_template_lock = threading.Lock()


def _read_cached_html(path: Path) -> str:
    try:
        st = path.stat()
        key = str(path)
        with _html_template_lock:
            cached = _html_template_cache.get(key)
            if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                return cached[2]
        content = path.read_text(encoding="utf-8")
        with _html_template_lock:
            _html_template_cache[key] = (st.st_mtime_ns, st.st_size, content)
        return content
    except OSError:
        return path.read_text(encoding="utf-8")


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    html = _read_cached_html(STATIC_DIR / "login.html")
    asset_revision = web_asset_cache_revision(STATIC_DIR, __version__)
    html = html.replace("?v=__APP_VERSION__", f"?v={asset_revision}")
    error = (
        '<div class="err">Falsches Login oder vorübergehend gesperrt</div>'
        if request.query_params.get("error")
        else ""
    )
    nonce = secrets.token_urlsafe(32)
    next_path = "/security" if request.query_params.get("next") == "/security" else ""
    html = (
        html.replace("<!--LOGIN_ERROR-->", error)
        .replace("<!--LOGIN_CSRF-->", nonce)
        .replace("<!--LOGIN_NEXT-->", next_path)
    )
    response = HTMLResponse(html)
    response.set_cookie(
        LOGIN_CSRF_COOKIE,
        nonce,
        httponly=True,
        secure=_cookie_secure(request),
        samesite="strict",
        max_age=600,
        path="/login",
    )
    return response


@app.post("/login")
def login_submit(
    request: Request,
    username: str = Form(..., min_length=1, max_length=128),
    password: str = Form(..., min_length=1, max_length=1024),
    login_csrf: str = Form(..., min_length=20, max_length=256),
    next: str = Form(default="", max_length=128),
):
    target = "/security" if next == "/security" else "/"
    retry_url = "/login?next=/security&" if target == "/security" else "/login?"
    cookie_nonce = request.cookies.get(LOGIN_CSRF_COOKIE, "")
    if not csrf_tokens_match(cookie_nonce, login_csrf):
        return RedirectResponse(url=retry_url + "error=csrf", status_code=303)
    status, retry_after = _authenticate_login(request, username, password)
    if status == "rate_limited":
        response = RedirectResponse(url=retry_url + "error=rate", status_code=303)
        response.headers["Retry-After"] = str(retry_after)
        return response
    if status != "success":
        return RedirectResponse(url=retry_url + "error=1", status_code=303)
    response = RedirectResponse(url=target, status_code=303)
    if not _set_authenticated_session(response, request, username):
        return RedirectResponse(url=retry_url + "error=1", status_code=303)
    response.delete_cookie(LOGIN_CSRF_COOKIE, path="/login")
    return response


@app.get(NATIVE_LOGIN_PATH, response_model=NativeLoginChallenge)
def native_login_challenge(request: Request):
    nonce = secrets.token_urlsafe(32)
    response = JSONResponse(content=NativeLoginChallenge(login_csrf=nonce).model_dump())
    response.set_cookie(
        LOGIN_CSRF_COOKIE,
        nonce,
        httponly=True,
        secure=_cookie_secure(request),
        samesite="strict",
        max_age=600,
        path=NATIVE_LOGIN_PATH,
    )
    return response


@app.post(NATIVE_LOGIN_PATH, response_model=NativeLoginResponse)
def native_login_submit(request: Request, credentials: NativeLoginRequest):
    cookie_nonce = request.cookies.get(LOGIN_CSRF_COOKIE, "")
    if not csrf_tokens_match(cookie_nonce, credentials.login_csrf):
        return JSONResponse(status_code=403, content={"status": "csrf_failed"})

    status, retry_after = _authenticate_login(
        request, credentials.username, credentials.password
    )
    if status == "rate_limited" or (
        status == "invalid_credentials" and retry_after > 0
    ):
        response = JSONResponse(
            status_code=429,
            content={
                "status": "rate_limited",
                "retry_after_seconds": retry_after,
            },
        )
        response.headers["Retry-After"] = str(retry_after)
        return response
    if status != "success":
        return JSONResponse(status_code=401, content={"status": "invalid_credentials"})

    response = JSONResponse(content={"status": "success"})
    if not _set_authenticated_session(response, request, credentials.username):
        return JSONResponse(status_code=401, content={"status": "invalid_credentials"})
    response.delete_cookie(LOGIN_CSRF_COOKIE, path=NATIVE_LOGIN_PATH)
    return response


@app.get("/logout")
def logout_get():
    return RedirectResponse(url="/", status_code=303)


@app.post("/logout", dependencies=[Depends(require_auth), Depends(require_csrf)])
def logout():
    # Stateless Tokens lassen sich nur über die Session-Version widerrufen.
    # Beim Single-Admin-Konto ist "alle Sessions beenden" das erwartete Verhalten.
    try:
        bump_session_version()
    except Exception as exc:
        logger.exception(
            "Globale Sitzungswiderrufung beim Logout fehlgeschlagen; "
            "lokale Cookies werden trotzdem gelöscht"
        )
        try:
            get_db().audit_add(
                "logout_revocation_failed",
                actor="web",
                details={
                    "global_revocation": False,
                    "local_cookies_cleared": True,
                    "error_type": type(exc).__name__,
                },
            )
        except Exception:
            logger.exception("Logout-Fehler konnte nicht im Audit protokolliert werden")
        response = JSONResponse(
            status_code=503,
            content={
                "ok": False,
                "partial": True,
                "global_revocation": False,
                "local_session_cleared": True,
                "detail": (
                    "Lokale Sitzung beendet, aber nicht alle bestehenden Sitzungen "
                    "konnten widerrufen werden. Bitte später erneut anmelden und "
                    "noch einmal abmelden."
                ),
            },
        )
        response.delete_cookie(SESSION_COOKIE, path="/")
        response.delete_cookie(CSRF_COOKIE, path="/")
        return response
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")
    return response


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    token = request.cookies.get(SESSION_COOKIE, "")
    if not session_user(token):
        return RedirectResponse(url="/login", status_code=303)
    html = _read_cached_html(STATIC_DIR / "index.html")
    asset_revision = web_asset_cache_revision(STATIC_DIR, __version__)
    html = html.replace("?v=__APP_VERSION__", f"?v={asset_revision}")
    response = HTMLResponse(html)
    if not request.cookies.get(CSRF_COOKIE):
        _set_csrf_cookie(response, request, new_csrf_token())
    return response


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    request_id = getattr(request.state, "request_id", uuid.uuid4().hex)
    logger.exception(
        "Unbehandelter Fehler request_id=%s path=%s", request_id, request.url.path
    )
    response = JSONResponse(
        status_code=500,
        content={"detail": "Interner Serverfehler", "request_id": request_id},
    )
    # Der generische Exception-Handler läuft in Starlettes äußerster
    # ServerErrorMiddleware und damit außerhalb der security_middleware.
    # Fehlerantworten dürfen unabhängig vom Pfad nie gecacht werden.
    response.headers["Cache-Control"] = "no-store"
    return _apply_security_headers(response, request, request_id)


@app.get("/healthz")
def healthz():
    return {"ok": True, "version": __version__}


@app.get("/readyz")
def readyz():
    """Kompakter Readiness-Check für systemd/Uptime Kuma ohne sensible Details."""
    try:
        cfg = get_config()
        paths = cfg.get("paths", default={}) or {}
        data_dir = Path(str(paths.get("data_dir") or "/opt/rclone-sync/data"))
        ready = (
            data_dir.is_dir()
            and os.access(data_dir, os.R_OK | os.W_OK)
            and check_database_readonly(database_path())
        )
    except Exception:
        ready = False
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "ok": ready,
            "version": __version__,
        },
    )


@app.get("/healthz/deep")
def healthz_deep(_user: str = Depends(require_auth)):
    """Authentifizierter Check von DB und rclone, ohne öffentliche Remote-Leaks."""
    import subprocess

    checks = {}
    try:
        with get_db().conn() as connection:
            connection.execute("SELECT 1").fetchone()
        checks["db"] = {"ok": True}
    except Exception as exc:
        checks["db"] = {"ok": False, "error": str(exc)[:200]}
    try:
        result = subprocess.run(
            ["rclone", "listremotes"],
            capture_output=True,
            text=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
            env=rclone_subprocess_env(),
        )
        checks["rclone"] = {
            "ok": result.returncode == 0,
            "remote_count": len(result.stdout.splitlines())
            if result.returncode == 0
            else 0,
        }
        if result.returncode != 0:
            checks["rclone"]["error"] = result.stderr.strip()[:200]
    except FileNotFoundError:
        checks["rclone"] = {"ok": False, "error": "rclone binary nicht gefunden"}
    except Exception as exc:
        checks["rclone"] = {"ok": False, "error": str(exc)[:200]}
    ok = all(item.get("ok") for item in checks.values())
    return JSONResponse(
        status_code=200 if ok else 503, content={"ok": ok, "checks": checks}
    )
