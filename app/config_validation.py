"""Validierung und Normalisierung der editierbaren YAML-Konfiguration."""

from __future__ import annotations

import copy
import math
import os
import ipaddress
import re
import uuid
from urllib.parse import urlsplit
from collections import Counter
from pathlib import Path
from typing import Any

from .cron_utils import valid_minute_schedule

from .job_definitions import legacy_job_definitions, stable_job_id
from .pbs_identity import canonical_pbs_backup_id
from .rclone_args import UnsafeRcloneArgument, validate_rclone_args
from .security import (
    DEFAULT_HIDDEN_REMOTE_PATHS,
    is_hidden_remote_path,
    normalize_hidden_remote_paths,
    normalize_remote_path,
)

_KNOWN_SECTIONS = frozenset(
    {"web", "paths", "backup", "notifications", "pbs", "maintenance", "schema_version"}
)
_KNOWN_WEB_KEYS = frozenset(
    {
        "username",
        "password",
        "password_hash",
        "secret_key",
        "session_version",
        "session_max_age_seconds",
        "session_idle_timeout_seconds",
        "allowed_hosts",
        "trusted_proxy_ips",
        "local_browse_roots",
        "hidden_remote_paths",
        "secure_cookie",
        "hsts_seconds",
        "login_window_seconds",
        "login_max_failures",
        "login_lock_seconds",
        "webauthn_rp_id",
        "webauthn_origin",
    }
)

_DISABLED_SCHEDULES = {"", "off", "manual", "disabled", "none"}
_NAME_RE = re.compile(r"^[^\x00-\x1f/\\]{1,80}$")
_STABLE_ID_RE = re.compile(r"^[a-f0-9]{32}$")
_PBS_BACKUP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_DURATION_RE = re.compile(r"^\d+(?:\.\d+)?(?:ms|s|m|h|d|w)?$")
_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_. -]{0,127}:.*$")
_APNS_IDENTIFIER_RE = re.compile(r"^[A-Z0-9]{10}$")
_APNS_TOPIC_RE = re.compile(r"^[A-Za-z0-9.-]{3,255}$")
_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
_MAX_TAGS = 10
_MAX_VPN_PROBES = 10
_HOSTNAME_RE = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
)
_PROBE_RE = re.compile(
    r"^(?:\[(?P<v6>[0-9A-Fa-f:.]+)\]|(?P<host>[^:\[\]]+)):(?P<port>[0-9]{1,5})$"
)
_PBS_DRILL_GROUP_RE = re.compile(r"^(vm|ct|host)/[A-Za-z0-9_.-]{1,64}$")
_PBS_DRILL_ARCHIVE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_MAX_PAIRS = 256
_MAX_JOBS = 256
_MAX_PBS_TARGETS = 128
_MAX_PBS_PATHS = 64
CONFIG_SCHEMA_VERSION = 3
SESSION_SECRET_PLACEHOLDER = "change-this-to-random-string-32chars-min"
MIN_SESSION_SECRET_BYTES = 32
MIN_SESSION_SECRET_ENTROPY_BITS = 128.0
DEFAULT_APNS_ERROR_EVENTS = (
    "sync_error",
    "mount_check_failed",
    "pair_overdue",
    "restore_test_error",
    "anomaly_blocked",
    "recovery_error",
    "bitrot_detected",
    "boot_drill_error",
    "lockdown",
)
_NOTIFICATION_EVENTS = {
    "sync_started",
    "sync_ok",
    "sync_error",
    "conflict",
    "mount_check_failed",
    "cancelled",
    "pair_overdue",
    "restore_test_ok",
    "restore_test_error",
    "restore_test_warning",
    "anomaly_blocked",
    "recovery_ready",
    "recovery_error",
    "bitrot_detected",
    "boot_drill_ok",
    "boot_drill_error",
    "lockdown",
}


class ConfigValidationError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


