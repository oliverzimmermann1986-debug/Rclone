"""Robuste rclone-Sync-/Backup-Jobs für Web-UI, CLI und Scheduler."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from ..airgap import airgap_session
from ..config_store import get_config
from ..db import get_db
from .. import protection
from ..preflight_matrix import exclude_filter_args
from ..rclone_args import (
    UnsafeRcloneConfigError,
    assert_safe_rclone_config,
    normalize_filter_aliases,
    redact_command_text,
    rclone_subprocess_env,
    validate_parsed_rclone_args,
    validate_rclone_args,
)
from . import runtime_state
from .log_tail import read_tail
from .pair_planner import has_overlapping_pairs, pairs_conflict, paths_overlap
from .scheduler import rclone_history_key
from ..utils import bounded_number as _bounded_number
from ..zfs_freeze import frozen_source

logger = logging.getLogger(__name__)

RCLONE_CACHE_DIR = os.getenv("RCLONE_CACHE_DIR", "/opt/rclone-sync/data/.rclone-cache")
DEFAULT_CANCEL_SCOPE = runtime_state.DEFAULT_CANCEL_SCOPE

_ACTIVE_PROCS: list[tuple[subprocess.Popen, str]] = []
_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PAIR_LOGS: dict[str, str] = {}
_ACTIVE_PAIR_LOGS_LOCK = threading.Lock()


class _SnapshotConfig:
    """Read-only Config-compatible view over one job's configuration snapshot."""

    def __init__(self, data: dict[str, Any]):
        self.data = data

    def get(self, *keys: str, default: Any = None) -> Any:
        current: Any = self.data
        for key in keys:
            if not isinstance(current, dict) or key not in current:
                return default
            current = current[key]
        return current


_CANCEL_EVENT = threading.Event()
_CANCEL_EVENTS: dict[str, threading.Event] = {
    DEFAULT_CANCEL_SCOPE: _CANCEL_EVENT,
}
_CANCEL_EVENTS_LOCK = threading.Lock()

_RESYNC_RE = re.compile(
    r"^\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?\s+"
    r"(?:ERROR\s*:|NOTICE:)\s+Bisync aborted\. Must run --resync to recover\.[ \t]*\r?$",
    re.IGNORECASE | re.MULTILINE,
)
_STATS_RE = re.compile(
    r"Transferred:\s*([^,\n]+?)(?:\s*/\s*([^,\n]+?))?"
    r"(?:,\s*(?:([\d.]+)%|-))?(?:,\s*([^,\n]+?/s))?(?:,\s*ETA\s*(\S+))?\s*$"
)
# --stats-one-line (Projektstandard): "1.234 GiB / 2 GiB, 61%, 10 MiB/s, ETA 1m (xfr#3/5)",
# bei 0 Bytes "0 B / 0 B, -, 0 B/s, ETA -"; optional mit Log-Präfix davor.
_STATS_ONE_LINE_RE = re.compile(
    r"(?:^|:\s)\s*([\d.]+\s*[KMGTPE]?i?B)\s*/\s*([\d.]+\s*[KMGTPE]?i?B),\s*"
    r"(?:([\d.]+)%|-),\s*([\d.]+\s*[KMGTPE]?i?B/s),\s*ETA\s*(\S+?)"
    r"(?:\s*\(xfr#(\d+)/(\d+)\))?\s*$"
)
_LOG_PREFIX_RE = re.compile(
    r"^(?:\d{4}[/.-]\d{2}[/.-]\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s+)?"
    r"(?:(?:DEBUG|INFO|NOTICE|WARNING|ERROR|CRITICAL)\s*:\s*)?",
    re.IGNORECASE,
)
_COUNTER_RE = re.compile(
    r"\b(Checks|Deleted|Renamed|Listed|Errors|Transferred)\s*:\s*"
    r"([\d,]+)(?:\s*/\s*([\d,]+))?",
    re.IGNORECASE,
)
_MAX_PROGRESS_READ_BYTES = 512 * 1024

_SINGLE_VALUE_RCLONE_FLAGS = {
    "--bwlimit",
    "--checkers",
    "--conflict-resolve",
    "--contimeout",
    "--log-level",
    "--low-level-retries",
    "--max-delete",
    "--max-delete-size",
    "--max-duration",
    "--max-lock",
    "--max-transfer",
    "--retries",
    "--stats-log-level",
    "--timeout",
    "--tpslimit",
    "--tpslimit-burst",
    "--transfers",
}
_PREFLIGHT_LOG_ARGS = [
    "--log-level",
    "NOTICE",
    "--log-format",
    "date,time",
    "--use-json-log=false",
]


class RcloneWatchdogTimeout(subprocess.TimeoutExpired):
    """Kennzeichnet, welcher anwendungsseitige Watchdog ausgelöst hat."""

    def __init__(self, cmd: list[str], limit_sec: float, *, reason: str):
        super().__init__(cmd, limit_sec)
        self.watchdog_reason = reason


def _progress_marker(raw_line: str) -> tuple[str, tuple[str, ...] | str] | None:
    """Extrahiert stabilen Fortschritt und ignoriert reine Stats-Herzschläge."""

    line = _LOG_PREFIX_RE.sub("", raw_line.strip()).strip()
    if not line:
        return None

    transferred = _STATS_RE.search(line)
    if transferred:
        return (
            "transferred",
            tuple(
                (transferred.group(index) or "").strip().casefold()
                for index in (1, 2, 3)
            ),
        )

    one_line = _STATS_ONE_LINE_RE.search(line)
    if one_line:
        return (
            "one_line_transferred",
            tuple(
                (one_line.group(index) or "").strip().casefold()
                for index in (1, 2, 3, 6, 7)
            ),
        )

    counters = tuple(
        (
            match.group(1).casefold(),
            match.group(2).replace(",", ""),
            (match.group(3) or "").replace(",", ""),
        )
        for match in _COUNTER_RE.finditer(line)
    )
    if counters:
        return ("counters", tuple("|".join(item) for item in counters))

    folded = line.casefold()
    if folded.startswith(("elapsed time:", "eta ")):
        return None
    # Unstrukturierte Ausgaben (z. B. einzelne kopierte Dateien) zählen genau
    # einmal. Zeitstempel wurden oben entfernt, damit derselbe Fehler/Heartbeat
    # den Stall-Watchdog nicht unbegrenzt verschiebt.
    return ("log", line)


class _LogProgressTracker:
    def __init__(self) -> None:
        self._partial = ""
        self._structured: dict[str, tuple[str, ...] | str] = {}
        self._recent_logs: list[str] = []

    def feed(self, chunk: str) -> bool:
        text = self._partial + chunk
        lines = re.split(r"[\r\n]+", text)
        if text and not text.endswith(("\r", "\n")):
            self._partial = lines.pop()
        else:
            self._partial = ""
        advanced = False
        for raw_line in lines:
            marker = _progress_marker(raw_line)
            if marker is None:
                continue
            kind, value = marker
            if kind == "log":
                normalized = str(value)
                if normalized in self._recent_logs:
                    continue
                self._recent_logs.append(normalized)
                del self._recent_logs[:-64]
                advanced = True
                continue
            if self._structured.get(kind) != value:
                self._structured[kind] = value
                advanced = True
        return advanced


def _read_new_log_output(log_file: Path, offset: int) -> tuple[str, int]:
    try:
        size = log_file.stat().st_size
    except OSError:
        return "", offset
    if size < offset:
        offset = 0
    if size <= offset:
        return "", size
    start = offset
    if size - start > _MAX_PROGRESS_READ_BYTES:
        start = size - _MAX_PROGRESS_READ_BYTES
    try:
        with log_file.open("rb") as reader:
            reader.seek(start)
            raw = reader.read(_MAX_PROGRESS_READ_BYTES)
    except OSError:
        return "", offset
    return raw.decode("utf-8", errors="replace"), size


def _rclone_cache_args(verb: Optional[str] = None) -> list[str]:
    Path(RCLONE_CACHE_DIR).mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(RCLONE_CACHE_DIR, 0o700)
    except OSError:
        pass
    args = ["--cache-dir", RCLONE_CACHE_DIR]
    if verb == "bisync":
        workdir = str(Path(RCLONE_CACHE_DIR) / "bisync")
        Path(workdir).mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(workdir, 0o700)
        except OSError:
            pass
        args += ["--workdir", workdir]
    return args


def read_log_tail(path: Path, max_bytes: int = 1024 * 1024) -> str:
    return read_tail(path, max_bytes=max_bytes)


def get_active_pair_logs() -> dict[str, str]:
    with _ACTIVE_PAIR_LOGS_LOCK:
        logs = dict(_ACTIVE_PAIR_LOGS)
    state = runtime_state.load_run_state() or {}
    if state.get("status") == "running":
        for name, pair in (state.get("pairs") or {}).items():
            if pair.get("status") == "running" and pair.get("log_file"):
                logs[str(name)] = str(pair["log_file"])
    return logs


def get_runtime_state() -> Optional[dict[str, Any]]:
    return runtime_state.load_run_state()


def _set_active_pair_log(name: str, log_file: Optional[Path]) -> None:
    with _ACTIVE_PAIR_LOGS_LOCK:
        if log_file is None:
            _ACTIVE_PAIR_LOGS.pop(name, None)
        else:
            _ACTIVE_PAIR_LOGS[name] = str(log_file)


def _register_proc(
    proc: subprocess.Popen,
    *,
    pair_name: str = "",
    log_file: str = "",
    cancel_scope: str = DEFAULT_CANCEL_SCOPE,
    run_id: str = "",
) -> None:
    normalized_scope = runtime_state._scope_name(cancel_scope)
    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS.append((proc, normalized_scope))
    executable = (
        str(proc.args[0])
        if isinstance(proc.args, (list, tuple)) and proc.args
        else "rclone"
    )
    runtime_state.register_process(
        proc.pid,
        pair_name=pair_name,
        log_file=log_file,
        scope=normalized_scope,
        executable=executable,
        run_id=run_id,
    )


def _unregister_proc(proc: subprocess.Popen) -> bool:
    """Entfernt Marker nur für einen sicher beendeten und gereapten Prozess."""
    try:
        if proc.poll() is None:
            return False
    except OSError:
        return False
    with _ACTIVE_PROCS_LOCK:
        before = len(_ACTIVE_PROCS)
        _ACTIVE_PROCS[:] = [item for item in _ACTIVE_PROCS if item[0] is not proc]
        removed = len(_ACTIVE_PROCS) != before
    if removed:
        runtime_state.unregister_process(proc.pid)
    return removed


