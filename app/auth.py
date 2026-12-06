"""Session-Authentifizierung mit bcrypt, persistenter Sperrlogik und Rotation."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import copy
import secrets
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from typing import Any, Iterator, Mapping, Optional

import bcrypt
from fastapi import Cookie, HTTPException, Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from .config_store import get_config
from .config_validation import SESSION_SECRET_PLACEHOLDER, session_secret_strength_error
from .db import get_db
from .utils import bounded_int as _bounded_int

logger = logging.getLogger(__name__)

SESSION_COOKIE = "rclone_sync_session"
LOGIN_CSRF_COOKIE = "rclone_sync_login_csrf"
DEFAULT_SESSION_MAX_AGE = 7 * 24 * 3600
WEBAUTHN_REAUTH_PREFIX = "webauthn_reauth:"
_WEBAUTHN_REAUTH_RUNTIME_KEY = "webauthn_reauth_tokens"
_webauthn_reauth_memory: dict[str, dict[str, Any]] = {}


def account_generation(snapshot: Mapping[str, Any] | None = None) -> str:
    """Bind short-lived grants to the current identity and credential generation."""
    if snapshot is None:
        # Resolve legacy empty secrets before any shared configuration lock.
        _serializer()
    data = get_config().snapshot() if snapshot is None else snapshot
    web = data.get("web") or {}
    identity = [
        str(web.get("username") or "admin").casefold(),
        str(web.get("secret_key") or ""),
        str(web.get("session_version") or 1),
        str(web.get("password_hash") or ""),
        str(web.get("password") or ""),
        str(web.get("webauthn_rp_id") or ""),
        str(web.get("webauthn_origin") or ""),
    ]
    return hashlib.sha256(
        json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


@contextmanager
def account_generation_guard(
    expected: str | None = None, *, exclusive: bool = False
) -> Iterator[str]:
    """Keep a final grant decision serialized with configuration rotations."""
    _serializer()
    with get_config().locked_snapshot(exclusive=exclusive) as snapshot:
        current = account_generation(snapshot)
        if expected is not None and (
            not expected or not secrets.compare_digest(expected, current)
        ):
            raise ValueError(
                "Die Freigabe wurde widerrufen. Starte den Vorgang erneut."
            )
        yield current


# DB ist die primäre Sperre. Der In-Memory-Fallback schützt weiterhin, falls die
# DB gerade nicht erreichbar ist.
_login_lock = threading.Lock()
_login_failures: dict[str, deque[float]] = defaultdict(deque)
_login_blocked_until: dict[str, float] = {}


def _login_policy() -> tuple[int, int, int]:
    web = get_config().get("web", default={}) or {}
    return (
        _bounded_int(
            web.get("login_window_seconds", 300), default=300, minimum=60, maximum=86400
        ),
        _bounded_int(
            web.get("login_max_failures", 10), default=10, minimum=3, maximum=100
        ),
        _bounded_int(
            web.get("login_lock_seconds", 900), default=900, minimum=60, maximum=86400
        ),
    )


def session_max_age() -> int:
    return _bounded_int(
        get_config().get(
            "web", "session_max_age_seconds", default=DEFAULT_SESSION_MAX_AGE
        ),
        default=DEFAULT_SESSION_MAX_AGE,
        minimum=300,
        maximum=30 * 24 * 3600,
    )


def session_idle_timeout() -> int:
    raw = get_config().get("web", "session_idle_timeout_seconds", default=0)
    if raw in (None, "", 0, "0", False):
        return 0
    return _bounded_int(
        raw,
        default=0,
        minimum=300,
        maximum=30 * 24 * 3600,
    )


def _serializer() -> URLSafeTimedSerializer:
    cfg = get_config()
    secret = str(cfg.get("web", "secret_key", default="") or "")
    if not secret or secret == SESSION_SECRET_PLACEHOLDER:
        generated = secrets.token_urlsafe(48)

        def updater(data: dict) -> None:
            web = data.setdefault("web", {})
            if not isinstance(web, dict):
                raise ValueError("web muss ein Mapping sein")
            current = str(web.get("secret_key") or "")
            if not current or current == SESSION_SECRET_PLACEHOLDER:
                web["secret_key"] = generated

        cfg.update(updater)
        secret = str(cfg.get("web", "secret_key", default=generated) or generated)
        logger.warning("web.secret_key war leer/default — neuer wurde generiert.")
    strength_error = session_secret_strength_error(secret)
    if strength_error:
        logger.critical("Unsicheres Session-Secret abgelehnt: %s", strength_error)
        raise RuntimeError(strength_error)
    return URLSafeTimedSerializer(secret, salt="rclone-sync-session-v3")


def _session_version() -> int:
    try:
        return max(1, int(get_config().get("web", "session_version", default=1) or 1))
    except (TypeError, ValueError):
        return 1


def bump_session_version() -> int:
    # Das bestehende Sitzungsmodell widerruft global. APNs-Registrierungen sind
    # an genau diese Sitzungsgeneration gebunden und müssen vor der Rotation
    # verschwinden, damit nach erfolgreicher Rückkehr kein Altgerät mehr sendbar ist.
    from .push_notifications import revoke_all_push_devices

    result: dict[str, int] = {}

    def updater(data: dict) -> None:
        web = data.setdefault("web", {})
        if not isinstance(web, dict):
            raise ValueError("web muss ein Mapping sein")
        # Serialize registration, revocation and version rotation with the
        # configuration write lock; no registration may slip into the gap.
        revoke_all_push_devices()
        try:
            version = int(web.get("session_version", 1) or 1)
        except (TypeError, ValueError):
            version = 1
        web["session_version"] = max(1, version) + 1
        result["version"] = web["session_version"]

    get_config().update(updater)
    return result["version"]


def _trusted_proxy_networks() -> tuple[
    ipaddress.IPv4Network | ipaddress.IPv6Network, ...
]:
    configured = get_config().get("web", "trusted_proxy_ips", default=[]) or []
    if isinstance(configured, str):
        configured = [configured]
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for value in configured:
        try:
            networks.append(ipaddress.ip_network(str(value).strip(), strict=False))
        except ValueError:
            logger.error(
                "Ungültiger vertrauenswürdiger Proxy wird ignoriert: %r", value
            )
    return tuple(networks)


def request_is_https(request: Request) -> bool:
    """Trust one overwritten proto header only from an explicitly trusted peer."""
    if request.url.scheme == "https":
        return True
    try:
        peer = (
            ipaddress.ip_address(request.client.host.split("%", 1)[0])
            if request.client
            else None
        )
    except ValueError:
        return False
    if peer is None or not any(
        peer.version == network.version and peer in network
        for network in _trusted_proxy_networks()
    ):
        return False
    return request.headers.get("x-forwarded-proto", "").strip().lower() == "https"


def client_host(request: Request) -> str:
    """Return the socket peer or the first untrusted hop from the right.

    The web service deliberately disables Uvicorn's implicit proxy-header
    rewriting so ``request.client`` remains the actual socket peer. Forwarded
    chains are considered only when that peer and every traversed proxy hop are
    explicitly trusted by CIDR.
    """

    peer = request.client.host if request.client else "unknown"
    try:
        peer_ip = ipaddress.ip_address(peer.split("%", 1)[0])
    except ValueError:
        return peer[:255]
    networks = _trusted_proxy_networks()

    def trusted(value: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        return any(
            value.version == network.version and value in network
            for network in networks
        )

    if not networks or not trusted(peer_ip):
        return str(peer_ip)
    raw_chain = request.headers.get("x-forwarded-for", "")
    values = [item.strip() for item in raw_chain.split(",") if item.strip()]
    if not values or len(values) > 32:
        return str(peer_ip)
    try:
        forwarded = [ipaddress.ip_address(value.split("%", 1)[0]) for value in values]
    except ValueError:
        logger.warning("Ungültige X-Forwarded-For-Kette verworfen")
        return str(peer_ip)

    selected = peer_ip
    current = peer_ip
    for hop in reversed(forwarded):
        if not trusted(current):
            break
        selected = hop
        current = hop
    return str(selected)[:255]


def login_key(request: Request, username: str) -> str:
    del username  # Ein Administratorkonto: Fantasie-Nutzernamen dürfen die IP-Bremse nicht umgehen.
    return client_host(request)


def _fallback_retry_after(key: str, window_sec: int) -> int:
    now = time.monotonic()
    with _login_lock:
        blocked = _login_blocked_until.get(key, 0.0)
        if blocked > now:
            return max(1, int(blocked - now))
        _login_blocked_until.pop(key, None)
        failures = _login_failures.get(key)
        if failures:
            while failures and now - failures[0] > window_sec:
                failures.popleft()
            if not failures:
                _login_failures.pop(key, None)
    return 0


def login_retry_after(key: str) -> int:
    window_sec, _max_failures, _lock_sec = _login_policy()
    try:
        return get_db().auth_retry_after(key)
    except Exception:
        logger.exception("Persistente Login-Sperre nicht verfügbar; nutze Fallback")
        return _fallback_retry_after(key, window_sec)


def record_login_failure(key: str) -> int:
    window_sec, max_failures, lock_sec = _login_policy()
    try:
        return get_db().auth_record_failure(
            key,
            window_sec=window_sec,
            max_failures=max_failures,
            lock_sec=lock_sec,
        )
    except Exception:
        logger.exception(
            "Login-Fehler konnte nicht persistent gespeichert werden; nutze Fallback"
        )
        now = time.monotonic()
        with _login_lock:
            failures = _login_failures[key]
            while failures and now - failures[0] > window_sec:
                failures.popleft()
            failures.append(now)
            if len(failures) >= max_failures:
                _login_blocked_until[key] = now + lock_sec
                failures.clear()
                return lock_sec
        return 0


def clear_login_failures(key: str) -> None:
    try:
        get_db().auth_clear(key)
    except Exception:
        logger.exception("Persistente Login-Sperre konnte nicht gelöscht werden")
    with _login_lock:
        _login_failures.pop(key, None)
        _login_blocked_until.pop(key, None)


def reauth_keys(request: Request) -> tuple[str, str]:
    """Anonyme, getrennte Sperrschlüssel für Sitzung und Client-IP.

    Weder die signierte Sitzung noch die IP-Adresse landen im Klartext in der
    Datenbank. Das serverseitige Session-Geheimnis verhindert zudem, dass der
    IP-Schlüssel durch simples Durchprobieren zurückgerechnet werden kann.
    """
    session_token = str(request.cookies.get(SESSION_COOKIE, "") or "")
    client_identity = client_host(request)
    secret = str(get_config().get("web", "secret_key", default="") or "")
    secret_bytes = secret.encode("utf-8") or b"rclone-sync-reauth-v1"

    def digest(scope: str, value: str) -> str:
        payload = f"{scope}\0{value}".encode("utf-8", errors="surrogatepass")
        return hmac.new(secret_bytes, payload, hashlib.sha256).hexdigest()

    return (
        f"reauth:session:{digest('session', session_token)}",
        f"reauth:ip:{digest('ip', client_identity)}",
    )


def _fallback_reauth_retry_after(keys: tuple[str, ...], window_sec: int) -> int:
    return max((_fallback_retry_after(key, window_sec) for key in keys), default=0)


def reauth_retry_after(request: Request) -> int:
    keys = reauth_keys(request)
    window_sec, _max_failures, _lock_sec = _login_policy()
    try:
        return get_db().auth_retry_after_many(keys)
    except Exception:
        logger.exception("Persistente Reauth-Sperre nicht verfügbar; nutze Fallback")
        return _fallback_reauth_retry_after(keys, window_sec)


def record_reauth_failure(request: Request) -> int:
    keys = reauth_keys(request)
    window_sec, max_failures, lock_sec = _login_policy()
    try:
        return get_db().auth_record_failure_many(
            keys,
            window_sec=window_sec,
            max_failures=max_failures,
            lock_sec=lock_sec,
        )
    except Exception:
        logger.exception(
            "Reauth-Fehler konnte nicht persistent gespeichert werden; nutze Fallback"
        )
        now = time.monotonic()
        longest = 0
        with _login_lock:
            for key in keys:
                failures = _login_failures[key]
                while failures and now - failures[0] > window_sec:
                    failures.popleft()
                failures.append(now)
                if len(failures) >= max_failures:
                    _login_blocked_until[key] = now + lock_sec
                    failures.clear()
                    longest = max(longest, lock_sec)
        return longest


def clear_reauth_failures(request: Request) -> None:
    keys = reauth_keys(request)
    try:
        get_db().auth_clear_many(keys)
    except Exception:
        logger.exception("Persistente Reauth-Sperre konnte nicht gelöscht werden")
    with _login_lock:
        for key in keys:
            _login_failures.pop(key, None)
            _login_blocked_until.pop(key, None)


def issue_webauthn_reauth_token(
    request: Request, username: str, *, ttl_seconds: int = 90
) -> str:
    """Erzeugt einen einmaligen, sitzungsgebundenen Step-up-Token nach WebAuthn-Prüfung."""
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode("ascii")).hexdigest()
    session_key, _ip_key = reauth_keys(request)
    gen = account_generation()
    now = time.time()
    entry = {
        "username": str(username or "admin"),
        "session_key": session_key,
        "account_generation": gen,
        "expires_at": now + max(15, min(int(ttl_seconds), 300)),
        "created_at": now,
    }
    try:

        def _store(current: Any) -> dict[str, Any]:
            state = current if isinstance(current, dict) else {}
            tokens = state.get("tokens")
            if not isinstance(tokens, dict):
                tokens = {}
            pruned = {
                k: v
                for k, v in tokens.items()
                if isinstance(v, dict) and float(v.get("expires_at") or 0) >= now
            }
            if len(pruned) >= 64:
                oldest = sorted(
                    pruned.items(),
                    key=lambda item: float(item[1].get("created_at") or 0),
                )[0][0]
                pruned.pop(oldest, None)
            pruned[token_hash] = entry
            return {"tokens": pruned}

        get_db().runtime_update(_WEBAUTHN_REAUTH_RUNTIME_KEY, _store, default={})
    except Exception:
        with _login_lock:
            _webauthn_reauth_memory[token_hash] = entry
    return f"{WEBAUTHN_REAUTH_PREFIX}{raw_token}"


def consume_webauthn_reauth_token(
    request: Request, username: str, token: str
) -> str | None:
    """Verbraucht einen einmaligen WebAuthn-Step-up-Token und liefert die Generation."""
    text = str(token or "").strip()
    if not text.startswith(WEBAUTHN_REAUTH_PREFIX):
        return None
    raw_token = text[len(WEBAUTHN_REAUTH_PREFIX) :].strip()
    if not raw_token or len(raw_token) > 256:
        return None
    token_hash = hashlib.sha256(raw_token.encode("utf-8", errors="ignore")).hexdigest()
    session_key, _ip_key = reauth_keys(request)
    now = time.time()
    consumed: dict[str, Any] = {}
    try:

        def _consume(current: Any) -> dict[str, Any]:
            state = current if isinstance(current, dict) else {}
            tokens = state.get("tokens")
            if not isinstance(tokens, dict):
                tokens = {}
            found = tokens.pop(token_hash, None)
            if isinstance(found, dict):
                consumed.update(found)
            pruned = {
                k: v
                for k, v in tokens.items()
                if isinstance(v, dict) and float(v.get("expires_at") or 0) >= now
            }
            return {"tokens": pruned}

        get_db().runtime_update(_WEBAUTHN_REAUTH_RUNTIME_KEY, _consume, default={})
    except Exception:
        # The callback runs before the write commits. A failed transaction must
        # not authorize a token that is still present in persistent storage.
        return None
    if not consumed:
        with _login_lock:
            mem_entry = _webauthn_reauth_memory.pop(token_hash, None)
            if isinstance(mem_entry, dict):
                consumed.update(mem_entry)
    if not consumed:
        return None
    if float(consumed.get("expires_at") or 0) < now:
        return None
    if not secrets.compare_digest(str(consumed.get("session_key") or ""), session_key):
        return None
    if not _constant_time_text_equal(
        str(consumed.get("username") or "").casefold(),
        str(username or "").casefold(),
    ):
        return None
    current_gen = account_generation()
    expected_gen = str(consumed.get("account_generation") or "")
    if not expected_gen or not secrets.compare_digest(expected_gen, current_gen):
        return None
    return expected_gen


def require_reauthentication(request: Request, username: str, password: str) -> str:
    """Prüft ein aktuelles Passwort oder einen WebAuthn-Step-up-Token mit Sitzung/IP-Sperre."""

    def rate_limited(retry_after: int) -> HTTPException:
        retry = max(1, int(retry_after))
        return HTTPException(
            429,
            {
                "message": "Zu viele falsche Passwortbestätigungen",
                "reauth_required": True,
                "retry_after_seconds": retry,
            },
            headers={"Retry-After": str(retry)},
        )

    retry_after = reauth_retry_after(request)
    if retry_after:
        raise rate_limited(retry_after)
    if str(password or "").startswith(WEBAUTHN_REAUTH_PREFIX):
        generation = consume_webauthn_reauth_token(request, username, password)
    else:
        generation = verify_password_with_generation(username, password)
    if generation is None:
        retry_after = record_reauth_failure(request)
        if retry_after:
            raw_session = str(request.cookies.get(SESSION_COOKIE, "") or "")
            if raw_session and session_user(raw_session) is not None:
                try:
                    new_ver = bump_session_version()
                    get_db().audit_add(
                        "reauth_lockout_session_revoked",
                        actor=str(username or "admin"),
                        details={
                            "client": client_host(request),
                            "session_version": new_ver,
                            "retry_after_seconds": int(retry_after),
                        },
                    )
                except Exception:
                    logger.exception(
                        "Sitzungswiderruf nach Reauth-Sperre fehlgeschlagen"
                    )
            raise rate_limited(retry_after)
        raise HTTPException(
            403,
            {
                "message": "Aktuelles Passwort falsch",
                "reauth_required": True,
            },
        )
    clear_reauth_failures(request)
    return generation


def _constant_time_text_equal(first: str, second: str) -> bool:
    """Vergleicht beliebigen Unicode-Text ohne den ASCII-only-Stringpfad."""
    try:
        return secrets.compare_digest(first.encode("utf-8"), second.encode("utf-8"))
    except UnicodeError:
        return False


def verify_password_with_generation(username: str, password: str) -> str | None:
    """Return proof of the exact credential generation that was verified."""
    cfg = get_config()
    observed = {"web": copy.deepcopy(cfg.get("web", default={}) or {})}
    web = observed["web"]
    generation = account_generation(observed)
    cfg_user = str(web.get("username") or "admin")
    user_ok = _constant_time_text_equal(username.casefold(), cfg_user.casefold())
    hashed = str(web.get("password_hash") or "")
    encoded_password = password.encode("utf-8")
    if len(encoded_password) > 72:
        return None

    if not hashed:
        plain = str(web.get("password") or "")
        if not plain or plain == "changeme":
            return None
        password_ok = _constant_time_text_equal(password, plain)
        if user_ok and password_ok:
            try:
                new_hash = bcrypt.hashpw(
                    encoded_password, bcrypt.gensalt(rounds=12)
                ).decode("ascii")
            except ValueError:
                logger.exception("Klartext-Passwort konnte nicht migriert werden")
                return None

            proof: dict[str, str] = {}

            def updater(data: dict) -> None:
                web = data.setdefault("web", {})
                if not isinstance(web, dict):
                    raise ValueError("web muss ein Mapping sein")
                if not secrets.compare_digest(account_generation(data), generation):
                    raise ValueError(
                        "Zugangsdaten wurden während der Anmeldung geändert"
                    )
                web["password_hash"] = new_hash
                web["password"] = ""
                proof["generation"] = account_generation(data)

            try:
                cfg.update(updater)
            except ValueError:
                return None
            logger.info("Klartext-Passwort migriert zu bcrypt-Hash")
            generation = proof["generation"]
        else:
            return None

    else:
        try:
            password_ok = bcrypt.checkpw(encoded_password, hashed.encode("ascii"))
        except (ValueError, TypeError, UnicodeError):
            logger.warning("Ungültiger bcrypt-Hash in der Konfiguration")
            return None
        if not user_ok or not password_ok:
            return None

    current = {"web": cfg.get("web", default={}) or {}}
    if not secrets.compare_digest(account_generation(current), generation):
        return None
    return generation


def verify_password(username: str, password: str) -> bool:
    return verify_password_with_generation(username, password) is not None


_ACTIVE_SESSIONS_KEY = "active_sessions"
_MAX_ACTIVE_SESSIONS = 64
_SESSION_TOUCH_INTERVAL = 60


def _device_label_from_request(request: Request | None, label: str = "") -> str:
    explicit = " ".join(str(label or "").split()).strip()
    if explicit:
        return explicit[:80]
    if request is None:
        return "Unbekanntes Gerät"
    ua = str(request.headers.get("user-agent") or "").strip()
    if not ua:
        return "Unbekanntes Gerät"
    lower = ua.lower()
    if "sicherpfad" in lower or "rclonemobile" in lower or "cfnetwork" in lower:
        return "Sicherpfad iOS-App"
    browser = (
        "Edge"
        if "edg/" in lower
        else "Firefox"
        if "firefox/" in lower
        else "Chrome"
        if "chrome/" in lower or "crios/" in lower
        else "Safari"
        if "safari/" in lower
        else "Browser"
    )
    platform = (
        "iPhone"
        if "iphone" in lower
        else "iPad"
        if "ipad" in lower
        else "Android"
        if "android" in lower
        else "Windows"
        if "windows" in lower
        else "macOS"
        if "mac os" in lower or "macintosh" in lower
        else "Linux"
        if "linux" in lower
        else ""
    )
    return f"{browser} ({platform})" if platform else browser


def _normalize_sessions_state(raw: Any, now: float, max_age: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"active": {}, "revoked": {}}
    active_raw = raw.get("active") if isinstance(raw.get("active"), dict) else {}
    revoked_raw = raw.get("revoked") if isinstance(raw.get("revoked"), dict) else {}
    min_created = now - max_age
    active = {
        str(k): v
        for k, v in active_raw.items()
        if isinstance(v, dict) and float(v.get("created_at") or 0) >= min_created
    }
    revoked = {
        str(k): float(v)
        for k, v in revoked_raw.items()
        if isinstance(v, (int, float)) and float(v) >= min_created
    }
    if len(active) > _MAX_ACTIVE_SESSIONS:
        ordered = sorted(
            active.items(),
            key=lambda item: float(item[1].get("last_seen") or 0),
            reverse=True,
        )
        active = dict(ordered[:_MAX_ACTIVE_SESSIONS])
    if len(revoked) > _MAX_ACTIVE_SESSIONS * 2:
        ordered_rev = sorted(revoked.items(), key=lambda item: item[1], reverse=True)
        revoked = dict(ordered_rev[: _MAX_ACTIVE_SESSIONS * 2])
    return {"active": active, "revoked": revoked}


def create_session(
    username: str,
    *,
    request: Request | None = None,
    label: str = "",
) -> str:
    version = _session_version()
    sid = secrets.token_hex(12)
    now = time.time()
    max_age = session_max_age()
    record = {
        "sid": sid,
        "user": username,
        "version": version,
        "created_at": now,
        "last_seen": now,
        "ip": client_host(request) if request is not None else "",
        "device": _device_label_from_request(request, label),
    }
    try:
        database = get_db()

        def _register(raw: Any) -> dict[str, Any]:
            state = _normalize_sessions_state(raw, now, max_age)
            state["active"][sid] = record
            state["revoked"].pop(sid, None)
            return state

        database.runtime_update(_ACTIVE_SESSIONS_KEY, _register, default={})
    except Exception:
        pass
    return _serializer().dumps(
        {"u": username, "v": version, "n": secrets.token_hex(8), "sid": sid}
    )


def session_id_from_token(token: str) -> str | None:
    if not token:
        return None
    try:
        data = _serializer().loads(token, max_age=session_max_age())
        sid = str(data.get("sid") or "").strip()
        return sid or None
    except Exception:
        return None


def _check_and_touch_session(sid: str, now: float) -> bool:
    """Return False if ``sid`` is explicitly revoked or idle-expired."""
    max_age = session_max_age()
    idle_limit = session_idle_timeout()
    try:
        database = get_db()
        raw = database.runtime_get(_ACTIVE_SESSIONS_KEY, {})
    except Exception:
        return True
    if not isinstance(raw, dict):
        return True
    revoked = raw.get("revoked")
    if isinstance(revoked, dict) and sid in revoked:
        return False
    active = raw.get("active")
    entry = active.get(sid) if isinstance(active, dict) else None
    if not isinstance(entry, dict):
        return True
    last_seen = float(entry.get("last_seen") or entry.get("created_at") or now)
    if idle_limit > 0 and (now - last_seen) > idle_limit:
        try:

            def _expire(cur: Any) -> dict[str, Any]:
                state = _normalize_sessions_state(cur, now, max_age)
                state["active"].pop(sid, None)
                state["revoked"][sid] = now
                return state

            database.runtime_update(_ACTIVE_SESSIONS_KEY, _expire, default={})
        except Exception:
            pass
        return False
    if (now - last_seen) >= _SESSION_TOUCH_INTERVAL:
        try:

            def _touch(cur: Any) -> dict[str, Any]:
                state = _normalize_sessions_state(cur, now, max_age)
                if sid in state["active"]:
                    state["active"][sid]["last_seen"] = now
                return state

            database.runtime_update(_ACTIVE_SESSIONS_KEY, _touch, default={})
        except Exception:
            pass
    return True


def list_active_sessions(current_token: str = "") -> list[dict[str, Any]]:
    now = time.time()
    max_age = session_max_age()
    idle_limit = session_idle_timeout()
    current_sid = session_id_from_token(current_token) if current_token else None
    version = _session_version()
    try:
        raw = get_db().runtime_get(_ACTIVE_SESSIONS_KEY, {})
    except Exception:
        return []
    state = _normalize_sessions_state(raw, now, max_age)
    items: list[dict[str, Any]] = []
    for sid, entry in state["active"].items():
        if int(entry.get("version") or 0) != version:
            continue
        last_seen = float(entry.get("last_seen") or entry.get("created_at") or 0)
        if idle_limit > 0 and (now - last_seen) > idle_limit:
            continue
        items.append(
            {
                "sid": sid,
                "device": str(entry.get("device") or "Unbekanntes Gerät"),
                "ip": str(entry.get("ip") or ""),
                "created_at": float(entry.get("created_at") or 0),
                "last_seen": last_seen,
                "current": bool(
                    current_sid and secrets.compare_digest(sid, current_sid)
                ),
            }
        )
    items.sort(key=lambda item: (not item["current"], -item["last_seen"]))
    return items


def revoke_session(sid: str) -> bool:
    clean = str(sid or "").strip()
    if not clean or len(clean) > 64:
        return False
    now = time.time()
    max_age = session_max_age()
    found = {"ok": False}

    def _revoke(raw: Any) -> dict[str, Any]:
        state = _normalize_sessions_state(raw, now, max_age)
        if clean in state["active"]:
            state["active"].pop(clean, None)
            found["ok"] = True
        state["revoked"][clean] = now
        return state

    get_db().runtime_update(_ACTIVE_SESSIONS_KEY, _revoke, default={})
    return found["ok"]


def revoke_other_sessions(current_token: str) -> int:
    current_sid = session_id_from_token(current_token)
    now = time.time()
    max_age = session_max_age()
    count = {"removed": 0}

    def _revoke_others(raw: Any) -> dict[str, Any]:
        state = _normalize_sessions_state(raw, now, max_age)
        for sid in list(state["active"].keys()):
            if current_sid and secrets.compare_digest(sid, current_sid):
                continue
            state["active"].pop(sid, None)
            state["revoked"][sid] = now
            count["removed"] += 1
        return state

    get_db().runtime_update(_ACTIVE_SESSIONS_KEY, _revoke_others, default={})
    return count["removed"]


def session_user(token: str) -> Optional[str]:
    if not token:
        return None
    try:
        data = _serializer().loads(token, max_age=session_max_age())
        if int(data.get("v", 0)) != _session_version():
            return None
        user = str(data.get("u") or "")
        configured = str(
            get_config().get("web", "username", default="admin") or "admin"
        )
        if not user or not _constant_time_text_equal(
            user.casefold(), configured.casefold()
        ):
            return None
        sid = str(data.get("sid") or "").strip()
        if sid and not _check_and_touch_session(sid, time.time()):
            return None
        return user
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return None
    except Exception:
        logger.exception("Session konnte nicht geprüft werden")
        return None


def require_auth(
    request: Request,
    session_cookie: Optional[str] = Cookie(default=None, alias=SESSION_COOKIE),
) -> str:
    user = session_user(session_cookie or "")
    if not user:
        raise HTTPException(401, "Nicht eingeloggt")
    return user
