"""Guided rclone setup; unfinished credentials stay outside the live config."""

from __future__ import annotations

import base64
import binascii
import hashlib
import http.client
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, SecretStr

from ..auth import SESSION_COOKIE, require_auth
from ..config_store import get_config
from ..db import get_db
from ..jobs import runtime_state
from ..jobs.job_lifecycle import BACKUP_KINDS
from ..jobs.locks import try_file_lock
from ..rclone_args import (
    DANGEROUS_RCLONE_CONFIG_KEYS,
    DANGEROUS_RCLONE_REMOTE_TYPES,
    DANGEROUS_RCLONE_TRUTHY_KEYS,
    UnsafeRcloneConfigError,
    assert_safe_rclone_config,
    rclone_subprocess_env,
    resolve_rclone_config_path,
)
from ..security import require_csrf

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/remotes",
    tags=["remotes"],
    dependencies=[Depends(require_auth), Depends(require_csrf)],
)
_lock = threading.RLock()
_TTL = 1800
_MAX_SESSIONS = 8

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{1,63}")
_ALLOWED_DRIVE_SCOPES = {
    "drive",
    "drive.file",
    "drive.readonly",
    "drive.metadata.readonly",
    "drive.appfolder",
}
_ALLOWED_ICLOUD_SERVICES = {"drive", "photos"}
_TWO_FA_DIGIT_RE = re.compile(r"^\d{6,8}$")

_PROVIDER_DESCRIPTIONS_DE: dict[str, str] = {
    "iclouddrive": "Apple iCloud (iCloud Drive & Fotos)",
}

_PROVIDER_OPTION_HINTS_DE: dict[tuple[str, str], tuple[str, str]] = {
    ("iclouddrive", "service"): (
        "iCloud-Dienst auswählen",
        "„drive“ bindet iCloud Drive für Backups & Ordner ein (Lesen/Schreiben). „photos“ bindet deine Apple-iCloud-Fotos-Mediathek ein.",
    ),
    ("iclouddrive", "apple_id"): (
        "Apple-ID (E-Mail-Adresse)",
        "Deine reguläre Apple-Account-E-Mail-Adresse (z. B. name@icloud.com).",
    ),
    ("iclouddrive", "password"): (
        "Apple-Account-Passwort (reguläres Passwort, kein App-Passwort!)",
        "Wichtig: Apple verlangt für iCloud Drive & Fotos dein normales Apple-Account-Passwort zusammen mit dem 6-stelligen 2FA-Code – kein anwendungsspezifisches Passwort.",
    ),
    ("iclouddrive", "config_2fa"): (
        "6-stelliger Apple-2FA-Bestätigungscode",
        "Tippe auf deinem iPhone, iPad oder Mac bei der Apple-Anmeldeabfrage auf „Erlauben“ und gib den 6-stelligen Code ein (Leerzeichen werden automatisch entfernt). Kein Apple-Gerät zur Hand? Klicke auf „Code per SMS anfordern“ oder gib „sms“ ein.",
    ),
    ("iclouddrive", "config_2fa_phone"): (
        "Telefonnummer für SMS-Bestätigungscode wählen",
        "Wähle die hinterlegte Telefonnummer aus, an die Apple den 6-stelligen SMS-Code senden soll.",
    ),
    ("iclouddrive", "config_2fa_sms"): (
        "6-stelliger SMS-Bestätigungscode",
        "Gib den 6-stelligen Bestätigungscode ein, den Apple per SMS gesendet hat.",
    ),
    ("iclouddrive", "client_id"): (
        "iCloud API Client-ID (Standard beibehalten)",
        "Leer lassen, um die integrierte Standard-Kennung von rclone zu verwenden.",
    ),
}

_OPTION_HINTS_DE: dict[str, tuple[str, str]] = {
    "client_id": (
        "Eigene OAuth Client-ID (optional)",
        "Leer lassen, um die integrierte Standard-Anmeldung von rclone zu verwenden.",
    ),
    "client_secret": (
        "Eigenes OAuth Client-Secret (optional)",
        "Leer lassen, sofern keine eigene Client-ID eingetragen wurde.",
    ),
    "scope": (
        "Zugriffsumfang (Scope)",
        "„drive“ erlaubt vollen Lese-/Schreibzugriff für Backups; „drive.file“ beschränkt rclone auf selbst angelegte Dateien.",
    ),
    "root_folder_id": (
        "Google-Drive-Startordner-ID (optional)",
        "Leer lassen für das gesamte Drive oder die Ordner-ID aus der Browser-URL (nach /folders/…) eintragen.",
    ),
    "service_account_file": (
        "Service-Account-JSON-Pfad (optional)",
        "Für reguläre Anmeldung per Google-Konto leer lassen.",
    ),
    "config_fs_advanced": (
        "Erweiterte Optionen bearbeiten?",
        "Für die normale Einrichtung „false“ (Nein) wählen.",
    ),
    "config_token": (
        "Google-Anmeldung abschließen (URL aus Adresszeile oder Token)",
        "Klicke oben auf „1. Bei Google im Browser anmelden“, bestätige den Zugriff und füge danach einfach die Adresse aus der Browser-Adresszeile (127.0.0.1:53682/?code=…) hier ein.",
    ),
    "config_change_team_drive": (
        "Als Geteilte Ablage (Shared Drive / Team Drive) einrichten?",
        "„false“ für dein persönliches Google Drive, „true“ für eine Google-Workspace-Geteilte-Ablage.",
    ),
    "config_team_drive": (
        "Geteilte Ablage auswählen",
        "Wähle die gewünschte Geteilte Ablage aus der Liste.",
    ),
    "url": (
        "Server-URL",
        "Vollständige HTTPS-Adresse des Speichers (z. B. WebDAV- oder Nextcloud-URL).",
    ),
    "user": (
        "Benutzername",
        "Anmeldename beim Speicheranbieter.",
    ),
    "pass": (
        "Passwort / App-Passwort",
        "Bei Konten mit 2-Faktor-Anmeldung ein App-Passwort verwenden.",
    ),
}


class StartRemote(BaseModel):
    name: str
    provider: str
    express: bool | None = None
    scope: str = "drive"
    client_id: str = ""
    client_secret: SecretStr | None = None
    root_folder_id: str = ""
    team_drive: bool = False
    icloud_service: str = "drive"
    apple_id: str = Field(default="", max_length=320)
    apple_password: SecretStr | None = None
    reconnect: bool = False
    require_own_client: bool = False


class RemoteAnswer(BaseModel):
    answer: SecretStr
    step: int


class GoogleDriveServiceAccountPayload(BaseModel):
    name: str
    service_account_json: SecretStr
    scope: str = "drive"
    root_folder_id: str = Field(default="", max_length=256)
    team_drive: str = Field(default="", max_length=256)
    impersonate: str = Field(default="", max_length=320)


@dataclass
class Setup:
    owner: str
    name: str
    provider: str
    directory: Any
    updated: float = field(default_factory=time.monotonic)
    state: str = ""
    option: dict = field(default_factory=dict)
    step: int = 0
    error: bool = False
    timer: threading.Timer | None = None
    express: bool = False
    reconnect: bool = False
    auto_answers: dict[str, str] = field(default_factory=dict)
    auth_proc: subprocess.Popen[str] | None = None
    auth_output: list[str] = field(default_factory=list)
    auth_local_base: str = "http://127.0.0.1:53682"
    auth_state: str = ""
    direct_auth_url: str = ""
    require_own_client: bool = False
    original_config: dict[str, Any] = field(default_factory=dict)
    original_fingerprint: str = ""
    live_config_path: str = ""
    oauth_client: dict[str, str] = field(default_factory=dict)

    @property
    def config(self) -> str:
        return str(Path(self.directory.name) / "rclone.conf")