def _terminate_proc(
    proc: subprocess.Popen, *, graceful_sec: float = 10, forceful_sec: float = 5
) -> None:
    """Beendet und reapt einen Prozess; unbestätigte Exits schlagen geschlossen fehl."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (AttributeError, ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=max(0.0, float(graceful_sec)))
        return
    except subprocess.TimeoutExpired:
        pass
    except OSError:
        if proc.poll() is not None:
            return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (AttributeError, ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=max(0.0, float(forceful_sec)))
    except subprocess.TimeoutExpired as exc:
        if proc.poll() is None:
            raise runtime_state.ProcessTerminationError(
                f"Prozess {proc.pid} ist auch nach SIGKILL nicht sicher beendet"
            ) from exc
    except OSError as exc:
        if proc.poll() is None:
            raise runtime_state.ProcessTerminationError(
                f"Exit von Prozess {proc.pid} konnte nach SIGKILL nicht bestätigt werden"
            ) from exc


def _cancel_event(scope: str = DEFAULT_CANCEL_SCOPE) -> threading.Event:
    normalized_scope = runtime_state._scope_name(scope)
    with _CANCEL_EVENTS_LOCK:
        return _CANCEL_EVENTS.setdefault(normalized_scope, threading.Event())


def cancel_job(scope: str = DEFAULT_CANCEL_SCOPE) -> dict[str, Any]:
    """Beendet laufende rclone-Prozesse auch aus CLI-/Scheduler-Prozessen."""
    normalized_scope = runtime_state._scope_name(scope)
    _cancel_event(normalized_scope).set()
    marker_error: OSError | None = None
    termination_error: OSError | None = None
    try:
        runtime_state.request_cancel_marker(normalized_scope)
    except OSError as exc:
        marker_error = exc
        logger.exception(
            "Cancel-Signal für Scope %s konnte nicht dauerhaft gespeichert werden",
            normalized_scope,
        )
    try:
        killed = runtime_state.terminate_active_processes(
            graceful_sec=8,
            scope=normalized_scope,
            request_cancel=False,
        )
    except OSError as exc:
        killed = 0
        termination_error = exc
        logger.exception(
            "Registrierte Prozesse für Scope %s konnten nicht vollständig geprüft werden",
            normalized_scope,
        )
    # Fallback für einen Marker-Schreibfehler im aktuellen Prozess.
    with _ACTIVE_PROCS_LOCK:
        local_procs = [
            proc for proc, proc_scope in _ACTIVE_PROCS if proc_scope == normalized_scope
        ]
    for proc in local_procs:
        try:
            if proc.poll() is None:
                _terminate_proc(proc, graceful_sec=2)
            _unregister_proc(proc)
        except runtime_state.ProcessTerminationError as exc:
            if termination_error is None:
                termination_error = exc
            logger.error(
                "Lokaler Prozess %s blieb nach Cancel unbestätigt aktiv",
                getattr(proc, "pid", "?"),
            )

    signal_persisted = marker_error is None
    process_scan_ok = termination_error is None
    ok = signal_persisted and process_scan_ok

    def _notify_cancelled() -> None:
        try:
            from ..notifications import notify

            title = "Sync abgebrochen" if ok else "Sync-Abbruch unvollständig"
            if ok:
                message = f"{killed} rclone-Prozess(e) beendet"
            elif not process_scan_ok:
                message = (
                    "Mindestens ein Prozess-Exit konnte nicht sicher bestätigt werden"
                )
            else:
                message = (
                    "Lokale Prozesse wurden beendet, aber das dauerhafte "
                    "Cancel-Signal konnte nicht zuverlässig gesetzt werden"
                )
            notify(
                "cancelled",
                title,
                message,
            )
        except Exception:
            logger.exception("Cancel-Benachrichtigung fehlgeschlagen")

    # Benachrichtigungen dürfen den Cancel-Request nicht blockieren.
    threading.Thread(
        target=_notify_cancelled, name="notify-cancelled", daemon=True
    ).start()
    result: dict[str, Any] = {
        "ok": ok,
        "killed": killed,
        "scope": normalized_scope,
        "signal_persisted": signal_persisted,
        "process_scan_ok": process_scan_ok,
    }
    if not ok:
        result["error"] = (
            "Abbruchsignal konnte nicht zuverlässig an alle Worker übermittelt werden"
        )
        result["error_code"] = (
            "cancel_signal_persist_failed"
            if marker_error is not None
            else "cancel_process_scan_failed"
        )
    return result


def is_cancelled(scope: str = DEFAULT_CANCEL_SCOPE) -> bool:
    normalized_scope = runtime_state._scope_name(scope)
    return _cancel_event(normalized_scope).is_set() or runtime_state.cancel_requested(
        normalized_scope
    )


def reset_cancel(scope: str = DEFAULT_CANCEL_SCOPE) -> None:
    normalized_scope = runtime_state._scope_name(scope)
    _cancel_event(normalized_scope).clear()
    runtime_state.reset_cancel_marker(normalized_scope)


def _is_remote(path: str) -> bool:
    return bool(
        path
        and not Path(path).is_absolute()
        and not path.startswith("-")
        and ":" in path
    )


def _safe_name(value: str, fallback: str = "pair") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or fallback)).strip("._")
    return cleaned[:80] or fallback


def _parse_rclone_args(value: Any, *, allow_unsafe: bool = False) -> list[str]:
    return validate_rclone_args(value, allow_unsafe=allow_unsafe)


def _split_lines(value: Any) -> list[str]:
    if not value:
        return []
    raw = value if isinstance(value, list) else str(value).splitlines()
    return [
        str(item).strip()
        for item in raw
        if str(item).strip() and not str(item).strip().startswith("#")
    ]


def _structured_rclone_args(
    settings: dict[str, Any], *, verb: Optional[str] = None
) -> list[str]:
    if not isinstance(settings, dict):
        return []
    args: list[str] = []
    numeric_or_string = {
        "transfers": "--transfers",
        "checkers": "--checkers",
        "retries": "--retries",
        "low_level_retries": "--low-level-retries",
        "tpslimit": "--tpslimit",
        "tpslimit_burst": "--tpslimit-burst",
        "max_transfer": "--max-transfer",
        "max_duration": "--max-duration",
        "contimeout": "--contimeout",
        "timeout": "--timeout",
        "bwlimit": "--bwlimit",
        "log_level": "--log-level",
    }
    for key, flag in numeric_or_string.items():
        value = settings.get(key)
        if value not in (None, ""):
            args.append(f"{flag}={value}")

    if verb in {"sync", "bisync"}:
        max_delete = settings.get("max_delete")
        if max_delete not in (None, ""):
            args.append(f"--max-delete={max_delete}")
        max_delete_size = settings.get("max_delete_size")
        if max_delete_size not in (None, ""):
            args.append(f"--max-delete-size={max_delete_size}")
        if settings.get("delete_excluded"):
            args.append("--delete-excluded")

    bool_flags = {
        "fast_list": "--fast-list",
        "track_renames": "--track-renames",
        "metadata": "--metadata",
        "create_empty_src_dirs": "--create-empty-src-dirs",
        "ignore_existing": "--ignore-existing",
        "drive_acknowledge_abuse": "--drive-acknowledge-abuse",
    }
    for key, flag in bool_flags.items():
        if settings.get(key):
            args.append(flag)

    # ignore_errors ist bei sync/bisync gefährlich, weil es Löschungen trotz
    # I/O-Fehlern erlauben kann. Nur mit bewusstem allow_unsafe_flags übernehmen.
    if settings.get("ignore_errors") and settings.get("allow_unsafe_flags"):
        args.append("--ignore-errors")
    return args


def _dedupe_single_value_rclone_args(args: list[str]) -> list[str]:
    """Behält für strukturierte Einzelwert-Flags nur die letzte Vorgabe.

    Freie Legacy-Argumente stehen vor den kanonischen globalen/Pair-Werten. Ohne
    diese Normalisierung erscheinen z. B. ``--transfers`` und ``--checkers``
    doppelt im Befehl; rclone nimmt zwar den letzten Wert, Plan und Logs sind dann
    aber missverständlich. Wiederholbare Filter-Flags bleiben unangetastet.
    """

    chunks: list[tuple[Optional[str], list[str]]] = []
    index = 0
    while index < len(args):
        token = str(args[index])
        flag = token.split("=", 1)[0]
        if flag not in _SINGLE_VALUE_RCLONE_FLAGS:
            chunks.append((None, [token]))
            index += 1
            continue
        if "=" in token or index + 1 >= len(args):
            chunks.append((flag, [token]))
            index += 1
            continue
        chunks.append((flag, [token, str(args[index + 1])]))
        index += 2

    last_occurrence = {
        flag: index for index, (flag, _tokens) in enumerate(chunks) if flag is not None
    }
    normalized: list[str] = []
    for index, (flag, tokens) in enumerate(chunks):
        if flag is None or last_occurrence[flag] == index:
            normalized.extend(tokens)
    return normalized


RESERVED_SUBTREES = ("Sicherpfad", ".sicherpfad-snapshots", ".rclone-versions", ".zfs")


def _protected_filter_args(
    args: list[str], *, leading_rules: list[str] | None = None
) -> list[str]:
    """Compile filters once, with reserved paths ahead of every user include.

    rclone groups include/exclude/filter flag types independently of CLI order.
    Converting all of them to one ordered rule stream prevents an early include
    from bypassing the Vault exclusions. Filter resets and files-from overrides
    cannot coexist with these mandatory protections, including expert mode.
    """
    args = normalize_filter_aliases(args)
    groups: dict[str, list[str]] = {
        key: []
        for key in (
            "--include",
            "--include-from",
            "--exclude",
            "--exclude-from",
            "--filter",
            "--filter-from",
        )
    }
    remainder: list[str] = []
    index = 0
    while index < len(args):
        token = str(args[index])
        flag, sep, value = token.partition("=")
        if flag in {"--files-from", "--files-from-raw", "--files-from0"}:
            raise ValueError("files-from würde den verbindlichen Vault-Schutz umgehen")
        if flag == "--delete-excluded" and (
            not sep or value.lower() not in {"false", "0"}
        ):
            raise ValueError(
                "delete-excluded gefährdet geschützte Vault- und Recovery-Kopien"
            )
        group = "--filter-from" if flag == "--filters-file" else flag
        if group not in groups:
            remainder.append(token)
            index += 1
            continue
        if not sep:
            index += 1
            if index >= len(args):
                raise ValueError(f"Wert fehlt für {flag}")
            value = str(args[index])
        if group.endswith("-from"):
            path = Path(value)
            if value == "-" or not path.is_file() or path.stat().st_size > 1024 * 1024:
                raise ValueError("Filterdatei fehlt oder überschreitet 1 MiB")
            values = [
                line.strip()
                for line in path.read_text(encoding="utf-8-sig").splitlines()
            ]
            groups[group].extend(
                line for line in values if line and not line.startswith(("#", ";"))
            )
        else:
            groups[group].append(value.strip())
        index += 1
    rules = [f"- /{name}/**" for name in RESERVED_SUBTREES]
    # Preflight-Ausschlüsse direkt hinter den Schutzregeln. Danach Ausschlüsse
    # vor Einschlüssen: rclone nimmt die erste passende Regel, sonst könnte ein
    # breites Include explizite Excludes aushebeln (tests/test_reserved_paths.py).
    rules.extend(leading_rules or [])
    ordered_groups = (
        "--exclude",
        "--exclude-from",
        "--filter",
        "--filter-from",
        "--include",
        "--include-from",
    )
    for group in ordered_groups:
        for value in groups[group]:
            if group.startswith("--filter"):
                if value == "!":
                    raise ValueError(
                        "Filter-Reset (!) würde den verbindlichen Vault-Schutz entfernen"
                    )
                rules.append(value)
            else:
                rules.append(f"{'+' if group.startswith('--include') else '-'} {value}")
    if groups["--include"] or groups["--include-from"]:
        rules.append("- **")
    return remainder + [
        value for rule in dict.fromkeys(rules) for value in ("--filter", rule)
    ]


def _bisync_filter_snapshot(args: list[str], cfg) -> list[str]:
    """Give bisync an immutable combined rules file so its hash guard applies."""
    rules: list[str] = []
    rest: list[str] = []
    index = 0
    while index < len(args):
        if args[index] == "--filter":
            rules.append(args[index + 1])
            index += 2
        else:
            rest.append(args[index])
            index += 1
    content = "\n".join(rules) + "\n"
    digest = hashlib.sha256(content.encode()).hexdigest()
    directory = (
        Path(cfg.get("paths", "data_dir", default="/opt/rclone-sync/data"))
        / ".protected-filters"
    )
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{digest}.txt"
    if not target.is_file() or target.read_text(encoding="utf-8") != content:
        fd, name = tempfile.mkstemp(prefix="filter-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
            os.replace(name, target)
        finally:
            Path(name).unlink(missing_ok=True)
    return rest + ["--filters-file", str(target)]


def _filter_args(cfg, pair: dict[str, Any], verb: str) -> list[str]:
    args: list[str] = []
    for pattern in _split_lines(pair.get("include")):
        args += [
            "--include",
            pattern[2:].strip() if pattern.startswith("+ ") else pattern,
        ]
    for pattern in _split_lines(pair.get("exclude")):
        args += [
            "--exclude",
            pattern[2:].strip() if pattern.startswith("- ") else pattern,
        ]
    for rule in _split_lines(pair.get("filter")):
        args += ["--filter", rule]

    for key, flag in (
        ("include_file", "--include-from"),
        ("exclude_file", "--exclude-from"),
    ):
        value = str(pair.get(key) or "").strip()
        if value:
            if not Path(value).is_file():
                raise ValueError(f"{key} nicht gefunden: {value}")
            args += [flag, value]

    # Pair-Datei überschreibt die globale Filterdatei. Bisync nutzt bewusst
    # --filters-file, damit rclone Änderungen hasht und einen Resync erzwingt.
    filter_file = str(
        pair.get("filter_file") or cfg.get("backup", "filter_file", default="") or ""
    ).strip()
    if filter_file:
        if not Path(filter_file).is_file():
            raise ValueError(
                f"filter_file gesetzt, aber nicht vorhanden: {filter_file}"
            )
        args += ["--filters-file" if verb == "bisync" else "--filter-from", filter_file]
    return _protected_filter_args(args)


def command_to_string(cmd: list[str]) -> str:
    rendered = " ".join(shlex.quote(str(item)) for item in cmd)
    return redact_command_text(rendered)


def _pair_warnings(pair: dict[str, Any], *, dry_run: bool) -> list[str]:
    warnings: list[str] = []
    name = pair.get("name") or "?"
    direction = str(pair.get("direction") or "bisync").lower().strip()
    mode = str(pair.get("mode") or "bisync").lower().strip()
    destructive = direction == "bisync" or (
        direction in {"pull", "push"} and mode == "sync"
    )
    if destructive and not dry_run:
        warnings.append(f"{name}: {mode} kann Dateien löschen. Erst Dry-Run prüfen.")
        if not pair.get("allow_delete"):
            warnings.append(
                f"{name}: produktiver {mode} ist ohne allow_delete gesperrt."
            )
        if pair.get("max_delete") in (None, "", -1, "-1"):
            warnings.append(f"{name}: kein begrenztes max_delete am Pair gesetzt.")
    if direction in {"bisync", "push"} and pair.get("min_local_files", 1) in (0, "0"):
        warnings.append(
            f"{name}: min_local_files=0 deaktiviert den lokalen Mount-/Quellschutz."
        )
    if pair.get("exclude") and pair.get("include"):
        warnings.append(
            f"{name}: include und exclude kombiniert — Filterreihenfolge prüfen."
        )
    if pair.get("require_mountpoint") and not pair.get("mountpoint"):
        warnings.append(
            f"{name}: require_mountpoint prüft mangels mountpoint den lokalen Pair-Pfad selbst."
        )
    if not pair.get("remote") or not pair.get("local"):
        warnings.append(f"{name}: remote/local unvollständig.")
    return warnings


def _count_files_up_to(path: Path, limit: int) -> int:
    if limit <= 0:
        return 0
    count = 0
    for _root, _dirs, files in os.walk(path):
        count += len(files)
        if count >= limit:
            return count
    return count


def _run_rclone_command(
    cmd: list[str],
    log_file: Path,
    *,
    timeout_sec: float,
    max_runtime_sec: float | None = None,
    append: bool = False,
    header: Optional[str] = None,
    pair_name: str = "",
    extra_env: Optional[dict[str, str]] = None,
    cancel_scope: str = DEFAULT_CANCEL_SCOPE,
    run_id: str = "",
    pre_spawn_check: Optional[Callable[[], tuple[bool, str]]] = None,
) -> int:
    normalized_scope = runtime_state._scope_name(cancel_scope)
    mode = "a" if append else "w"
    with log_file.open(mode, encoding="utf-8") as handle:
        try:
            os.chmod(log_file, 0o600)
        except OSError:
            pass
        if header:
            handle.write(header)
            handle.flush()
        if is_cancelled(normalized_scope):
            return 130
        if pre_spawn_check is not None:
            check_ok, check_message = pre_spawn_check()
            if not check_ok:
                raise RuntimeError(
                    f"Sicherheits-Recheck direkt vor Prozessstart fehlgeschlagen: "
                    f"{check_message}"
                )
        if is_cancelled(normalized_scope):
            return 130
        # Capture the existing prefix before the child can emit output. Reading
        # the offset after registration would discard early progress messages.
        handle.flush()
        log_offset = os.fstat(handle.fileno()).st_size
        proc = subprocess.Popen(
            cmd,
            stdout=handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env={**rclone_subprocess_env(), **(extra_env or {})},
        )
        try:
            _register_proc(
                proc,
                pair_name=pair_name,
                log_file=str(log_file),
                cancel_scope=normalized_scope,
                run_id=run_id,
            )
        except Exception:
            _terminate_proc(proc, graceful_sec=2)
            _unregister_proc(proc)
            raise
        # ``timeout_hours`` ist ein Stall-Watchdog, kein pauschales Laufzeitlimit.
        # Regelmäßige, aber unveränderte rclone-Stats sind nur Herzschläge und
        # dürfen die Frist nicht verlängern. Ein separates absolutes Limit ist
        # optional und wird unabhängig von echtem Fortschritt durchgesetzt.
        inactivity_timeout = max(0.01, float(timeout_sec))
        now = time.monotonic()
        deadline = now + inactivity_timeout
        progress_tracker = _LogProgressTracker()
        hard_deadline = (
            now + float(max_runtime_sec)
            if max_runtime_sec is not None and float(max_runtime_sec) > 0
            else None
        )
        activity_check_interval = min(1.0, max(0.01, inactivity_timeout / 10.0))
        next_activity_check = now + activity_check_interval
        try:
            while True:
                rc = proc.poll()
                if rc is not None:
                    return int(rc)
                if is_cancelled(normalized_scope):
                    _terminate_proc(proc)
                    return 130
                now = time.monotonic()
                if now >= next_activity_check:
                    chunk, log_offset = _read_new_log_output(log_file, log_offset)
                    if chunk and progress_tracker.feed(chunk):
                        deadline = now + inactivity_timeout
                        if pair_name and run_id:
                            try:
                                runtime_state.update_pair(
                                    run_id,
                                    pair_name,
                                    "running",
                                    last_progress_at=time.time(),
                                )
                            except OSError:
                                logger.warning(
                                    "[%s] Fortschrittsstatus konnte nicht gespeichert werden",
                                    pair_name,
                                )
                    next_activity_check = now + activity_check_interval
                if hard_deadline is not None and now >= hard_deadline:
                    _terminate_proc(proc)
                    raise RcloneWatchdogTimeout(
                        cmd, float(max_runtime_sec), reason="max_runtime"
                    )
                if now >= deadline:
                    _terminate_proc(proc)
                    raise RcloneWatchdogTimeout(
                        cmd, inactivity_timeout, reason="stalled"
                    )
                time.sleep(min(0.25, activity_check_interval))
        finally:
            _unregister_proc(proc)


def _global_verb_args(cfg, verb: str) -> list[str]:
    backup = cfg.get("backup", default={}) or {}
    args: list[str] = []
    bwlimit = str(backup.get("bwlimit") or "").strip()
    if bwlimit:
        args += ["--bwlimit", bwlimit]
    if backup.get("immutable"):
        args.append("--immutable")
    if verb == "bisync":
        conflict = str(backup.get("conflict_resolve") or "auto").strip().lower()
        if conflict not in {"", "auto", "none"}:
            args += ["--conflict-resolve", conflict]
        # Herkunft im Namen, je Seite eigene Nummer (a.txt.conflict-path1-1, Default
        # --conflict-loser num); pathname überschreibt laut Doku vorhandene .path2.
        # shortcut: Namensform nur aus https://rclone.org/bisync/ (--conflict-suffix),
        # nicht gegen echtes rclone geprüft; ändert sie sich, conflicts.CONFLICT_RE anpassen.
        args += ["--conflict-suffix", "conflict-path1-,conflict-path2-"]
        if backup.get("resilient", True):
            args.append("--resilient")
        if backup.get("recover", True):
            args.append("--recover")
        max_lock = str(backup.get("max_lock") or "2m").strip()
        if max_lock:
            args += ["--max-lock", max_lock]
    return args


def _resolve_backup_path(root: str, spec: str, stamp: str) -> str:
    resolved = spec.replace("{date}", stamp)
    if _is_remote(resolved) or resolved.startswith("/"):
        return resolved
    separator = "" if root.endswith(("/", ":")) else "/"
    return f"{root}{separator}{resolved}"


def _backup_dir_args(
    cfg, pair: dict[str, Any], verb: str, src: str, dst: str
) -> list[str]:
    backup = cfg.get("backup", default={}) or {}
    generic = str(pair.get("backup_dir") or backup.get("backup_dir") or "").strip()
    stamp = datetime.now().strftime("%Y-%m-%dT%H-%M-%S")

    def checked_backup_path(root: str, spec: str) -> str:
        if any(ch in spec for ch in ("\x00", "\r", "\n")) or ".." in re.split(
            r"[:/\\]+", spec.replace("{date}", "x")
        ):
            raise ValueError(
                "backup_dir enthält unzulässige Zeichen oder Pfadnavigation"
            )
        resolved = _resolve_backup_path(root, spec, stamp)
        if (_is_remote(spec) or spec.startswith("/")) and any(
            _paths_overlap(resolved, endpoint) for endpoint in (src, dst)
        ):
            raise ValueError(
                "backup_dir darf nicht mit Quell- oder Zielpfad überlappen"
            )
        return resolved

    if verb == "bisync":
        dir1 = str(pair.get("backup_dir1") or backup.get("backup_dir1") or "").strip()
        dir2 = str(pair.get("backup_dir2") or backup.get("backup_dir2") or "").strip()
        if generic and not (_is_remote(generic) or generic.startswith("/")):
            dir1 = dir1 or generic
            dir2 = dir2 or generic
        args: list[str] = []
        if dir1:
            args += ["--backup-dir1", checked_backup_path(src, dir1)]
        if dir2:
            args += ["--backup-dir2", checked_backup_path(dst, dir2)]
        if generic and not dir1 and not dir2:
            logger.warning(
                "Absolutes backup_dir kann bei bisync nicht beiden Seiten sicher zugeordnet werden; nutze backup_dir1/backup_dir2"
            )
        return args
    if generic:
        return ["--backup-dir", checked_backup_path(dst, generic)]
    return []


def _remote_reachable(
    path: str, timeout: int = 90, *, allow_missing: bool = False
) -> tuple[bool, str]:
    if not path:
        return False, "Pfad leer"
    if _is_remote(path):
        try:
            env = rclone_subprocess_env()
            env["RCLONE_LOG_LEVEL"] = "NOTICE"
            result = subprocess.run(
                [
                    "rclone",
                    "lsjson",
                    "--stat",
                    "--no-mimetype",
                    "--no-modtime",
                    "--contimeout",
                    "15s",
                    "--low-level-retries",
                    "15",
                    *_rclone_cache_args(),
                    "--",
                    path,
                ],
                capture_output=True,
                text=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                env=env,
            )
            if result.returncode == 0:
                return True, "ok"
            error = (result.stderr or result.stdout or "").strip()[:500]
            lowered_error = error.lower()
            missing = result.returncode in {3, 4} or any(
                token in lowered_error
                for token in (
                    "directory not found",
                    "object not found",
                    "path not found",
                )
            )
            if missing and allow_missing:
                return True, "Ziel wird beim ersten Sync angelegt"
            if missing and not allow_missing and not error:
                return (
                    False,
                    f"Remote-Pfad nicht gefunden (rclone exit {result.returncode})",
                )
            if (
                "google drive api has not been used in project" in lowered_error
                or "service_disabled" in lowered_error
                or "accessnotconfigured" in lowered_error
            ):
                project_match = re.search(
                    r"\bproject\s+(\d{6,20})\b", error, re.IGNORECASE
                )
                project_hint = (
                    f" im Google-Cloud-Projekt {project_match.group(1)}"
                    if project_match
                    else ""
                )
                return (
                    False,
                    f"Google Drive API{project_hint} ist noch nicht aktiviert "
                    "(Error 403) ? bitte in der Google Cloud Console unter "
                    "?APIs & Dienste ? Google Drive API? aktivieren",
                )
            if (
                "ratelimitexceeded" in lowered_error
                or "rate_limit_exceeded" in lowered_error
            ):
                return (
                    False,
                    "Google Drive API-Limit erreicht (geteilte rclone client_id "
                    "überlastet – bitte erneut versuchen oder eigene Google OAuth "
                    "Client-ID hinterlegen)",
                )
            if not error:
                from ..rclone_args import inspect_rclone_config

                remote_prefix = path.split(":", 1)[0].strip()
                try:
                    cfg_report = inspect_rclone_config()
                except Exception:
                    cfg_report = {}
                for token_entry in cfg_report.get("expiring_tokens") or []:
                    if str(
                        token_entry.get("remote") or ""
                    ).casefold() == remote_prefix.casefold() and (
                        token_entry.get("needs_attention")
                        or (
                            token_entry.get("expired")
                            and not token_entry.get("has_refresh_token")
                        )
                    ):
                        return (
                            False,
                            f"OAuth-Anmeldung für Remote '{remote_prefix}' abgelaufen "
                            f"oder ungültig (rclone exit={result.returncode}) – "
                            "bitte Remote neu verbinden",
                        )
                return (
                    False,
                    f"rclone lsjson --stat exit={result.returncode} "
                    "(keine Detailmeldung von rclone)",
                )
            return False, f"rclone lsjson --stat exit={result.returncode}: {error}"
        except subprocess.TimeoutExpired:
            return False, f"Timeout nach {timeout}s"
        except FileNotFoundError:
            return False, "rclone Binary nicht gefunden"
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    local = Path(path)
    if local.exists() and local.is_dir():
        return True, "ok"
    if allow_missing and local.parent.exists() and local.parent.is_dir():
        return True, "Ziel wird beim ersten Sync angelegt"
    return False, f"Verzeichnis nicht erreichbar: {path}"


def _format_bytes(value: int) -> str:
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if abs(amount) < 1024 or unit == "PiB":
            return f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{value} B"


def _pair_stats(path: str) -> tuple[int, str]:
    """Ein einzelner rclone-size-Aufruf statt kompletter Doppel-Traversierung."""
    try:
        result = subprocess.run(
            ["rclone", "size", "--json", *_rclone_cache_args(), "--", path],
            capture_output=True,
            text=True,
            timeout=180,
            stdin=subprocess.DEVNULL,
            env=rclone_subprocess_env(),
        )
        if result.returncode != 0:
            return 0, "?"
        data = json.loads(result.stdout or "{}")
        count = int(data.get("count") or 0)
        size = int(data.get("bytes") or 0)
        return count, _format_bytes(size)
    except Exception as exc:
        logger.warning("Stats für %s nicht verfügbar: %s", path, exc)
        return 0, "?"


def _paths_overlap(a: str, b: str) -> bool:
    return paths_overlap(a, b)


def _has_overlapping_pairs(pairs: list[dict[str, Any]]) -> bool:
    return has_overlapping_pairs(pairs)


def _build_pair_command(
    pair: dict[str, Any],
    base_args: list[str],
    dry_run: bool,
    *,
    config_snapshot: Optional[dict[str, Any]] = None,
    exclude_paths: list[str] | None = None,
) -> tuple[list[str], str, str, str]:
    remote = str(pair["remote"])
    local = str(pair["local"])
    cfg = (
        _SnapshotConfig(config_snapshot)
        if config_snapshot is not None
        else get_config()
    )
    backup = cfg.get("backup", default={}) or {}

    direction = str(pair.get("direction") or "bisync").lower().strip()
    mode = str(pair.get("mode") or "bisync").lower().strip()
    if direction == "bisync":
        verb, src, dst, mode = "bisync", remote, local, "bisync"
    elif direction == "pull":
        verb, src, dst = ("sync" if mode == "sync" else "copy"), remote, local
    elif direction == "push":
        verb, src, dst = ("sync" if mode == "sync" else "copy"), local, remote
    else:
        raise ValueError(f"Unbekannte direction: {direction}")

    # Reject destructive commands before reading filters or creating bisync's
    # on-disk filter snapshot. A denied run must have no preparation side effects.
    if verb in {"sync", "bisync"} and not dry_run:
        if backup.get("require_delete_confirmation", True) and not pair.get(
            "allow_delete", False
        ):
            raise ValueError(
                f"Produktiver {verb} ist gesperrt: Pair-Option allow_delete fehlt"
            )
        effective_max_delete = pair.get(
            "max_delete", (backup.get("tuning") or {}).get("max_delete")
        )
        if backup.get("require_max_delete_for_sync", True) and effective_max_delete in (
            None,
            "",
            -1,
            "-1",
        ):
            raise ValueError(
                f"Produktiver {verb} ist gesperrt: begrenztes max_delete fehlt"
            )

    allow_unsafe = bool(backup.get("allow_unsafe_rclone_args", False))
    effective_args = validate_parsed_rclone_args(
        list(base_args), allow_unsafe=allow_unsafe
    )
    effective_args += _global_verb_args(cfg, verb)
    effective_args += _structured_rclone_args(backup.get("tuning") or {}, verb=verb)
    effective_args += _structured_rclone_args(pair, verb=verb)
    effective_args += _filter_args(cfg, pair, verb)
    effective_args += _parse_rclone_args(
        pair.get("rclone_args"), allow_unsafe=allow_unsafe
    )
    effective_args += _backup_dir_args(cfg, pair, verb, src, dst)
    effective_args = _dedupe_single_value_rclone_args(effective_args)
    leading_rules: list[str] = []
    if exclude_paths:
        if verb == "bisync":
            raise ValueError(
                "Ausschlüsse sind bei bisync nicht möglich (Filteränderung erfordert Resync)"
            )
        leading_rules = exclude_filter_args(exclude_paths)[1::2]
    effective_args = _protected_filter_args(effective_args, leading_rules=leading_rules)
    if verb == "bisync":
        effective_args = _bisync_filter_snapshot(effective_args, cfg)

    stats_interval = str((backup.get("tuning") or {}).get("stats_interval") or "10s")
    has_stats_level = any(
        str(arg).split("=", 1)[0] == "--stats-log-level" for arg in effective_args
    )
    cmd = [
        "rclone",
        verb,
        *_rclone_cache_args(verb),
        "--stats",
        stats_interval,
        "--stats-one-line",
        *([] if has_stats_level else ["--stats-log-level", "NOTICE"]),
    ]
    cmd += effective_args
    if dry_run and "--dry-run" not in cmd:
        cmd.append("--dry-run")
        options = {argument.split("=", 1)[0] for argument in effective_args}
        custom_logging = bool(
            options & {"--quiet", "--verbose", "--log-format", "--use-json-log"}
        ) or any(re.fullmatch(r"-[A-Za-z]*[qv][A-Za-z]*", option) for option in options)
        redirected_logging = any(
            os.getenv(key)
            for key in (
                "RCLONE_QUIET",
                "RCLONE_VERBOSE",
                "RCLONE_LOG_FILE",
                "RCLONE_SYSLOG",
                "RCLONE_LOG_SYSTEMD",
            )
        )
        if not (allow_unsafe or custom_logging or redirected_logging):
            # The matrix parser needs text NOTICE records even when production
            # uses a more restrictive log level.
            cmd = _dedupe_single_value_rclone_args(cmd + _PREFLIGHT_LOG_ARGS)
    cmd += ["--", src, dst]
    return cmd, verb, direction, mode


def _nearest_existing_path(path: Path) -> Optional[Path]:
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return current if current.exists() else None


def _local_endpoint_fields(pair: dict[str, Any]) -> list[tuple[str, Path]]:
    endpoints: list[tuple[str, Path]] = []
    for field in ("remote", "local"):
        value = str(pair.get(field) or "")
        if value and not _is_remote(value):
            endpoints.append((field, Path(value)))
    return endpoints


def _endpoint_guard_settings(
    pair: dict[str, Any], field: str, path: Path
) -> dict[str, Any]:
    direction = str(pair.get("direction") or "bisync").lower()
    if field == "remote":
        # Mountpoint und Sentinel sind laut Schema relativ zum kanonischen
        # ``local``-Pfad. Ein zweiter lokaler Endpunkt darf diese Guards nicht
        # versehentlich erben; für ihn gilt weiterhin min_remote_files.
        require_mountpoint = False
        mountpoint = path
        sentinel = ""
        min_files = pair.get("min_remote_files", 0)
        destination = direction in {"push", "bisync"}
    else:
        require_mountpoint = bool(pair.get("require_mountpoint", False))
        mountpoint = Path(str(pair.get("mountpoint") or path))
        sentinel = str(pair.get("sentinel_file") or "").strip()
        min_files = pair.get("min_local_files", 1)
        destination = direction in {"pull", "bisync"}
    try:
        min_files_value = max(0, int(min_files if min_files is not None else 0))
    except (TypeError, ValueError):
        min_files_value = 0 if field == "remote" else 1
    if field == "remote":
        check_min_files = direction in {"pull", "bisync"} or min_files_value > 0
    else:
        check_min_files = True
    return {
        "require_mountpoint": require_mountpoint,
        "mountpoint": mountpoint,
        "sentinel": sentinel,
        "min_files": min_files_value,
        "check_min_files": check_min_files,
        "destination": destination,
    }


def _local_endpoint_parent_guard(path: Path) -> tuple[bool, str]:
    """Prevent another local UID from replacing an endpoint before rclone opens it.

    This guards the root's directory entries, not concurrently edited contents.
    Root-owned sticky temporary parents are safe only for an already owned child.
    """
    if os.name != "posix":
        return True, ""
    allowed = {0, os.geteuid()}
    child = path.absolute()
    for parent in child.parents:
        try:
            info = parent.lstat()
        except FileNotFoundError:
            child = parent
            continue
        except OSError:
            return False, f"Pfadvorfahr kann nicht geprüft werden: {parent}"
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in allowed:
            return False, f"Unsicherer oder fremder Pfadvorfahr: {parent}"
        if info.st_mode & 0o022:
            try:
                child_info = child.lstat()
                sticky_owned = bool(
                    info.st_uid == 0
                    and info.st_mode & stat.S_ISVTX
                    and child_info.st_uid in allowed
                    and not stat.S_ISLNK(child_info.st_mode)
                )
            except OSError:
                sticky_owned = False
            if not sticky_owned:
                return (
                    False,
                    f"Pfadvorfahr ist durch andere Benutzer austauschbar: {parent}",
                )
        child = parent
    if path.is_symlink():
        return False, f"Lokale Endpunkte dürfen keine symbolischen Links sein: {path}"
    return True, ""


def _check_local_endpoint(
    pair: dict[str, Any],
    field: str,
    path: Path,
    *,
    include_counts: bool,
    include_free_space: bool,
) -> tuple[bool, str]:
    trusted, explanation = _local_endpoint_parent_guard(path)
    if not trusted:
        return False, explanation
    settings = _endpoint_guard_settings(pair, field, path)
    label = "Remote-Lokalpfad" if field == "remote" else "Lokaler Pfad"
    require_mountpoint = bool(settings["require_mountpoint"])
    mountpoint = settings["mountpoint"]

    if require_mountpoint:
        if not mountpoint.exists() or not os.path.ismount(mountpoint):
            return False, f"Erwarteter Mountpoint ist nicht eingehängt: {mountpoint}"
        try:
            path.resolve().relative_to(mountpoint.resolve())
        except (ValueError, OSError, RuntimeError):
            return False, f"{label} liegt nicht unter dem Mountpoint: {mountpoint}"

    sentinel = str(settings["sentinel"])
    if sentinel and not (path / sentinel).is_file():
        return False, f"Sentinel-Datei fehlt: {path / sentinel}"

    if include_free_space and settings["destination"]:
        try:
            min_free_gb = max(0.0, float(pair.get("min_free_gb", 0) or 0))
        except (TypeError, ValueError):
            min_free_gb = 0.0
        if min_free_gb > 0:
            usage_target = _nearest_existing_path(path)
            if usage_target is None:
                return False, f"Freier Speicher konnte für {path} nicht bestimmt werden"
            free_gb = shutil.disk_usage(usage_target).free / (1024**3)
            if free_gb < min_free_gb:
                return (
                    False,
                    f"Zu wenig freier Speicher unter {usage_target}: "
                    f"{free_gb:.1f} GiB < {min_free_gb:.1f} GiB",
                )

    min_files = int(settings["min_files"])
    if include_counts and settings["check_min_files"] and min_files > 0:
        if not path.exists():
            setting_name = (
                "min_remote_files" if field == "remote" else "min_local_files"
            )
            return False, (
                f"{label} fehlt: {path}. Für ein bewusst neues Ziel "
                f"{setting_name}=0 setzen; andernfalls wird ein fehlender Mount vermutet."
            )
        count = _count_files_up_to(path, min_files)
        if count < min_files:
            setting_name = (
                "min_remote_files" if field == "remote" else "min_local_files"
            )
            return False, (
                f"Nur {count} Dateien unter {path}, {setting_name}={min_files}; "
                "Mount-Drop vermutet."
            )
    return True, "ok"


def _path_identity(path: Path) -> dict[str, Any]:
    resolved = path.resolve(strict=True)
    info = resolved.stat()
    return {
        "resolved": str(resolved),
        "device": int(info.st_dev),
        "inode": int(info.st_ino),
    }


def _capture_local_endpoint_guards(
    pair: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    guards: dict[str, dict[str, Any]] = {}
    for field, path in _local_endpoint_fields(pair):
        settings = _endpoint_guard_settings(pair, field, path)
        guard: dict[str, Any] = {
            "path": str(path),
            "identity": _path_identity(path),
        }
        if settings["require_mountpoint"]:
            guard["mountpoint_identity"] = _path_identity(settings["mountpoint"])
        sentinel = str(settings["sentinel"])
        if sentinel:
            guard["sentinel_identity"] = _path_identity(path / sentinel)
        guards[field] = guard
    return guards


def _prepare_local_destinations(pair: dict[str, Any]) -> None:
    for field, path in _local_endpoint_fields(pair):
        settings = _endpoint_guard_settings(pair, field, path)
        if settings["destination"] and not path.exists():
            path.mkdir(parents=True, exist_ok=True)


def _recheck_local_endpoint_guards(
    pair: dict[str, Any], guards: dict[str, dict[str, Any]]
) -> tuple[bool, str]:
    for field, path in _local_endpoint_fields(pair):
        ok, message = _check_local_endpoint(
            pair,
            field,
            path,
            include_counts=False,
            include_free_space=False,
        )
        if not ok:
            return False, message
        guard = guards.get(field)
        if guard is None:
            return False, f"Kein Identitäts-Snapshot für {field} vorhanden"
        try:
            if _path_identity(path) != guard["identity"]:
                return False, f"Pfadidentität hat sich geändert: {path}"
            settings = _endpoint_guard_settings(pair, field, path)
            if settings["require_mountpoint"] and _path_identity(
                settings["mountpoint"]
            ) != guard.get("mountpoint_identity"):
                return False, (
                    f"Mountpoint-Identität hat sich geändert: {settings['mountpoint']}"
                )
            sentinel = str(settings["sentinel"])
            if sentinel and _path_identity(path / sentinel) != guard.get(
                "sentinel_identity"
            ):
                return False, f"Sentinel-Identität hat sich geändert: {path / sentinel}"
        except (KeyError, OSError, RuntimeError, ValueError) as exc:
            return False, f"Pfadidentität konnte nicht bestätigt werden: {exc}"
    return True, "ok"


def _remote_file_count(path: str, timeout: int = 120) -> tuple[Optional[int], str]:
    try:
        result = subprocess.run(
            ["rclone", "size", "--json", *_rclone_cache_args(), "--", path],
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            env=rclone_subprocess_env(),
        )
        if result.returncode != 0:
            return None, (
                result.stderr or result.stdout or f"exit {result.returncode}"
            ).strip()[:500]
        data = json.loads(result.stdout or "{}")
        return int(data.get("count") or 0), "ok"
    except subprocess.TimeoutExpired:
        return None, f"Timeout nach {timeout}s"
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return None, str(exc)


def _precheck_pair(pair: dict[str, Any]) -> tuple[bool, str]:
    remote = str(pair.get("remote") or "")
    local = str(pair.get("local") or "")
    direction = str(pair.get("direction") or "bisync").lower()

    remote_is_destination = direction == "push"
    local_is_destination = direction == "pull"
    remote_ok, remote_msg = _remote_reachable(
        remote, allow_missing=remote_is_destination
    )
    local_ok, local_msg = _remote_reachable(local, allow_missing=local_is_destination)
    if not remote_ok or not local_ok:
        return (
            False,
            f"Pre-Check fehlgeschlagen (remote: {remote_msg} / local: {local_msg})",
        )

    min_remote_files = max(0, int(pair.get("min_remote_files", 0) or 0))
    if min_remote_files > 0 and direction in {"pull", "bisync"} and _is_remote(remote):
        remote_count, remote_count_msg = _remote_file_count(remote)
        if remote_count is None:
            return (
                False,
                f"Remote-Dateischutz konnte nicht geprüft werden: {remote_count_msg}",
            )
        if remote_count < min_remote_files:
            return (
                False,
                f"Nur {remote_count} Dateien unter {remote}, min_remote_files={min_remote_files}.",
            )

    for field, path in _local_endpoint_fields(pair):
        endpoint_ok, endpoint_message = _check_local_endpoint(
            pair,
            field,
            path,
            include_counts=True,
            include_free_space=True,
        )
        if not endpoint_ok:
            return False, endpoint_message
    return True, "ok"


def parse_final_stats(log_tail: str) -> dict[str, Any]:
    """Parst die letzte rclone-'Transferred:'-Byte-Zeile aus einem Log-Ausschnitt.

    Im mehrzeiligen Abschlussblock folgt ihr eine 'Transferred:'-Zeile mit der
    Dateizahl; die liefert ``files_transferred``/``files_total``.
    """
    files: dict[str, int] = {}
    for line in reversed(log_tail.splitlines()):
        match = _STATS_RE.search(line)
        if not match:
            continue
        done, total = (match.group(1) or "").strip(), (match.group(2) or "").strip()
        if not match.group(4) and not re.search(r"\d\s*[KMGTPE]?i?B", done):
            if not files and done.isdigit() and total.isdigit():
                files = {"files_transferred": int(done), "files_total": int(total)}
            continue
        return {
            "transferred": done or None,
            "total": total or None,
            "percent": float(match.group(3)) if match.group(3) else None,
            "speed": match.group(4).strip() if match.group(4) else None,
            "eta": match.group(5),
            **files,
        }
    for line in reversed(log_tail.splitlines()):
        match = _STATS_ONE_LINE_RE.search(line)
        if not match:
            continue
        result: dict[str, Any] = {
            "transferred": match.group(1).strip(),
            "total": match.group(2).strip(),
            "percent": float(match.group(3)) if match.group(3) else None,
            "speed": match.group(4).strip(),
            "eta": match.group(5),
        }
        if match.group(6):
            result["files_transferred"] = int(match.group(6))
            result["files_total"] = int(match.group(7))
        return result
    return {}


def _first_run_resync_allowed(
    pair: dict[str, Any], backup: dict[str, Any], pair_name: str
) -> bool:
    """Erlaubt den Baseline-Resync genau einmal: solange das Pair noch nie
    erfolgreich gelaufen ist. Danach ist ein Resync-Verlangen ein Störfall,
    der bewusst per auto_resync freigegeben werden muss."""
    if not bool(
        pair.get("auto_resync_first_run", backup.get("auto_resync_first_run", True))
    ):
        return False
    try:
        from ..db import get_db

        state = get_db().pair_baseline_state(
            pair_name,
            history_key=rclone_history_key(pair),
        )
        if state == "new":
            return True
        if state == "ambiguous":
            logger.warning(
                "[%s] Baseline-Historie ist nicht eindeutig; automatischer "
                "Erststart-Resync bleibt gesperrt",
                pair_name,
            )
        return False
    except Exception:
        logger.exception(
            "[%s] Erststart-Prüfung fehlgeschlagen; Resync bleibt gesperrt", pair_name
        )
        return False


def _sync_pair(
    pair: dict[str, Any],
    args: list[str],
    log_dir: Path,
    dry_run: bool,
    timeout_sec: int,
    max_runtime_sec: int | None,
    run_id: str,
    config_snapshot: dict[str, Any],
    exclude_paths: list[str] | None = None,
) -> dict[str, Any]:
    call = (pair, args, log_dir, dry_run, timeout_sec, max_runtime_sec, run_id)
    if not pair.get("airgap_device"):
        return _sync_mounted_pair(*call, config_snapshot, exclude_paths)
    name = str(pair["name"])
    airgap: dict[str, Any] = {}
    try:
        # Prechecks, Pfad-Guards und Nacharbeiten brauchen das eingebundene Gerät.
        with airgap_session(pair) as airgap:
            summary = _sync_mounted_pair(*call, config_snapshot, exclude_paths)
    except (RuntimeError, ValueError) as exc:
        logger.error("[%s] %s", name, exc)
        summary = {
            "name": name,
            "remote": str(pair["remote"]),
            "local": str(pair["local"]),
            "log_file": "",
            "ok": False,
            "error": str(exc),
            "dry_run": dry_run,
            "skipped": True,
        }
        runtime_state.update_pair(run_id, name, "error", error=str(exc))
    summary["airgap"] = airgap
    eject_error = ((airgap or {}).get("eject") or {}).get("error")
    if eject_error:
        summary.setdefault("warning", f"Airgap-Gerät nicht ausgeworfen: {eject_error}")
    return summary


def _sync_mounted_pair(
    pair: dict[str, Any],
    args: list[str],
    log_dir: Path,
    dry_run: bool,
    timeout_sec: int,
    max_runtime_sec: int | None,
    run_id: str,
    config_snapshot: dict[str, Any],
    exclude_paths: list[str] | None,
) -> dict[str, Any]:
    name = str(pair["name"])
    remote = str(pair["remote"])
    local = str(pair["local"])
    summary: dict[str, Any] = {
        "name": name,
        "remote": remote,
        "local": local,
        "log_file": "",
        "ok": False,
        "error": "",
        "dry_run": dry_run,
    }
    if exclude_paths:
        summary["excluded_paths"] = list(exclude_paths)

    runtime_state.update_pair(run_id, name, "checking")
    try:
        assert_safe_rclone_config()
    except UnsafeRcloneConfigError as exc:
        message = str(exc)
        logger.error("[%s] %s", name, message)
        summary.update({"error": message, "skipped": True})
        runtime_state.update_pair(run_id, name, "error", error=message)
        return summary
    ok, message = _precheck_pair(pair)
    if not ok:
        logger.error("[%s] %s", name, message)
        summary.update({"error": message, "skipped": True})
        runtime_state.update_pair(run_id, name, "error", error=message)
        # Der aggregierte ``sync_error`` am Laufende enthält Job-ID und alle
        # fehlgeschlagenen Datenwege. Eine zusätzliche sofortige APNs-Meldung
        # würde denselben Fehler doppelt anzeigen.
        return summary

    try:
        _prepare_local_destinations(pair)
        endpoint_guards = _capture_local_endpoint_guards(pair)
    except (OSError, RuntimeError, ValueError) as exc:
        summary.update(
            {
                "error": f"Lokale Pfadidentität konnte nicht fixiert werden: {exc}",
                "skipped": True,
            }
        )
        runtime_state.update_pair(run_id, name, "error", error=summary["error"])
        return summary

    log_file = (
        log_dir / f"sync-{_safe_name(name)}-{datetime.now():%Y%m%d-%H%M%S-%f}.log"
    )
    summary["log_file"] = str(log_file)
    _set_active_pair_log(name, log_file)
    runtime_state.update_pair(
        run_id,
        name,
        "running",
        log_file=str(log_file),
        started_at=time.time(),
        last_progress_at=time.time(),
        stall_timeout_sec=timeout_sec,
        max_runtime_sec=max_runtime_sec,
    )

    backup = config_snapshot.get("backup") or {}
    collect_stats = bool(backup.get("collect_pre_post_stats", False))
    if collect_stats:
        cloud_files, cloud_size = _pair_stats(remote)
        local_files_before, local_size_before = _pair_stats(local)
        summary.update(
            {
                "cloud_files": cloud_files,
                "cloud_size": cloud_size,
                "local_files_before": local_files_before,
                "local_size_before": local_size_before,
            }
        )

    freeze = ExitStack()
    frozen: dict[str, Any] = {"active": False, "source": local}
    try:
        if pair.get("sqlite_backup") and not dry_run:
            from ..sqlite_consistency import sqlite_consistent_source

            sqlite_info = freeze.enter_context(sqlite_consistent_source(pair))
            if sqlite_info.get("active"):
                summary["sqlite_backup"] = sqlite_info
        if pair.get("zfs_snapshot") and not dry_run:
            frozen = freeze.enter_context(frozen_source(pair))
            if frozen["active"]:
                summary["zfs_snapshot"] = frozen
        cmd, verb, direction, mode = _build_pair_command(
            {**pair, "local": frozen["source"]},
            args,
            dry_run,
            config_snapshot=config_snapshot,
            exclude_paths=exclude_paths,
        )
        if dry_run:
            separator = cmd.index("--")
            if (
                cmd[separator - len(_PREFLIGHT_LOG_ARGS) : separator]
                == _PREFLIGHT_LOG_ARGS
            ):
                summary["preflight_log_format"] = "rclone-text-v1"
        summary.update(
            {
                "verb": verb,
                "direction": direction,
                "mode": mode,
                "command": command_to_string(cmd),
            }
        )
        logger.info("[%s] [%s/%s] %s", name, direction, mode, summary["command"])

        if is_cancelled():
            summary["error"] = "Vor Start abgebrochen"
            summary["cancelled"] = True
            runtime_state.update_pair(run_id, name, "cancelled", error=summary["error"])
            return summary

        quarantine_db = None if dry_run else get_db()
        if quarantine_db is not None and protection.active_quarantine(
            quarantine_db, pair=pair, configured_pairs=backup.get("pairs") or ()
        ):
            summary.update({"error": "Datenweg ist quarantänisiert", "skipped": True})
            runtime_state.update_pair(run_id, name, "error", error=summary["error"])
            return summary

        pre_hook_name = str(pair.get("pre_hook") or "").strip()
        if pre_hook_name:
            from ..hooks import HookSecurityError, run_hook

            try:
                hook_res = run_hook(
                    pre_hook_name,
                    phase="pre",
                    pair_name=name,
                    direction=direction,
                    mode=mode,
                    dry_run=dry_run,
                    status="",
                    config_snapshot=config_snapshot,
                )
            except (HookSecurityError, ValueError) as exc:
                hook_res = {
                    "ok": False,
                    "hook": pre_hook_name,
                    "phase": "pre",
                    "error": str(exc),
                }
            summary["pre_hook"] = hook_res
            if not hook_res.get("ok"):
                message = (
                    f"Pre-Hook '{pre_hook_name}' fehlgeschlagen: "
                    f"{hook_res.get('error') or 'Exit != 0'}"
                )
                logger.error("[%s] %s", name, message)
                summary.update({"error": message, "skipped": True})
                runtime_state.update_pair(run_id, name, "error", error=message)
                return summary

        if is_cancelled():
            summary["error"] = "Vor Start abgebrochen"
            summary["cancelled"] = True
            runtime_state.update_pair(run_id, name, "cancelled", error=summary["error"])
            return summary

        anomaly_finding: dict[str, Any] | None = None
        if not dry_run:
            if direction in {"push", "bisync"}:
                from ..ransomware_guard import preflight_ransomware_guard

                rw_finding = preflight_ransomware_guard(
                    get_db(),
                    pair=pair,
                    backup=backup,
                    source=local if frozen["active"] else str(cmd[-2]),
                )
                if rw_finding.get("blocked"):
                    message = str(
                        rw_finding.get("message")
                        or "Ransomware-/Canary-Schutz hat den Lauf gestoppt."
                    )
                    logger.error("[%s] %s", name, message)
                    summary.update(
                        {
                            "error": message,
                            "skipped": True,
                            "quarantined": True,
                            "ransomware": rw_finding,
                        }
                    )
                    runtime_state.update_pair(run_id, name, "error", error=message)
                    from ..notifications import notify

                    notify(
                        "anomaly_blocked",
                        f"{name}: Ransomware-/Canary-Stopp",
                        message,
                        run_id=run_id,
                        pair=name,
                    )
                    return summary
            snapshot_config = _SnapshotConfig(config_snapshot)
            anomaly_finding = protection.preflight_anomaly_guard(
                get_db(),
                pair=pair,
                backup=backup,
                # Guard misst den echten Pfad, nicht den kurzlebigen Snapshot.
                source=local if frozen["active"] else str(cmd[-2]),
                filter_args=_filter_args(snapshot_config, pair, "sync"),
            )
            if anomaly_finding.get("blocked"):
                file_drop = float(anomaly_finding.get("file_drop_percent") or 0)
                size_drop = float(anomaly_finding.get("size_drop_percent") or 0)
                message = (
                    "Anomalieprüfung konnte die Quelle nicht messen; Lauf wurde quarantänisiert."
                    if anomaly_finding.get("reason") == "measurement_failed"
                    else (
                        "Unerwarteter Rückgang der Quelle: "
                        f"Dateien {file_drop:.1f} %, Größe {size_drop:.1f} %. "
                        "Lauf wurde quarantänisiert."
                    )
                )
                logger.error("[%s] %s", name, message)
                summary.update(
                    {
                        "error": message,
                        "skipped": True,
                        "quarantined": True,
                        "anomaly": anomaly_finding,
                    }
                )
                runtime_state.update_pair(run_id, name, "error", error=message)
                from ..notifications import notify

                notify(
                    "anomaly_blocked",
                    f"{name}: Sicherheitsstopp",
                    message,
                    run_id=run_id,
                    pair=name,
                )
                return summary

        def pre_spawn_check() -> tuple[bool, str]:
            if not dry_run and protection.active_quarantine(
                get_db(), pair=pair, configured_pairs=backup.get("pairs") or ()
            ):
                return False, "Datenweg wurde vor dem Prozessstart quarantänisiert"
            return _recheck_local_endpoint_guards(pair, endpoint_guards)

        rc = _run_rclone_command(
            cmd,
            log_file,
            timeout_sec=timeout_sec,
            max_runtime_sec=max_runtime_sec,
            header="# Sicherpfad Änderungsmatrix\n"
            if summary.get("preflight_log_format")
            else None,
            pair_name=name,
            run_id=run_id,
            pre_spawn_check=pre_spawn_check,
        )
        log_tail = read_log_tail(log_file)
        needs_resync = (
            verb == "bisync" and rc != 0 and bool(_RESYNC_RE.search(log_tail))
        )
        auto_resync = bool(pair.get("auto_resync", backup.get("auto_resync", False)))
        first_run_resync = False
        if needs_resync and not auto_resync:
            first_run_resync = _first_run_resync_allowed(pair, backup, name)
        if needs_resync and (auto_resync or first_run_resync) and not is_cancelled():
            mode_value = (
                str(pair.get("resync_mode") or backup.get("resync_mode") or "")
                .strip()
                .lower()
            )
            separator_index = cmd.index("--")
            resync_flags = ["--resync"]
            if mode_value and mode_value != "path1":
                resync_flags += ["--resync-mode", mode_value]
            resync_cmd = [*cmd[:separator_index], *resync_flags, *cmd[separator_index:]]
            if first_run_resync:
                logger.warning(
                    "[%s] Erstlauf: Baseline-Resync wird automatisch ausgeführt", name
                )
                summary["resync"] = "first_run"
            else:
                logger.warning("[%s] automatischer Resync wird ausgeführt", name)
                summary["resync"] = "auto"
            rc = _run_rclone_command(
                resync_cmd,
                log_file,
                timeout_sec=timeout_sec,
                max_runtime_sec=max_runtime_sec,
                append=True,
                header="\n\n=== AUTO RESYNC ===\n\n",
                pair_name=name,
                run_id=run_id,
                pre_spawn_check=pre_spawn_check,
            )
            summary["resync_return_code"] = rc
            log_tail = read_log_tail(log_file)
        elif needs_resync:
            summary["resync_required"] = True

        summary["return_code"] = rc
        summary.update(parse_final_stats(log_tail))
        summary["cancelled"] = is_cancelled() or rc == 130
        summary["ok"] = rc == 0 and not summary["cancelled"]
        if summary["ok"] and not dry_run:
            try:
                trend = protection.evaluate_transfer_trend(
                    get_db(),
                    pair=pair,
                    current_transferred=summary.get("transferred"),
                )
                summary["transfer_trend"] = trend
                if trend.get("spike"):
                    summary.setdefault(
                        "warning",
                        str(
                            trend.get("message")
                            or "Transfervolumen deutlich über dem 7-Läufe-Mittelwert"
                        ),
                    )
            except Exception:
                logger.exception("[%s] Transfer-Trend-Auswertung fehlgeschlagen", name)
        post_hook_name = str(pair.get("post_hook") or "").strip()
        if post_hook_name and not summary["cancelled"]:
            from ..hooks import HookSecurityError, run_hook

            try:
                post_res = run_hook(
                    post_hook_name,
                    phase="post",
                    pair_name=name,
                    direction=direction,
                    mode=mode,
                    dry_run=dry_run,
                    status="ok" if rc == 0 else "error",
                    config_snapshot=config_snapshot,
                )
            except (HookSecurityError, ValueError) as exc:
                post_res = {
                    "ok": False,
                    "hook": post_hook_name,
                    "phase": "post",
                    "error": str(exc),
                }
            summary["post_hook"] = post_res
            if not post_res.get("ok"):
                warn_msg = (
                    f"Post-Hook '{post_hook_name}' fehlgeschlagen: "
                    f"{post_res.get('error') or 'Exit != 0'}"
                )
                logger.warning("[%s] %s", name, warn_msg)
                summary.setdefault("warning", warn_msg)
        if summary["ok"] and anomaly_finding is not None:
            protection.record_anomaly_baseline(
                get_db(),
                pair=pair,
                measurement=anomaly_finding.get("measurement"),
            )
        if (
            summary["ok"]
            and not dry_run
            and not is_cancelled()
            and pair.get("recovery_snapshots")
        ):
            from ..recovery_snapshots import capture_if_enabled

            try:
                summary["recovery_snapshot"] = capture_if_enabled(
                    snapshot_config.data, pair
                )
            except Exception as exc:
                logger.exception(
                    "[%s] Vollständiger Recovery-Stand fehlgeschlagen", name
                )
                summary["recovery_snapshot"] = {"status": "error", "error": str(exc)}
                summary["warning"] = (
                    "Sicherung erfolgreich; vollständiger Recovery-Stand konnte nicht erstellt werden"
                )
        if summary["ok"] and not dry_run and not is_cancelled():
            # Lokal: versions_lifecycle importiert aus diesem Modul.
            from ..versions_lifecycle import apply_lifecycle

            try:
                lifecycle_db = get_db()
                if lifecycle_db is not None and protection.active_quarantine(
                    lifecycle_db, pair=pair, configured_pairs=backup.get("pairs") or ()
                ):
                    summary.setdefault(
                        "warning",
                        "Versionsordner wegen aktiver Quarantäne nicht ausgedünnt",
                    )
                    lifecycle = {"skipped": True}
                else:
                    lifecycle = apply_lifecycle(config_snapshot, pair, dry_run=False)
            except Exception:
                logger.exception("[%s] Versionsordner-Ausdünnung fehlgeschlagen", name)
                summary.setdefault(
                    "warning", "Sicherung erfolgreich; Versionsordner nicht ausgedünnt"
                )
            else:
                if not lifecycle.get("skipped"):
                    summary["versions_lifecycle"] = lifecycle
                    if lifecycle["warnings"] or any(
                        root.get("error") or root["failed"]
                        for root in lifecycle["roots"]
                    ):
                        summary.setdefault(
                            "warning",
                            "Sicherung erfolgreich; Versionsordner nur teilweise ausgedünnt",
                        )
        if not summary["ok"]:
            if summary["cancelled"]:
                summary["error"] = "Abgebrochen"
            elif summary.get("resync_required"):
                summary["error"] = "rclone verlangt einen geprüften --resync-Lauf"
            else:
                summary["error"] = f"rclone exit {rc}"

        if collect_stats:
            local_files_after, local_size_after = _pair_stats(local)
            summary["local_files_after"] = local_files_after
            summary["local_size_after"] = local_size_after
            if (
                summary.get("cloud_files")
                and local_files_after
                and direction == "bisync"
                and summary["cloud_files"] != local_files_after
            ):
                summary["warning"] = "Cloud/Lokal-Dateianzahl unterschiedlich"

        state = (
            "done"
            if summary["ok"]
            else ("cancelled" if summary["cancelled"] else "error")
        )
        runtime_state.update_pair(
            run_id, name, state, ok=summary["ok"], error=summary.get("error", "")
        )
        return summary
    except subprocess.TimeoutExpired as exc:
        if getattr(exc, "watchdog_reason", "stalled") == "max_runtime":
            limit = float(max_runtime_sec or 0)
            summary["error"] = (
                f"Maximale Laufzeit von {round(limit / 3600, 1)}h überschritten"
            )
            logger.error("[%s] Maximale Laufzeit überschritten", name)
        else:
            summary["error"] = (
                f"Kein rclone-Fortschritt seit {round(timeout_sec / 3600, 1)}h"
            )
            logger.error("[%s] Fortschritts-Timeout", name)
        runtime_state.update_pair(run_id, name, "error", error=summary["error"])
        return summary
    except Exception as exc:
        summary["error"] = str(exc)
        logger.exception("[%s] Exception", name)
        runtime_state.update_pair(run_id, name, "error", error=summary["error"])
        return summary
    finally:
        freeze.close()
        if frozen.get("cleanup_error") and summary["ok"]:
            summary.setdefault(
                "warning",
                "Sicherung erfolgreich; ZFS-Snapshot konnte nicht entfernt werden",
            )
        _set_active_pair_log(name, None)


def _selected_pairs(
    pairs: Iterable[dict[str, Any]], pairs_filter: Optional[list[str]]
) -> list[dict[str, Any]]:
    selected = [pair for pair in pairs if pair.get("enabled", True)]
    if pairs_filter:
        ordered_names = [
            str(name).strip() for name in pairs_filter if str(name).strip()
        ]
        indexed = {str(pair.get("name") or ""): pair for pair in selected}
        selected = [indexed[name] for name in ordered_names if name in indexed]
    return selected


def _next_runnable_pair_index(
    pending: list[dict[str, Any]], running: Iterable[dict[str, Any]]
) -> Optional[int]:
    active = list(running)
    for index, candidate in enumerate(pending):
        if not any(pairs_conflict(candidate, item) for item in active):
            return index
    return None


def run_job(
    dry_run: bool = False,
    pairs_filter: Optional[list[str]] = None,
    *,
    trigger: str = "manual",
    job_id: int | None = None,
    defer_runtime_finish: bool = False,
    reset_cancel_state: bool = True,
    execution_mode: str | None = None,
    max_parallel_override: int | None = None,
    definition_id: str | None = None,
    definition_name: str | None = None,
    config_revision: str | None = None,
    scheduled_slot: str | None = None,
    config_snapshot: Mapping[str, Any] | None = None,
    exclude_paths: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    trigger = str(trigger or "manual").strip().lower()[:32] or "manual"
    cfg = get_config()
    snapshot_with_revision = getattr(cfg, "snapshot_with_revision", None)
    if config_snapshot is not None:
        effective_snapshot = copy.deepcopy(dict(config_snapshot))
        effective_revision = str(config_revision or "")
    elif callable(snapshot_with_revision):
        effective_snapshot, effective_revision = snapshot_with_revision()
    else:
        effective_snapshot = cfg.snapshot()
        effective_revision = str(config_revision or "")
    effective_revision = str(config_revision or effective_revision or "")
    backup = effective_snapshot.get("backup") or {}
    if not backup.get("enabled", True):
        return {"enabled": False, "ok": True}

    pairs = _selected_pairs(backup.get("pairs") or [], pairs_filter)
    if not pairs:
        return {
            "enabled": True,
            "ok": False,
            "error": "Keine aktiven Sync-Paare passend zur Auswahl",
        }

    names = [str(pair.get("name") or "").strip() for pair in pairs]
    if any(not name for name in names):
        return {
            "enabled": True,
            "ok": False,
            "error": "Aktives Pair ohne Namen gefunden",
        }
    folded_names = [name.casefold() for name in names]
    if len(set(folded_names)) != len(folded_names):
        return {
            "enabled": True,
            "ok": False,
            "error": "Doppelte aktive Pair-Namen gefunden",
        }

    # Alles, was vor einem Lauf fehlschlagen kann, vor dem Laufzeit-Marker prüfen.
    base_args = _parse_rclone_args(
        backup.get("rclone_args"),
        allow_unsafe=bool(backup.get("allow_unsafe_rclone_args", False)),
    )
    log_dir = (
        Path(
            (effective_snapshot.get("paths") or {}).get(
                "logs_dir", "/opt/rclone-sync/logs"
            )
        )
        / "rclone"
    )
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(log_dir, 0o700)
    except OSError:
        pass
    timeout_sec = int(
        _bounded_number(
            backup.get("timeout_hours", 4), default=4, minimum=0.1, maximum=168
        )
        * 3600
    )
    max_runtime_hours = float(
        _bounded_number(
            backup.get("max_runtime_hours", 0),
            default=0,
            minimum=0,
            maximum=720,
        )
    )
    max_runtime_sec = (
        max(1, int(max_runtime_hours * 3600)) if max_runtime_hours > 0 else None
    )
    max_parallel = int(
        _bounded_number(backup.get("max_parallel", 2), default=2, minimum=1, maximum=16)
    )
    normalized_execution_mode = str(execution_mode or "parallel").casefold()
    if max_parallel_override is not None:
        max_parallel = int(
            _bounded_number(max_parallel_override, default=1, minimum=1, maximum=16)
        )
    if normalized_execution_mode == "sequential":
        max_parallel = 1
    max_parallel = min(max_parallel, len(pairs))

    if reset_cancel_state:
        reset_cancel()
    run_id = runtime_state.begin_run(names, dry_run=dry_run, job_id=job_id)
    warnings: list[str] = []

    if not dry_run:
        try:
            from ..notifications import notify

            notify(
                "sync_started",
                "Sync gestartet",
                f"{len(pairs)} Pair(s): {', '.join(names)}",
            )
        except Exception:
            logger.exception("Start-Benachrichtigung fehlgeschlagen")
    if _has_overlapping_pairs(pairs):
        warnings.append(
            "Überlappende Pair-Pfade erkannt; nur aktuell kollidierende Pairs "
            "werden serialisiert."
        )

    logger.info("Starte Sync mit %d Worker(n) für %d Pair(s)", max_parallel, len(pairs))
    started = time.time()
    results_by_name: dict[str, dict[str, Any]] = {}
    try:
        with ThreadPoolExecutor(
            max_workers=max_parallel, thread_name_prefix="rclone-pair"
        ) as executor:
            pending = list(pairs)
            running: dict[Future[dict[str, Any]], dict[str, Any]] = {}
            while pending or running:
                if is_cancelled() and pending:
                    for pair in pending:
                        name = str(pair.get("name") or "?")
                        result = {
                            "name": name,
                            "ok": False,
                            "cancelled": True,
                            "skipped": True,
                            "error": "Vor Start abgebrochen",
                            "trigger": trigger,
                        }
                        runtime_state.update_pair(
                            run_id, name, "cancelled", error=result["error"]
                        )
                        results_by_name[name] = result
                    pending.clear()

                while pending and len(running) < max_parallel:
                    runnable_index = _next_runnable_pair_index(
                        pending, running.values()
                    )
                    if runnable_index is None:
                        break
                    pair = pending.pop(runnable_index)
                    future = executor.submit(
                        _sync_pair,
                        pair,
                        base_args,
                        log_dir,
                        dry_run,
                        timeout_sec,
                        max_runtime_sec,
                        run_id,
                        effective_snapshot,
                        (exclude_paths or {}).get(str(pair.get("name"))),
                    )
                    running[future] = pair

                if not running:
                    continue
                done, _not_done = wait(tuple(running), return_when=FIRST_COMPLETED)
                for future in done:
                    pair = running.pop(future)
                    try:
                        result = future.result()
                    except Exception as exc:
                        logger.exception("Pair-Worker fehlgeschlagen")
                        result = {
                            "name": pair.get("name", "?"),
                            "ok": False,
                            "error": str(exc),
                        }
                    result.setdefault("trigger", trigger)
                    results_by_name[str(pair.get("name"))] = result
    except BaseException as exc:
        if not defer_runtime_finish:
            runtime_state.finish_run(run_id, "error", error=str(exc))
        raise

    results = [
        results_by_name.get(
            str(pair.get("name")),
            {"name": pair.get("name"), "ok": False, "error": "Kein Ergebnis"},
        )
        for pair in pairs
    ]
    for pair, result in zip(pairs, results):
        result.setdefault("history_key", rclone_history_key(pair))
    duration = time.time() - started
    ok_count = sum(1 for result in results if result.get("ok"))
    cancelled = is_cancelled()
    summary: dict[str, Any] = {
        "enabled": True,
        "ok": ok_count == len(pairs) and not cancelled,
        "started_at": datetime.fromtimestamp(started).isoformat(),
        "duration_sec": round(duration, 1),
        "dry_run": dry_run,
        "pairs": results,
        "ok_count": ok_count,
        "total_pairs": len(pairs),
        "cancelled": cancelled,
        "warnings": warnings,
        "run_id": run_id,
        "job_id": job_id,
        "trigger": trigger,
        "definition_id": str(definition_id or "") or None,
        "definition_name": str(definition_name or "") or None,
        "config_revision": effective_revision or None,
        "scheduled_slot": str(scheduled_slot or "") or None,
        "execution_mode": normalized_execution_mode,
        "max_parallel": max_parallel,
    }

    if not defer_runtime_finish:
        runtime_state.finish_run(
            run_id, "cancelled" if cancelled else ("ok" if summary["ok"] else "error")
        )
    if not dry_run:
        try:
            from ..notifications import notify

            if summary["ok"]:
                notify(
                    "sync_ok",
                    f"Sync erfolgreich ({ok_count}/{len(pairs)} Paare)",
                    f"Dauer: {duration:.0f}s",
                    summary=summary,
                )
            elif not cancelled:
                failed = [
                    str(result.get("name", "?"))
                    for result in results
                    if not result.get("ok")
                ]
                notify(
                    "sync_error",
                    f"Sync mit Fehlern ({ok_count}/{len(pairs)})",
                    f"Fehlgeschlagen: {', '.join(failed)}\nDauer: {duration:.0f}s",
                    summary=summary,
                )
        except Exception as exc:
            logger.warning("Benachrichtigung fehlgeschlagen: %s", exc)
    return summary


def build_job_plan(
    dry_run: bool = True,
    pairs_filter: Optional[list[str]] = None,
    *,
    config_snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = get_config()
    snapshot = (
        copy.deepcopy(dict(config_snapshot))
        if config_snapshot is not None
        else cfg.snapshot()
    )
    backup = snapshot.get("backup") or {}
    pairs = _selected_pairs(backup.get("pairs") or [], pairs_filter)
    base_args = _parse_rclone_args(
        backup.get("rclone_args"),
        allow_unsafe=bool(backup.get("allow_unsafe_rclone_args", False)),
    )
    planned: list[dict[str, Any]] = []
    warnings: list[str] = []
    if _has_overlapping_pairs(pairs):
        warnings.append(
            "Überlappende Pair-Pfade: produktive Läufe werden automatisch seriell ausgeführt."
        )
    for pair in pairs:
        try:
            cmd, verb, direction, mode = _build_pair_command(
                pair, base_args, dry_run=dry_run
            )
            pair_warnings = _pair_warnings(pair, dry_run=dry_run)
            warnings.extend(pair_warnings)
            planned.append(
                {
                    "name": pair.get("name"),
                    "enabled": pair.get("enabled", True),
                    "remote": pair.get("remote"),
                    "local": pair.get("local"),
                    "verb": verb,
                    "direction": direction,
                    "mode": mode,
                    "dry_run": dry_run,
                    "command": command_to_string(cmd),
                    "warnings": pair_warnings,
                }
            )
        except Exception as exc:
            planned.append({"name": pair.get("name"), "ok": False, "error": str(exc)})
            warnings.append(
                f"{pair.get('name', '?')}: Plan konnte nicht gebaut werden: {exc}"
            )
    return {
        "ok": not any(item.get("error") for item in planned),
        "dry_run": dry_run,
        "total_pairs": len(planned),
        "pairs": planned,
        "warnings": list(dict.fromkeys(warnings)),
    }


def run_pair_check(
    pair_name: str,
    *,
    one_way: Optional[bool] = None,
    download: bool = False,
    reset_cancel_state: bool = True,
    config_snapshot: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    effective_snapshot = (
        copy.deepcopy(dict(config_snapshot)) if config_snapshot is not None else None
    )
    cfg = (
        _SnapshotConfig(effective_snapshot)
        if effective_snapshot is not None
        else get_config()
    )
    backup = cfg.get("backup", default={}) or {}
    matches = [
        pair for pair in (backup.get("pairs") or []) if pair.get("name") == pair_name
    ]
    if not matches:
        return {"ok": False, "error": f"Pair nicht gefunden: {pair_name}"}
    pair = matches[0]
    precheck_ok, precheck_message = _precheck_pair(pair)
    if not precheck_ok:
        return {
            "ok": False,
            "skipped": True,
            "error": precheck_message,
            "pair": pair_name,
        }
    try:
        endpoint_guards = _capture_local_endpoint_guards(pair)
    except (OSError, RuntimeError, ValueError) as exc:
        return {
            "ok": False,
            "skipped": True,
            "error": f"Lokale Pfadidentität konnte nicht fixiert werden: {exc}",
            "pair": pair_name,
        }
    direction = str(pair.get("direction") or "bisync").lower().strip()
    src, dst = (
        (pair.get("local"), pair.get("remote"))
        if direction == "push"
        else (pair.get("remote"), pair.get("local"))
    )
    if one_way is None:
        one_way = direction in {"pull", "push"}

    if reset_cancel_state:
        reset_cancel()
    log_dir = (
        Path(cfg.get("paths", "logs_dir", default="/opt/rclone-sync/logs")) / "rclone"
    )
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = (
        log_dir / f"check-{_safe_name(pair_name)}-{datetime.now():%Y%m%d-%H%M%S-%f}.log"
    )
    args = _filter_args(cfg, pair, "check")
    args += _parse_rclone_args(
        backup.get("check_args"),
        allow_unsafe=bool(backup.get("allow_unsafe_rclone_args", False)),
    )
    args = _protected_filter_args(args)
    bwlimit = str(
        backup.get("bwlimit") or (backup.get("tuning") or {}).get("bwlimit") or ""
    ).strip()
    if bwlimit:
        args += ["--bwlimit", bwlimit]
    has_stats_level = any(
        str(arg).split("=", 1)[0] == "--stats-log-level" for arg in args
    )
    cmd = [
        "rclone",
        "check",
        *_rclone_cache_args(),
        "--stats",
        "10s",
        "--stats-one-line",
        *([] if has_stats_level else ["--stats-log-level", "NOTICE"]),
        *args,
    ]
    if one_way:
        cmd.append("--one-way")
    if download:
        cmd.append("--download")
    cmd += ["--", str(src), str(dst)]
    timeout_sec = max(300, int(float(backup.get("timeout_hours", 4) or 4) * 3600))
    result: dict[str, Any] = {
        "pair": pair_name,
        "src": src,
        "dst": dst,
        "one_way": one_way,
        "download": download,
        "log_file": str(log_file),
        "command": command_to_string(cmd),
    }
    try:
        rc = _run_rclone_command(
            cmd,
            log_file,
            timeout_sec=timeout_sec,
            pair_name=f"check:{pair_name}",
            pre_spawn_check=lambda: _recheck_local_endpoint_guards(
                pair, endpoint_guards
            ),
        )
        result.update(
            {
                "return_code": rc,
                "ok": rc == 0 and not is_cancelled(),
                "cancelled": is_cancelled(),
            }
        )
        result.update(parse_final_stats(read_log_tail(log_file)))
        if not result["ok"]:
            result["error"] = (
                "Abgebrochen" if result["cancelled"] else f"rclone check exit {rc}"
            )
    except subprocess.TimeoutExpired:
        result.update(
            {
                "ok": False,
                "error": (
                    f"Kein rclone-Fortschritt seit {round(timeout_sec / 3600, 1)}h"
                ),
            }
        )
    except Exception as exc:
        logger.exception("Pair-Check fehlgeschlagen")
        result.update({"ok": False, "error": str(exc)})
    return result


def run_quick(
    remote_path: str,
    local_path: str,
    direction: str = "bisync",
    mode: str = "bisync",
    dry_run: bool = False,
    extra_args: Optional[list[str] | str] = None,
    allow_delete: bool = False,
    max_delete: Optional[int] = None,
    min_local_files: int = 1,
    reset_cancel_state: bool = True,
    config_snapshot: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    direction = str(direction or "").strip().lower()
    mode = str(mode or "").strip().lower()
    effective_snapshot = (
        copy.deepcopy(dict(config_snapshot)) if config_snapshot is not None else None
    )
    cfg = (
        _SnapshotConfig(effective_snapshot)
        if effective_snapshot is not None
        else get_config()
    )
    try:
        min_local_files_i = max(0, int(min_local_files))
    except (TypeError, ValueError):
        min_local_files_i = 1
    pair = {
        "name": "quick",
        "remote": remote_path,
        "local": local_path,
        "direction": direction,
        "mode": mode,
        "min_local_files": min_local_files_i,
        "allow_delete": bool(allow_delete),
        "max_delete": max_delete,
    }
    backup = cfg.get("backup", default={}) or {}

    def current_quarantine() -> dict[str, Any] | None:
        if dry_run:
            return None
        return protection.active_quarantine(
            get_db(), pair=pair, configured_pairs=backup.get("pairs") or ()
        )

    roots = [
        Path(str(value)).expanduser().resolve()
        for value in (
            cfg.get(
                "web",
                "local_browse_roots",
                default=["/mnt", "/media", "/srv", "/opt/rclone-sync/data"],
            )
            or []
        )
        if str(value).strip()
    ]
    try:
        for field, path in _local_endpoint_fields(pair):
            resolved = path.expanduser().resolve()
            if roots and not any(
                resolved == root or resolved.is_relative_to(root) for root in roots
            ):
                raise ValueError(
                    f"Quick-Sync-{field} liegt außerhalb erlaubter Wurzeln: {resolved}"
                )
            pair[field] = str(resolved)
        remote_path = str(pair["remote"])
        local_path = str(pair["local"])
    except (OSError, RuntimeError, ValueError) as exc:
        return {
            "ok": False,
            "error": str(exc),
            "skipped": True,
            "remote": remote_path,
            "local": local_path,
        }
    quarantine = current_quarantine()
    if quarantine is not None:
        return {
            "ok": False,
            "skipped": True,
            "quarantined": True,
            "anomaly": quarantine,
            "error": "Datenweg ist quarantänisiert und muss ausdrücklich freigegeben werden.",
            "remote": remote_path,
            "local": local_path,
        }
    ok, message = _precheck_pair(pair)
    if not ok:
        return {
            "ok": False,
            "error": message,
            "skipped": True,
            "remote": remote_path,
            "local": local_path,
        }

    anomaly_finding: dict[str, Any] | None = None
    if not dry_run:
        from ..ransomware_guard import preflight_ransomware_guard

        guard_pair = dict(pair)
        endpoints = protection._quarantine_endpoints(pair)
        for configured in backup.get("pairs") or ():
            if (
                not isinstance(configured, Mapping)
                or protection._quarantine_endpoints(configured) != endpoints
            ):
                continue
            for key in (
                "anomaly_guard",
                "ransomware_guard",
                "canary_file",
                "canary_sha256",
            ):
                if key in configured:
                    guard_pair[key] = configured[key]
            break
        database = get_db()
        if direction in {"push", "bisync"}:
            ransomware_finding = preflight_ransomware_guard(
                database,
                pair=guard_pair,
                backup=backup,
                source=local_path,
            )
            if ransomware_finding.get("blocked"):
                return {
                    "ok": False,
                    "skipped": True,
                    "quarantined": True,
                    "ransomware": ransomware_finding,
                    "error": str(
                        ransomware_finding.get("message")
                        or "Ransomware-Prüfung fehlgeschlagen"
                    ),
                    "remote": remote_path,
                    "local": local_path,
                }
        anomaly_finding = protection.preflight_anomaly_guard(
            database,
            pair=guard_pair,
            backup=backup,
            source=local_path if direction in {"push", "bisync"} else remote_path,
            filter_args=_filter_args(cfg, pair, "sync"),
        )
        if anomaly_finding.get("blocked"):
            return {
                "ok": False,
                "skipped": True,
                "quarantined": True,
                "anomaly": anomaly_finding,
                "error": (
                    "Anomalieprüfung konnte die Quelle nicht messen"
                    if anomaly_finding.get("reason") == "measurement_failed"
                    else "Datenweg ist quarantänisiert oder die Quelle hat unerwartet Daten verloren"
                ),
                "remote": remote_path,
                "local": local_path,
            }

    # Bewusst neue lokale Ziele werden erst nach bestandenem Precheck angelegt.
    try:
        _prepare_local_destinations(pair)
        endpoint_guards = _capture_local_endpoint_guards(pair)
    except (OSError, RuntimeError, ValueError) as exc:
        return {
            "ok": False,
            "error": f"Lokale Pfadidentität konnte nicht fixiert werden: {exc}",
            "skipped": True,
            "remote": remote_path,
            "local": local_path,
        }

    if reset_cancel_state:
        reset_cancel()
    log_dir = (
        Path(cfg.get("paths", "logs_dir", default="/opt/rclone-sync/logs")) / "rclone"
    )
    log_dir.mkdir(parents=True, exist_ok=True)
    safe = _safe_name(f"{remote_path}-{local_path}", "quick")
    log_file = log_dir / f"quick-{safe}-{datetime.now():%Y%m%d-%H%M%S-%f}.log"
    allow_unsafe = bool(backup.get("allow_unsafe_rclone_args", False))
    base_args = _parse_rclone_args(
        backup.get("rclone_args", []), allow_unsafe=allow_unsafe
    )
    if extra_args:
        base_args += _parse_rclone_args(extra_args, allow_unsafe=allow_unsafe)
    summary: dict[str, Any] = {
        "direction": direction,
        "mode": mode,
        "remote": remote_path,
        "local": local_path,
        "dry_run": dry_run,
        "log_file": str(log_file),
    }

    def pre_spawn_check() -> tuple[bool, str]:
        quarantine = current_quarantine()
        if quarantine is not None:
            summary.update(quarantined=True, anomaly=quarantine)
            return False, "Datenweg wurde vor dem Prozessstart quarantänisiert"
        return _recheck_local_endpoint_guards(pair, endpoint_guards)

    try:
        cmd, verb, direction, mode = _build_pair_command(
            pair,
            base_args,
            dry_run,
            config_snapshot=effective_snapshot,
        )
        summary.update(
            {
                "command": command_to_string(cmd),
                "verb": verb,
                "direction": direction,
                "mode": mode,
            }
        )
        timeout_sec = max(
            300,
            int(
                float(
                    (cfg.get("backup", default={}) or {}).get("timeout_hours", 4) or 4
                )
                * 3600
            ),
        )
        max_runtime_hours = float(
            (cfg.get("backup", default={}) or {}).get("max_runtime_hours", 0) or 0
        )
        rc = _run_rclone_command(
            cmd,
            log_file,
            timeout_sec=timeout_sec,
            max_runtime_sec=(
                max(1, int(max_runtime_hours * 3600)) if max_runtime_hours > 0 else None
            ),
            pair_name="quick",
            pre_spawn_check=pre_spawn_check,
        )
        tail = read_log_tail(log_file)
        needs_resync = verb == "bisync" and rc != 0 and bool(_RESYNC_RE.search(tail))
        if needs_resync:
            summary["resync_required"] = True
        summary.update(
            {
                "return_code": rc,
                "cancelled": is_cancelled(),
                "ok": rc == 0 and not is_cancelled(),
            }
        )
        summary.update(parse_final_stats(tail))
        if summary["ok"] and anomaly_finding is not None:
            protection.record_anomaly_baseline(
                get_db(),
                pair=guard_pair,
                measurement=anomaly_finding.get("measurement"),
            )
        if not summary["ok"]:
            summary["error"] = (
                "Abgebrochen"
                if summary["cancelled"]
                else (
                    "rclone verlangt --resync" if needs_resync else f"rclone exit {rc}"
                )
            )
    except subprocess.TimeoutExpired as exc:
        summary.update(
            {
                "ok": False,
                "error": (
                    "Maximale Laufzeit überschritten"
                    if getattr(exc, "watchdog_reason", "stalled") == "max_runtime"
                    else "Kein rclone-Fortschritt innerhalb des Zeitlimits"
                ),
            }
        )
    except Exception as exc:
        logger.exception("Quick-Sync fehlgeschlagen")
        summary.update({"ok": False, "error": str(exc)})
    return summary
