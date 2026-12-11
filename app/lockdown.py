"""Notfall-Lockdown: stoppt Jobs, pausiert den Scheduler und meldet alle ab."""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from .config_store import get_config
from .db import Database, get_db
from .push_notifications import send_push_notifications

logger = logging.getLogger(__name__)

_KEY = "lockdown"
_MAX_MOUNTS = 50
_MAX_REPORT_BYTES = 4096
_PAUSE_SECONDS = 31 * 24 * 3600
_DENIED = "keine Berechtigung (CAP_SYS_ADMIN fehlt)"
_DENIED_MARKERS = ("superuser", "only root", "permission denied", "not permitted")
_MOUNTINFO = Path("/proc/self/mountinfo")
_MOUNT_ESCAPE = re.compile(r"\\(040|011|012|134)")


class LockdownTransitionBusy(RuntimeError):
    pass


@contextmanager
def _transition(database: Database) -> Iterator[None]:
    from .jobs.locks import try_file_lock

    lock = try_file_lock("lockdown", directory=database.path.parent / "locks")
    if lock is None:
        raise LockdownTransitionBusy(
            "Ein Lockdown-Schritt läuft bereits. Bitte erneut prüfen."
        )
    with lock:
        yield


def lockdown_state(db: Database | None = None) -> dict[str, Any]:
    database = db or get_db()
    read = getattr(database, "runtime_get_strict", None)
    raw = read(_KEY, None) if callable(read) else database.runtime_get(_KEY, None)
    if raw is None:
        return {"active": False}
    if not isinstance(raw, dict) or type(raw.get("active")) is not bool:
        raise ValueError("Lockdown-Status ist beschädigt")
    return raw


def is_locked_down(db: Database | None = None) -> bool:
    return lockdown_state(db)["active"]


def _error(exc: BaseException) -> str:
    return (str(exc) or type(exc).__name__)[:200]


def _step(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
    try:
        return {"ok": True, "result": fn(*args, **kwargs)}
    except Exception as exc:
        logger.exception(
            "Lockdown-Schritt %s fehlgeschlagen", getattr(fn, "__name__", fn)
        )
        return {"ok": False, "error": _error(exc)}


def _mountpoints() -> list[str]:
    found: list[str] = []
    for pair in get_config().get("backup", "pairs", default=[]) or []:
        if not isinstance(pair, dict) or not pair.get("enabled", True):
            continue
        # rstrip: "/" fällt so heraus, damit nie das Root-Dateisystem remountet wird.
        mountpoint = str(pair.get("mountpoint") or "").strip().rstrip("/")
        if pair.get("require_mountpoint") and mountpoint.startswith("/"):
            if os.name == "posix":
                mountpoint = os.path.realpath(mountpoint)
            if mountpoint != "/" and mountpoint not in found:
                found.append(mountpoint)
    return found[:_MAX_MOUNTS]


def _mount_info(paths: set[str]) -> dict[str, tuple[list[str], bool]]:
    """Find exact mounts and their stable source, including read-only bind mounts."""
    if not paths:
        return {}
    found = {}
    ambiguous = set()

    def unescape(value: str) -> str:
        return _MOUNT_ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), value)

    with _MOUNTINFO.open(encoding="utf-8", errors="surrogateescape") as entries:
        for line in entries:
            before, separator, after = line.partition(" - ")
            fields, filesystem = before.split(), after.split()
            if not separator or len(fields) < 6 or len(filesystem) < 3:
                raise ValueError("Mount-Tabelle ist unvollständig")
            mountpoint = unescape(fields[4])
            if mountpoint not in paths:
                continue
            if mountpoint in found:
                ambiguous.add(mountpoint)
                continue
            identity = [unescape(filesystem[1]), unescape(fields[3]), filesystem[0]]
            read_only = "ro" in fields[5].split(",") or "ro" in filesystem[2].split(",")
            found[mountpoint] = (identity, read_only)
    return {path: mount for path, mount in found.items() if path not in ambiguous}


def _mounts_to_verify(state: dict[str, Any]) -> dict[str, list[str] | None]:
    if "mounts_to_verify" in state:
        mounts = state["mounts_to_verify"]
        if not isinstance(mounts, dict) or any(
            not isinstance(path, str)
            or not path.startswith("/")
            or path == "/"
            or (
                identity is not None
                and (
                    not isinstance(identity, list)
                    or len(identity) != 3
                    or any(not isinstance(value, str) for value in identity)
                )
            )
            for path, identity in mounts.items()
        ):
            raise ValueError("Aufgezeichnete Mounts des Lockdowns sind beschädigt")
        return mounts.copy()

    # Older lock states only stored successful entries in the clipped report.
    report = state.get("report") or {}
    mounts = {
        path: None
        for entry in report.get("remount") or []
        if isinstance(entry, dict)
        and entry.get("ok") is True
        and isinstance(path := entry.get("mountpoint"), str)
        and path.startswith("/")
        and path != "/"
    }
    if report.get("remount_omitted"):
        for path in _mountpoints():
            mounts.setdefault(path, None)
    return mounts