_setups: dict[str, Setup] = {}
_AUTH_URL_RE = re.compile(r"https?://[^\s\"'<>]+")
_AUTH_CMD_RE = re.compile(r"rclone\s+authorize\s+[^\r\n]+")
_PASTE_ARROW_RE = re.compile(r"--->\s*(.+?)\s*<---", re.DOTALL)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _stop_browser_auth_helper(setup: Setup) -> None:
    proc = setup.auth_proc
    setup.auth_proc = None
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except OSError:
            pass


def _resolve_redirect_location(local_auth_url: str) -> str:
    """Liest die OAuth-Provider-Redirect-URL (z. B. accounts.google.com) vom lokalen rclone-authorize-Port."""
    parsed = urllib.parse.urlparse(local_auth_url)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
        return ""
    opener = urllib.request.build_opener(_NoRedirectHandler())
    for _ in range(15):
        loc = ""
        try:
            resp = opener.open(local_auth_url, timeout=2.0)
            loc = resp.headers.get("Location") or ""
        except urllib.error.HTTPError as err:
            loc = err.headers.get("Location") if err.headers else ""
        except OSError:
            loc = ""
        if loc and loc.startswith("https://"):
            return loc
        time.sleep(0.05)
    return ""


def _authorize_backend_options(authorize_cmd: str) -> tuple[str, dict[str, str]] | None:
    """Extract approved OAuth options without copying credentials into argv."""
    try:
        parts = shlex.split(authorize_cmd)
        if len(parts) < 3 or parts[:2] != ["rclone", "authorize"]:
            return None
        args = [part for part in parts[2:] if part != "--auth-no-open-browser"]
        if not 1 <= len(args) <= 3 or any(part.startswith("-") for part in args):
            return None
        backend = args[0].lower()
        if backend not in {"drive", "onedrive", "pcloud"}:
            return None
        options: dict[str, str] = {}
        if len(args) == 2:
            encoded = args[1].strip()
            if len(encoded) > 32768:
                return None
            padded = encoded + "=" * (-len(encoded) % 4)
            decoded = base64.b64decode(padded, validate=True)
            if len(decoded) > 16384:
                return None
            values = json.loads(decoded)
            if not isinstance(values, dict):
                return None
            for key in ("client_id", "client_secret", "scope"):
                if key in values:
                    if not isinstance(values[key], str) or len(values[key]) > 4096:
                        return None
                    options[key] = values[key]
        elif len(args) == 3:
            if len(args[1]) > 4096 or len(args[2]) > 4096:
                return None
            options = {"client_id": args[1], "client_secret": args[2]}
        return backend, options
    except (ValueError, UnicodeError, binascii.Error):
        return None


