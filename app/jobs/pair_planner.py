"""Plan parallel execution without running overlapping sync pairs together."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..security import normalize_remote_path


def is_remote(path: str) -> bool:
    return bool(
        path
        and not Path(path).is_absolute()
        and not path.startswith("-")
        and ":" in path
    )


def paths_overlap(a: str, b: str) -> bool:
    if not a or not b or is_remote(a) != is_remote(b):
        return False
    if is_remote(a):

        def canonical_remote(value: str) -> str:
            remote, _, path = normalize_remote_path(value).partition(":")
            return f"{remote.casefold()}:{path}".rstrip("/")

        aa, bb = canonical_remote(a), canonical_remote(b)
        return aa == bb or aa.startswith(bb + "/") or bb.startswith(aa + "/")
    try:
        pa, pb = Path(a).resolve(), Path(b).resolve()
        # Backups liegen häufig auf CIFS-/FUSE-/Wechselmedien, deren
        # Groß-/Kleinschreibung nicht zuverlässig aus dem Host-OS ableitbar ist.
        # Eine case-insensitive Alias-Beziehung wird deshalb fail-closed als
        # Konflikt behandelt und nur seriell ausgeführt.
        aa = tuple(part.casefold() for part in pa.parts)
        bb = tuple(part.casefold() for part in pb.parts)
        return aa == bb or aa[: len(bb)] == bb or bb[: len(aa)] == aa
    except (OSError, RuntimeError, ValueError):
        # Unklare Ressourcenidentität wird sicherheitshalber seriell geplant.
        return True


def is_read_only_fanout_pair(first: dict[str, Any], second: dict[str, Any]) -> bool:
    """True when both pairs only read from the same local source and write to disjoint remotes.

    Explicitly requires ``direction == 'push'`` on both pairs (missing/unknown
    directions stay fail-closed), no shared airgap device, no local mutating
    helpers (``zfs_snapshot`` / ``sqlite_backup``), and no overlap involving
    either remote destination.
    """
    if (
        str(first.get("direction") or "").strip().lower() != "push"
        or str(second.get("direction") or "").strip().lower() != "push"
    ):
        return False
    if (
        first.get("zfs_snapshot")
        or second.get("zfs_snapshot")
        or first.get("sqlite_backup")
        or second.get("sqlite_backup")
    ):
        return False
    device = str(first.get("airgap_device") or "")
    if device and device == str(second.get("airgap_device") or ""):
        return False
    first_local = str(first.get("local") or "")
    second_local = str(second.get("local") or "")
    first_remote = str(first.get("remote") or "")
    second_remote = str(second.get("remote") or "")
    if paths_overlap(first_remote, second_remote):
        return False
    if paths_overlap(first_local, second_remote) or paths_overlap(
        first_remote, second_local
    ):
        return False
    return True


def pairs_conflict(first: dict[str, Any], second: dict[str, Any]) -> bool:
    # Gleiches Airgap-Gerät: der Auswurf des ersten Laufs träfe den zweiten.
    device = str(first.get("airgap_device") or "")
    if device and device == str(second.get("airgap_device") or ""):
        return True
    if is_read_only_fanout_pair(first, second):
        return False
    return any(
        paths_overlap(
            str(first.get(first_key) or ""), str(second.get(second_key) or "")
        )
        for first_key in ("local", "remote")
        for second_key in ("local", "remote")
    )


def has_overlapping_pairs(pairs: list[dict[str, Any]]) -> bool:
    return any(
        pairs_conflict(first, second)
        for index, first in enumerate(pairs)
        for second in pairs[index + 1 :]
    )
