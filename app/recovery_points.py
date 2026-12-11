"""Browse and compare the version folders created by rclone ``--backup-dir``."""

from __future__ import annotations

import codecs
import hashlib
import json
import os
import stat
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, closing
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .jobs.rclone_sync import RESERVED_SUBTREES
from .jobs.restore_test import _endpoints
from .rclone_args import (
    UnsafeRcloneConfigError,
    assert_safe_rclone_config,
    rclone_subprocess_env,
)
from .recovery_walk import WalkLimitError, bounded_walk

MAX_POINTS = 180
MAX_DIFF_FILES = 20_000
MAX_DIFF_SCAN = 100_000
MAX_DIFF_RESULTS = 750
MAX_BROWSE_ITEMS = 500
MAX_BROWSE_SCAN = 10_000
MAX_REMOTE_BYTES = 8 * 1024 * 1024
MAX_REMOTE_LINE_BYTES = 16 * 1024
REMOTE_TIMEOUT_SECONDS = 60
SEARCH_POINT_LIMIT = 25
SEARCH_FILE_LIMIT = 5000
SEARCH_SECONDS = 40


class RecoveryPointError(ValueError):
    pass


class RecoverySearchCursorError(RecoveryPointError):
    pass


def _is_remote(path: str) -> bool:
    if len(path) >= 3 and path[1] == ":" and path[2] in {"/", "\\"}:
        return False
    return ":" in path.split("/", 1)[0] and not path.startswith("/")


def _join(root: str, relative: str) -> str:
    if not relative:
        return root.rstrip("/") if not root.endswith(":") else root
    if not _is_remote(root):
        return str(Path(root).joinpath(*PurePosixPath(relative).parts))
    separator = "" if root.endswith(("/", ":")) else "/"
    return f"{root}{separator}{relative.lstrip('/')}"


def _safe_relative(value: str) -> str:
    raw = str(value or "")
    candidate = PurePosixPath(raw)
    if (
        candidate.is_absolute()
        or ".." in candidate.parts
        or ":" in raw
        or any(char in raw for char in ("\x00", "\r", "\n"))
    ):
        raise RecoveryPointError("Ungültiger relativer Pfad")
    return "" if raw in {"", "."} else candidate.as_posix()


