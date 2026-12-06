"""Diagnose-/Doctor-Endpoint für Config, Scheduler, rclone und Mount-Schutz."""

from __future__ import annotations

import copy
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from croniter import croniter
from fastapi import APIRouter, Depends

from .. import __version__
from ..auth import require_auth
from ..config_store import get_config
from ..config_validation import ConfigValidationError, validate_config
from ..copies import build_matrix as build_copy_matrix
from ..db import get_db
from ..job_definitions import (
    effective_job_definitions,
    scheduled_data_path_ids,
    stable_data_path_id,
)
from ..jobs.rclone_sync import (
    _count_files_up_to,
    _is_remote,
    _SnapshotConfig,
    build_job_plan,
)
from ..jobs.scheduler import next_run_after, rclone_history_key
from ..overdue import evaluate_pair
from ..rclone_args import inspect_rclone_config, rclone_subprocess_env
from ..restore_evidence import is_partial_restore_summary
from ..scheduler_control import scheduler_state
from ..security import require_csrf
from ..system_info import system_snapshot
from ..vpn_sensor import vpn_snapshot

router = APIRouter(
    prefix="/api/diagnostics",
    tags=["diagnostics"],
    dependencies=[Depends(require_auth), Depends(require_csrf)],
)


def _item(name: str, level: str, message: str, **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "ok": level != "error",
        "level": level,
        "message": message,
        **extra,
    }


def _ok(name: str, message: str, **extra: Any) -> dict[str, Any]:
    return _item(name, "ok", message, **extra)


def _warn(name: str, message: str, **extra: Any) -> dict[str, Any]:
    return _item(name, "warn", message, **extra)


def _err(name: str, message: str, **extra: Any) -> dict[str, Any]:
    return _item(name, "error", message, **extra)


def _rclone_version_check() -> dict[str, Any]:
    """Prüft die installierte rclone-Version und warnt bei zu alten Builds."""
    try:
        result = subprocess.run(
            ["rclone", "version"],
            capture_output=True,
            text=True,
            timeout=8,
            stdin=subprocess.DEVNULL,
            env=rclone_subprocess_env(),
        )
        out = (result.stdout or "") + (result.stderr or "")
        match = re.search(r"rclone\s+v?(\d+\.\d+\.\d+)", out, re.IGNORECASE)
        ver = match.group(1) if match else "unknown"
        if ver == "unknown":
            return _warn(
                "rclone-version",
                "rclone Version konnte nicht geparst werden",
                version=ver,
            )

        parts = [int(x) for x in ver.split(".")]
        # 1.76.0 contains the fixes for unsafe object names and credential
        # forwarding in affected remote backends.
        if tuple(parts) >= (1, 76, 0):
            return _ok("rclone-version", f"rclone {ver}", version=ver)
        return _warn(
            "rclone-version",
            f"rclone {ver} hat bekannte Sicherheitslücken – empfohlen ≥ 1.76.0",
            version=ver,
        )
    except FileNotFoundError:
        return _err("rclone-version", "rclone Binary nicht gefunden")
    except Exception as exc:
        return _err("rclone-version", f"rclone version fehlgeschlagen: {exc}")


def _writable_dir(path: str) -> dict[str, Any]:
    target = Path(path)
    try:
        target.mkdir(parents=True, exist_ok=True)
        probe = target / f".doctor-write-test-{time.time_ns()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        usage = shutil.disk_usage(str(target))
        return _ok(
            str(target), "beschreibbar", free_bytes=usage.free, total_bytes=usage.total
        )
    except Exception as exc:
        return _err(str(target), f"nicht beschreibbar: {exc}")


_SYSTEMCTL_CACHE: dict[str, tuple[float, tuple[str, str]]] = {}
_SYSTEMCTL_CACHE_LOCK = threading.Lock()
_SYSTEMCTL_CACHE_TTL = 10.0
_OVERVIEW_CACHE: tuple[float, dict[str, Any]] | None = None
_OVERVIEW_CACHE_LOCK = threading.Lock()
_OVERVIEW_BUILD_LOCK = threading.Lock()
_OVERVIEW_CACHE_TTL = 8.0
_OPERATIONAL_CACHE: tuple[float, tuple[int, str, int], dict[str, Any]] | None = None
_OPERATIONAL_CACHE_LOCK = threading.Lock()
_OPERATIONAL_BUILD_LOCK = threading.Lock()
_OPERATIONAL_CACHE_TTL = 8.0