def _start_browser_auth_helper(setup: Setup, authorize_cmd: str) -> None:
    """Startet `rclone authorize --auth-no-open-browser` auf dem Server, um die direkte Google-Login-URL bereitzustellen."""
    for other in list(_setups.values()):
        if (
            other is not setup
            and other.auth_proc is not None
            and other.auth_proc.poll() is None
        ):
            raise HTTPException(
                409,
                "Eine Browser-Anmeldung läuft bereits. Bitte zuerst abschließen oder abbrechen.",
            )
    _stop_browser_auth_helper(setup)
    setup.auth_output.clear()
    setup.direct_auth_url = ""
    setup.auth_state = ""
    if not authorize_cmd or not shutil.which("rclone"):
        return
    extracted = _authorize_backend_options(authorize_cmd)
    if extracted is None:
        return
    backend, options = extracted
    prefix = f"RCLONE_{backend.upper()}_"
    env = {
        key: value
        for key, value in rclone_subprocess_env().items()
        if not key.startswith(prefix)
    }
    for key, value in options.items():
        env[f"{prefix}{key.upper()}"] = value
    try:
        proc = subprocess.Popen(
            ["rclone", "authorize", backend, "--auth-no-open-browser"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return
    setup.auth_proc = proc

    def _reader() -> None:
        stream = proc.stdout
        if stream is None:
            return
        retained = 0
        while line := stream.readline(8192):
            if retained < 256 * 1024:
                setup.auth_output.append(line[: 256 * 1024 - retained])
                retained += min(len(line), 256 * 1024 - retained)
            if not setup.direct_auth_url:
                match = _AUTH_URL_RE.search(line)
                if match:
                    candidate = match.group(0).rstrip(".,)\"'")
                    parsed = urllib.parse.urlparse(candidate)
                    if (
                        parsed.hostname in {"127.0.0.1", "localhost"}
                        and parsed.port
                        and ("/auth" in parsed.path or "state=" in parsed.query)
                    ):
                        setup.auth_local_base = f"http://127.0.0.1:{parsed.port}"
                        qs = urllib.parse.parse_qs(parsed.query)
                        if qs.get("state"):
                            setup.auth_state = qs["state"][0]
                        redirect_url = _resolve_redirect_location(candidate)
                        if redirect_url:
                            setup.direct_auth_url = redirect_url

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and not setup.direct_auth_url:
        if proc.poll() is not None:
            break
        time.sleep(0.05)


def _extract_callback_query(raw_value: str, fallback_state: str = "") -> str | None:
    """Erkennt eingefügte Browser-Redirect-URLs (http://127.0.0.1:53682/?state=...&code=...) oder reine OAuth-Codes."""
    text = str(raw_value or "").strip()
    if not text:
        return None
    if text.startswith(
        (
            "http://127.0.0.1",
            "http://localhost",
            "https://127.0.0.1",
            "https://localhost",
        )
    ):
        parsed = urllib.parse.urlparse(text)
        qs = urllib.parse.parse_qs(parsed.query)
        if "code" in qs:
            if "state" not in qs and fallback_state:
                qs["state"] = [fallback_state]
            return urllib.parse.urlencode({k: v[0] for k, v in qs.items()})
    if "code=" in text and "{" not in text:
        qtext = text.lstrip("?/")
        qs = urllib.parse.parse_qs(qtext)
        if "code" in qs:
            if "state" not in qs and fallback_state:
                qs["state"] = [fallback_state]
            return urllib.parse.urlencode({k: v[0] for k, v in qs.items()})
    if text.startswith("4/") and " " not in text and "{" not in text and len(text) > 16:
        params = {"code": text}
        if fallback_state:
            params["state"] = fallback_state
        return urllib.parse.urlencode(params)
    return None


def _complete_browser_auth_if_needed(setup: Setup, raw_value: str) -> str:
    """Übergibt eine eingefügte Browser-Redirect-URL an den lokalen rclone-authorize-Listener und liest das OAuth-Token."""
    query = _extract_callback_query(raw_value, setup.auth_state)
    if query and setup.auth_proc is not None and setup.auth_proc.poll() is None:
        callback_url = f"{setup.auth_local_base}/?{query}"
        try:
            urllib.request.urlopen(callback_url, timeout=10.0).read()
        except OSError:
            pass
    if (query or not raw_value.strip()) and setup.auth_proc is not None:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            combined = "".join(setup.auth_output)
            if "--->" in combined and "<---" in combined:
                _stop_browser_auth_helper(setup)
                return _normalize_oauth_token_input(combined)
            if setup.auth_proc.poll() is not None:
                break
            time.sleep(0.05)
        combined = "".join(setup.auth_output)
        if "access_token" in combined or "--->" in combined:
            _stop_browser_auth_helper(setup)
            return _normalize_oauth_token_input(combined)
    return _normalize_oauth_token_input(raw_value)


def _normalize_oauth_token_input(raw_value: str) -> str:
    """Extrahiert Token-Blobs oder JSON auch dann sauber, wenn Terminal-Rahmen (---> ... <---) oder Zeilenumbrüche mitkopiert wurden."""
    text = str(raw_value or "").strip()
    if not text:
        return ""
    arrow_match = _PASTE_ARROW_RE.search(text)
    if arrow_match:
        text = arrow_match.group(1).strip()
    if "{" in text and "}" in text and "access_token" in text:
        start_idx = text.find("{")
        end_idx = text.rfind("}")
        if 0 <= start_idx < end_idx:
            candidate = text[start_idx : end_idx + 1]
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict) and "access_token" in parsed:
                    return json.dumps(parsed, separators=(",", ":"))
            except ValueError:
                pass
    # Wenn rclone einen mehrzeilig umgebrochenen Base64-Token-Block ausgegeben hat:
    if "\n" in text or "\r" in text:
        lines = [
            ln.strip()
            for ln in text.splitlines()
            if ln.strip()
            and not ln.strip().startswith("Paste the following")
            and not ln.strip().startswith("End paste")
        ]
        joined = "".join(lines)
        if joined:
            return joined
    return text


def _owner(request: Request) -> str:
    return hashlib.sha256(request.cookies.get(SESSION_COOKIE, "").encode()).hexdigest()


def _setup_failure(
    result: subprocess.CompletedProcess, payload: dict | None
) -> HTTPException:
    # Upstream errors may contain the complete submitted JSON, auth URLs or
    # cookies. Only fixed categories and a parsed HTTP status may leave here.
    error = f"{result.stdout or ''}\n{result.stderr or ''}".lower()
    stage = next(
        (
            name
            for name in (
                "authstart",
                "authfederate",
                "authsrpinit",
                "authsrpcomplete",
                "authwithtoken",
                "requestpcs",
            )
            if f"{name}:" in error
        ),
        "unknown",
    )
    apple = (
        (payload or {}).get("type") == "iclouddrive"
        or stage != "unknown"
        or "icloud" in error
        or "apple.com" in error
        or "incorrect username or password" in error
    )
    status_match = re.search(
        r"\b(?:http(?: error)?|status(?: code)?)\s*[:=]?\s*([45]\d{2})\b",
        error,
    ) or re.search(
        r"\b([45]\d{2}) (?:bad request|unauthorized|forbidden|too many requests|"
        r"internal server error|bad gateway|service (?:temporarily )?unavailable|"
        r"gateway timeout)\b",
        error,
    )
    status = int(status_match[1]) if status_match else None
    logger.warning(
        "Remote setup failed: provider=%s stage=%s upstream_http=%s exit=%s",
        "icloud" if apple else "other",
        stage,
        status or "unknown",
        result.returncode,
    )
    if apple and "incorrect username or password" in error:
        return HTTPException(
            400,
            "Apple-Anmeldung fehlgeschlagen: Apple-ID oder Passwort nicht akzeptiert. Wichtig: Für iCloud wird das reguläre Apple-Account-Passwort benötigt (kein anwendungsspezifisches Passwort).",
        )
    if apple and status == 429:
        return HTTPException(
            502,
            "Apple begrenzt gerade die Anmeldeversuche (HTTP 429). Bitte später erneut versuchen.",
        )
    if apple and status and status >= 500:
        return HTTPException(
            502,
            f"Apples Anmeldedienst ist vorübergehend nicht verfügbar (HTTP {status}). Bitte später erneut versuchen.",
        )
    if apple and status:
        return HTTPException(
            502,
            f"Apple hat den Anmeldeschritt abgelehnt (HTTP {status}). Prüfe die Anmeldung bei iCloud.com und bestätige dort gegebenenfalls angezeigte Hinweise. Danach hier erneut versuchen.",
        )
    if apple and any(
        marker in error
        for marker in (
            "connection refused",
            "no such host",
            "network is unreachable",
            "i/o timeout",
            "context deadline exceeded",
            "tls handshake",
            "x509:",
        )
    ):
        return HTTPException(
            502,
            "Der Sicherpfad-Server konnte keine Verbindung zu Apples Anmeldedienst herstellen. Bitte später erneut versuchen.",
        )
    if apple:
        return HTTPException(
            502,
            "Die Apple-Anmeldung konnte nicht abgeschlossen werden. Prüfe die Anmeldung bei iCloud.com und versuche es anschließend erneut.",
        )
    return HTTPException(
        502,
        "rclone konnte den Einrichtungsschritt nicht abschließen. Bitte Angaben prüfen.",
    )


def _assert_safe_config_http(config_path: Any = None) -> None:
    try:
        assert_safe_rclone_config(config_path)
    except UnsafeRcloneConfigError as exc:
        raise HTTPException(400, str(exc)) from exc


def _validate_remote_parameters(provider: str, parameters: dict[str, Any]) -> None:
    provider_clean = str(provider or "").strip().lower()
    type_clean = str(parameters.get("type") or provider_clean).strip().lower()
    if (
        provider_clean in DANGEROUS_RCLONE_REMOTE_TYPES
        or type_clean in DANGEROUS_RCLONE_REMOTE_TYPES
    ):
        raise HTTPException(
            400, "Lokale oder Alias-Remotes sind aus Sicherheitsgründen nicht erlaubt"
        )
    for raw_key, raw_val in parameters.items():
        key_clean = str(raw_key or "").strip().lower()
        if not key_clean:
            continue
        if key_clean in DANGEROUS_RCLONE_CONFIG_KEYS or key_clean.endswith("_command"):
            raise HTTPException(400, f"Unzulässiger Konfigurationsschlüssel: {raw_key}")
        if key_clean in DANGEROUS_RCLONE_TRUTHY_KEYS and str(
            raw_val or ""
        ).strip().lower() in {"true", "1", "yes", "on"}:
            raise HTTPException(400, f"Unzulässige Konfigurationsoption: {raw_key}")


class _UnixRCConnection(http.client.HTTPConnection):
    """HTTP over a private Unix socket; no RC port is exposed on the network."""

    def __init__(self, path: str) -> None:
        super().__init__("localhost", timeout=60)
        self._socket_path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.sock.settimeout(self.timeout)
            self.sock.connect(self._socket_path)
        except OSError:
            self.sock.close()
            self.sock = None
            raise


def _wait_for_rc_socket(process: subprocess.Popen[Any], path: Path) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        if path.exists():
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.settimeout(0.2)
                    probe.connect(str(path))
                return
            except OSError:
                pass
        time.sleep(0.05)
    raise OSError("rclone RC konnte nicht gestartet werden")


def _run(method: str, payload: dict | None = None, config: str | None = None) -> Any:
    if os.name != "posix":
        raise HTTPException(503, "Die sichere Remote-Einrichtung benötigt Unix-Sockets")
    env = {
        key: value
        for key, value in rclone_subprocess_env().items()
        if not key.startswith("RCLONE_RC_")
    }
    env["RCLONE_LOG_LEVEL"] = "NOTICE"
    try:
        with tempfile.TemporaryDirectory(prefix="sfp-rc-") as directory:
            os.chmod(directory, 0o700)
            socket_path = Path(directory) / "rc.sock"
            command = [
                "rclone",
                "rcd",
                f"--rc-addr=unix://{socket_path}",
                "--rc-no-auth",
            ]
            if config:
                command += ["--config", config]
            process = subprocess.Popen(
                command,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                _wait_for_rc_socket(process, socket_path)
                connection = _UnixRCConnection(str(socket_path))
                try:
                    connection.request(
                        "POST",
                        f"/{method}",
                        body=json.dumps(payload or {}),
                        headers={"Content-Type": "application/json"},
                    )
                    response = connection.getresponse()
                    output = response.read(8 * 1024 * 1024 + 1)
                    if len(output) > 8 * 1024 * 1024:
                        raise ValueError("rclone RC response too large")
                finally:
                    connection.close()
            finally:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        decoded = output.decode("utf-8", errors="replace")
        if not 200 <= response.status < 300:
            raise _setup_failure(
                subprocess.CompletedProcess(command, response.status, decoded, ""),
                payload,
            )
        return json.loads(decoded or "{}")
    except FileNotFoundError:
        raise HTTPException(
            503, "rclone ist auf dem Server nicht installiert"
        ) from None
    except (TimeoutError, subprocess.TimeoutExpired):
        raise HTTPException(
            504, "Zeitlimit bei der Remote-Einrichtung erreicht"
        ) from None
    except (OSError, ValueError, UnicodeError):
        raise HTTPException(
            502, "Die rclone-Antwort konnte nicht verarbeitet werden"
        ) from None


def _rc(method: str, payload: dict | None = None, config: str | None = None) -> dict:
    return _run(method, payload, config)


def _expire() -> None:
    for key, setup in list(_setups.items()):
        if time.monotonic() - setup.updated > _TTL:
            _discard(key)


def _discard(key: str) -> None:
    setup = _setups.pop(key, None)
    if setup:
        if setup.timer:
            setup.timer.cancel()
        _stop_browser_auth_helper(setup)
        setup.directory.cleanup()


def _get(key: str, request: Request) -> Setup:
    _expire()
    setup = _setups.get(key)
    if setup is None or setup.owner != _owner(request):
        raise HTTPException(404, "Einrichtung abgelaufen. Bitte neu beginnen.")
    return setup


def _view(key: str, setup: Setup) -> dict:
    option = setup.option
    # Do not echo secret defaults or backend error text containing submitted values.
    default = option.get("Default")
    opt_name = str(option.get("Name", "") or "")
    help_text = str(option.get("Help", "") or "")
    url_match = _AUTH_URL_RE.search(help_text)
    cmd_match = _AUTH_CMD_RE.search(help_text)
    label_de, hint_de = _PROVIDER_OPTION_HINTS_DE.get(
        (setup.provider, opt_name), _OPTION_HINTS_DE.get(opt_name, ("", ""))
    )
    is_two_fa_code = opt_name in {"config_2fa", "config_2fa_sms"}
    raw_auth_url = url_match.group(0).rstrip(".,)") if url_match else ""
    if "rclone.org" in raw_auth_url:
        raw_auth_url = ""
    private_drive = setup.provider == "drive" and (
        setup.require_own_client or setup.reconnect
    )
    if private_drive:
        # rclone's authorize command can embed the OAuth client secret in its
        # config blob. Keep that command on the server-side helper only.
        help_text = (
            "Bei Google im Browser anmelden und anschließend die Rückrufadresse "
            "oder das neue Anmeldeergebnis hier einfügen. Die Einrichtung bleibt "
            "30 Minuten gültig; erst Speichern ändert das Remote."
        )
    return {
        "id": key,
        "name": setup.name,
        "provider": setup.provider,
        "step": setup.step,
        "ready": not bool(setup.state) and not setup.error,
        "error": "Die Angabe wurde nicht akzeptiert. Bitte prüfen und erneut eingeben."
        if setup.error
        else "",
        "option": {
            "name": opt_name,
            "label_de": label_de or None,
            "hint_de": hint_de or None,
            "help": help_text,
            "auth_url": (
                setup.direct_auth_url or ("" if private_drive else raw_auth_url)
            )
            or None,
            "direct_auth_url": setup.direct_auth_url or None,
            "authorize_command": cmd_match.group(0).strip()
            if cmd_match and not private_drive
            else None,
            "input_mode": "numeric" if is_two_fa_code else None,
            "secret": False
            if is_two_fa_code
            else (
                bool(option.get("IsPassword"))
                or "token" in opt_name.lower()
                or (private_drive and opt_name == "client_secret")
            ),
            "required": bool(option.get("Required")),
            "default": ""
            if option.get("IsPassword")
            or "token" in opt_name.lower()
            or (private_drive and opt_name in {"client_id", "client_secret"})
            else (
                ""
                if default is None
                else str(default).lower()
                if isinstance(default, bool)
                else str(default)
            ),
            "examples": [
                {"value": str(e["Value"]), "help": e.get("Help", "")}
                for e in (option.get("Examples") or [])
                if not (
                    private_drive
                    and opt_name in {"client_id", "client_secret", "config_token"}
                )
            ],
            "exclusive": bool(option.get("Exclusive")),
        },
    }


def _advance(setup: Setup, result: dict) -> None:
    # Always use remote authorization: a browser on the server is not the client.
    # In express mode, pre-filled standard options are answered automatically so the
    # user jumps directly to the OAuth token step.
    for _ in range(15):
        option = result.get("Option") or {}
        opt_name = str(option.get("Name") or "")
        if not result.get("State") or result.get("Error"):
            break
        if opt_name == "config_is_local":
            auto_val: str | None = "false"
        elif setup.express and opt_name in setup.auto_answers:
            auto_val = setup.auto_answers.pop(opt_name)
            if (
                auto_val
                and option.get("IsPassword")
                and str(result.get("State") or "").startswith("*all-set,")
            ):
                auto_val = _rc("core/obscure", {"clear": auto_val}, setup.config)[
                    "obscured"
                ]
        else:
            break
        result = _rc(
            "config/update",
            {
                "name": setup.name,
                "parameters": {},
                "opt": {
                    "nonInteractive": True,
                    "all": True,
                    "obscure": True,
                    "continue": True,
                    "state": result["State"],
                    "result": auto_val,
                },
            },
            setup.config,
        )
    setup.state = result.get("State", "")
    setup.option = result.get("Option") or {}
    setup.step += 1
    setup.error = bool(result.get("Error"))
    if str(setup.option.get("Name") or "") == "config_token":
        help_text = str(setup.option.get("Help", "") or "")
        cmd_match = _AUTH_CMD_RE.search(help_text)
        if cmd_match:
            _start_browser_auth_helper(setup, cmd_match.group(0).strip())
    elif not setup.state:
        _stop_browser_auth_helper(setup)


def _provider_items() -> list[dict[str, str]]:
    data = _rc("config/providers")
    preferred = ["drive", "iclouddrive", "pcloud", "webdav", "onedrive"]
    return sorted(
        [
            {
                "name": p["Name"],
                "description": _PROVIDER_DESCRIPTIONS_DE.get(
                    p["Name"], p.get("Description", p["Name"])
                ),
            }
            for p in data.get("providers", [])
            if str(p.get("Name") or "").strip().lower()
            not in DANGEROUS_RCLONE_REMOTE_TYPES
        ],
        key=lambda p: (
            preferred.index(p["name"]) if p["name"] in preferred else len(preferred),
            p["description"].casefold(),
        ),
    )


def _existing_icloud_remotes() -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    try:
        names = _rc("config/listremotes").get("remotes", [])
        for raw_name in names:
            clean = str(raw_name).rstrip(":").strip()
            if not clean:
                continue
            cfg = _rc("config/get", {"name": clean})
            if isinstance(cfg, dict) and cfg.get("type") == "iclouddrive":
                items.append(
                    {
                        "name": clean,
                        "service": str(cfg.get("service") or "drive"),
                        "apple_id": str(cfg.get("apple_id") or ""),
                    }
                )
    except Exception:
        return []
    return items


def _existing_drive_remotes() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        for name in _rc("config/listremotes").get("remotes", []):
            clean = str(name).rstrip(":").strip()
            if not clean:
                continue
            cfg = _rc("config/get", {"name": clean})
            if isinstance(cfg, dict) and cfg.get("type") == "drive":
                items.append(
                    {
                        "name": clean,
                        "has_own_client": bool(
                            str(cfg.get("client_id") or "").strip()
                            and str(cfg.get("client_secret") or "").strip()
                        ),
                    }
                )
    except Exception:
        return []
    return items


def _config_fingerprint(config: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(config, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _drive_token_fingerprint(parameters: dict[str, Any]) -> str:
    try:
        token = json.loads(str(parameters.get("token") or ""))
    except (TypeError, ValueError):
        return ""
    if not isinstance(token, dict) or not all(
        isinstance(token.get(key), str) and token[key].strip()
        for key in ("access_token", "refresh_token")
    ):
        return ""
    return _config_fingerprint(token)


def _drive_live_config_path() -> Path:
    path = _resolve_live_rclone_conf_path()
    if path.is_symlink():
        raise HTTPException(400, "rclone.conf darf kein Symlink sein")
    if path.is_file():
        with path.open("rb") as stream:
            if stream.read(128).lstrip().startswith(b"RCLONE_ENCRYPT_V"):
                raise HTTPException(
                    409,
                    "Diese rclone.conf ist verschlüsselt. Sie wird von der geführten Google-Anmeldung nicht verändert.",
                )
    return path.resolve()


def _resolve_live_rclone_conf_path() -> Path:
    env_cfg = os.environ.get("RCLONE_CONFIG", "").strip()
    if env_cfg:
        return Path(env_cfg).expanduser()
    try:
        rc_cfg = str(_rc("config/paths").get("config") or "").strip()
        if rc_cfg:
            return Path(rc_cfg).expanduser()
    except Exception:
        pass
    resolved = resolve_rclone_config_path()
    if resolved is not None:
        return resolved
    return Path.home() / ".config" / "rclone" / "rclone.conf"


def _persist_remote_section_direct(
    name: str,
    provider: str,
    parameters: dict[str, Any],
    *,
    allow_replace: bool = False,
    config_path: Path | None = None,
) -> None:
    """Schreibt ein bereits verifiziertes Remote (z. B. iCloud mit 2FA-Trust-Token) atomar in rclone.conf, ohne erneut eine 2FA-Anmeldung auszulösen."""
    if not _NAME_RE.fullmatch(name):
        raise HTTPException(400, "Ungültiger Remote-Name")
    _validate_remote_parameters(provider, parameters)
    clean_entries: list[tuple[str, str]] = [("type", provider)]
    for raw_key, raw_val in parameters.items():
        k = str(raw_key or "").strip()
        if not k or k in {"type", "config_refresh_token", "config_is_local"}:
            continue
        k_lower = k.lower()
        if (
            k_lower in DANGEROUS_RCLONE_CONFIG_KEYS
            or k_lower.endswith("_command")
            or any(ch in k for ch in ("\r", "\n", "\x00", "=", "[", "]"))
        ):
            raise HTTPException(400, f"Unzulässiger Konfigurationsschlüssel: {k}")
        if raw_val is None:
            continue
        v = str(raw_val)
        if k == "_auth_session" and not v.strip():
            continue
        if any(ch in v for ch in ("\r", "\n", "\x00")):
            raise HTTPException(400, f"Unzulässiger Konfigurationswert in Feld {k}")
        clean_entries.append((k, v))

    live_path = (
        config_path if config_path is not None else _resolve_live_rclone_conf_path()
    )
    live_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if live_path.exists() and live_path.is_symlink():
        raise HTTPException(400, "rclone.conf darf kein Symlink sein")

    existing_text = live_path.read_text(encoding="utf-8") if live_path.is_file() else ""
    existing_lines = existing_text.splitlines()
    new_section_lines = [f"[{name}]"] + [f"{k} = {v}" for k, v in clean_entries]

    out_lines: list[str] = []
    in_target = False
    replaced = False
    for line in existing_lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            sec_name = stripped[1:-1].strip()
            if sec_name.casefold() == name.casefold():
                if not allow_replace:
                    raise HTTPException(
                        409, "Ein Remote mit diesem Namen existiert inzwischen bereits"
                    )
                if not replaced:
                    if out_lines and out_lines[-1].strip() != "":
                        out_lines.append("")
                    out_lines.extend(new_section_lines)
                    replaced = True
                in_target = True
                continue
            if in_target:
                in_target = False
                if out_lines and out_lines[-1].strip() != "":
                    out_lines.append("")
        if not in_target:
            out_lines.append(line)

    if not replaced:
        if out_lines and out_lines[-1].strip() != "":
            out_lines.append("")
        out_lines.extend(new_section_lines)

    rendered = "\n".join(out_lines).rstrip("\n") + "\n"
    tmp_path = live_path.parent / f".rclone.conf.tmp.{secrets.token_hex(8)}"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, stat.S_IRUSR | stat.S_IWUSR)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(rendered.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        _assert_safe_config_http(tmp_path)
        os.replace(tmp_path, live_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


@router.get("/providers")
def providers() -> dict:
    return {
        "providers": _provider_items(),
        "icloud_remotes": _existing_icloud_remotes(),
        "drive_remotes": _existing_drive_remotes(),
        "drive_reconnect_supported": True,
    }


@router.post("/setup")
def start(payload: StartRemote, request: Request) -> dict:
    if not _NAME_RE.fullmatch(payload.name):
        raise HTTPException(
            400, "Remote-Name: 2–64 Buchstaben, Ziffern, Bindestriche oder Unterstriche"
        )
    if payload.provider.strip().lower() in DANGEROUS_RCLONE_REMOTE_TYPES:
        raise HTTPException(
            400, "Lokale oder Alias-Remotes sind aus Sicherheitsgründen nicht erlaubt"
        )
    if payload.provider not in {p["name"] for p in _provider_items()}:
        raise HTTPException(400, "Unbekannter Remote-Anbieter")
    drive_scope = payload.scope.strip() or "drive"
    if payload.provider == "drive" and drive_scope not in _ALLOWED_DRIVE_SCOPES:
        raise HTTPException(400, "Ungültiger Google-Drive-Zugriffsumfang (Scope)")
    icloud_service = payload.icloud_service.strip().lower() or "drive"
    if (
        payload.provider == "iclouddrive"
        and icloud_service not in _ALLOWED_ICLOUD_SERVICES
    ):
        raise HTTPException(
            400, "Ungültiger iCloud-Dienst (erlaubt: „drive“ oder „photos“)"
        )
    with _lock:
        _expire()
        existing = _rc("config/listremotes").get("remotes", [])
        existing_map = {n.rstrip(":").casefold(): n.rstrip(":") for n in existing}
        matched_existing = existing_map.get(payload.name.casefold())
        existing_cfg: dict[str, Any] = {}
        if matched_existing:
            if not payload.reconnect or payload.provider not in {
                "iclouddrive",
                "drive",
            }:
                raise HTTPException(
                    409, "Ein Remote mit diesem Namen existiert bereits"
                )
            existing_cfg = _rc("config/get", {"name": matched_existing})
            if existing_cfg.get("type") != payload.provider:
                raise HTTPException(
                    409,
                    "Ein Remote anderen Typs mit diesem Namen existiert bereits",
                )
        elif payload.reconnect and payload.provider == "drive":
            raise HTTPException(404, "Das Google-Drive-Remote ist nicht mehr vorhanden")
        drive_reconnect = bool(
            matched_existing and payload.reconnect and payload.provider == "drive"
        )
        if drive_reconnect and (
            any(
                existing_cfg.get(key)
                for key in ("service_account_file", "service_account_credentials")
            )
            or str(existing_cfg.get("env_auth") or "").lower()
            not in {"", "false", "0", "no"}
            or str(existing_cfg.get("client_credentials") or "").lower()
            not in {"", "false", "0", "no"}
        ):
            raise HTTPException(
                409,
                "Dieses Drive-Remote verwendet einen Service-Account oder Umgebungszugang. Die Browser-Anmeldung ändert diesen Zugangstyp nicht.",
            )
        if len(_setups) >= _MAX_SESSIONS:
            raise HTTPException(
                429, "Zu viele offene Einrichtungen. Bitte eine Einrichtung schließen."
            )
        auto_answers: dict[str, str] = {}
        initial_params: dict[str, str] = {}
        use_express = (
            payload.express
            if payload.express is not None
            else (payload.provider in {"drive", "iclouddrive"})
        )
        if drive_reconnect or (
            payload.provider == "drive" and payload.require_own_client
        ):
            use_express = True
        own_drive_client = payload.provider == "drive" and (
            payload.require_own_client or drive_reconnect
        )
        keep_drive_client = False
        if use_express:
            auto_answers["config_fs_advanced"] = "false"
            auto_answers["config_advanced"] = "false"
            if payload.provider == "drive":
                client_id = payload.client_id.strip()
                client_secret = (
                    payload.client_secret.get_secret_value().strip()
                    if payload.client_secret
                    else ""
                )
                if bool(client_id) != bool(client_secret):
                    raise HTTPException(
                        400,
                        "Client-ID und Client-Secret müssen gemeinsam eingegeben werden",
                    )
                if not client_id and drive_reconnect:
                    client_id = str(existing_cfg.get("client_id") or "").strip()
                    client_secret = str(existing_cfg.get("client_secret") or "").strip()
                    keep_drive_client = bool(client_id and client_secret)
                if own_drive_client and not (client_id and client_secret):
                    raise HTTPException(
                        400,
                        "Für Google Drive sind eine eigene Client-ID und das zugehörige Client-Secret nötig",
                    )
                if drive_reconnect:
                    drive_scope = str(existing_cfg.get("scope") or "drive")
                root_folder_id = payload.root_folder_id.strip()
                auto_answers.update(
                    {
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "scope": drive_scope,
                        "root_folder_id": root_folder_id,
                        "service_account_file": "",
                        "config_change_team_drive": "true"
                        if payload.team_drive and not drive_reconnect
                        else "false",
                    }
                )
                initial_params["scope"] = drive_scope
                if client_id and not keep_drive_client:
                    initial_params["client_id"] = client_id
                if client_secret and not keep_drive_client:
                    initial_params["client_secret"] = client_secret
                if root_folder_id:
                    initial_params["root_folder_id"] = root_folder_id
            elif payload.provider == "iclouddrive":
                resolved_service = (
                    icloud_service
                    if payload.icloud_service.strip()
                    else str(existing_cfg.get("service") or "drive")
                )
                if resolved_service not in _ALLOWED_ICLOUD_SERVICES:
                    resolved_service = "drive"
                apple_id = (
                    payload.apple_id.strip()
                    or str(existing_cfg.get("apple_id") or "").strip()
                )
                apple_pw = (
                    payload.apple_password.get_secret_value()
                    if payload.apple_password
                    else ""
                )
                auto_answers["service"] = resolved_service
                auto_answers["client_id"] = ""
                if apple_id:
                    auto_answers["apple_id"] = apple_id
                if apple_pw:
                    auto_answers["password"] = apple_pw

        setup = Setup(
            _owner(request),
            matched_existing or payload.name,
            payload.provider,
            tempfile.TemporaryDirectory(prefix="sicherpfad-remote-"),
            express=bool(use_express),
            reconnect=bool(payload.reconnect and matched_existing),
            auto_answers=auto_answers,
            require_own_client=own_drive_client,
            original_config=dict(existing_cfg) if drive_reconnect else {},
            original_fingerprint=_config_fingerprint(existing_cfg)
            if drive_reconnect
            else "",
            live_config_path=str(_drive_live_config_path()) if own_drive_client else "",
        )
        key = secrets.token_urlsafe(32)
        _setups[key] = setup

        def expire_setup() -> None:
            with _lock:
                _discard(key)

        timer = threading.Timer(_TTL, expire_setup)
        timer.daemon = True
        setup.timer = timer
        timer.start()
        try:
            if drive_reconnect:
                # Preserve every existing option in the private draft, except
                # the old account token. Keep rclone's stored credential
                # representation unchanged; only new values enter RC conversion.
                draft = {
                    key: value for key, value in existing_cfg.items() if key != "token"
                }
                _persist_remote_section_direct(
                    setup.name, "drive", draft, config_path=Path(setup.config)
                )
                reconnect_params = {
                    key: value
                    for key, value in initial_params.items()
                    if key in {"client_id", "client_secret"}
                }
                result = _rc(
                    "config/update",
                    {
                        "name": setup.name,
                        "parameters": reconnect_params,
                        "opt": {"nonInteractive": True, "obscure": True},
                    },
                    setup.config,
                )
            else:
                result = _rc(
                    "config/create",
                    {
                        "name": setup.name,
                        "type": setup.provider,
                        "parameters": initial_params,
                        "opt": {
                            "nonInteractive": True,
                            "all": not own_drive_client,
                            "obscure": True,
                        },
                    },
                    setup.config,
                )
            if own_drive_client:
                staged_client = _rc("config/get", {"name": setup.name}, setup.config)
                setup.oauth_client = {
                    field: str(staged_client.get(field) or "")
                    for field in ("client_id", "client_secret")
                }
            _advance(
                setup,
                result,
            )
        except Exception:
            _discard(key)
            raise
        return _view(key, setup)


@router.post("/setup/{key}/answer")
def answer(key: str, payload: RemoteAnswer, request: Request) -> dict:
    with _lock:
        setup = _get(key, request)
        if payload.step != setup.step or not setup.state:
            raise HTTPException(
                409, "Dieser Einrichtungsschritt ist nicht mehr aktuell"
            )
        value = payload.answer.get_secret_value()
        if len(value) > 65536 or "\x00" in value:
            raise HTTPException(
                400, "Die Angabe ist zu lang oder enthält ungültige Zeichen"
            )
        opt_name = str(setup.option.get("Name") or "")
        opt_name_lower = opt_name.strip().lower()
        if (
            opt_name_lower in DANGEROUS_RCLONE_CONFIG_KEYS
            or opt_name_lower.endswith("_command")
            or (
                opt_name_lower in DANGEROUS_RCLONE_TRUTHY_KEYS
                and value.strip().lower() in {"true", "1", "yes", "on"}
            )
        ):
            raise HTTPException(400, f"Unzulässige Konfigurationsoption: {opt_name}")
        if "token" in opt_name.lower():
            value = _complete_browser_auth_if_needed(setup, value)
        elif setup.provider == "iclouddrive" and opt_name in {
            "config_2fa",
            "config_2fa_sms",
        }:
            cleaned_code = value.strip()
            if cleaned_code.lower() == "sms" and opt_name == "config_2fa":
                value = "sms"
            else:
                compact_code = re.sub(r"[\s-]+", "", cleaned_code)
                if _TWO_FA_DIGIT_RE.fullmatch(compact_code):
                    value = compact_code
        if not value and setup.option.get("Required"):
            raise HTTPException(
                400, "Bitte eine Angabe für dieses Pflichtfeld eingeben"
            )
        if setup.option.get("Exclusive") and setup.option.get("Examples"):
            if value not in {str(e["Value"]) for e in setup.option["Examples"]}:
                raise HTTPException(400, "Bitte einen der angebotenen Werte auswählen")
        # The generic *all-set state stores its answer verbatim. Post-config
        # password questions, in contrast, expect clear text and handle it themselves.
        if (
            value
            and setup.option.get("IsPassword")
            and setup.state.startswith("*all-set,")
        ):
            value = _rc("core/obscure", {"clear": value})["obscured"]
        _advance(
            setup,
            _rc(
                "config/update",
                {
                    "name": setup.name,
                    "parameters": {},
                    "opt": {
                        "nonInteractive": True,
                        "all": True,
                        "obscure": True,
                        "continue": True,
                        "state": setup.state,
                        "result": value,
                    },
                },
                setup.config,
            ),
        )
        _assert_safe_config_http(setup.config)
        return _view(key, setup)


def _save_drive_remote(setup: Setup) -> None:
    """Publish only after OAuth, under the same lease used by backup workers."""
    busy = "Während einer Sicherung, Prüfung oder Recovery kann das Drive-Remote nicht gespeichert werden"
    lease = try_file_lock(runtime_state.DEFAULT_CANCEL_SCOPE)
    if lease is None:
        raise HTTPException(409, busy)
    try:
        try:
            database = get_db()
            running = any(database.job_running(kind) for kind in BACKUP_KINDS)
            active = runtime_state.active_processes(runtime_state.DEFAULT_CANCEL_SCOPE)
            run = runtime_state.load_run_state() or {}
        except Exception as exc:
            raise HTTPException(
                503, "Laufende Jobs konnten nicht sicher geprüft werden"
            ) from exc
        if running or active or run.get("status") == "running":
            raise HTTPException(409, busy)
        live_path = _drive_live_config_path()
        if str(live_path) != setup.live_config_path:
            raise HTTPException(
                409,
                "Die aktive rclone-Konfiguration wurde geändert. Bitte neu beginnen.",
            )
        names = _rc("config/listremotes").get("remotes", [])
        matches = [
            str(name).rstrip(":")
            for name in names
            if str(name).rstrip(":").casefold() == setup.name.casefold()
        ]
        if setup.reconnect:
            if matches != [setup.name]:
                raise HTTPException(
                    409,
                    "Das Drive-Remote wurde inzwischen geändert. Bitte neu beginnen.",
                )
            current = _rc("config/get", {"name": setup.name})
            if _config_fingerprint(current) != setup.original_fingerprint:
                raise HTTPException(
                    409,
                    "Das Drive-Remote wurde inzwischen geändert. Bitte neu beginnen.",
                )
        elif matches:
            raise HTTPException(
                409, "Ein Remote mit diesem Namen existiert inzwischen bereits"
            )

        _assert_safe_config_http(setup.config)
        staged = _rc("config/get", {"name": setup.name}, setup.config)
        _validate_remote_parameters("drive", staged)
        if staged.get("type") != "drive":
            raise HTTPException(
                409, "Der Drive-Entwurf ist nicht mehr gültig. Bitte neu beginnen."
            )
        if setup.require_own_client:
            if (
                not str(staged.get("client_id") or "").strip()
                or not str(staged.get("client_secret") or "").strip()
            ):
                raise HTTPException(
                    409, "Der eigene OAuth-Client fehlt im Drive-Entwurf"
                )
            if any(
                str(staged.get(key) or "") != value
                for key, value in setup.oauth_client.items()
            ):
                raise HTTPException(
                    409,
                    "Der OAuth-Client wurde während der Anmeldung verändert. Bitte neu beginnen.",
                )
            token = _drive_token_fingerprint(staged)
            if not token or (
                setup.reconnect
                and token == _drive_token_fingerprint(setup.original_config)
            ):
                raise HTTPException(
                    409, "Bitte die Google-Anmeldung mit einem neuen Token abschließen"
                )
        if setup.reconnect:
            # The authentication ceremony may emit defaults or suggestions;
            # only its OAuth credentials may replace the original settings.
            parameters = dict(setup.original_config)
            for key in ("client_id", "client_secret", "token"):
                parameters[key] = staged.get(key, "")
        else:
            parameters = dict(staged)
        parameters.pop("type", None)
        _persist_remote_section_direct(
            setup.name,
            "drive",
            parameters,
            allow_replace=setup.reconnect,
            config_path=live_path,
        )
        _assert_safe_config_http(live_path)
    finally:
        lease.release()


def _finish_saved_setup(key: str, setup: Setup) -> dict:
    name = setup.name
    reconnected = setup.reconnect
    try:
        get_db().audit_add(
            "remote_reconnected" if reconnected else "remote_created",
            actor="web",
            details={"name": name, "provider": setup.provider},
        )
    except Exception:
        pass
    _discard(key)
    return {"ok": True, "name": name, "path": name + ":", "reconnected": reconnected}


@router.post("/setup/{key}/save")
def save(key: str, request: Request) -> dict:
    with _lock:
        setup = _get(key, request)
        if setup.provider.strip().lower() in DANGEROUS_RCLONE_REMOTE_TYPES:
            raise HTTPException(
                400,
                "Lokale oder Alias-Remotes sind aus Sicherheitsgründen nicht erlaubt",
            )
        if setup.state or setup.error:
            raise HTTPException(
                409, "Bitte zuerst alle Einrichtungsschritte abschließen"
            )
        if setup.provider == "drive" and setup.require_own_client:
            _save_drive_remote(setup)
            return _finish_saved_setup(key, setup)
        _assert_safe_config_http(setup.config)
        existing = _rc("config/listremotes").get("remotes", [])
        existing_map = {n.rstrip(":").casefold(): n.rstrip(":") for n in existing}
        if setup.name.casefold() in existing_map and not setup.reconnect:
            raise HTTPException(
                409, "Ein Remote mit diesem Namen existiert inzwischen bereits"
            )
        parameters = dict(_rc("config/get", {"name": setup.name}, setup.config))
        _validate_remote_parameters(setup.provider, parameters)
        parameters.pop("type", None)
        if setup.provider == "iclouddrive" or setup.reconnect:
            _persist_remote_section_direct(
                setup.name,
                setup.provider,
                parameters,
                allow_replace=setup.reconnect,
            )
            _assert_safe_config_http()
        else:
            # The staged OAuth flow is already complete. Recreating the section must
            # not prompt for another login or open a browser on the server.
            parameters["config_refresh_token"] = "false"
            parameters["config_is_local"] = "false"
            result = _rc(
                "config/create",
                {
                    "name": setup.name,
                    "type": setup.provider,
                    "parameters": parameters,
                    "opt": {"nonInteractive": True, "noObscure": True},
                },
            )
            post_answers = {
                "config_is_local": "false",
                "config_refresh_token": "false",
                "config_change_team_drive": "true"
                if parameters.get("team_drive")
                else "false",
                "config_fs_advanced": "false",
                "config_advanced": "false",
            }
            for _ in range(8):
                if not result.get("State") or result.get("Error"):
                    break
                opt_name = str((result.get("Option") or {}).get("Name") or "")
                if opt_name not in post_answers:
                    break
                result = _rc(
                    "config/update",
                    {
                        "name": setup.name,
                        "parameters": {},
                        "opt": {
                            "nonInteractive": True,
                            "continue": True,
                            "state": result["State"],
                            "result": post_answers[opt_name],
                        },
                    },
                )
            if result.get("State") or result.get("Error"):
                # Only this newly created remote can be removed; existing ones are rejected above.
                _rc("config/delete", {"name": setup.name})
                raise HTTPException(
                    502,
                    "Die Anmeldung ist noch nicht vollständig. Bitte Einrichtung wiederholen.",
                )
            try:
                _assert_safe_config_http()
            except HTTPException:
                try:
                    _rc("config/delete", {"name": setup.name})
                except Exception:
                    pass
                raise
        return _finish_saved_setup(key, setup)


@router.delete("/setup/{key}")
def cancel(key: str, request: Request) -> dict:
    with _lock:
        _get(key, request)
        _discard(key)
        return {"ok": True}


@router.post("/google-drive/service-account")
def create_google_drive_service_account(
    payload: GoogleDriveServiceAccountPayload,
) -> dict:
    """Richtet ein Google-Drive-Remote direkt über ein Google-Service-Account-JSON ein."""
    name = payload.name.strip()
    if not _NAME_RE.fullmatch(name):
        raise HTTPException(
            400, "Remote-Name: 2–64 Buchstaben, Ziffern, Bindestriche oder Unterstriche"
        )
    scope = payload.scope.strip() or "drive"
    if scope not in _ALLOWED_DRIVE_SCOPES:
        raise HTTPException(400, "Ungültiger Google-Drive-Zugriffsumfang (Scope)")
    raw_json = payload.service_account_json.get_secret_value().strip()
    if len(raw_json) > 131072 or "\x00" in raw_json:
        raise HTTPException(400, "Service-Account-JSON ist zu groß oder ungültig")
    try:
        parsed_sa = json.loads(raw_json)
    except ValueError as exc:
        raise HTTPException(
            400, "Service-Account-Datei ist kein gültiges JSON"
        ) from exc
    if (
        not isinstance(parsed_sa, dict)
        or parsed_sa.get("type") != "service_account"
        or not str(parsed_sa.get("client_email") or "").strip()
        or "BEGIN PRIVATE KEY" not in str(parsed_sa.get("private_key") or "")
    ):
        raise HTTPException(
            400,
            "Ungültige Google-Service-Account-Datei (erwartet type='service_account', client_email und private_key)",
        )
    client_email = str(parsed_sa["client_email"]).strip()

    with _lock:
        _assert_safe_config_http()
        existing = _rc("config/listremotes").get("remotes", [])
        if name.casefold() in {n.rstrip(":").casefold() for n in existing}:
            raise HTTPException(409, "Ein Remote mit diesem Namen existiert bereits")

        try:
            snap = get_config().snapshot()
            paths = snap.get("paths") if isinstance(snap, dict) else {}
            data_dir = Path(
                str((paths or {}).get("data_dir") or "/opt/rclone-sync/data")
            )
        except Exception:
            data_dir = Path("/opt/rclone-sync/data")

        sa_dir = data_dir / "service-accounts"
        sa_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if sa_dir.is_symlink():
            raise HTTPException(
                400, "Service-Account-Verzeichnis darf kein Symlink sein"
            )
        try:
            os.chmod(sa_dir, stat.S_IRWXU)
        except OSError:
            pass

        sa_file = sa_dir / f"{name}.json"
        if sa_file.is_symlink():
            raise HTTPException(400, "Service-Account-Zieldatei darf kein Symlink sein")
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(sa_file, flags, stat.S_IRUSR | stat.S_IWUSR)
        except FileExistsError as exc:
            raise HTTPException(
                409,
                "Eine Service-Account-Datei mit diesem Namen existiert bereits; sie wurde nicht verändert.",
            ) from exc
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(
                    json.dumps(parsed_sa, ensure_ascii=False, indent=2).encode("utf-8")
                )
                stream.flush()
                os.fsync(stream.fileno())
        except Exception:
            sa_file.unlink(missing_ok=True)
            raise

        parameters: dict[str, str] = {
            "scope": scope,
            "service_account_file": str(sa_file),
            "config_is_local": "false",
            "config_refresh_token": "false",
        }
        if payload.root_folder_id.strip():
            parameters["root_folder_id"] = payload.root_folder_id.strip()
        if payload.team_drive.strip():
            parameters["team_drive"] = payload.team_drive.strip()
        if payload.impersonate.strip():
            parameters["impersonate"] = payload.impersonate.strip()

        try:
            result = _rc(
                "config/create",
                {
                    "name": name,
                    "type": "drive",
                    "parameters": parameters,
                    "opt": {"nonInteractive": True, "noObscure": True},
                },
            )
            if result.get("State") or result.get("Error"):
                _rc("config/delete", {"name": name})
                sa_file.unlink(missing_ok=True)
                raise HTTPException(
                    502,
                    "Google-Drive-Service-Account konnte nicht in rclone angelegt werden.",
                )
            _assert_safe_config_http()
        except Exception:
            sa_file.unlink(missing_ok=True)
            raise

        try:
            get_db().audit_add(
                "remote_created",
                actor="web",
                details={
                    "name": name,
                    "provider": "drive",
                    "auth_mode": "service_account",
                    "client_email": client_email,
                },
            )
        except Exception:
            pass
        return {
            "ok": True,
            "name": name,
            "path": f"{name}:",
            "client_email": client_email,
        }