def _local_browse(
    root: str,
    relative: str,
    *,
    max_items: int | None = None,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Read bounded metadata once, never following an entry's symlink.

    POSIX traversal and scanning stay anchored to no-follow directory handles.
    Other platforms reject links/reparse points and check directory identities;
    they do not provide the same descriptor-relative race guarantee.
    """
    if max_items is None:
        max_items = MAX_BROWSE_ITEMS
    relative = _safe_relative(relative)
    # Do not resolve a root that may have been replaced since point_target().
    # Every component, including the root itself, must pass the no-follow walk.
    base = Path(root).expanduser().absolute()
    items = []
    truncated = False
    try:
        with ExitStack() as stack:
            anchored = (
                os.open in os.supports_dir_fd
                and os.scandir in os.supports_fd
                and hasattr(os, "O_NOFOLLOW")
                and hasattr(os, "O_DIRECTORY")
            )
            if anchored:
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                flags |= getattr(os, "O_CLOEXEC", 0)
                directory = os.open(base.anchor, flags)
                stack.callback(os.close, directory)
                for part in (*base.parts[1:], *PurePosixPath(relative).parts):
                    directory = os.open(part, flags, dir_fd=directory)
                    stack.callback(os.close, directory)
                scan_target = directory
                identities = []
            else:
                directory = Path(base.anchor)
                identities = []
                for part in (None, *base.parts[1:], *PurePosixPath(relative).parts):
                    if part is not None:
                        directory = directory / part
                    info = directory.lstat()
                    if not stat.S_ISDIR(info.st_mode) or _is_link_stat(info):
                        raise RecoveryPointError("Unsicherer Ordner im Recovery-Punkt")
                    identities.append((directory, info))
                scan_target = directory
            entries = stack.enter_context(os.scandir(scan_target))
            for index, entry in enumerate(entries):
                if index >= MAX_BROWSE_SCAN or (
                    deadline is not None and time.monotonic() >= deadline
                ):
                    truncated = True
                    break
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    if deadline is not None:
                        truncated = True
                    continue
                is_dir = stat.S_ISDIR(info.st_mode)
                is_file = stat.S_ISREG(info.st_mode)
                if _is_link_stat(info) or not (is_dir or is_file):
                    continue
                items.append(
                    {
                        "name": entry.name,
                        "path": f"{relative}/{entry.name}" if relative else entry.name,
                        "is_dir": is_dir,
                        "size": info.st_size if is_file else None,
                        "modified_at": info.st_mtime,
                    }
                )
            for directory, previous in identities:
                current = directory.lstat()
                if _is_link_stat(current) or (
                    current.st_dev,
                    current.st_ino,
                    current.st_mode,
                ) != (previous.st_dev, previous.st_ino, previous.st_mode):
                    raise RecoveryPointError(
                        "Recovery-Ordner wurde während des Lesens geändert"
                    )
    except FileNotFoundError as exc:
        raise RecoveryPointError("Ordner nicht gefunden") from exc
    except OSError as exc:
        raise RecoveryPointError(
            "Recovery-Ordner konnte nicht sicher gelesen werden"
        ) from exc
    items.sort(key=lambda item: (not item["is_dir"], item["name"].casefold()))
    return items[:max_items], truncated or len(items) > max_items


def _is_link_stat(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _resolve_spec(target: str, spec: str) -> str:
    if _is_remote(spec) or Path(spec).expanduser().is_absolute():
        return spec.rstrip("/")
    return _join(target, spec)


def version_root(
    config: Mapping[str, Any], pair: Mapping[str, Any], *, side: str = "local"
) -> str | None:
    backup = config.get("backup") if isinstance(config.get("backup"), Mapping) else {}
    generic = str(
        pair.get("backup_dir") or (backup or {}).get("backup_dir") or ""
    ).strip()
    direction = str(pair.get("direction") or "bisync").lower().strip()
    _source, target = _endpoints(pair)
    if direction == "bisync":
        if side == "remote":
            target = str(pair.get("remote") or "")
        specific_key = "backup_dir1" if side == "remote" else "backup_dir2"
        specific = str(
            pair.get(specific_key) or (backup or {}).get(specific_key) or ""
        ).strip()
        if specific:
            generic = specific
        elif generic and (_is_remote(generic) or generic.startswith("/")):
            return None
    if not generic:
        return None
    prefix = (
        generic.split("{date}", 1)[0].rstrip("/")
        if "{date}" in generic
        else generic.rstrip("/")
    )
    if not prefix:
        return None
    return _resolve_spec(target, prefix)


def _configured_timezone(config: Mapping[str, Any]) -> ZoneInfo:
    backup = config.get("backup") if isinstance(config.get("backup"), Mapping) else {}
    name = str((backup or {}).get("timezone") or "Europe/Berlin")
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def _parse_point_time(name: str, display_timezone: ZoneInfo) -> float | None:
    value = name.rstrip("/")
    for pattern in ("%Y-%m-%dT%H-%M-%S", "%Y-%m-%d_%H-%M-%S", "%Y-%m-%d"):
        try:
            return (
                datetime.strptime(value, pattern)
                .replace(tzinfo=display_timezone)
                .timestamp()
            )
        except ValueError:
            continue
    return None


def _remote_chunks(
    command: list[str], *, deadline: float | None = None
) -> Iterator[bytes]:
    """Bound output while a watchdog also covers a blocked pipe read."""
    try:
        assert_safe_rclone_config()
    except UnsafeRcloneConfigError as exc:
        raise RecoveryPointError(f"Unsichere rclone-Konfiguration: {exc}") from exc
    timeout = REMOTE_TIMEOUT_SECONDS
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise RecoveryPointError("Recovery-Listing hat das Zeitlimit überschritten")
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        # Diagnostics are deliberately discarded: no second pipe may block
        # the producer or grow without a bound while stdout is being read.
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        env=rclone_subprocess_env(),
    )
    timed_out = threading.Event()

    def kill_on_timeout() -> None:
        timed_out.set()
        try:
            process.kill()
        except OSError:
            pass

    watchdog = None
    total = 0
    try:
        watchdog = threading.Timer(timeout, kill_on_timeout)
        watchdog.daemon = True
        watchdog.start()
        assert process.stdout is not None
        with process.stdout:
            while block := process.stdout.read(64 * 1024):
                total += len(block)
                if total > MAX_REMOTE_BYTES:
                    raise RecoveryPointError(
                        "Recovery-Listing überschreitet das Datenlimit"
                    )
                yield block
        process.wait(timeout=10)
        if timed_out.is_set():
            raise RecoveryPointError("Recovery-Listing hat das Zeitlimit überschritten")
        if process.returncode != 0:
            raise RecoveryPointError(
                f"Recovery-Punkt konnte nicht gelesen werden (exit {process.returncode})"
            )
    finally:
        # Thread creation can fail before the stdout context is entered. Always
        # attempt every cleanup step, without replacing the original failure.
        failed = sys.exc_info()[0] is not None
        cleanup_error = None
        for cleanup in (
            lambda: watchdog.cancel() if watchdog is not None else None,
            lambda: process.kill() if process.poll() is None else None,
            lambda: process.wait(timeout=10),
            lambda: process.stdout.close() if process.stdout is not None else None,
        ):
            try:
                cleanup()
            except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                cleanup_error = cleanup_error or exc
        if cleanup_error is not None and not failed:
            raise cleanup_error


def _remote_lines(command: list[str], **options) -> Iterator[str]:
    pending = b""
    with closing(_remote_chunks(command, **options)) as chunks:
        for block in chunks:
            lines = (pending + block).split(b"\n")
            pending = lines.pop()
            for raw in lines:
                if len(raw) > MAX_REMOTE_LINE_BYTES:
                    raise RecoveryPointError("Recovery-Listing enthält zu lange Zeilen")
                yield raw.decode("utf-8", errors="replace")
            if len(pending) > MAX_REMOTE_LINE_BYTES:
                raise RecoveryPointError("Recovery-Listing enthält zu lange Zeilen")
        if pending:
            yield pending.decode("utf-8", errors="replace")


def _remote_listing(
    command: list[str], *, max_items: int | None = None, **options
) -> tuple[list[dict[str, Any]], bool]:
    """Decode only the displayed entries plus one sentinel for truncation."""
    if max_items is None:
        max_items = MAX_BROWSE_ITEMS
    decoder = json.JSONDecoder()
    utf8 = codecs.getincrementaldecoder("utf-8")()
    pending = ""
    started, need_value, may_end, finished = False, True, True, False
    items: list[dict[str, Any]] = []

    def parse(final: bool = False) -> Iterator[dict[str, Any]]:
        nonlocal pending, started, need_value, may_end, finished
        while True:
            pending = pending.lstrip()
            if not pending:
                break
            if finished:
                raise RecoveryPointError("Recovery-Punkt lieferte ungültige Daten")
            if not started:
                if pending[0] != "[":
                    raise RecoveryPointError("Recovery-Punkt lieferte ungültige Daten")
                pending, started = pending[1:], True
                continue
            if pending[0] == "]" and (not need_value or may_end):
                pending, finished = pending[1:], True
                continue
            if not need_value:
                if pending[0] != ",":
                    raise RecoveryPointError("Recovery-Punkt lieferte ungültige Daten")
                pending, need_value, may_end = pending[1:], True, False
                continue
            try:
                item, end = decoder.raw_decode(pending)
            except (ValueError, RecursionError) as exc:
                if final:
                    raise RecoveryPointError(
                        "Recovery-Punkt lieferte ungültige Daten"
                    ) from exc
                break
            if not isinstance(item, dict):
                raise RecoveryPointError("Recovery-Punkt lieferte ungültige Daten")
            pending, need_value = pending[end:], False
            yield item
        if final and (not finished or pending.strip()):
            raise RecoveryPointError("Recovery-Punkt lieferte ungültige Daten")

    try:
        with closing(_remote_chunks(command, **options)) as chunks:
            for block in chunks:
                pending += utf8.decode(block)
                for item in parse():
                    items.append(item)
                    if len(items) > max_items:
                        return items[:max_items], True
            pending += utf8.decode(b"", final=True)
            items.extend(parse(final=True))
    except RecoveryPointError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise RecoveryPointError("Recovery-Punkt lieferte ungültige Daten") from exc
    return items[:max_items], len(items) > max_items


def _remote_directories(root: str, **options) -> list[str]:
    command = [
        "rclone",
        "lsf",
        "--dirs-only",
        "--max-depth",
        "1",
        "--format",
        "p",
        "--",
        root,
    ]
    names = []
    with closing(_remote_lines(command, **options)) as lines:
        for index, line in enumerate(lines):
            if index >= MAX_BROWSE_SCAN:
                raise RecoveryPointError(
                    "Versionsablage überschreitet das Eintragslimit"
                )
            if line.strip():
                names.append(line.strip().rstrip("/"))
    return names


def list_points(
    config: Mapping[str, Any],
    pair: Mapping[str, Any],
    *,
    _side: str = "local",
    _deadline: float | None = None,
    _issues: set[str] | None = None,
) -> list[dict[str, Any]]:
    from .recovery_snapshots import SnapshotError, list_snapshots

    bisync = str(pair.get("direction") or "bisync").lower() == "bisync"
    root = version_root(config, pair, side=_side)
    result: list[dict[str, Any]] = [
        {
            "id": "current",
            "label": "Lokale Live-Seite (Bi-Sync)"
            if bisync
            else "Aktueller Sicherungsstand",
            "created_at": None,
            "kind": "current",
            "complete": False,
        }
    ]
    try:
        complete = list_snapshots(config, pair)
    except SnapshotError as exc:
        raise RecoveryPointError(str(exc)) from exc
    display_timezone = _configured_timezone(config)
    for point in complete:
        point["label"] = (
            datetime.fromtimestamp(point["created_at"], display_timezone).strftime(
                "%d.%m.%Y · %H:%M"
            )
            + " · Vollständig"
        )
    result.extend(complete)
    if bisync and _side == "local":
        remote_pair = {**pair, "direction": "push"}
        remote_root = version_root(config, pair, side="remote")
        remote_config = {
            **config,
            "backup": {**(config.get("backup") or {}), "backup_dir": ""},
        }
        remote_pair["backup_dir"] = remote_root or ""
        # Reuse the same bounded archive listing for the other side. Full
        # snapshots remain bound to the original pair and are listed only once.
        remote_points = list_points(
            remote_config,
            remote_pair,
            _side="remote",
            _deadline=_deadline,
            _issues=_issues,
        )
        result.append(
            {
                "id": "current-remote",
                "label": "Remote-Live-Seite (Bi-Sync)",
                "created_at": None,
                "kind": "current",
                "complete": False,
            }
        )
        result.extend(
            {**p, "id": "remote:" + p["id"], "label": "Remote · " + p["label"]}
            for p in remote_points
            if p["kind"] == "version"
        )
    if not root:
        return result
    if _is_remote(root):
        options = (
            {"deadline": min(_deadline, time.monotonic() + 8)}
            if _deadline is not None
            else {}
        )
        try:
            names = _remote_directories(root, **options)
        except (RecoveryPointError, OSError, subprocess.SubprocessError):
            if _issues is None:
                raise
            _issues.add("version_catalog")
            return result
    else:
        directory = Path(root).expanduser()
        if not directory.is_dir():
            return result
        names = [item.name for item in directory.iterdir() if item.is_dir()]
    display_timezone = _configured_timezone(config)
    points = []
    for name in names:
        if not name or name in {".", ".."} or "/" in name or "\\" in name:
            continue
        created_at = _parse_point_time(name, display_timezone)
        points.append(
            {
                "id": "local:" + name if bisync else name,
                "label": ("Lokal · " if bisync else "")
                + (
                    datetime.fromtimestamp(created_at, display_timezone).strftime(
                        "%d.%m.%Y · %H:%M"
                    )
                    if created_at is not None
                    else name
                ),
                "created_at": created_at,
                "kind": "version",
                "complete": False,
                "warning": "Änderungsarchiv: enthält nur ersetzte oder gelöschte Dateien, keinen vollständigen Stand.",
            }
        )
    points.sort(
        key=lambda item: (float(item.get("created_at") or 0), str(item["id"])),
        reverse=True,
    )
    if _issues is not None and len(points) > MAX_POINTS:
        _issues.add("version_catalog_limit")
    return result + points[:MAX_POINTS]


def point_target(
    config: Mapping[str, Any],
    pair: Mapping[str, Any],
    point_id: str,
    *,
    _known_ids: set[str] | None = None,
) -> str:
    value = str(point_id or "current")
    if value.startswith("full-"):
        from .recovery_snapshots import SnapshotError, snapshot_target

        try:
            return snapshot_target(config, pair, value)
        except SnapshotError as exc:
            raise RecoveryPointError(str(exc)) from exc
    if value == "current":
        return _endpoints(pair)[1]
    if (
        value == "current-remote"
        and str(pair.get("direction") or "bisync").lower() == "bisync"
    ):
        return str(pair.get("remote") or "")
    if _known_ids is None:
        _known_ids = {str(item["id"]) for item in list_points(config, pair)}
    if value not in _known_ids:
        raise RecoveryPointError("Recovery-Punkt nicht gefunden")
    side, separator, archive_id = value.partition(":")
    if separator and side in {"local", "remote"}:
        root = version_root(config, pair, side=side)
        value = archive_id
    else:
        root = version_root(config, pair)
    if not root:
        raise RecoveryPointError("Für diesen Datenweg gibt es keine Versionsablage")
    return _join(root, value)


def browse_point(
    config: Mapping[str, Any],
    pair: Mapping[str, Any],
    point_id: str,
    relative_path: str,
) -> dict[str, Any]:
    root = point_target(config, pair, point_id)
    relative = _safe_relative(relative_path)
    target = _join(root, relative)
    truncated = False
    if _is_remote(target):
        entries, truncated = _remote_listing(
            ["rclone", "lsjson", "--max-depth", "1", "--", target]
        )
        items = [
            {
                "name": str(item.get("Name") or ""),
                "path": _join(relative, str(item.get("Name") or "")),
                "is_dir": bool(item.get("IsDir")),
                "size": item.get("Size"),
                "modified_at": item.get("ModTime"),
            }
            for item in entries[:MAX_BROWSE_ITEMS]
            if isinstance(item, Mapping)
            and str(item.get("Name") or "") not in {"", ".", ".."}
        ]
    else:
        items, truncated = _local_browse(root, relative)
    return {
        "point_id": point_id,
        "path": relative,
        "items": items,
        "truncated": truncated,
    }


def _searchable_path(value: str) -> bool:
    parts = PurePosixPath(value).parts
    return (
        bool(parts)
        and not any(part in RESERVED_SUBTREES for part in parts)
        and "\\" not in value
        and len(value) <= 1024
        and _safe_relative(value) == value
    )


def _search_local(root: str, deadline: float) -> tuple[list[dict[str, Any]], bool]:
    pending = [""]
    files = []
    visited = 0
    partial = False
    while pending:
        if visited >= SEARCH_FILE_LIMIT or time.monotonic() >= deadline:
            return files, True
        relative = pending.pop()
        try:
            entries, limited = _local_browse(
                root, relative, max_items=SEARCH_FILE_LIMIT - visited, deadline=deadline
            )
        except RecoveryPointError:
            if not relative:
                raise
            partial = True
            continue
        partial = partial or limited
        visited += max(1, len(entries))
        for entry in reversed(entries):
            path = entry["path"]
            try:
                if not _searchable_path(path):
                    continue
            except RecoveryPointError:
                continue
            if entry["is_dir"]:
                pending.append(path)
            else:
                files.append(entry)
    return files, partial


def _search_entries(
    config: Mapping[str, Any],
    pair: Mapping[str, Any],
    point: Mapping[str, Any],
    known_ids: set[str],
    deadline: float,
) -> tuple[list[dict[str, Any]], bool]:
    from .recovery_snapshots import load_manifest

    point_id = point["id"]
    if point_id.startswith("full-"):
        manifest = load_manifest(config, pair, point_id)
        return [
            {**entry, "modified_at": point.get("created_at")}
            for entry in manifest["entries"]
        ], False
    target = point_target(config, pair, point_id, _known_ids=known_ids)
    if not _is_remote(target):
        return _search_local(target, deadline)
    excludes = [
        arg for name in RESERVED_SUBTREES for arg in ("--exclude", f"/{name}/**")
    ]
    entries, limited = _remote_listing(
        [
            "rclone",
            "lsjson",
            "--recursive",
            "--files-only",
            "--no-mimetype",
            *excludes,
            "--",
            target,
        ],
        max_items=SEARCH_FILE_LIMIT,
        deadline=min(deadline, time.monotonic() + 12),
    )
    return [
        {
            "path": entry["Path"],
            "size": entry.get("Size"),
            "modified_at": entry.get("ModTime"),
        }
        for entry in entries
        if isinstance(entry.get("Path"), str) and not entry.get("IsDir")
    ], limited


def search_points(
    config: Mapping[str, Any],
    pair: Mapping[str, Any],
    needle: str,
    *,
    offset: int,
    limit: int,
    cursor_point: str | None = None,
    after: str | None = None,
) -> dict[str, Any]:
    from .recovery_snapshots import SnapshotError

    deadline = time.monotonic() + SEARCH_SECONDS
    issues: set[str] = set()
    points = list_points(config, pair, _deadline=deadline, _issues=issues)
    if cursor_point is not None:
        cursor_offset = next(
            (
                index
                for index, point in enumerate(points)
                if point["id"] == cursor_point
            ),
            None,
        )
        if cursor_offset is None:
            raise RecoverySearchCursorError(
                "Der Wiederherstellungspunkt ist nicht mehr verfügbar"
            )
        offset = cursor_offset
    known_ids = {point["id"] for point in points}
    results = []
    checked = partial = unavailable = inspected = 0
    next_cursor = None
    for point in points[offset : offset + SEARCH_POINT_LIMIT]:
        if time.monotonic() >= deadline:
            issues.add("time_limit")
            break
        inspected += 1
        try:
            entries, limited = _search_entries(config, pair, point, known_ids, deadline)
        except (RecoveryPointError, SnapshotError, OSError, subprocess.SubprocessError):
            unavailable += 1
            continue
        # Backends can return the same entries in a different order each time.
        entries.sort(key=lambda item: item["path"])
        if point["id"] == cursor_point and after is not None:
            anchor = next(
                (
                    index
                    for index, entry in enumerate(entries)
                    if _search_anchor(entry["path"]) == after
                ),
                None,
            )
            if anchor is None:
                raise RecoverySearchCursorError(
                    "Der Suchstand hat sich geändert. Bitte suche erneut."
                )
            entries = entries[anchor + 1 :]
        for entry in entries:
            if time.monotonic() >= deadline:
                issues.add("time_limit")
                limited = True
                break
            path = entry["path"]
            if needle not in path.casefold():
                continue
            try:
                if not _searchable_path(path):
                    continue
            except RecoveryPointError:
                continue
            if len(results) >= limit:
                issues.add("result_limit")
                limited = True
                next_cursor = {
                    "point_id": point["id"],
                    "after": _search_anchor(results[-1]["path"]),
                }
                break
            results.append(
                {
                    "point_id": point["id"],
                    "point_label": point.get("label") or point["id"],
                    "path": path,
                    "name": PurePosixPath(path).name,
                    "size": entry.get("size"),
                    "modified_at": entry.get("modified_at"),
                }
            )
        if limited:
            partial += 1
        else:
            checked += 1
        if len(results) >= limit:
            break
    next_offset = offset + inspected
    return {
        "results": results,
        "coverage": {
            "total_points": len(points),
            "offset": offset,
            "complete_points": checked,
            "partial_points": partial,
            "unavailable_points": unavailable,
            "issues": sorted(issues),
            "next_cursor": next_cursor,
            "next_offset": next_offset
            if inspected and next_offset < len(points)
            else None,
        },
    }


def _search_anchor(path: str) -> str:
    # Keep the query small even for deeply nested non-ASCII paths.
    return hashlib.sha256(path.encode("utf-8", errors="surrogatepass")).hexdigest()


def _local_inventory(root: str) -> tuple[dict[str, tuple[int, str]], bool]:
    base = Path(root).expanduser().resolve()
    if not base.is_dir():
        raise RecoveryPointError("Recovery-Punkt ist nicht erreichbar")
    inventory: dict[str, tuple[int, str]] = {}
    truncated = False
    try:
        for current, directories, filenames in bounded_walk(
            base, max_entries=MAX_DIFF_SCAN
        ):
            directories.sort(key=str.casefold)
            filenames.sort(key=str.casefold)
            for filename in filenames:
                path = current / filename
                try:
                    metadata = path.stat()
                except OSError:
                    continue
                relative = path.relative_to(base).as_posix()
                fingerprint = f"mtime:{metadata.st_mtime_ns}"
                inventory[relative] = (metadata.st_size, fingerprint)
                if len(inventory) >= MAX_DIFF_FILES:
                    truncated = True
                    return inventory, truncated
    except WalkLimitError:
        truncated = True
    return inventory, truncated


def _remote_inventory(root: str) -> tuple[dict[str, tuple[int, str]], bool]:
    command = [
        "rclone",
        "lsf",
        "--recursive",
        "--files-only",
        "--format",
        "psh",
        "--separator",
        "\t",
        "--",
        root,
    ]
    inventory: dict[str, tuple[int, str]] = {}
    truncated = False
    with closing(_remote_lines(command)) as lines:
        for index, raw in enumerate(lines):
            if index >= MAX_DIFF_FILES:
                truncated = True
                break
            parts = raw.rstrip("\r\n").split("\t", 2)
            if len(parts) < 2:
                continue
            try:
                size = int(parts[1])
            except ValueError:
                continue
            if size < 0:
                continue
            inventory[parts[0].rstrip("/")] = (size, parts[2] if len(parts) > 2 else "")
    return inventory, truncated


def _inventory(target: str) -> tuple[dict[str, tuple[int, str]], bool]:
    return _remote_inventory(target) if _is_remote(target) else _local_inventory(target)


def compare_points(
    config: Mapping[str, Any],
    pair: Mapping[str, Any],
    from_point: str,
    to_point: str,
) -> dict[str, Any]:
    comparing_full = from_point.startswith("full-") or to_point.startswith("full-")

    def inventory(point: str) -> tuple[dict[str, tuple[int, str]], bool]:
        if not comparing_full:
            return _inventory(point_target(config, pair, point))
        from .recovery_snapshots import (
            MAX_BYTES,
            SnapshotError,
            _inventory_local,
            _inventory_remote as remote_snapshot_inventory,
            load_manifest,
            snapshot_root,
        )

        try:
            if point.startswith("full-"):
                manifest = load_manifest(config, pair, point)
                return {
                    item["path"]: (item["size"], item["sha256"])
                    for item in manifest["entries"]
                }, False
            target = point_target(config, pair, point)
            if _is_remote(target):
                entries, _dirs = remote_snapshot_inventory(
                    target, snapshot_root(config), MAX_BYTES
                )
                # Provider hashes may be MD5/SHA1; never compare them to SHA-256.
                return {
                    name: (value["size"], "") for name, value in entries.items()
                }, False
            files, _directories = _inventory_local(
                Path(target).expanduser().resolve(), limit_bytes=MAX_BYTES, hashes=True
            )
            return {
                name: (value["size"], value["sha256"]) for name, value in files.items()
            }, False
        except SnapshotError as exc:
            raise RecoveryPointError(str(exc)) from exc

    source, source_truncated = inventory(from_point)
    destination, destination_truncated = inventory(to_point)
    source_paths = set(source)
    destination_paths = set(destination)
    added = sorted(destination_paths - source_paths, key=str.casefold)
    removed = sorted(source_paths - destination_paths, key=str.casefold)
    changed = sorted(
        (
            path
            for path in source_paths & destination_paths
            if source[path][0] != destination[path][0]
            or (
                source[path][1]
                and destination[path][1]
                and source[path][1] != destination[path][1]
            )
        ),
        key=str.casefold,
    )
    unverified = sorted(
        path
        for path in source_paths & destination_paths
        if comparing_full
        and source[path][0] == destination[path][0]
        and not (source[path][1] and destination[path][1])
    )

    def entries(
        paths: list[str], values: Mapping[str, tuple[int, str]]
    ) -> list[dict[str, Any]]:
        return [
            {"path": path, "size": values[path][0]} for path in paths[:MAX_DIFF_RESULTS]
        ]

    return {
        "from_point": from_point,
        "to_point": to_point,
        "added": entries(added, destination),
        "removed": entries(removed, source),
        "changed": [
            {
                "path": path,
                "from_size": source[path][0],
                "to_size": destination[path][0],
            }
            for path in changed[:MAX_DIFF_RESULTS]
        ],
        "unverified": entries(unverified, destination),
        "verification": "sha256" if comparing_full and not unverified else "metadata",
        "warning": (
            "Für gleich große Dateien fehlen vergleichbare Cloud-Prüfsummen. Diese Dateien sind nicht als unverändert bestätigt."
            if unverified
            else None
        ),
        "counts": {
            "added": len(added),
            "removed": len(removed),
            "changed": len(changed),
        },
        "truncated": source_truncated
        or destination_truncated
        or bool(unverified)
        or any(len(items) > MAX_DIFF_RESULTS for items in (added, removed, changed)),
    }


__all__ = [
    "RecoveryPointError",
    "browse_point",
    "compare_points",
    "list_points",
    "point_target",
    "version_root",
]