def _systemctl_state(unit: str) -> tuple[str, str]:
    now = time.monotonic()
    with _SYSTEMCTL_CACHE_LOCK:
        cached = _SYSTEMCTL_CACHE.get(unit)
        if cached and now - cached[0] < _SYSTEMCTL_CACHE_TTL:
            return cached[1]
    try:
        enabled = (
            subprocess.run(
                ["systemctl", "is-enabled", unit],
                capture_output=True,
                text=True,
                timeout=5,
                stdin=subprocess.DEVNULL,
            ).stdout.strip()
            or "unknown"
        )
        active = (
            subprocess.run(
                ["systemctl", "is-active", unit],
                capture_output=True,
                text=True,
                timeout=5,
                stdin=subprocess.DEVNULL,
            ).stdout.strip()
            or "unknown"
        )
        result = (enabled, active)
    except (OSError, subprocess.TimeoutExpired):
        result = ("unknown", "unknown")
    with _SYSTEMCTL_CACHE_LOCK:
        _SYSTEMCTL_CACHE[unit] = (now, result)
    return result


def operational_snapshot(
    *,
    config_snapshot: dict[str, Any] | None = None,
    database: Any | None = None,
) -> dict[str, Any]:
    """Berechnet die teure DB-/System-Sicht einmal für parallele Diagnose-Reads."""

    global _OPERATIONAL_CACHE
    snapshot = config_snapshot or get_config().snapshot()
    paths = snapshot.get("paths") or {}
    data_dir = str(paths.get("data_dir") or "/opt/rclone-sync/data")
    db = database or get_db()
    key = (id(db), data_dir, id(system_snapshot))
    now = time.monotonic()
    with _OPERATIONAL_CACHE_LOCK:
        cached = _OPERATIONAL_CACHE
        if cached and cached[1] == key and now - cached[0] < _OPERATIONAL_CACHE_TTL:
            return copy.deepcopy(cached[2])

    with _OPERATIONAL_BUILD_LOCK:
        now = time.monotonic()
        with _OPERATIONAL_CACHE_LOCK:
            cached = _OPERATIONAL_CACHE
            if cached and cached[1] == key and now - cached[0] < _OPERATIONAL_CACHE_TTL:
                return copy.deepcopy(cached[2])
        result = {
            "database": {
                "ok": True,
                "stats": db.stats(),
                "integrity": db.integrity_check(),
            },
            "system": system_snapshot(data_dir),
            "services": {
                "legacy_scheduler": _systemctl_state("rclone-sync.timer"),
                "scheduler": _systemctl_state("sync-scheduler.timer"),
                "web": _systemctl_state("rclone-sync-web.service"),
            },
        }
        with _OPERATIONAL_CACHE_LOCK:
            _OPERATIONAL_CACHE = (time.monotonic(), key, copy.deepcopy(result))
        return result