def _secure_mounts(
    database: Database, state: dict[str, Any], run: Callable[..., Any]
) -> list[dict[str, Any]]:
    candidates = _mountpoints()
    current = _mount_info(set(candidates))
    tracked = state["mounts_to_verify"]
    new_mounts = set()
    for path, (identity, read_only) in current.items():
        if not read_only and path not in tracked:
            tracked[path] = identity
            new_mounts.add(path)

    # Persist the expected filesystem before making any change. An interrupted
    # activation must retain the mount checks even when the report was never saved.
    if new_mounts:
        database.runtime_set(_KEY, state)

    report = []
    failed_new_mounts = set()
    for path in candidates:
        mount = current.get(path)
        if mount is None:
            report.append(
                {
                    "mountpoint": path,
                    "ok": False,
                    "error": "Mount fehlt oder ist nicht eindeutig",
                }
            )
        elif mount[1]:
            report.append(
                {
                    "mountpoint": path,
                    "ok": True,
                    "error": None,
                    "already_read_only": True,
                }
            )
        elif tracked[path] not in (None, mount[0]):
            report.append(
                {
                    "mountpoint": path,
                    "ok": False,
                    "error": "Ein anderes Dateisystem ist eingehängt",
                }
            )
        else:
            entry = _remount_ro(path, run)
            report.append(entry)
            if not entry["ok"] and path in new_mounts:
                failed_new_mounts.add(path)

    # A failed command may still have changed a mount. Only forget a new
    # candidate after confirming it still has its original writable state.
    if failed_new_mounts:
        try:
            after = _mount_info(failed_new_mounts)
        except (OSError, ValueError):
            logger.exception(
                "Fehlgeschlagene Lockdown-Remounts konnten nicht geprüft werden"
            )
        else:
            for path, mount in after.items():
                if mount == (tracked[path], False):
                    del tracked[path]
    return report


def _remount_ro(mountpoint: str, run: Callable[..., Any]) -> dict[str, Any]:
    try:
        result = run(
            ["mount", "-o", "remount,ro", mountpoint],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env={
                **os.environ,
                "LC_ALL": "C",
            },  # englische Meldungen für die Rechteerkennung
        )
        stderr = str(result.stderr or "").strip()
        if result.returncode == 0:
            error = None
        elif any(marker in stderr.lower() for marker in _DENIED_MARKERS):
            error = _DENIED
        else:
            error = (
                stderr.splitlines()[-1] if stderr else f"Exit-Code {result.returncode}"
            )[:200]
    except FileNotFoundError:
        error = "mount-Programm nicht gefunden"
    except subprocess.TimeoutExpired:
        error = "Zeitüberschreitung nach 20 s"
    except Exception as exc:
        error = _error(exc)
    return {"mountpoint": mountpoint, "ok": error is None, "error": error}


def _fit(report: dict[str, Any]) -> None:
    """Kürzt die Remount-Liste auf 4 KB; erfolgreiche Einträge bleiben am längsten."""
    entries = report["remount"]
    while (
        entries
        and len(json.dumps(report, ensure_ascii=False, default=str).encode("utf-8"))
        > _MAX_REPORT_BYTES
    ):
        failed = [index for index, entry in enumerate(entries) if not entry["ok"]]
        entries.pop(failed[-1] if failed else -1)
        report["remount_omitted"] = report.get("remount_omitted", 0) + 1


def _previous_pause(database: Database) -> dict[str, Any] | None:
    from .scheduler_control import scheduler_state

    current = lockdown_state(database)
    if current["active"]:
        # Erneute Aktivierung: die Pause vor dem ersten Lockdown bleibt maßgeblich.
        return current.get("previous_pause")
    state = scheduler_state(database)
    return {key: state[key] for key in ("paused", "until", "reason")}