def session_secret_strength_error(value: str) -> str | None:
    """Validate explicit session secrets while preserving auto-generation migration."""

    if not value or value == SESSION_SECRET_PLACEHOLDER:
        return None
    raw = value.encode("utf-8", errors="strict")
    if len(raw) < MIN_SESSION_SECRET_BYTES:
        return (
            f"web.secret_key muss mindestens {MIN_SESSION_SECRET_BYTES} "
            "UTF-8-Bytes lang sein"
        )
    for period in range(1, min(16, len(raw) // 2) + 1):
        if len(raw) % period == 0 and raw == raw[:period] * (len(raw) // period):
            return "web.secret_key darf kein wiederholtes Muster enthalten"
    counts = Counter(raw)
    entropy_per_byte = -sum(
        (count / len(raw)) * math.log2(count / len(raw)) for count in counts.values()
    )
    entropy_bits = entropy_per_byte * len(raw)
    if entropy_bits < MIN_SESSION_SECRET_ENTROPY_BITS:
        return (
            "web.secret_key besitzt zu wenig Entropie; mindestens "
            f"{int(MIN_SESSION_SECRET_ENTROPY_BITS)} Bit und keine "
            "Wiederholungsmuster erforderlich"
        )
    return None


def _number(
    value: Any, *, default: float, minimum: float, maximum: float, integer: bool = False
):
    try:
        parsed = int(value) if integer else float(value)
    except (TypeError, ValueError):
        parsed = int(default) if integer else float(default)
    return max(minimum, min(maximum, parsed))


def _boolean(value: Any, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "ja"}:
        return True
    if text in {"0", "false", "no", "off", "nein", ""}:
        return False
    return default


def _clean_path(value: Any) -> str:
    text = str(value or "").strip()
    if any(ch in text for ch in ("\x00", "\n", "\r")):
        raise ValueError("enthält Steuerzeichen")
    return text


def _has_parent_segment(value: str) -> bool:
    # Split both remote-name separators and either local path separator.
    return ".." in re.split(r"[:/\\]+", value.replace("{date}", "x"))


def _is_remote(path: str) -> bool:
    return bool(
        path
        and not Path(path).is_absolute()
        and _REMOTE_RE.match(path)
        and not path.startswith("-")
    )


def _is_absolute_local(path: str) -> bool:
    # Accept deployment-style POSIX paths even when validating a config from a
    # Windows development host; also accept native absolute paths for tests.
    return path.startswith("/") or (os.name == "nt" and Path(path).is_absolute())


def _normalize_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [line.strip() for line in value.splitlines() if line.strip()]
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    raise ValueError("muss Text oder Liste sein")


def _paths_overlap(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if _is_remote(a) != _is_remote(b):
        return False
    if _is_remote(a):

        def canonical_remote(value: str) -> str:
            remote, _, path = normalize_remote_path(value).partition(":")
            return f"{remote.casefold()}:{path}".rstrip("/")

        aa = canonical_remote(a)
        bb = canonical_remote(b)
        return aa == bb or aa.startswith(bb + "/") or bb.startswith(aa + "/")
    try:
        pa = Path(a).expanduser().resolve()
        pb = Path(b).expanduser().resolve()
        return pa == pb or pa.is_relative_to(pb) or pb.is_relative_to(pa)
    except (OSError, RuntimeError, ValueError):
        return False


def _strict_path_ancestor(ancestor: str, child: str) -> bool:
    if not ancestor or not child or _is_remote(ancestor) != _is_remote(child):
        return False
    if _is_remote(ancestor):
        base_remote, _, base_path = normalize_remote_path(ancestor).partition(":")
        leaf_remote, _, leaf_path = normalize_remote_path(child).partition(":")
        base = f"{base_remote.casefold()}:{base_path}".rstrip("/")
        leaf = f"{leaf_remote.casefold()}:{leaf_path}".rstrip("/")
        return leaf != base and leaf.startswith(
            base + ("" if base.endswith(":") else "/")
        )
    try:
        base, leaf = (
            Path(ancestor).expanduser().resolve(),
            Path(child).expanduser().resolve(),
        )
        return base != leaf and leaf.is_relative_to(base)
    except (OSError, RuntimeError, ValueError):
        return False


def _valid_cron(expression: str) -> bool:
    """Only accept the five-field minute-based format used by the systemd timer."""
    return valid_minute_schedule(expression)


def _valid_probe(value: str) -> bool:
    """host:port bzw. [IPv6]:port mit Port 1..65535."""
    match = _PROBE_RE.fullmatch(value)
    if not match or not 1 <= int(match["port"]) <= 65535:
        return False
    if match["v6"]:
        try:
            ipaddress.IPv6Address(match["v6"])
        except ValueError:
            return False
        return True
    host = match["host"]
    return len(host) <= 253 and bool(_HOSTNAME_RE.fullmatch(host))


def _versions_lifecycle(raw: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    """Klemmt einen versions_lifecycle-Block; fehlende Felder erben von ``base``."""
    out: dict[str, Any] = {
        "enabled": _boolean(
            raw.get("enabled", base["enabled"]), default=base["enabled"]
        )
    }
    for key, maximum in (
        ("keep_daily", 365),
        ("keep_weekly", 104),
        ("keep_monthly", 120),
    ):
        out[key] = int(
            _number(
                raw.get(key, base[key]),
                default=base[key],
                minimum=0,
                maximum=maximum,
                integer=True,
            )
        )
    return out


def validate_config(data: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    if not isinstance(data, dict):
        raise ConfigValidationError(["Config-Root muss ein Mapping sein"])

    cfg = copy.deepcopy(data)
    errors: list[str] = []
    warnings: list[str] = []
    try:
        schema_version = int(cfg.get("schema_version", 1) or 1)
    except (TypeError, ValueError):
        schema_version = 0
    if schema_version < 1 or schema_version > CONFIG_SCHEMA_VERSION:
        errors.append(
            f"schema_version {schema_version} wird nicht unterstützt "
            f"(erwartet 1 bis {CONFIG_SCHEMA_VERSION})"
        )
    cfg["schema_version"] = CONFIG_SCHEMA_VERSION

    web = cfg.setdefault("web", {})
    if not isinstance(web, dict):
        errors.append("web muss ein Mapping sein")
        web = cfg["web"] = {}
    username = str(web.get("username") or "admin").strip()
    if not username or len(username) > 128 or any(c in username for c in "\r\n\x00"):
        errors.append("web.username ist ungültig")
    web["username"] = username or "admin"
    secret_key = str(web.get("secret_key") or "")
    try:
        secret_error = session_secret_strength_error(secret_key)
    except UnicodeError:
        secret_error = "web.secret_key enthält ungültigen Unicode-Text"
    if secret_error:
        errors.append(secret_error)
    web["secret_key"] = secret_key
    secure_cookie = web.get("secure_cookie", "auto")
    if secure_cookie is None:
        secure_cookie = "auto"
    if isinstance(secure_cookie, str) and secure_cookie.strip().lower() == "auto":
        web["secure_cookie"] = "auto"
    else:
        if not isinstance(secure_cookie, bool) and str(
            secure_cookie
        ).strip().lower() not in {
            "1",
            "0",
            "true",
            "false",
            "yes",
            "no",
            "on",
            "off",
            "ja",
            "nein",
        }:
            errors.append("web.secure_cookie muss true, false oder auto sein")
        web["secure_cookie"] = _boolean(secure_cookie, default=False)
    web["session_version"] = int(
        _number(
            web.get("session_version", 1),
            default=1,
            minimum=1,
            maximum=2_147_483_647,
            integer=True,
        )
    )
    web["session_max_age_seconds"] = int(
        _number(
            web.get("session_max_age_seconds", 604800),
            default=604800,
            minimum=300,
            maximum=2_592_000,
            integer=True,
        )
    )
    raw_idle = web.get("session_idle_timeout_seconds", 0)
    if raw_idle in (None, "", 0, "0", False):
        web["session_idle_timeout_seconds"] = 0
    else:
        web["session_idle_timeout_seconds"] = int(
            _number(
                raw_idle,
                default=0,
                minimum=300,
                maximum=2_592_000,
                integer=True,
            )
        )
    web["login_window_seconds"] = int(
        _number(
            web.get("login_window_seconds", 300),
            default=300,
            minimum=60,
            maximum=86_400,
            integer=True,
        )
    )
    web["login_max_failures"] = int(
        _number(
            web.get("login_max_failures", 10),
            default=10,
            minimum=3,
            maximum=100,
            integer=True,
        )
    )
    web["login_lock_seconds"] = int(
        _number(
            web.get("login_lock_seconds", 900),
            default=900,
            minimum=60,
            maximum=86_400,
            integer=True,
        )
    )
    web["hsts_seconds"] = int(
        _number(
            web.get("hsts_seconds", 0),
            default=0,
            minimum=0,
            maximum=63_072_000,
            integer=True,
        )
    )
    try:
        allowed_hosts = _normalize_string_list(
            web.get("allowed_hosts", ["localhost", "127.0.0.1", "::1"])
        )
    except ValueError:
        errors.append("web.allowed_hosts muss Text oder Liste sein")
        allowed_hosts = ["localhost", "127.0.0.1", "::1"]
    clean_hosts: list[str] = []
    for host in allowed_hosts:
        if len(host) > 255 or any(ch in host for ch in ("/", "\\", "\x00", "\r", "\n")):
            errors.append(f"Ungültiger Host in web.allowed_hosts: {host}")
        else:
            clean_hosts.append(host.casefold())
    web["allowed_hosts"] = list(
        dict.fromkeys(clean_hosts or ["localhost", "127.0.0.1", "::1"])
    )
    webauthn_rp_id = str(web.get("webauthn_rp_id") or "").strip().casefold()
    webauthn_origin = str(web.get("webauthn_origin") or "").strip().rstrip("/")
    if bool(webauthn_rp_id) != bool(webauthn_origin):
        errors.append(
            "web.webauthn_rp_id und web.webauthn_origin müssen gemeinsam gesetzt werden"
        )
    if webauthn_rp_id:
        if web["secure_cookie"] is not True:
            errors.append(
                "web.secure_cookie muss für Passkeys und Sicherheitsschlüssel true sein"
            )
        if (
            len(webauthn_rp_id) > 253
            or ":" in webauthn_rp_id
            or "/" in webauthn_rp_id
            or not re.fullmatch(r"[a-z0-9.-]+", webauthn_rp_id)
        ):
            errors.append(
                "web.webauthn_rp_id muss ein DNS-Name ohne Schema oder Port sein"
            )
        try:
            parsed_origin = urlsplit(webauthn_origin)
        except ValueError:
            parsed_origin = None
        origin_host = (
            str(parsed_origin.hostname or "").casefold() if parsed_origin else ""
        )
        if (
            parsed_origin is None
            or not origin_host
            or parsed_origin.username is not None
            or parsed_origin.password is not None
            or parsed_origin.path not in {"", "/"}
            or parsed_origin.query
            or parsed_origin.fragment
            or parsed_origin.scheme
            not in ({"http", "https"} if origin_host == "localhost" else {"https"})
        ):
            errors.append(
                "web.webauthn_origin muss eine HTTPS-Origin ohne Pfad sein "
                "(HTTP ist nur für localhost erlaubt)"
            )
        elif not (
            origin_host == webauthn_rp_id or origin_host.endswith("." + webauthn_rp_id)
        ):
            errors.append("web.webauthn_rp_id muss die Domain der WebAuthn-Origin sein")
    web["webauthn_rp_id"] = webauthn_rp_id
    web["webauthn_origin"] = webauthn_origin
    try:
        trusted_proxy_ips = _normalize_string_list(web.get("trusted_proxy_ips", []))
    except ValueError:
        errors.append("web.trusted_proxy_ips muss Text oder Liste sein")
        trusted_proxy_ips = []
    clean_proxies: list[str] = []
    for value in trusted_proxy_ips:
        try:
            clean_proxies.append(str(ipaddress.ip_network(value, strict=False)))
        except ValueError:
            errors.append(f"Ungültiges CIDR in web.trusted_proxy_ips: {value}")
    web["trusted_proxy_ips"] = list(dict.fromkeys(clean_proxies))
    roots = web.get(
        "local_browse_roots", ["/mnt", "/media", "/srv", "/opt/rclone-sync/data"]
    )
    try:
        roots = _normalize_string_list(roots)
    except ValueError:
        errors.append("web.local_browse_roots muss Text oder Liste sein")
        roots = []
    clean_roots: list[str] = []
    for root in roots:
        try:
            root = _clean_path(root)
            if not _is_absolute_local(root):
                errors.append(f"Browser-Root muss absolut sein: {root}")
            else:
                clean_roots.append(root.rstrip("/") or "/")
        except ValueError as exc:
            errors.append(f"Browser-Root {exc}")
    web["local_browse_roots"] = list(dict.fromkeys(clean_roots))

    hidden_raw = web.get("hidden_remote_paths", list(DEFAULT_HIDDEN_REMOTE_PATHS))
    try:
        hidden_list = _normalize_string_list(hidden_raw)
    except ValueError:
        errors.append("web.hidden_remote_paths muss Text oder Liste sein")
        hidden_list = list(DEFAULT_HIDDEN_REMOTE_PATHS)
    clean_hidden: list[str] = []
    for entry in hidden_list:
        if ":" not in entry:
            errors.append(
                f"web.hidden_remote_paths braucht 'remote:pfad', nicht {entry!r}"
            )
            continue
        clean_hidden.append(normalize_remote_path(entry))
    web["hidden_remote_paths"] = list(dict.fromkeys(clean_hidden))
    hidden_remote_paths = normalize_hidden_remote_paths(web["hidden_remote_paths"])

    paths = cfg.setdefault("paths", {})
    if not isinstance(paths, dict):
        errors.append("paths muss ein Mapping sein")
        paths = cfg["paths"] = {}
    for key, default in (
        ("data_dir", "/opt/rclone-sync/data"),
        ("logs_dir", "/opt/rclone-sync/logs"),
        ("temp_dir", "/opt/rclone-sync/temp"),
        ("recovery_dir", "/opt/rclone-sync/data/recovery"),
        ("recovery_snapshots_dir", "/opt/rclone-sync/data/recovery-snapshots"),
        ("device_vault_dir", "/opt/rclone-sync/data/device-vault"),
    ):
        try:
            if key in {"recovery_dir", "recovery_snapshots_dir"}:
                default = (
                    Path(str(paths.get("data_dir") or "/opt/rclone-sync/data"))
                    / ("recovery" if key == "recovery_dir" else "recovery-snapshots")
                ).as_posix()
            value = _clean_path(paths.get(key, default)) or default
            if not _is_absolute_local(value):
                errors.append(f"paths.{key} muss absolut sein")
            paths[key] = value
        except ValueError as exc:
            errors.append(f"paths.{key} {exc}")
    if "hooks_dir" in paths and paths.get("hooks_dir") not in (None, ""):
        try:
            hooks_dir_val = _clean_path(paths.get("hooks_dir"))
            normalized_hooks_dir = hooks_dir_val.rstrip("/") or "/"
            if normalized_hooks_dir != "/etc/rclone-sync/hooks.d":
                errors.append(
                    "paths.hooks_dir darf nicht überschrieben werden "
                    "(nur /etc/rclone-sync/hooks.d erlaubt)"
                )
            paths["hooks_dir"] = "/etc/rclone-sync/hooks.d"
        except ValueError as exc:
            errors.append(f"paths.hooks_dir {exc}")
    elif "hooks_dir" in paths:
        paths["hooks_dir"] = "/etc/rclone-sync/hooks.d"

    backup = cfg.setdefault("backup", {})
    if not isinstance(backup, dict):
        errors.append("backup muss ein Mapping sein")
        backup = cfg["backup"] = {}
    backup["enabled"] = _boolean(backup.get("enabled", True), default=True)
    backup["recovery_staging_max_mb"] = int(
        _number(
            backup.get("recovery_staging_max_mb", 51_200),
            default=51_200,
            minimum=1,
            maximum=1_048_576,
            integer=True,
        )
    )
    backup["recovery_snapshot_retention_days"] = int(
        _number(
            backup.get("recovery_snapshot_retention_days", 90),
            default=90,
            minimum=1,
            maximum=3650,
            integer=True,
        )
    )
    jobs_were_explicit = "jobs" in backup
    backup["max_parallel"] = int(
        _number(
            backup.get("max_parallel", 2),
            default=2,
            minimum=1,
            maximum=16,
            integer=True,
        )
    )
    backup["timeout_hours"] = float(
        _number(backup.get("timeout_hours", 4), default=4, minimum=0.1, maximum=168)
    )
    backup["max_runtime_hours"] = float(
        _number(
            backup.get("max_runtime_hours", 0),
            default=0,
            minimum=0,
            maximum=720,
        )
    )
    backup["collect_pre_post_stats"] = _boolean(
        backup.get("collect_pre_post_stats", False)
    )
    backup["auto_resync"] = _boolean(backup.get("auto_resync", False))
    backup["auto_resync_first_run"] = _boolean(
        backup.get("auto_resync_first_run", True), default=True
    )
    backup["recover"] = _boolean(backup.get("recover", True), default=True)
    backup["resilient"] = _boolean(backup.get("resilient", True), default=True)
    backup["allow_unsafe_rclone_args"] = _boolean(
        backup.get("allow_unsafe_rclone_args", False)
    )
    backup["allow_external_filter_files"] = _boolean(
        backup.get("allow_external_filter_files", False)
    )
    backup["require_delete_confirmation"] = _boolean(
        backup.get("require_delete_confirmation", True), default=True
    )
    backup["require_max_delete_for_sync"] = _boolean(
        backup.get("require_max_delete_for_sync", True), default=True
    )
    max_lock = str(backup.get("max_lock") or "2m").strip()
    if not _DURATION_RE.match(max_lock):
        errors.append("backup.max_lock ist ungültig")
    backup["max_lock"] = max_lock
    conflict = str(backup.get("conflict_resolve") or "auto").strip().lower()
    if conflict not in {
        "auto",
        "newer",
        "older",
        "larger",
        "smaller",
        "path1",
        "path2",
        "none",
    }:
        errors.append("backup.conflict_resolve ist ungültig")
        conflict = "auto"
    backup["conflict_resolve"] = conflict
    backup["run_on_first_tick"] = _boolean(backup.get("run_on_first_tick", False))
    backup["scheduler_retry_minutes"] = int(
        _number(
            backup.get("scheduler_retry_minutes", 60),
            default=60,
            minimum=1,
            maximum=10080,
            integer=True,
        )
    )
    backup["scheduler_grace_minutes"] = int(
        _number(
            backup.get("scheduler_grace_minutes", 15),
            default=15,
            minimum=1,
            maximum=1440,
            integer=True,
        )
    )
    overdue_alerts = backup.get("overdue_alerts")
    if not isinstance(overdue_alerts, dict):
        overdue_alerts = {}
    backup["overdue_alerts"] = {
        "enabled": _boolean(overdue_alerts.get("enabled", True)),
        "repeat_hours": int(
            _number(
                overdue_alerts.get("repeat_hours", 24),
                default=24,
                minimum=1,
                maximum=720,
                integer=True,
            )
        ),
    }
    anomaly_guard = backup.get("anomaly_guard")
    if not isinstance(anomaly_guard, dict):
        anomaly_guard = {}
    backup["anomaly_guard"] = {
        "enabled": _boolean(anomaly_guard.get("enabled", True), default=True),
        "file_drop_percent": float(
            _number(
                anomaly_guard.get("file_drop_percent", 35),
                default=35,
                minimum=5,
                maximum=100,
            )
        ),
        "size_drop_percent": float(
            _number(
                anomaly_guard.get("size_drop_percent", 35),
                default=35,
                minimum=5,
                maximum=100,
            )
        ),
        "min_baseline_files": int(
            _number(
                anomaly_guard.get("min_baseline_files", 100),
                default=100,
                minimum=1,
                maximum=10_000_000,
                integer=True,
            )
        ),
        "measurement_timeout_seconds": int(
            _number(
                anomaly_guard.get("measurement_timeout_seconds", 180),
                default=180,
                minimum=10,
                maximum=900,
                integer=True,
            )
        ),
    }
    restore_test = backup.get("restore_test")
    if not isinstance(restore_test, dict):
        restore_test = {}
    restore_schedule = str(restore_test.get("schedule") or "manual").strip()
    if (
        restore_schedule
        and restore_schedule.lower() not in _DISABLED_SCHEDULES
        and not _valid_cron(restore_schedule)
    ):
        errors.append(f"backup.restore_test.schedule ist ungültig: {restore_schedule}")
    backup["restore_test"] = {
        "enabled": _boolean(restore_test.get("enabled", False)),
        "schedule": restore_schedule or "manual",
        "sample_files": int(
            _number(
                restore_test.get("sample_files", 20),
                default=20,
                minimum=1,
                maximum=500,
                integer=True,
            )
        ),
        "max_total_mb": int(
            _number(
                restore_test.get("max_total_mb", 256),
                default=256,
                minimum=1,
                maximum=51_200,
                integer=True,
            )
        ),
        "max_scan_files": int(
            _number(
                restore_test.get("max_scan_files", 20_000),
                default=20_000,
                minimum=100,
                maximum=1_000_000,
                integer=True,
            )
        ),
    }
    versions_lifecycle = backup.get("versions_lifecycle")
    if not isinstance(versions_lifecycle, dict):
        versions_lifecycle = {}
    backup["versions_lifecycle"] = _versions_lifecycle(
        versions_lifecycle,
        {"enabled": False, "keep_daily": 7, "keep_weekly": 4, "keep_monthly": 12},
    )
    ransomware_guard = backup.get("ransomware_guard")
    if ransomware_guard is not None and not isinstance(ransomware_guard, dict):
        errors.append("backup.ransomware_guard muss ein Mapping sein")
        ransomware_guard = {}
    if isinstance(ransomware_guard, dict):
        try:
            raw_exts = _normalize_string_list(
                ransomware_guard.get("suspect_extensions")
            )
        except ValueError:
            errors.append(
                "backup.ransomware_guard.suspect_extensions muss Text oder Liste sein"
            )
            raw_exts = []
        norm_exts = [
            (ext.lower() if ext.startswith(".") else f".{ext.lower()}")
            for ext in raw_exts
            if ext.strip()
        ]
        from .ransomware_guard import DEFAULT_SUSPECT_EXTENSIONS

        backup["ransomware_guard"] = {
            "enabled": _boolean(ransomware_guard.get("enabled", True), default=True),
            "suspect_extensions": norm_exts or list(DEFAULT_SUSPECT_EXTENSIONS),
            "max_suspect_files": int(
                _number(
                    ransomware_guard.get("max_suspect_files", 1),
                    default=1,
                    minimum=1,
                    maximum=10_000,
                    integer=True,
                )
            ),
            "max_scan_entries": int(
                _number(
                    ransomware_guard.get("max_scan_entries", 50_000),
                    default=50_000,
                    minimum=1,
                    maximum=10_000_000,
                    integer=True,
                )
            ),
            "auto_lockdown": _boolean(
                ransomware_guard.get("auto_lockdown", False), default=False
            ),
        }
    transfer_budget = backup.get("transfer_budget")
    if transfer_budget is not None and not isinstance(transfer_budget, dict):
        errors.append("backup.transfer_budget muss ein Mapping sein")
        transfer_budget = {}
    if isinstance(transfer_budget, dict):
        backup["transfer_budget"] = {
            "enabled": _boolean(transfer_budget.get("enabled", False), default=False),
            "monthly_egress_gb": int(
                _number(
                    transfer_budget.get("monthly_egress_gb", 0),
                    default=0,
                    minimum=0,
                    maximum=1_000_000,
                    integer=True,
                )
            ),
            "monthly_upload_gb": int(
                _number(
                    transfer_budget.get("monthly_upload_gb", 0),
                    default=0,
                    minimum=0,
                    maximum=1_000_000,
                    integer=True,
                )
            ),
            "warn_percent": int(
                _number(
                    transfer_budget.get("warn_percent", 80),
                    default=80,
                    minimum=10,
                    maximum=100,
                    integer=True,
                )
            ),
            "throttle_optional_jobs": _boolean(
                transfer_budget.get("throttle_optional_jobs", True), default=True
            ),
        }
    bitrot_scrub = backup.get("bitrot_scrub")
    if not isinstance(bitrot_scrub, dict):
        bitrot_scrub = {}
    bitrot_schedule = str(bitrot_scrub.get("schedule") or "0 4 * * *").strip()
    if bitrot_schedule.lower() not in _DISABLED_SCHEDULES and not _valid_cron(
        bitrot_schedule
    ):
        errors.append(f"backup.bitrot_scrub.schedule ist ungültig: {bitrot_schedule}")
    backup["bitrot_scrub"] = {
        "enabled": _boolean(bitrot_scrub.get("enabled", False)),
        "schedule": bitrot_schedule,
        **{
            key: int(
                _number(
                    bitrot_scrub.get(key, default),
                    default=default,
                    minimum=low,
                    maximum=high,
                    integer=True,
                )
            )
            for key, default, low, high in (
                ("sample_percent", 2, 1, 100),
                ("max_files", 200, 1, 5000),
                ("max_total_mb", 256, 1, 10_240),
                ("max_scan_files", 20_000, 100, 1_000_000),
                ("rotation_days", 30, 1, 365),
            )
        },
    }
    try:
        vpn_probes = _normalize_string_list(backup.get("vpn_probes"))
    except ValueError:
        errors.append("backup.vpn_probes muss Text oder Liste sein")
        vpn_probes = []
    if len(vpn_probes) > _MAX_VPN_PROBES:
        errors.append(
            f"backup.vpn_probes darf höchstens {_MAX_VPN_PROBES} Einträge enthalten"
        )
        vpn_probes = vpn_probes[:_MAX_VPN_PROBES]
    for index, probe in enumerate(vpn_probes):
        if not _valid_probe(probe):
            errors.append(
                f"backup.vpn_probes[{index}] ist ungültig (host:port erwartet)"
            )
    backup["vpn_probes"] = vpn_probes
    timezone = str(backup.get("timezone") or "Europe/Berlin").strip()
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(timezone)
    except Exception:
        errors.append(f"backup.timezone ist ungültig: {timezone}")
    backup["timezone"] = timezone

    default_schedule = str(backup.get("default_schedule") or "manual").strip()
    if default_schedule.lower() not in _DISABLED_SCHEDULES and not _valid_cron(
        default_schedule
    ):
        errors.append(f"backup.default_schedule ist ungültig: {default_schedule}")
    backup["default_schedule"] = default_schedule

    tuning = backup.setdefault("tuning", {})
    if not isinstance(tuning, dict):
        errors.append("backup.tuning muss ein Mapping sein")
        tuning = backup["tuning"] = {}
    stats_interval = str(tuning.get("stats_interval") or "10s").strip()
    if not _DURATION_RE.match(stats_interval):
        errors.append("backup.tuning.stats_interval ist ungültig")
    tuning["stats_interval"] = stats_interval
    for key, low, high in (
        ("transfers", 1, 128),
        ("checkers", 1, 256),
        ("retries", 0, 100),
        ("low_level_retries", 0, 1000),
        ("max_delete", -1, 10_000_000),
    ):
        if tuning.get(key) not in (None, ""):
            try:
                tuning[key] = int(
                    _number(
                        tuning[key],
                        default=low,
                        minimum=low,
                        maximum=high,
                        integer=True,
                    )
                )
            except Exception:
                errors.append(f"backup.tuning.{key} ist ungültig")

    try:
        backup["rclone_args"] = _normalize_string_list(backup.get("rclone_args"))
        validate_rclone_args(
            backup["rclone_args"], allow_unsafe=backup["allow_unsafe_rclone_args"]
        )
    except (ValueError, UnsafeRcloneArgument) as exc:
        errors.append(f"backup.rclone_args {exc}")

    for key in ("backup_dir", "backup_dir1", "backup_dir2"):
        spec = str(backup.get(key) or "").strip()
        if any(ch in spec for ch in ("\x00", "\r", "\n")):
            errors.append(f"backup.{key} enthält unzulässige Zeichen")
            spec = ""
        elif _has_parent_segment(spec):
            errors.append(f"backup.{key} darf kein '..' enthalten")
            spec = ""
        backup[key] = spec

    filter_file = str(backup.get("filter_file") or "").strip()
    if filter_file:
        try:
            clean_filter_file = _clean_path(filter_file)
            filter_path = Path(clean_filter_file).expanduser()
            if not _is_absolute_local(clean_filter_file):
                errors.append("backup.filter_file muss absolut sein")
            elif not backup["allow_external_filter_files"]:
                data_root = (
                    Path(str(paths.get("data_dir") or "/opt/rclone-sync/data"))
                    .expanduser()
                    .resolve()
                )
                resolved = filter_path.resolve()
                if resolved != data_root and not resolved.is_relative_to(data_root):
                    errors.append(
                        "backup.filter_file muss innerhalb paths.data_dir liegen"
                    )
        except (ValueError, OSError, RuntimeError) as exc:
            errors.append(f"backup.filter_file ist ungültig: {exc}")
    backup["filter_file"] = filter_file

    pairs = backup.get("pairs") or []
    if not isinstance(pairs, list):
        errors.append("backup.pairs muss eine Liste sein")
        pairs = []
    elif len(pairs) > _MAX_PAIRS:
        errors.append(f"backup.pairs darf höchstens {_MAX_PAIRS} Einträge enthalten")
        pairs = pairs[:_MAX_PAIRS]
    # Vor dem Entfernen der Legacy-Zeitpläne ableiten. Der Helper nutzt dieselbe
    # deterministische Datenweg-ID wie die Normalisierung weiter unten.
    migrated_legacy_jobs = legacy_job_definitions({**backup, "pairs": pairs})
    normalized_pairs: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    seen_pair_ids: set[str] = set()
    for idx, raw in enumerate(pairs):
        label = f"backup.pairs[{idx}]"
        if not isinstance(raw, dict):
            errors.append(f"{label} muss ein Mapping sein")
            continue
        pair = copy.deepcopy(raw)
        name = str(pair.get("name") or "").strip()
        if not _NAME_RE.match(name):
            errors.append(f"{label}.name fehlt oder ist ungültig")
        elif "," in name or name.casefold().startswith("pbs:"):
            errors.append(
                f"{label}.name darf weder Kommas enthalten noch mit 'pbs:' beginnen"
            )
        folded = name.casefold()
        if folded in seen_names:
            errors.append(f"Doppelter Pair-Name: {name}")
        seen_names.add(folded)
        pair["name"] = name
        pair["enabled"] = _boolean(pair.get("enabled", True), default=True)
        pair["recovery_snapshots"] = _boolean(
            pair.get("recovery_snapshots", False), default=False
        )
        pair["recovery_snapshot_max_mb"] = int(
            _number(
                pair.get("recovery_snapshot_max_mb", 5120),
                default=5120,
                minimum=1,
                maximum=51_200,
                integer=True,
            )
        )

        legacy_options = pair.pop("options", None)
        if legacy_options not in (None, {}):
            errors.append(
                f"{label}.options wird nicht mehr unterstützt; "
                "Werte müssen als explizite Pair-Felder konfiguriert werden"
            )

        try:
            remote = _clean_path(pair.get("remote"))
            local = _clean_path(pair.get("local"))
        except ValueError as exc:
            errors.append(f"{label} Pfad {exc}")
            remote = local = ""
        if not _is_remote(remote) and not _is_absolute_local(remote):
            errors.append(
                f"{label}.remote muss ein rclone-Pfad (remote:/ordner) "
                "oder ein absoluter lokaler Pfad sein"
            )
        if not local:
            errors.append(f"{label}.local fehlt")
        elif not _is_remote(local) and not _is_absolute_local(local):
            errors.append(f"{label}.local muss absolut sein")
        if remote and local and remote.rstrip("/") == local.rstrip("/"):
            errors.append(f"{label}: Quelle und Ziel sind identisch")
        elif (
            _is_absolute_local(remote)
            and _is_absolute_local(local)
            and _paths_overlap(remote, local)
        ):
            errors.append(
                f"{label}: Lokale Pfade dürfen nicht ineinander liegen (Endlos-Kopien)"
            )
        pair["remote"] = remote
        pair["local"] = local

        direction = str(pair.get("direction") or "bisync").lower().strip()
        if direction not in {"bisync", "pull", "push"}:
            errors.append(f"{label}.direction ist ungültig")
            direction = "bisync"
        mode = (
            str(pair.get("mode") or ("bisync" if direction == "bisync" else "copy"))
            .lower()
            .strip()
        )
        if direction == "bisync":
            mode = "bisync"
        elif mode not in {"copy", "sync"}:
            errors.append(f"{label}.mode ist ungültig")
            mode = "copy"
        pair["direction"] = direction
        pair["mode"] = mode

        airgap_device = str(pair.get("airgap_device") or "").strip()
        if airgap_device and (
            not airgap_device.startswith("/dev/")
            or len(airgap_device) > 256
            or ".." in airgap_device.split("/")
            or any(
                ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in airgap_device
            )
        ):
            errors.append(f"{label}.airgap_device ist ungültig")
            airgap_device = ""
        pair["airgap_device"] = airgap_device
        pair["zfs_snapshot"] = _boolean(pair.get("zfs_snapshot", False))
        pair["sqlite_backup"] = _boolean(pair.get("sqlite_backup", False))
        if pair["sqlite_backup"]:
            if direction not in {"push", "bisync"}:
                errors.append(
                    f"{label}.sqlite_backup ist nur bei direction: push oder bisync möglich"
                )
            elif not _is_absolute_local(local):
                errors.append(
                    f"{label}.sqlite_backup erfordert einen lokalen Quellpfad in local"
                )
        canary_file = str(pair.get("canary_file") or "").strip()
        if canary_file:
            from .ransomware_guard import validate_canary_filename

            try:
                canary_file = validate_canary_filename(canary_file)
            except ValueError as exc:
                errors.append(f"{label}.canary_file {exc}")
                canary_file = ""
        pair["canary_file"] = canary_file
        canary_sha256 = str(pair.get("canary_sha256") or "").strip().lower()
        if canary_sha256 and (
            len(canary_sha256) != 64
            or any(c not in "0123456789abcdef" for c in canary_sha256)
        ):
            errors.append(
                f"{label}.canary_sha256 muss ein 64-stelliger SHA-256-Hexwert sein"
            )
            canary_sha256 = ""
        pair["canary_sha256"] = canary_sha256
        if pair.get("ransomware_guard") is not None:
            if not isinstance(pair["ransomware_guard"], dict):
                errors.append(f"{label}.ransomware_guard muss ein Mapping sein")
                del pair["ransomware_guard"]
            else:
                pg = pair["ransomware_guard"]
                pair["ransomware_guard"] = {
                    "enabled": _boolean(pg.get("enabled", True), default=True),
                    "max_suspect_files": int(
                        _number(
                            pg.get("max_suspect_files", 1),
                            default=1,
                            minimum=1,
                            maximum=10_000,
                            integer=True,
                        )
                    ),
                    "auto_lockdown": _boolean(
                        pg.get("auto_lockdown", False), default=False
                    ),
                }
                if "max_scan_entries" in pg:
                    pair["ransomware_guard"]["max_scan_entries"] = int(
                        _number(
                            pg["max_scan_entries"],
                            default=50_000,
                            minimum=1,
                            maximum=10_000_000,
                            integer=True,
                        )
                    )
        if pair["zfs_snapshot"] and direction != "push":
            errors.append(f"{label}.zfs_snapshot ist nur bei direction: push möglich")
        try:
            raw_tags = _normalize_string_list(pair.get("tags"))
        except ValueError:
            errors.append(f"{label}.tags: muss Text oder Liste sein")
            raw_tags = []
        tags = list(dict.fromkeys(tag.lower() for tag in raw_tags))
        for tag in tags:
            if not _TAG_RE.fullmatch(tag):
                errors.append(
                    f"{label}.tags: ungültiger Tag {tag!r} (a-z, 0-9, _ und -, "
                    "1 bis 24 Zeichen, nicht mit _ oder - beginnend)"
                )
        if len(tags) > _MAX_TAGS:
            errors.append(f"{label}.tags: höchstens {_MAX_TAGS} Tags erlaubt")
            tags = tags[:_MAX_TAGS]
        pair["tags"] = tags
        if pair.get("versions_lifecycle") is not None:
            if isinstance(pair["versions_lifecycle"], dict):
                pair["versions_lifecycle"] = _versions_lifecycle(
                    pair["versions_lifecycle"], backup["versions_lifecycle"]
                )
            else:
                errors.append(f"{label}.versions_lifecycle muss ein Mapping sein")
                del pair["versions_lifecycle"]

        # Optionaler physischer/logischer Ausfallbereich für Remote-Ziele.
        # ``location_id`` bleibt als kompatibler Alias erhalten; die
        # Kopien-Matrix akzeptiert beide Namen. Ohne explizite Angabe kann sie
        # bei Remotes nur den rclone-Remote-Namen als Näherung verwenden.
        explicit_domains: dict[str, str] = {}
        for domain_key in ("failure_domain", "location_id"):
            if domain_key not in pair:
                continue
            domain_value = str(pair.get(domain_key) or "").strip()
            if len(domain_value) > 128 or any(
                ord(character) < 32 for character in domain_value
            ):
                errors.append(
                    f"{label}.{domain_key} muss eine druckbare Kennung mit "
                    "höchstens 128 Zeichen sein"
                )
                domain_value = ""
            pair[domain_key] = domain_value
            if domain_value:
                explicit_domains[domain_key] = domain_value
        if (
            len(explicit_domains) == 2
            and explicit_domains["failure_domain"].casefold()
            != explicit_domains["location_id"].casefold()
        ):
            errors.append(
                f"{label}.failure_domain und {label}.location_id widersprechen sich"
            )

        # Versionsablage: --backup-dir bewahrt überschriebene und gelöschte
        # Dateien auf. Ohne sie repliziert ein sync/bisync eine Verschlüsselung
        # oder Massenlöschung an der Quelle binnen eines Laufs zum Ziel — der
        # Löschschutz greift dabei nicht, weil Dateien ersetzt statt gelöscht
        # werden.
        destructive = mode == "sync" or direction == "bisync"
        for key in ("backup_dir", "backup_dir1", "backup_dir2"):
            pair_spec = str(pair.get(key) or "").strip()
            spec = pair_spec or str(backup.get(key) or "")
            if not spec:
                pair[key] = ""
                continue
            if any(ch in spec for ch in ("\x00", "\r", "\n")):
                errors.append(f"{label}.{key} enthält unzulässige Zeichen")
                spec = ""
            elif _has_parent_segment(spec):
                errors.append(f"{label}.{key} darf kein '..' enthalten")
                spec = ""
            else:
                # Nur absolute bzw. Remote-Angaben sind hier prüfbar; relative
                # werden erst zur Laufzeit an die Zielwurzel gehängt.
                probe = spec.replace("{date}", "0000-00-00T00-00-00")
                if _is_remote(probe) or _is_absolute_local(probe):
                    for endpoint, endpoint_label in (
                        (remote, "remote"),
                        (local, "local"),
                    ):
                        if endpoint and _paths_overlap(probe, endpoint):
                            errors.append(
                                f"{label}.{key} darf nicht mit {endpoint_label} "
                                "überlappen — rclone bricht sonst ab"
                            )
                            break
                elif destructive:
                    warnings.append(
                        f"{name}: {key} ist relativ und landet damit im Ziel selbst. "
                        "rclone lehnt überlappende Verzeichnisse ab — einen Pfad "
                        "neben dem Ziel angeben, z. B. "
                        f"{(remote or 'ziel').rstrip('/')}-versions/{{date}}."
                    )
            pair[key] = spec if pair_spec else ""
        if (
            destructive
            and pair["enabled"]
            and not any(
                pair.get(key) or backup.get(key)
                for key in ("backup_dir", "backup_dir1", "backup_dir2")
            )
        ):
            warnings.append(
                f"{name}: {'Bi-Sync' if direction == 'bisync' else 'Mirror (sync)'} "
                "ohne backup_dir — überschriebene und gelöschte Dateien sind sofort "
                "unwiederbringlich. Eine Versionsablage neben dem Ziel setzen."
            )

        pair_id = str(pair.get("id") or "").strip().lower()
        if not pair_id:
            identity = "\0".join(
                ("rclone", name.casefold(), remote, local, direction, mode)
            )
            pair_id = uuid.uuid5(uuid.NAMESPACE_URL, identity).hex
        elif not _STABLE_ID_RE.fullmatch(pair_id):
            errors.append(f"{label}.id ist ungültig")
        if pair_id in seen_pair_ids:
            errors.append(f"{label}.id ist doppelt")
        seen_pair_ids.add(pair_id)
        pair["id"] = pair_id

        schedule = str(pair.get("schedule") or "").strip()
        if (
            schedule
            and schedule.lower() not in _DISABLED_SCHEDULES
            and not _valid_cron(schedule)
        ):
            errors.append(f"{label}.schedule ist ungültig: {schedule}")
        # Zeitplanung gehört ausschließlich in backup.jobs.
        pair.pop("schedule", None)
        pair["min_local_files"] = int(
            _number(
                pair.get("min_local_files", 1),
                default=1,
                minimum=0,
                maximum=10_000_000,
                integer=True,
            )
        )
        pair["min_remote_files"] = int(
            _number(
                pair.get("min_remote_files", 0),
                default=0,
                minimum=0,
                maximum=10_000_000,
                integer=True,
            )
        )
        if (
            pair["enabled"]
            and hidden_remote_paths
            and is_hidden_remote_path(remote, hidden_remote_paths)
        ):
            warnings.append(
                f"{name}: Ziel liegt unter einem per web.hidden_remote_paths "
                "ausgeblendeten Remote-Pfad und ist im Browser nicht auswählbar."
            )
        pair["allow_empty_remote_target"] = _boolean(
            pair.get("allow_empty_remote_target", False)
        )
        if (
            pair["enabled"]
            and _is_absolute_local(remote)
            and direction in {"push", "bisync"}
            and pair["min_remote_files"] == 0
        ):
            if pair["allow_empty_remote_target"]:
                warnings.append(
                    f"{name}: lokales Ziel im remote-Feld ist per "
                    "allow_empty_remote_target ausdrücklich ohne Mount-Drop-Schutz."
                )
            else:
                pair["min_remote_files"] = 1
                warnings.append(
                    f"{name}: lokales Ziel im remote-Feld — min_remote_files auf 1 "
                    "gesetzt (Mount-Drop-Schutz). Für ein bewusst leeres Ziel "
                    "allow_empty_remote_target aktivieren."
                )
        pair["min_free_gb"] = float(
            _number(pair.get("min_free_gb", 0), default=0, minimum=0, maximum=1_000_000)
        )
        pair["max_success_age_hours"] = float(
            _number(
                pair.get("max_success_age_hours", 0),
                default=0,
                minimum=0,
                maximum=8760,
            )
        )
        pair["require_mountpoint"] = _boolean(pair.get("require_mountpoint", False))
        mountpoint = str(pair.get("mountpoint") or "").strip()
        if mountpoint:
            try:
                mountpoint = _clean_path(mountpoint)
                if not _is_absolute_local(mountpoint):
                    errors.append(f"{label}.mountpoint muss absolut sein")
                elif local and not _is_remote(local):
                    try:
                        local_resolved = Path(local).expanduser().resolve()
                        mount_resolved = Path(mountpoint).expanduser().resolve()
                        if (
                            local_resolved != mount_resolved
                            and not local_resolved.is_relative_to(mount_resolved)
                        ):
                            errors.append(
                                f"{label}.mountpoint muss den lokalen Pfad enthalten"
                            )
                    except (OSError, RuntimeError, ValueError) as exc:
                        errors.append(f"{label}.mountpoint ist nicht prüfbar: {exc}")
            except ValueError as exc:
                errors.append(f"{label}.mountpoint {exc}")
        pair["mountpoint"] = mountpoint
        pair["allow_delete"] = _boolean(pair.get("allow_delete", False))
        pair_guard = pair.get("anomaly_guard")
        if pair_guard is not None:
            if not isinstance(pair_guard, dict):
                errors.append(f"{label}.anomaly_guard muss ein Mapping sein")
                pair_guard = {}
            pair["anomaly_guard"] = {
                "enabled": _boolean(pair_guard.get("enabled", True), default=True),
                "file_drop_percent": float(
                    _number(
                        pair_guard.get(
                            "file_drop_percent",
                            backup["anomaly_guard"]["file_drop_percent"],
                        ),
                        default=backup["anomaly_guard"]["file_drop_percent"],
                        minimum=5,
                        maximum=100,
                    )
                ),
                "size_drop_percent": float(
                    _number(
                        pair_guard.get(
                            "size_drop_percent",
                            backup["anomaly_guard"]["size_drop_percent"],
                        ),
                        default=backup["anomaly_guard"]["size_drop_percent"],
                        minimum=5,
                        maximum=100,
                    )
                ),
                "min_baseline_files": int(
                    _number(
                        pair_guard.get(
                            "min_baseline_files",
                            backup["anomaly_guard"]["min_baseline_files"],
                        ),
                        default=backup["anomaly_guard"]["min_baseline_files"],
                        minimum=1,
                        maximum=10_000_000,
                        integer=True,
                    )
                ),
                "measurement_timeout_seconds": int(
                    _number(
                        pair_guard.get(
                            "measurement_timeout_seconds",
                            backup["anomaly_guard"]["measurement_timeout_seconds"],
                        ),
                        default=backup["anomaly_guard"]["measurement_timeout_seconds"],
                        minimum=10,
                        maximum=900,
                        integer=True,
                    )
                ),
            }
        sentinel = str(pair.get("sentinel_file") or "").strip()
        if sentinel:
            sentinel_path = Path(sentinel)
            if (
                _is_absolute_local(str(sentinel_path))
                or ".." in sentinel_path.parts
                or any(ch in sentinel for ch in ("\x00", "\r", "\n"))
            ):
                errors.append(
                    f"{label}.sentinel_file muss ein sicherer relativer Pfad sein"
                )
        pair["sentinel_file"] = sentinel
        if pair.get("max_delete") not in (None, ""):
            pair["max_delete"] = int(
                _number(
                    pair.get("max_delete"),
                    default=100,
                    minimum=-1,
                    maximum=10_000_000,
                    integer=True,
                )
            )
        for unsafe_key in ("ignore_errors", "allow_unsafe_flags"):
            if _boolean(pair.pop(unsafe_key, False)):
                errors.append(
                    f"{label}.{unsafe_key} ist nicht als strukturierte Pair-Option erlaubt"
                )
        for key, low, high in (
            ("transfers", 1, 128),
            ("checkers", 1, 256),
            ("retries", 0, 100),
            ("low_level_retries", 0, 1000),
            ("tpslimit", 0, 1_000_000),
            ("tpslimit_burst", 0, 1_000_000),
        ):
            if pair.get(key) not in (None, ""):
                pair[key] = int(
                    _number(
                        pair.get(key),
                        default=low,
                        minimum=low,
                        maximum=high,
                        integer=True,
                    )
                )
        for key in (
            "delete_excluded",
            "fast_list",
            "track_renames",
            "metadata",
            "create_empty_src_dirs",
            "ignore_existing",
            "drive_acknowledge_abuse",
        ):
            if key in pair:
                pair[key] = _boolean(pair.get(key))
        for key in (
            "max_transfer",
            "max_duration",
            "contimeout",
            "timeout",
            "bwlimit",
            "max_delete_size",
        ):
            if key in pair:
                value = str(pair.get(key) or "").strip()
                if len(value) > 64 or any(ch in value for ch in "\x00\r\n"):
                    errors.append(f"{label}.{key} ist ungültig")
                pair[key] = value
        if "log_level" in pair:
            log_level = str(pair.get("log_level") or "").strip().upper()
            if log_level not in {"DEBUG", "INFO", "NOTICE", "ERROR"}:
                errors.append(f"{label}.log_level ist ungültig")
            pair["log_level"] = log_level
        try:
            pair["rclone_args"] = _normalize_string_list(pair.get("rclone_args"))
            validate_rclone_args(
                pair["rclone_args"], allow_unsafe=backup["allow_unsafe_rclone_args"]
            )
        except (ValueError, UnsafeRcloneArgument) as exc:
            errors.append(f"{label}.rclone_args {exc}")

        for file_key in ("include_file", "exclude_file", "filter_file"):
            file_value = str(pair.get(file_key) or "").strip()
            if file_value:
                try:
                    clean_file_value = _clean_path(file_value)
                    candidate = Path(clean_file_value).expanduser()
                    if not _is_absolute_local(clean_file_value):
                        errors.append(f"{label}.{file_key} muss absolut sein")
                    elif not backup["allow_external_filter_files"]:
                        data_root = (
                            Path(str(paths.get("data_dir") or "/opt/rclone-sync/data"))
                            .expanduser()
                            .resolve()
                        )
                        resolved = candidate.resolve()
                        if resolved != data_root and not resolved.is_relative_to(
                            data_root
                        ):
                            errors.append(
                                f"{label}.{file_key} muss innerhalb paths.data_dir liegen"
                            )
                except (ValueError, OSError, RuntimeError) as exc:
                    errors.append(f"{label}.{file_key} ist ungültig: {exc}")
            pair[file_key] = file_value

        destructive = direction == "bisync" or (
            direction in {"pull", "push"} and mode == "sync"
        )
        if destructive and pair["enabled"]:
            if backup["require_delete_confirmation"] and not pair["allow_delete"]:
                warnings.append(
                    f"{name}: produktiver {mode} bleibt gesperrt, bis allow_delete aktiviert ist."
                )
            effective_max_delete = pair.get(
                "max_delete", (backup.get("tuning") or {}).get("max_delete")
            )
            if backup["require_max_delete_for_sync"] and effective_max_delete in (
                None,
                "",
                -1,
                "-1",
            ):
                warnings.append(
                    f"{name}: produktiver {mode} bleibt ohne begrenztes max_delete gesperrt."
                )
        for text_key in ("include", "exclude", "filter"):
            value = pair.get(text_key, "")
            if isinstance(value, list):
                value = "\n".join(str(item) for item in value)
            value = str(value or "")
            if len(value.encode("utf-8")) > 512 * 1024:
                errors.append(f"{label}.{text_key} ist zu groß")
            pair[text_key] = value
        for hook_key in ("pre_hook", "post_hook"):
            if hook_key in pair:
                from .hooks import validate_hook_name

                try:
                    pair[hook_key] = validate_hook_name(pair.get(hook_key))
                except ValueError as exc:
                    errors.append(f"{label}.{hook_key}: {exc}")
                    pair[hook_key] = ""
        normalized_pairs.append(pair)

    backup["pairs"] = normalized_pairs
    for recovery_key in ("recovery_dir", "recovery_snapshots_dir"):
        recovery_root = str(cfg["paths"].get(recovery_key) or "")
        for configured_pair in normalized_pairs:
            for endpoint_key in ("local", "remote"):
                endpoint = str(configured_pair.get(endpoint_key) or "")
                if _is_absolute_local(endpoint) and _paths_overlap(
                    recovery_root, endpoint
                ):
                    errors.append(
                        f"paths.{recovery_key} muss außerhalb aller lokalen Datenwege liegen"
                    )
        if _paths_overlap(
            recovery_root, str(cfg["paths"].get("device_vault_dir") or "")
        ):
            errors.append(
                f"paths.{recovery_key} darf sich nicht mit dem Geräte-Vault überschneiden"
            )
    if _paths_overlap(
        str(cfg["paths"].get("recovery_dir") or ""),
        str(cfg["paths"].get("recovery_snapshots_dir") or ""),
    ):
        errors.append(
            "Recovery-Staging und vollständige Stände dürfen sich nicht überschneiden"
        )

    raw_jobs = backup.get("jobs") if jobs_were_explicit else migrated_legacy_jobs
    if not isinstance(raw_jobs, list):
        errors.append("backup.jobs muss eine Liste sein")
        raw_jobs = []
    elif len(raw_jobs) > _MAX_JOBS:
        errors.append(f"backup.jobs darf höchstens {_MAX_JOBS} Einträge enthalten")
        raw_jobs = raw_jobs[:_MAX_JOBS]

    normalized_jobs: list[dict[str, Any]] = []
    seen_job_ids: set[str] = set()
    seen_job_names: set[str] = set()
    known_path_ids = {str(pair.get("id") or "") for pair in normalized_pairs}
    for index, raw_job in enumerate(raw_jobs):
        label = f"backup.jobs[{index}]"
        if not isinstance(raw_job, dict):
            errors.append(f"{label} muss ein Mapping sein")
            continue
        job = copy.deepcopy(raw_job)
        name = str(job.get("name") or "").strip()
        if not _NAME_RE.match(name):
            errors.append(f"{label}.name fehlt oder ist ungültig")
        folded_name = name.casefold()
        if folded_name in seen_job_names:
            errors.append(f"Doppelter Job-Name: {name}")
        seen_job_names.add(folded_name)

        raw_path_ids = job.get("data_path_ids")
        if not isinstance(raw_path_ids, list):
            errors.append(f"{label}.data_path_ids muss eine Liste sein")
            raw_path_ids = []
        path_ids = [str(value or "").strip().lower() for value in raw_path_ids]
        if not path_ids:
            errors.append(f"{label} muss mindestens einen Datenweg referenzieren")
        if len(set(path_ids)) != len(path_ids):
            errors.append(f"{label}.data_path_ids enthält Duplikate")
        unknown = [path_id for path_id in path_ids if path_id not in known_path_ids]
        if unknown:
            errors.append(
                f"{label}.data_path_ids enthält unbekannte IDs: {', '.join(unknown)}"
            )

        job_id = str(job.get("id") or "").strip().lower()
        if not job_id:
            job_id = stable_job_id(name, path_ids)
        elif not _STABLE_ID_RE.fullmatch(job_id):
            errors.append(f"{label}.id ist ungültig")
        if job_id in seen_job_ids:
            errors.append(f"{label}.id ist doppelt")
        seen_job_ids.add(job_id)

        schedule = str(job.get("schedule") or "manual").strip() or "manual"
        if schedule.casefold() not in _DISABLED_SCHEDULES and not _valid_cron(schedule):
            errors.append(f"{label}.schedule ist ungültig: {schedule}")
        execution_mode = str(job.get("execution_mode") or "sequential").casefold()
        if execution_mode not in {"sequential", "parallel"}:
            errors.append(f"{label}.execution_mode ist ungültig")
            execution_mode = "sequential"
        max_parallel = int(
            _number(
                job.get("max_parallel", 1),
                default=1,
                minimum=1,
                maximum=16,
                integer=True,
            )
        )
        if execution_mode == "sequential":
            max_parallel = 1
        retry_minutes = int(
            _number(
                job.get("retry_minutes", backup["scheduler_retry_minutes"]),
                default=backup["scheduler_retry_minutes"],
                minimum=1,
                maximum=10080,
                integer=True,
            )
        )
        normalized_jobs.append(
            {
                "id": job_id,
                "name": name,
                "enabled": _boolean(job.get("enabled", True), default=True),
                "data_path_ids": path_ids,
                "schedule": schedule,
                "execution_mode": execution_mode,
                "max_parallel": max_parallel,
                "retry_minutes": retry_minutes,
            }
        )
    backup["jobs"] = normalized_jobs
    for vault_pair in normalized_pairs:
        vault_target = str(
            vault_pair.get(
                "local" if vault_pair.get("direction") == "pull" else "remote"
            )
            or ""
        )
        for other in normalized_pairs:
            if other is vault_pair:
                continue
            if any(
                _strict_path_ancestor(str(other.get(key) or ""), vault_target)
                for key in ("local", "remote")
            ):
                errors.append(
                    f"Pair '{other.get('name')}' umfasst das verschachtelte Vault-Ziel von '{vault_pair.get('name')}'; reservierte Sicherpfad-Ablagen wären dort nicht geschützt"
                )

    for i, first in enumerate(normalized_pairs):
        for second in normalized_pairs[i + 1 :]:
            overlap_keys = next(
                (
                    (first_key, second_key)
                    for first_key in ("local", "remote")
                    for second_key in ("local", "remote")
                    if _paths_overlap(
                        str(first.get(first_key) or ""),
                        str(second.get(second_key) or ""),
                    )
                ),
                None,
            )
            if overlap_keys:
                first_key, second_key = overlap_keys
                # Gleiche Quelle im rein lesenden Push-Fan-Out an zwei verschiedene
                # Cloud-Ziele ist sicher parallel ausführbar und kein Konflikt.
                is_safe_fanout = (
                    first_key == "local"
                    and second_key == "local"
                    and str(first.get("direction") or "").strip().lower() == "push"
                    and str(second.get("direction") or "").strip().lower() == "push"
                    and not first.get("zfs_snapshot")
                    and not second.get("zfs_snapshot")
                    and not first.get("sqlite_backup")
                    and not second.get("sqlite_backup")
                    and not _paths_overlap(
                        str(first.get("remote") or ""),
                        str(second.get("remote") or ""),
                    )
                    and not _paths_overlap(
                        str(first.get("local") or ""),
                        str(second.get("remote") or ""),
                    )
                    and not _paths_overlap(
                        str(first.get("remote") or ""),
                        str(second.get("local") or ""),
                    )
                )
                if not is_safe_fanout:
                    warnings.append(
                        f"Pairs '{first.get('name')}' und '{second.get('name')}' "
                        f"überlappen bei {first_key}/{second_key}; "
                        "sie werden zur Sicherheit seriell ausgeführt."
                    )

    notifications = cfg.setdefault("notifications", {})
    if not isinstance(notifications, dict):
        errors.append("notifications muss ein Mapping sein")
        notifications = cfg["notifications"] = {}
    legacy_hooks = notifications.pop("webhooks", None)
    if legacy_hooks:
        warnings.append(
            "Legacy-Webhooks wurden entfernt; Fehlerbenachrichtigungen laufen über APNs."
        )
    for legacy_key in (
        "allow_http",
        "allow_private_targets",
        "timeout_seconds",
        "max_parallel",
    ):
        notifications.pop(legacy_key, None)
    apns = notifications.get("apns") or {}
    if not isinstance(apns, dict):
        errors.append("notifications.apns muss ein Mapping sein")
        apns = {}
    apns["enabled"] = _boolean(apns.get("enabled", False))
    apns["team_id"] = str(apns.get("team_id") or "").strip().upper()
    apns["key_id"] = str(apns.get("key_id") or "").strip().upper()
    apns["key_file"] = _clean_path(apns.get("key_file") or "")
    apns["topic"] = str(apns.get("topic") or "de.oliverzimmermann.rclonesync").strip()
    raw_apns_events = apns.get("events") or list(DEFAULT_APNS_ERROR_EVENTS)
    if not isinstance(raw_apns_events, list):
        errors.append("notifications.apns.events muss eine Liste sein")
        raw_apns_events = []
    apns["events"] = list(
        dict.fromkeys(
            str(event)
            for event in raw_apns_events
            if str(event) in _NOTIFICATION_EVENTS
        )
    )
    invalid_apns_events = [
        str(event)
        for event in raw_apns_events
        if str(event) not in _NOTIFICATION_EVENTS
    ]
    if invalid_apns_events:
        errors.append(
            "notifications.apns.events enthält unbekannte Events: "
            + ", ".join(invalid_apns_events)
        )
    apns["timeout_seconds"] = float(
        _number(apns.get("timeout_seconds", 10), default=10, minimum=1, maximum=30)
    )
    apns["retention_hours"] = float(
        _number(
            apns.get("retention_hours", 24),
            default=24,
            minimum=1,
            maximum=168,
        )
    )
    apns["max_attempts"] = int(
        _number(
            apns.get("max_attempts", 8),
            default=8,
            minimum=1,
            maximum=20,
            integer=True,
        )
    )
    apns["device_lease_days"] = int(
        _number(
            apns.get("device_lease_days", 7),
            default=7,
            minimum=1,
            maximum=90,
            integer=True,
        )
    )
    if apns["enabled"]:
        if not _APNS_IDENTIFIER_RE.fullmatch(apns["team_id"]):
            errors.append(
                "notifications.apns.team_id muss aus 10 Großbuchstaben/Ziffern bestehen"
            )
        if not _APNS_IDENTIFIER_RE.fullmatch(apns["key_id"]):
            errors.append(
                "notifications.apns.key_id muss aus 10 Großbuchstaben/Ziffern bestehen"
            )
        if not apns["key_file"] or not _is_absolute_local(apns["key_file"]):
            errors.append(
                "notifications.apns.key_file muss ein absoluter lokaler Pfad sein"
            )
        elif (
            not Path(apns["key_file"])
            .resolve(strict=False)
            .is_relative_to(
                Path(str(paths.get("data_dir") or "/opt/rclone-sync/data")).resolve(
                    strict=False
                )
            )
        ):
            errors.append(
                "notifications.apns.key_file muss innerhalb paths.data_dir liegen"
            )
        if not _APNS_TOPIC_RE.fullmatch(apns["topic"]):
            errors.append("notifications.apns.topic ist ungültig")
        if not apns["events"]:
            errors.append(
                "notifications.apns.events muss mindestens ein Event enthalten"
            )
    notifications["apns"] = apns

    maintenance = cfg.setdefault("maintenance", {})
    if not isinstance(maintenance, dict):
        errors.append("maintenance muss ein Mapping sein")
        maintenance = cfg["maintenance"] = {}
    maintenance["auto_prune"] = _boolean(
        maintenance.get("auto_prune", True), default=True
    )
    maintenance["job_retention_days"] = int(
        _number(
            maintenance.get("job_retention_days", 180),
            default=180,
            minimum=1,
            maximum=3650,
            integer=True,
        )
    )
    maintenance["keep_latest_jobs"] = int(
        _number(
            maintenance.get("keep_latest_jobs", 500),
            default=500,
            minimum=10,
            maximum=100000,
            integer=True,
        )
    )
    maintenance["log_retention_days"] = int(
        _number(
            maintenance.get("log_retention_days", 90),
            default=90,
            minimum=1,
            maximum=3650,
            integer=True,
        )
    )
    if (
        "bootstrap_export" in maintenance
        and maintenance.get("bootstrap_export") is not None
    ):
        boot_raw = maintenance.get("bootstrap_export")
        if not isinstance(boot_raw, dict):
            errors.append("maintenance.bootstrap_export muss ein Mapping sein")
            maintenance.pop("bootstrap_export", None)
        else:
            target_dir = ""
            try:
                target_dir = _clean_path(boot_raw.get("target_dir"))
                if target_dir and not _is_absolute_local(target_dir):
                    errors.append(
                        "maintenance.bootstrap_export.target_dir muss absolut sein"
                    )
            except ValueError as exc:
                errors.append(f"maintenance.bootstrap_export.target_dir {exc}")
            maintenance["bootstrap_export"] = {
                "enabled": _boolean(boot_raw.get("enabled", False), default=False),
                "target_dir": target_dir,
            }

    pbs = cfg.setdefault("pbs", {})
    if not isinstance(pbs, dict):
        errors.append("pbs muss ein Mapping sein")
        pbs = cfg["pbs"] = {}
    pbs["enabled"] = _boolean(pbs.get("enabled", False))
    repository = str(pbs.get("repository") or "").strip()
    if pbs["enabled"] and not repository:
        errors.append("pbs.repository ist erforderlich, wenn pbs.enabled gesetzt ist")
    if repository and not re.match(
        r"^[^\s@]+@[^\s@!]+(?:![^\s@:]+)?@[^\s:]+:\S+$", repository
    ):
        warnings.append(
            "pbs.repository sieht ungewöhnlich aus — erwartet user@realm[!token]@host:datastore"
        )
    pbs["repository"] = repository
    pbs["namespace"] = str(pbs.get("namespace") or "").strip()
    pbs["backup_id"] = str(pbs.get("backup_id") or "").strip()
    if pbs["backup_id"] and not _PBS_BACKUP_ID_RE.fullmatch(pbs["backup_id"]):
        errors.append(
            "pbs.backup_id muss mit einem Buchstaben oder einer Ziffer beginnen "
            "und darf nur Buchstaben, Ziffern, Punkt, Unterstrich und Bindestrich "
            "enthalten (maximal 80 Zeichen)"
        )
    fingerprint = str(pbs.get("fingerprint") or "").strip()
    if fingerprint and not re.match(
        r"^[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){31}$", fingerprint
    ):
        errors.append("pbs.fingerprint muss ein SHA-256-Fingerprint (aa:bb:…) sein")
    pbs["fingerprint"] = fingerprint
    pbs["password"] = str(pbs.get("password") or "")
    if pbs["enabled"] and not pbs["password"]:
        warnings.append(
            "pbs.password ist leer — proxmox-backup-client wird ohne Token/Passwort scheitern"
        )
    pbs["timeout_hours"] = _number(
        pbs.get("timeout_hours", 4), default=4, minimum=0.1, maximum=168
    )
    keep = pbs.setdefault("keep", {})
    if not isinstance(keep, dict):
        errors.append("pbs.keep muss ein Mapping sein")
        keep = pbs["keep"] = {}
    for key in (
        "keep_last",
        "keep_daily",
        "keep_weekly",
        "keep_monthly",
        "keep_yearly",
    ):
        if keep.get(key) in (None, ""):
            keep[key] = 0
            continue
        keep[key] = int(
            _number(keep.get(key), default=0, minimum=0, maximum=3650, integer=True)
        )
    gc_throttle = pbs.get("gc_throttle")
    if not isinstance(gc_throttle, dict):
        gc_throttle = {}
    pbs["gc_throttle"] = {
        "enabled": _boolean(gc_throttle.get("enabled", True), default=True),
        "poll_seconds": int(
            _number(
                gc_throttle.get("poll_seconds", 60),
                default=60,
                minimum=15,
                maximum=900,
                integer=True,
            )
        ),
    }
    boot_drill = pbs.get("boot_drill")
    if not isinstance(boot_drill, dict):
        boot_drill = {}
    drill_enabled = _boolean(boot_drill.get("enabled", False))
    drill_schedule = str(boot_drill.get("schedule") or "manual").strip()
    if drill_schedule.lower() not in _DISABLED_SCHEDULES and not _valid_cron(
        drill_schedule
    ):
        errors.append(f"pbs.boot_drill.schedule ist ungültig: {drill_schedule}")
    drill_group = str(boot_drill.get("group") or "").strip()
    if drill_group and not _PBS_DRILL_GROUP_RE.fullmatch(drill_group):
        errors.append(
            "pbs.boot_drill.group ist ungültig (vm/<id>, ct/<id> oder host/<id> erwartet)"
        )
    elif drill_enabled and not drill_group:
        errors.append(
            "pbs.boot_drill.group ist erforderlich, wenn pbs.boot_drill.enabled gesetzt ist"
        )
    drill_archive = str(boot_drill.get("archive") or "").strip()
    if drill_archive and not _PBS_DRILL_ARCHIVE_RE.fullmatch(drill_archive):
        errors.append("pbs.boot_drill.archive ist ungültig")
    try:
        drill_scratch = _clean_path(boot_drill.get("scratch_dir"))
    except ValueError as exc:
        errors.append(f"pbs.boot_drill.scratch_dir {exc}")
        drill_scratch = ""
    if drill_scratch and not _is_absolute_local(drill_scratch):
        errors.append("pbs.boot_drill.scratch_dir muss ein absoluter Pfad sein")
    if drill_scratch:
        scratch_after_drive = (
            drill_scratch[len(Path(drill_scratch).drive) :]
            if os.name == "nt" and not drill_scratch.startswith("/")
            else drill_scratch
        )
        if "," in drill_scratch or ":" in scratch_after_drive:
            errors.append(
                "pbs.boot_drill.scratch_dir darf weder ',' noch ':' enthalten"
            )
    if drill_scratch:
        for pair in backup.get("pairs") or []:
            for endpoint in (pair.get("local"), pair.get("remote")):
                if endpoint and _paths_overlap(drill_scratch, str(endpoint)):
                    errors.append(
                        "pbs.boot_drill.scratch_dir muss außerhalb aller Datenwege liegen"
                    )
                    break
    pbs["boot_drill"] = {
        "enabled": drill_enabled,
        "schedule": drill_schedule,
        "group": drill_group,
        "archive": drill_archive,
        "memory_mb": int(
            _number(
                boot_drill.get("memory_mb", 1024),
                default=1024,
                minimum=256,
                maximum=65_536,
                integer=True,
            )
        ),
        "timeout_seconds": int(
            _number(
                boot_drill.get("timeout_seconds", 60),
                default=60,
                minimum=10,
                maximum=900,
                integer=True,
            )
        ),
        "scratch_dir": drill_scratch,
    }
    targets = pbs.setdefault("targets", [])
    if not isinstance(targets, list):
        errors.append("pbs.targets muss eine Liste sein")
        targets = pbs["targets"] = []
    elif len(targets) > _MAX_PBS_TARGETS:
        errors.append(
            f"pbs.targets darf höchstens {_MAX_PBS_TARGETS} Einträge enthalten"
        )
        targets = pbs["targets"] = targets[:_MAX_PBS_TARGETS]
    seen_targets: set[str] = set()
    seen_target_ids: set[str] = set()
    for index, target in enumerate(targets):
        label = f"pbs.targets[{index}]"
        if not isinstance(target, dict):
            errors.append(f"{label} muss ein Mapping sein")
            continue
        name = str(target.get("name") or "").strip()
        if not name or not _NAME_RE.match(name):
            errors.append(f"{label}.name ist ungültig")
        elif "," in name:
            errors.append(f"{label}.name darf kein Komma enthalten")
        folded_name = name.casefold()
        if folded_name in seen_targets:
            errors.append(f"{label}.name ist doppelt: {name}")
        seen_targets.add(folded_name)
        target["name"] = name
        try:
            paths = _normalize_string_list(target.get("paths"))
        except ValueError:
            errors.append(f"{label}.paths muss Text oder Liste sein")
            paths = []
        if not paths:
            errors.append(f"{label}.paths braucht mindestens einen Pfad")
        elif len(paths) > _MAX_PBS_PATHS:
            errors.append(
                f"{label}.paths darf höchstens {_MAX_PBS_PATHS} Pfade enthalten"
            )
            paths = paths[:_MAX_PBS_PATHS]
        clean_paths: list[str] = []
        for path_value in paths:
            try:
                path_value = _clean_path(path_value)
            except ValueError as exc:
                errors.append(f"{label}: Pfad {exc}")
                continue
            if not _is_absolute_local(path_value):
                errors.append(f"{label}: Pfad muss absolut sein: {path_value}")
            clean_paths.append(path_value)
        paths = clean_paths
        target["paths"] = paths
        target["namespace"] = str(target.get("namespace") or "").strip()
        target["backup_id"] = str(target.get("backup_id") or "").strip()
        if target["backup_id"] and not _PBS_BACKUP_ID_RE.fullmatch(target["backup_id"]):
            errors.append(
                f"{label}.backup_id muss mit einem Buchstaben oder einer Ziffer "
                "beginnen und darf nur Buchstaben, Ziffern, Punkt, Unterstrich "
                "und Bindestrich enthalten (maximal 80 Zeichen)"
            )
        target_id = str(target.get("id") or "").strip().lower()
        if not target_id:
            identity = "\0".join(
                (
                    "pbs",
                    repository,
                    str(target["namespace"] or pbs.get("namespace") or "").strip(),
                    str(target["backup_id"] or pbs.get("backup_id") or "").strip(),
                    *sorted(paths),
                )
            )
            target_id = uuid.uuid5(uuid.NAMESPACE_URL, identity).hex
        elif not _STABLE_ID_RE.fullmatch(target_id):
            errors.append(f"{label}.id ist ungültig")
        if target_id in seen_target_ids:
            errors.append(f"{label}.id ist doppelt")
        seen_target_ids.add(target_id)
        target["id"] = target_id
        schedule = str(target.get("schedule") or "manual").strip()
        if schedule.lower() not in _DISABLED_SCHEDULES and not _valid_cron(schedule):
            errors.append(f"{label}.schedule ist ungültig: {schedule}")
        target["schedule"] = schedule
        target["require_mountpoint"] = _boolean(target.get("require_mountpoint", False))
        mountpoint = str(target.get("mountpoint") or "").strip()
        if mountpoint:
            try:
                mountpoint = _clean_path(mountpoint)
                if not _is_absolute_local(mountpoint):
                    errors.append(f"{label}.mountpoint muss absolut sein")
                else:
                    mount_resolved = Path(mountpoint).expanduser().resolve()
                    for path_value in paths:
                        if not _is_absolute_local(path_value):
                            continue
                        path_resolved = Path(path_value).expanduser().resolve()
                        if (
                            path_resolved != mount_resolved
                            and not path_resolved.is_relative_to(mount_resolved)
                        ):
                            errors.append(
                                f"{label}.mountpoint muss alle PBS-Pfade enthalten: "
                                f"{path_value}"
                            )
            except (OSError, RuntimeError, ValueError) as exc:
                errors.append(f"{label}.mountpoint ist nicht prüfbar: {exc}")
        target["mountpoint"] = mountpoint
        sentinel = str(target.get("sentinel_file") or "").strip()
        sentinel_path = Path(sentinel)
        if sentinel and (
            _is_absolute_local(sentinel)
            or ".." in sentinel_path.parts
            or any(ch in sentinel for ch in "\x00\r\n")
        ):
            errors.append(
                f"{label}.sentinel_file muss ein sicherer relativer Pfad sein"
            )
        target["sentinel_file"] = sentinel
        target["min_files"] = int(
            _number(
                target.get("min_files", 1),
                default=1,
                minimum=0,
                maximum=10_000_000,
                integer=True,
            )
        )
    if len(targets) > 1:
        seen_backup_ids: set[str] = set()
        for index, target in enumerate(targets):
            if not isinstance(target, dict):
                continue
            label = f"pbs.targets[{index}]"
            backup_id = str(target.get("backup_id") or "").strip()
            if not backup_id:
                errors.append(
                    f"{label}.backup_id ist bei mehreren PBS-Targets explizit "
                    "erforderlich"
                )
                continue
            folded_backup_id = canonical_pbs_backup_id(backup_id).casefold()
            if folded_backup_id in seen_backup_ids:
                errors.append(
                    f"{label}.backup_id ist bei mehreren PBS-Targets nicht eindeutig: "
                    f"{backup_id}"
                )
            seen_backup_ids.add(folded_backup_id)
    for target in targets:
        if not isinstance(target, dict):
            continue
        for endpoint in target.get("paths") or []:
            for recovery_key in ("recovery_dir", "recovery_snapshots_dir"):
                if _is_absolute_local(str(endpoint)) and _paths_overlap(
                    str(endpoint), str(cfg["paths"].get(recovery_key) or "")
                ):
                    errors.append(
                        f"paths.{recovery_key} muss außerhalb aller PBS-Pfade liegen"
                    )
    if pbs["enabled"] and not targets:
        warnings.append("pbs.enabled ohne pbs.targets — es wird nichts gesichert")

    # Unbekannte Keys sind kein Fehler — sonst würde jede ältere oder von Hand
    # erweiterte Config beim Laden scheitern. Ein Tippfehler in einem
    # Sicherheitsschalter wäre aber sonst wirkungslos und unsichtbar.
    for key in sorted(k for k in cfg if isinstance(k, str)):
        if key not in _KNOWN_SECTIONS:
            warnings.append(
                f"Unbekannte Konfigurationssektion {key!r} — wird ignoriert, "
                "bitte auf Tippfehler prüfen."
            )
    for key in sorted(k for k in web if isinstance(k, str)):
        if key not in _KNOWN_WEB_KEYS:
            warnings.append(
                f"Unbekannter Schlüssel web.{key} — wird ignoriert, bitte auf "
                "Tippfehler prüfen."
            )

    if errors:
        raise ConfigValidationError(errors)
    return cfg, list(dict.fromkeys(warnings))