def _integration_checks(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Werkzeuge und Rechte nur für tatsächlich aktivierte Zusatzfunktionen prüfen."""
    backup = snapshot.get("backup") or {}
    pairs = [
        pair
        for pair in backup.get("pairs") or []
        if isinstance(pair, dict) and pair.get("enabled", True)
    ]
    checks: list[dict[str, Any]] = []
    if any(pair.get("airgap_device") for pair in pairs):
        checks.append(
            _ok("Airgap", "udisksctl und findmnt vorhanden")
            if shutil.which("udisksctl") and shutil.which("findmnt")
            else _err(
                "Airgap", "udisksctl/findmnt nicht installiert (udisks2, util-linux)"
            )
        )
    if any(pair.get("zfs_snapshot") is True for pair in pairs):
        checks.append(
            _ok("ZFS", "zfs und /dev/zfs nutzbar")
            if shutil.which("zfs") and os.access("/dev/zfs", os.R_OK | os.W_OK)
            else _err(
                "ZFS",
                "zfs-Programm oder /dev/zfs nicht nutzbar: systemd-Drop-in mit "
                "PrivateDevices=false und DeviceAllow=/dev/zfs rw sowie "
                "'zfs allow' für den Dienstbenutzer einrichten",
            )
        )
    boot_drill = (snapshot.get("pbs") or {}).get("boot_drill") or {}
    if isinstance(boot_drill, dict) and boot_drill.get("enabled"):
        checks.append(
            _ok("Boot-Drill", "qemu-system-x86_64 vorhanden")
            if shutil.which("qemu-system-x86_64")
            else _warn("Boot-Drill", "qemu-system-x86_64 nicht installiert")
        )
        checks.append(
            _warn(
                "Boot-Drill",
                "Standard-Unit blockiert QEMU (MemoryDenyWriteExecute/PrivateDevices); "
                "Drop-in nötig",
            )
        )
    if backup.get("vpn_probes"):
        probes = vpn_snapshot(_SnapshotConfig(snapshot))["probes"]
        down = [str(probe["target"]) for probe in probes if not probe["reachable"]]
        checks.append(
            _warn("VPN", f"Probe(s) nicht erreichbar: {', '.join(down)}")
            if down
            else _ok("VPN", f"{len(probes)} Probe(s) erreichbar")
        )
    return checks


def _web_security_warnings(snapshot: dict[str, Any]) -> list[str]:
    """Erkennt riskante Web-Einstellungen für Doctor und Lagebild."""
    web = snapshot.get("web") if isinstance(snapshot, dict) else {}
    web = web if isinstance(web, dict) else {}
    warnings: list[str] = []
    allowed_hosts = web.get("allowed_hosts", ["localhost", "127.0.0.1", "::1"]) or [
        "localhost",
        "127.0.0.1",
        "::1",
    ]
    if isinstance(allowed_hosts, str):
        allowed_hosts = [allowed_hosts]
    if "*" in {str(item).strip() for item in allowed_hosts}:
        warnings.append(
            "web.allowed_hosts enthält den Wildcard-Eintrag '*' (auf konkrete Hostnamen einschränken)"
        )
    if web.get("secure_cookie", "auto") is False:
        warnings.append(
            "web.secure_cookie ist deaktiviert (Session-Cookie wird auch unverschlüsselt gesendet)"
        )
    try:
        hsts_seconds = int(web.get("hsts_seconds", 0) or 0)
    except (TypeError, ValueError):
        hsts_seconds = 0
    if hsts_seconds <= 0:
        warnings.append(
            "web.hsts_seconds ist deaktiviert (HSTS für HTTPS-Betrieb empfohlen)"
        )
    return warnings


@router.get("/doctor")
def doctor() -> dict[str, Any]:
    snapshot = get_config().snapshot()
    backup = snapshot.get("backup") or {}
    paths = snapshot.get("paths") or {}
    checks: list[dict[str, Any]] = []
    pair_checks: list[dict[str, Any]] = []
    operational: dict[str, Any] | None = None

    try:
        _normalized, warnings = validate_config(snapshot)
        checks.append(_ok("Konfiguration", "Schema und Werte gültig"))
        checks.extend(_warn("Konfiguration", warning) for warning in warnings)
    except ConfigValidationError as exc:
        checks.extend(_err("Konfiguration", message) for message in exc.errors)

    web_sec_warnings = _web_security_warnings(snapshot)
    if web_sec_warnings:
        checks.extend(_warn("Web-Sicherheit", msg) for msg in web_sec_warnings)
    else:
        checks.append(
            _ok("Web-Sicherheit", "Host-Allowlist, Secure-Cookie und HSTS konfiguriert")
        )

    try:
        db = get_db()
        operational = operational_snapshot(config_snapshot=snapshot, database=db)
        integrity = operational["database"]["integrity"]
        stats = operational["database"]["stats"]
        if integrity.get("ok"):
            checks.append(
                _ok(
                    "SQLite",
                    "DB erreichbar und konsistent",
                    integrity=integrity,
                    stats=stats,
                )
            )
        else:
            checks.append(
                _err(
                    "SQLite",
                    "Integritätsprüfung fehlgeschlagen",
                    integrity=integrity,
                    stats=stats,
                )
            )
    except Exception as exc:
        checks.append(_err("SQLite", f"DB-Fehler: {exc}"))

    try:
        db_inst = get_db()
        verify_chain = getattr(db_inst, "audit_verify_chain", None)
        if callable(verify_chain):
            chain_status = verify_chain()
            checked_count = chain_status.get("checked", chain_status.get("verified", 0))
            if chain_status.get("ok"):
                checks.append(
                    _ok(
                        "Audit-Hash-Kette",
                        f"{checked_count} verkettete Ereignisse geprüft",
                        chain=chain_status,
                    )
                )
            else:
                checks.append(
                    _err(
                        "Audit-Hash-Kette",
                        f"Manipulation oder Lücke bei Audit-ID #{chain_status.get('broken_at_id')}",
                        chain=chain_status,
                    )
                )
    except Exception as exc:
        checks.append(_warn("Audit-Hash-Kette", f"nicht prüfbar: {exc}"))

    try:
        rclone_conf_info = inspect_rclone_config()
        dangerous = (
            rclone_conf_info.get("dangerous_directives")
            or rclone_conf_info.get("unsafe_directives")
            or []
        )
        if dangerous:
            bad = ", ".join(
                f"{item.get('remote') or item.get('section') or 'global'}.{item.get('key')}"
                for item in dangerous[:5]
            )
            checks.append(
                _err(
                    "rclone.conf Sicherheit",
                    f"Blockierte Ausführungsdirektive(n) erkannt: {bad}",
                    details=rclone_conf_info,
                )
            )
        elif rclone_conf_info.get("permissions_warning") or not rclone_conf_info.get(
            "permissions_ok", True
        ):
            perm_msg = rclone_conf_info.get("permissions_warning") or (
                f"Dateirechte zu offen ({rclone_conf_info.get('mode_octal') or 'unbekannt'}, empfohlen 0600)"
            )
            checks.append(
                _warn(
                    "rclone.conf Sicherheit",
                    str(perm_msg),
                    details=rclone_conf_info,
                )
            )
        elif rclone_conf_info.get("found") or rclone_conf_info.get("exists"):
            checks.append(
                _ok(
                    "rclone.conf Sicherheit",
                    f"Geprüft ({rclone_conf_info.get('path')})",
                )
            )
        token_list = (
            rclone_conf_info.get("expiring_tokens")
            or rclone_conf_info.get("oauth_tokens")
            or []
        )
        for tok in token_list:
            sec = tok.get("remote") or tok.get("section") or "?"
            st = tok.get("status")
            is_expired = bool(tok.get("expired")) or st == "expired"
            rem = tok.get("hours_remaining", tok.get("remaining_hours"))
            has_refresh = bool(tok.get("has_refresh_token"))
            if is_expired and not has_refresh:
                checks.append(
                    _err(
                        f"OAuth-Token ({sec})",
                        f"OAuth-Token abgelaufen und kein Refresh-Token vorhanden ({tok.get('expiry')})",
                    )
                )
            elif (not is_expired or st == "expiring_soon") and not has_refresh:
                checks.append(
                    _warn(
                        f"OAuth-Token ({sec})",
                        f"OAuth-Token läuft in {rem}h ab (kein Refresh-Token)",
                    )
                )
            elif is_expired and has_refresh:
                checks.append(
                    _ok(
                        f"OAuth-Token ({sec})",
                        "Access-Token abgelaufen, automatischer Refresh-Token vorhanden",
                    )
                )
    except Exception as exc:
        checks.append(_warn("rclone.conf Sicherheit", f"Prüfung übersprungen: {exc}"))

    web_cfg = snapshot.get("web") or {}
    trusted_proxies = web_cfg.get("trusted_proxy_ips") or []
    webauthn_origin = str(web_cfg.get("webauthn_origin") or "").strip().lower()
    if (
        webauthn_origin.startswith("https://")
        and "localhost" not in webauthn_origin
        and "127.0.0.1" not in webauthn_origin
        and not trusted_proxies
    ):
        checks.append(
            _warn(
                "Reverse-Proxy-Trust",
                "HTTPS-Origin konfiguriert, aber web.trusted_proxy_ips ist leer "
                "(X-Forwarded-For wird ohne Proxy-Allowlist ignoriert)",
            )
        )
    else:
        checks.append(
            _ok(
                "Reverse-Proxy-Trust",
                f"{len(trusted_proxies)} vertrauenswürdige Proxy-IP(s)/Netze"
                if trusted_proxies
                else "Direktbetrieb (keine Proxy-Header-Übernahme)",
            )
        )

    for label, path in {
        "data_dir": paths.get("data_dir", "/opt/rclone-sync/data"),
        "logs_dir": paths.get("logs_dir", "/opt/rclone-sync/logs"),
        "temp_dir": paths.get("temp_dir", "/opt/rclone-sync/temp"),
    }.items():
        result = _writable_dir(str(path))
        result["name"] = label
        checks.append(result)
    checks.extend(_integration_checks(snapshot))

    version_check = _rclone_version_check()
    checks.append(
        _err(
            "rclone",
            str(version_check.get("message") or "Version-Check fehlgeschlagen"),
        )
        if version_check.get("level") == "error"
        else _warn("rclone", str(version_check.get("message") or "rclone veraltet"))
        if version_check.get("level") == "warn"
        else _ok("rclone", str(version_check.get("message") or "rclone ok"))
    )

    remotes: list[str] = []
    try:
        result = subprocess.run(
            ["rclone", "listremotes"],
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
            env=rclone_subprocess_env(),
        )
        remotes = (
            sorted(
                {
                    line.strip().rstrip(":")
                    for line in result.stdout.splitlines()
                    if line.strip()
                },
                key=str.casefold,
            )
            if result.returncode == 0
            else []
        )
        if remotes:
            checks.append(
                _ok(
                    "rclone remotes",
                    f"{len(remotes)} Remote(s): {', '.join(remotes)}",
                    remotes=remotes,
                )
            )
        else:
            checks.append(
                _warn(
                    "rclone remotes",
                    "keine Remotes gefunden",
                    stderr=result.stderr[:300],
                )
            )
    except Exception as exc:
        checks.append(_err("rclone remotes", f"listremotes fehlgeschlagen: {exc}"))

    filter_file = str(backup.get("filter_file") or "")
    if filter_file:
        checks.append(
            _ok("filter_file", f"gefunden: {filter_file}")
            if Path(filter_file).is_file()
            else _warn("filter_file", f"gesetzt, aber Datei fehlt: {filter_file}")
        )

    checks.append(
        _warn(
            "auto_resync",
            "aktiviert — automatische bisync-Reinitialisierung bewusst prüfen",
        )
        if backup.get("auto_resync")
        else _ok("auto_resync", "deaktiviert")
    )
    if backup.get("collect_pre_post_stats"):
        checks.append(
            _warn(
                "Pre/Post-Stats",
                "aktiviert — verursacht zusätzliche vollständige Traversierungen",
            )
        )
    else:
        checks.append(_ok("Pre/Post-Stats", "deaktiviert"))

    if operational is None:
        legacy_enabled, legacy_active = _systemctl_state("rclone-sync.timer")
        scheduler_enabled, scheduler_active = _systemctl_state("sync-scheduler.timer")
    else:
        legacy_enabled, legacy_active = operational["services"]["legacy_scheduler"]
        scheduler_enabled, scheduler_active = operational["services"]["scheduler"]
    if legacy_enabled == "enabled" and scheduler_enabled == "enabled":
        checks.append(
            _err(
                "Timer",
                "Legacy- und Per-Pair-Timer sind gleichzeitig aktiviert; Doppelstarts möglich",
            )
        )
    elif scheduler_enabled == "enabled":
        checks.append(
            _ok(
                "Timer",
                f"Per-Pair-Scheduler {scheduler_active}; Legacy-Timer {legacy_enabled}",
            )
        )
    else:
        checks.append(
            _warn(
                "Timer", f"Per-Pair-Scheduler: {scheduler_enabled}/{scheduler_active}"
            )
        )

    names: dict[str, int] = {}
    definitions = effective_job_definitions(snapshot)
    assignments: dict[str, list[dict[str, Any]]] = {}
    for definition in definitions:
        for path_id in definition.get("data_path_ids") or []:
            assignments.setdefault(str(path_id), []).append(definition)
    for pair in backup.get("pairs") or []:
        name = str(pair.get("name") or "<ohne Name>")
        names[name] = names.get(name, 0) + 1
        pair_result: dict[str, Any] = {
            "name": name,
            "enabled": pair.get("enabled", True),
            "remote": pair.get("remote"),
            "local": pair.get("local"),
            "checks": [],
            "warnings": [],
        }
        remote_name = str(pair.get("remote") or "").split(":", 1)[0]
        if remote_name and remote_name not in remotes:
            pair_result["checks"].append(
                _err("remote", f"Remote '{remote_name}' ist nicht konfiguriert")
            )

        pair_result["jobs"] = [
            {
                "id": definition.get("id"),
                "name": definition.get("name"),
                "enabled": definition.get("enabled", True),
                "schedule": definition.get("schedule", "manual"),
            }
            for definition in assignments.get(str(pair.get("id") or ""), [])
        ]

        local = str(pair.get("local") or "")
        if local and not _is_remote(local):
            local_path = Path(local)
            try:
                min_files = max(0, int(pair.get("min_local_files", 1) or 0))
            except (TypeError, ValueError):
                min_files = 1
            if not local_path.is_dir():
                pair_result["checks"].append(
                    _err("local", f"Pfad fehlt oder ist kein Verzeichnis: {local}")
                )
            elif min_files > 0:
                try:
                    count = _count_files_up_to(local_path, min_files)
                    pair_result["checks"].append(
                        _ok("mount_check", f">= {min_files} Dateien gefunden")
                        if count >= min_files
                        else _err(
                            "mount_check",
                            f"nur {count} Dateien, min_local_files={min_files}",
                        )
                    )
                except Exception as exc:
                    pair_result["checks"].append(
                        _warn("mount_check", f"nicht prüfbar: {exc}")
                    )
            else:
                pair_result["checks"].append(_warn("mount_check", "deaktiviert"))

        for file_key in ("include_file", "exclude_file", "filter_file"):
            configured_file = str(pair.get(file_key) or "").strip()
            if configured_file and not Path(configured_file).is_file():
                pair_result["checks"].append(
                    _err(file_key, f"Datei fehlt: {configured_file}")
                )

        if pair.get("require_mountpoint"):
            mountpoint = Path(str(pair.get("mountpoint") or local))
            if mountpoint.exists() and os.path.ismount(mountpoint):
                pair_result["checks"].append(
                    _ok("mountpoint", f"eingehängt: {mountpoint}")
                )
            else:
                pair_result["checks"].append(
                    _err("mountpoint", f"nicht eingehängt: {mountpoint}")
                )
        sentinel = str(pair.get("sentinel_file") or "").strip()
        if sentinel and local and not _is_remote(local):
            sentinel_path = Path(local) / sentinel
            pair_result["checks"].append(
                _ok("sentinel", f"gefunden: {sentinel}")
                if sentinel_path.is_file()
                else _err("sentinel", f"fehlt: {sentinel_path}")
            )

        direction = str(pair.get("direction") or "bisync").lower()
        mode = str(pair.get("mode") or "bisync").lower()
        destructive = direction == "bisync" or (
            direction in {"pull", "push"} and mode == "sync"
        )
        if destructive:
            if not pair.get("allow_delete"):
                pair_result["checks"].append(
                    _err("delete_confirmation", "allow_delete ist nicht aktiviert")
                )
            if pair.get("max_delete") in (None, "", -1, "-1"):
                pair_result["checks"].append(
                    _err("max_delete", "begrenztes max_delete fehlt")
                )
            pair_result["warnings"].append(
                "Mirror-Sync löscht im Ziel; Plan und Dry-Run vorher prüfen"
            )
        if pair.get("exclude") and pair.get("include"):
            pair_result["warnings"].append(
                "Include/Exclude kombiniert — Reihenfolge prüfen"
            )
        pair_checks.append(pair_result)

    duplicates = [name for name, count in names.items() if count > 1]
    checks.append(
        _err("Pair-Namen", "Doppelte Namen: " + ", ".join(duplicates))
        if duplicates
        else _ok("Pair-Namen", "eindeutig")
    )

    try:
        plan = build_job_plan(dry_run=True, config_snapshot=snapshot)
        checks.extend(_warn("Plan", warning) for warning in plan.get("warnings", []))
    except Exception as exc:
        checks.append(_err("Plan", f"Plan konnte nicht erstellt werden: {exc}"))

    checks.append(version_check)

    all_items = checks + [
        check for pair in pair_checks for check in pair.get("checks", [])
    ]
    has_error = any(item.get("level") == "error" for item in all_items)
    has_warning = any(item.get("level") == "warn" for item in all_items) or any(
        pair.get("warnings") for pair in pair_checks
    )
    return {
        "ok": not has_error,
        "level": "error" if has_error else ("warn" if has_warning else "ok"),
        "checks": checks,
        "pairs": pair_checks,
        "job_definitions": definitions,
        "generated_at": time.time(),
    }


def _cached_overview() -> dict[str, Any] | None:
    now_monotonic = time.monotonic()
    with _OVERVIEW_CACHE_LOCK:
        cached = _OVERVIEW_CACHE
        if cached and now_monotonic - cached[0] < _OVERVIEW_CACHE_TTL:
            return copy.deepcopy(cached[1])
    return None


@router.get("/copies")
def copies_matrix() -> dict[str, Any]:
    """Kopien je Quellpfad statt Zeilen je Pair — beantwortet 3-2-1."""
    return build_copy_matrix(get_config(), get_db())


@router.get("/overview")
def overview() -> dict[str, Any]:
    """Schnelle, gegen parallele Neuberechnung geschützte Betriebsübersicht."""
    cached = _cached_overview()
    if cached is not None:
        return cached

    # Nur ein Request baut den teuren Snapshot. Wartende Requests prüfen den
    # Cache nach Lock-Erwerb erneut und übernehmen das fertige Ergebnis.
    with _OVERVIEW_BUILD_LOCK:
        cached = _cached_overview()
        if cached is not None:
            return cached
        return _build_overview()


def _verified_partial_job(job: dict[str, Any]) -> bool:
    return (
        job.get("kind") == "restoretest"
        and job.get("status") in {"error", "warning"}
        and is_partial_restore_summary(job.get("summary") or {})
    )


def _last_job_alert(job: dict[str, Any] | None) -> dict[str, Any] | None:
    """Separate a bounded, verified drill from a real execution failure."""
    if not job:
        return None
    kind = str(job.get("kind") or "")
    context = {"source": "last_job", "job_id": job.get("id"), "kind": kind}
    if _verified_partial_job(job):
        return {
            **context,
            "level": "warn",
            "message": "Letzte Restore-Prüfung: Prüfumfang begrenzt. "
            "Die ausgewählten Dateien wurden erfolgreich geprüft; "
            "der angeforderte Umfang ist noch nicht erfüllt.",
        }
    if job.get("status") not in {"error", "stale"}:
        return None
    label = {
        "backup": "Letzte Sicherung",
        "pbs": "Letzte PBS-Sicherung",
        "restoretest": "Letzte Restore-Prüfung",
        "check": "Letzter Vergleichslauf",
        "quicksync": "Letzter Quick-Sync",
        "recovery": "Letzte Wiederherstellung",
    }.get(kind, "Letzter Job")
    if job.get("dry_run"):
        label = "Letzter Testlauf (ohne Änderungen)"
    state = (
        "wurde unterbrochen" if job.get("status") == "stale" else "ist fehlgeschlagen"
    )
    return {
        **context,
        "level": "error",
        "message": f"{label} {state} (Lauf #{job.get('id')}).",
    }


def _pair_failure_text(latest: dict[str, Any] | None) -> str | None:
    if not latest or latest.get("status") not in {"error", "stale", "skipped"}:
        return None
    pair = latest.get("pair") or {}
    message = str(pair.get("error") or "").strip()
    if latest.get("status") == "skipped":
        # Failed prechecks and anomaly guards prevent execution and therefore
        # persist as skipped. Only an explicit current failure is an incident;
        # a harmless skip must not acquire the generic failure fallback.
        if pair.get("ok") is True or pair.get("cancelled"):
            return None
        return message or None
    return (
        message
        or "Der letzte Lauf dieses Datenwegs ist fehlgeschlagen. Protokoll prüfen."
    )


def _build_overview() -> dict[str, Any]:
    global _OVERVIEW_CACHE
    cfg = get_config().snapshot()
    backup = cfg.get("backup") or {}
    pairs = [p for p in (backup.get("pairs") or []) if isinstance(p, dict)]
    enabled = [p for p in pairs if p.get("enabled", True)]
    definitions = effective_job_definitions(cfg)
    manual_values = {"", "manual", "off", "disabled", "none"}
    scheduled = [
        definition
        for definition in definitions
        if definition.get("enabled", True)
        and str(definition.get("schedule") or "manual").casefold() not in manual_values
    ]
    scheduled_path_ids = scheduled_data_path_ids(cfg)
    scheduled_paths = sum(
        1 for pair in enabled if stable_data_path_id(pair) in scheduled_path_ids
    )
    destructive = []
    for pair in enabled:
        direction = str(pair.get("direction") or "bisync").casefold()
        mode = str(pair.get("mode") or "bisync").casefold()
        if direction == "bisync" or mode == "sync":
            destructive.append(pair)

    db = get_db()
    operational = operational_snapshot(config_snapshot=cfg, database=db)
    last_jobs = db.job_list(limit=20)
    last_job = last_jobs[0] if last_jobs else None
    last_success = next((job for job in last_jobs if job.get("status") == "ok"), None)
    last_error = next(
        (
            job
            for job in last_jobs
            if job.get("status") in {"error", "stale"}
            and not _verified_partial_job(job)
        ),
        None,
    )
    now = time.time()
    stats_24h = db.job_statistics(since=now - 86400)
    pair_health = []
    identities = {
        rclone_history_key(pair): str(pair.get("name") or "")
        for pair in enabled
        if str(pair.get("name") or "")
    }
    histories = db.pair_last_history(identities)
    for pair in enabled:
        name = str(pair.get("name") or "")
        history_key = rclone_history_key(pair)
        history = histories.get(history_key) or {}
        latest = history.get("last_result")
        latest_success = history.get("last_success")
        assigned = [
            definition
            for definition in definitions
            if str(pair.get("id") or "")
            in {str(value) for value in definition.get("data_path_ids") or []}
        ]
        next_runs = []
        for definition in assigned:
            schedule = str(definition.get("schedule") or "manual")
            if (
                definition.get("enabled", True)
                and schedule.casefold() not in manual_values
                and len(schedule.split()) == 5
                and croniter.is_valid(schedule)
            ):
                try:
                    next_runs.append(
                        next_run_after(
                            schedule,
                            after=now,
                            timezone_name=str(
                                backup.get("timezone") or "Europe/Berlin"
                            ),
                        )
                    )
                except Exception:
                    pass
        last_success_at = (
            float(latest_success.get("ended_at"))
            if latest_success and latest_success.get("ended_at")
            else None
        )
        pair_health.append(
            {
                "name": name,
                "history_key": history_key,
                "direction": pair.get("direction", "bisync"),
                "mode": pair.get("mode", "bisync"),
                "jobs": [
                    {
                        "id": item.get("id"),
                        "name": item.get("name"),
                        "schedule": item.get("schedule", "manual"),
                    }
                    for item in assigned
                ],
                "next_run": min(next_runs) if next_runs else None,
                "last_status": latest.get("status") if latest else None,
                "last_run": latest.get("ended_at") if latest else None,
                "job_id": latest.get("job_id") if latest else None,
                **evaluate_pair(pair, last_success_at, now=now),
                "error": _pair_failure_text(latest),
            }
        )

    scheduler_enabled, scheduler_active = operational["services"]["scheduler"]
    scheduler_control = scheduler_state(db, now=now)
    web_enabled, web_active = operational["services"]["web"]
    system = operational["system"]
    alerts: list[dict[str, Any]] = []
    if not bool(backup.get("enabled", True)):
        alerts.append(
            {
                "level": "info",
                "message": "Automatische Zeitpläne sind in der Konfiguration deaktiviert",
            }
        )
    elif scheduler_control.get("paused"):
        until = scheduler_control.get("until")
        alerts.append(
            {
                "level": "info",
                "message": "Scheduler ist für ein Wartungsfenster pausiert"
                + (
                    f" bis {datetime.fromtimestamp(float(until)).strftime('%d.%m. %H:%M')}"
                    if until
                    else ""
                ),
            }
        )
    elif scheduler_active != "active":
        alerts.append(
            {"level": "warn", "message": "Per-Pair-Scheduler ist nicht aktiv"}
        )
    if alert := _last_job_alert(last_job):
        alerts.append(alert)
    if destructive and any(not pair.get("allow_delete") for pair in destructive):
        alerts.append(
            {
                "level": "info",
                "message": "Mindestens ein Mirror-/Bi-Sync-Pair ist noch nicht für Löschungen freigegeben",
            }
        )
    overdue_pairs = [item for item in pair_health if item.get("overdue")]
    if overdue_pairs:
        names = ", ".join(str(item.get("name")) for item in overdue_pairs[:3])
        suffix = " …" if len(overdue_pairs) > 3 else ""
        alerts.append(
            {
                "level": "warn",
                "message": f"{len(overdue_pairs)} Pair(s) ohne frischen erfolgreichen Lauf: {names}{suffix}",
            }
        )

    if system.get("memory", {}).get("percent_used", 0) >= 90:
        alerts.append(
            {
                "level": "warn",
                "message": "Arbeitsspeicher ist zu mindestens 90 % belegt",
            }
        )
    if system.get("data_disk", {}).get("percent_used", 0) >= 90:
        alerts.append(
            {
                "level": "error",
                "message": "Datenträger für Anwendungsdaten ist fast voll",
            }
        )
    pids_percent = system.get("pids", {}).get("percent_used")
    if pids_percent is not None and pids_percent >= 90:
        alerts.append(
            {
                "level": "warn",
                "message": "Prozesslimit des Proxmox-Gasts ist zu mindestens 90 % belegt",
            }
        )

    web_security_warnings = _web_security_warnings(cfg)
    for warning in web_security_warnings:
        alerts.append(
            {
                "source": "web_security",
                "level": "warn",
                "message": f"Web-Sicherheit: {warning}",
            }
        )

    # Kompakte Verlaufsdaten (Dauer & Datenvolumen) für Lagebild-Sparklines.
    trends: list[dict[str, Any]] = []
    for job in reversed(last_jobs[:14]):
        started = float(job.get("started_at") or 0)
        ended = float(job.get("ended_at") or 0)
        duration = max(0.0, ended - started) if started and ended >= started else 0.0
        summary = job.get("summary") if isinstance(job.get("summary"), dict) else {}
        transferred = int(
            summary.get("bytes_transferred")
            or summary.get("transferred_bytes")
            or summary.get("bytes")
            or 0
        )
        trends.append(
            {
                "id": job.get("id"),
                "kind": job.get("kind"),
                "status": job.get("status"),
                "started_at": started,
                "duration_s": round(duration, 1),
                "bytes": max(0, transferred),
            }
        )

    result = {
        "app": {
            "version": __version__,
            "timezone": backup.get("timezone", "Europe/Berlin"),
        },
        "system": system,
        "services": {
            "web": {"enabled": web_enabled, "active": web_active},
            "scheduler": {
                "enabled": scheduler_enabled,
                "active": scheduler_active,
                "configured_enabled": bool(backup.get("enabled", True)),
                "control": scheduler_control,
            },
        },
        "pairs": {
            "total": len(pairs),
            "enabled": len(enabled),
            "scheduled": scheduled_paths,
            "manual": len(enabled) - scheduled_paths,
            "destructive": len(destructive),
            "health": pair_health,
        },
        "jobs": {
            "definitions": definitions,
            "total_definitions": len(definitions),
            "scheduled_definitions": len(scheduled),
            "last": last_job,
            "last_success": last_success,
            "last_error": last_error,
            "stats_24h": stats_24h,
            "trends": trends,
        },
        "security_warnings": web_security_warnings,
        "alerts": alerts,
        "generated_at": now,
    }
    with _OVERVIEW_CACHE_LOCK:
        _OVERVIEW_CACHE = (time.monotonic(), copy.deepcopy(result))
    return result


@router.get("/system-bundle")
def system_bundle() -> dict[str, Any]:
    """Gebündelter System-/Diagnose-Abruf für schnellen Seitenaufbau ohne Request-Sturm."""
    from . import api_jobs, api_maintenance, api_push, api_ransomware

    cfg = get_config().snapshot()
    db = get_db()
    bundle: dict[str, Any] = {
        "generated_at": time.time(),
    }
    for key, fn in (
        ("overview", overview),
        ("doctor", doctor),
        ("copies", copies_matrix),
        ("logs", lambda: api_maintenance.list_logs(limit=200, query="")),
        ("database", api_maintenance.database_status),
        ("snapshots", api_maintenance.list_config_snapshots),
        ("audit", lambda: api_maintenance.audit_events(limit=100, event_type="")),
        ("scheduler", api_jobs.get_scheduler_state),
        ("push", api_push.push_status),
        ("ransomware", api_ransomware.get_ransomware_status),
        ("vpn", lambda: vpn_snapshot(_SnapshotConfig(cfg))),
    ):
        try:
            bundle[key] = fn()
        except Exception as exc:
            bundle[key] = {"error": str(exc)}
    try:
        from ..bitrot_scrub import scrub_status

        bundle["bitrot"] = scrub_status(cfg, db)
    except Exception as exc:
        bundle["bitrot"] = {"error": str(exc)}
    return bundle