def activate_lockdown(
    *,
    actor: str,
    reason: str,
    db: Database | None = None,
    run: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    database = db or get_db()
    with _transition(database):
        return _activate_lockdown(
            actor=actor, reason=reason, database=database, run=run
        )


def _activate_lockdown(
    *, actor: str, reason: str, database: Database, run: Callable[..., Any]
) -> dict[str, Any]:
    # Spät importiert, damit Scheduler/Jobs is_locked_down ohne Importzyklus nutzen können.
    from .auth import bump_session_version
    from .jobs import rclone_sync, runtime_state
    from .jobs.pbs_backup import PBS_CANCEL_SCOPE
    from .scheduler_control import pause_scheduler

    actor = str(actor or "system").strip()[:128] or "system"
    reason = str(reason or "").strip()[:300]
    scopes = (runtime_state.DEFAULT_CANCEL_SCOPE, PBS_CANCEL_SCOPE)
    previous_pause = _step(_previous_pause, database)
    state = {
        "active": True,
        "since": time.time(),
        "actor": actor,
        "reason": reason,
        "report": {},
        "previous_pause": previous_pause.get("result") or {"paused": False},
        "mounts_to_verify": _mounts_to_verify(lockdown_state(database)),
    }
    report: dict[str, Any] = {"state": _step(database.runtime_set, _KEY, state)}
    report["cancel"] = {scope: _step(rclone_sync.cancel_job, scope) for scope in scopes}
    # graceful_sec=0: SIGTERM, einmal prüfen, dann sofort SIGKILL.
    report["kill"] = {
        scope: _step(runtime_state.terminate_active_processes, 0, scope=scope)
        for scope in scopes
    }
    report["scheduler"] = _step(
        lambda: pause_scheduler(
            seconds=_PAUSE_SECONDS,
            reason=f"Lockdown: {reason}",
            actor=actor,
            db=database,
        )["until"]
    )
    try:
        report["remount"] = _secure_mounts(database, state, run)
    except Exception as exc:
        logger.exception("Mountpoints für den Lockdown nicht lesbar")
        report["remount"], report["remount_error"] = [], _error(exc)
    _fit(report)
    state["report"] = report
    report["report_saved"] = _step(database.runtime_set, _KEY, state)
    report["audit"] = _step(
        database.audit_add,
        "lockdown_activated",
        actor=actor,
        details={"reason": reason, "report": report},
    )
    # Synchron vor dem Session-Bump: der widerruft alle Geräte und leert die Outbox.
    # Zeitlimit je Gerät: notifications.apns.timeout_seconds (höchstens 30 s).
    push = _step(
        send_push_notifications,
        "lockdown",
        "Notfall-Lockdown aktiviert",
        f"Grund: {reason}"[:300],
        db=database,
    )
    counts = push.pop("result", None) or {}
    push["delivered"] = counts.get("sent", 0)
    # Wiederholungen löscht der Bump gleich mit, sie erreichen kein Gerät mehr.
    push["failed"] = counts.get("failed", 0) + counts.get("retrying", 0)
    report["notify"] = push
    report["sessions"] = _step(bump_session_version)
    report["sessions_invalidated"] = report["sessions"]["ok"]
    return report


def release_lockdown(*, actor: str, db: Database | None = None) -> dict[str, Any]:
    database = db or get_db()
    with _transition(database):
        return _release_lockdown(actor=actor, database=database)


def _release_lockdown(*, actor: str, database: Database) -> dict[str, Any]:
    from .scheduler_control import pause_scheduler, resume_scheduler

    state = lockdown_state(database)
    if not state["active"]:
        return {"released": False, "manual_steps": []}
    expected = _mounts_to_verify(state)
    manual_steps = []
    blocked_mounts = []
    mount_info_failed = False
    try:
        current = _mount_info(set(expected))
    except (OSError, ValueError):
        logger.exception("Mounts beim Aufheben des Lockdowns nicht prüfbar")
        current = {}
        mount_info_failed = True

    for path, identity in expected.items():
        mount = current.get(path)
        if mount_info_failed:
            reason = "Mount-Status konnte nicht geprüft werden"
        elif mount is None:
            reason = "Mount fehlt oder ist nicht eindeutig"
        elif identity is not None and mount[0] != identity:
            reason = "Ein anderes Dateisystem ist eingehängt"
        elif mount[1]:
            reason = "Dateisystem ist noch schreibgeschützt"
            manual_steps.append(f"mount -o remount,rw {shlex.quote(path)}")
        else:
            continue
        blocked_mounts.append({"mountpoint": path, "reason": reason})

    if blocked_mounts:
        return {
            "released": False,
            "manual_steps": manual_steps,
            "blocked_mounts": blocked_mounts,
            "scheduler": {"restored_pause": False},
        }

    previous = state.get("previous_pause") or {}
    restored_pause = False
    if previous.get("paused") and previous.get("until"):
        try:
            pause_scheduler(
                until=float(previous["until"]),
                reason=str(previous.get("reason") or ""),
                actor=actor,
                db=database,
            )
            restored_pause = True
        except ValueError:  # vorherige Pause ist inzwischen abgelaufen
            pass
    if not restored_pause:
        resume_scheduler(actor=actor, db=database)
    database.runtime_delete(_KEY)
    database.audit_add(
        "lockdown_released",
        actor=str(actor or "system")[:128],
        details={"since": state.get("since"), "verified_mounts": list(expected)},
    )
    return {
        "released": True,
        "manual_steps": [],
        "scheduler": {"restored_pause": restored_pause},
    }
