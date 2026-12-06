"""One-off cloud copies with byte-for-byte verification."""

from __future__ import annotations

import logging
import re
import subprocess
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import require_auth
from ..config_store import get_config
from ..db import get_db
from ..jobs import rclone_sync, runtime_state
from ..jobs.locks import HeldFileLock
from ..lockdown import is_locked_down
from ..rclone_args import rclone_subprocess_env
from ..security import is_hidden_remote_path, normalize_remote_path, require_csrf
from .api_browse import _hidden_remote_paths, _require_safe_rclone_config
from .api_jobs import (
    _audit_best_effort,
    _finish_external_result,
    _finish_runtime_for_job,
    _finish_status,
    _locks,
    _remove_job_logger,
    _reserve_backup_job,
    _setup_job_logger,
    _start_thread,
)

KIND = "cloudtransfer"
# Direct storage providers only. rclone wrappers can resolve to local paths
# or combine different providers behind a single configured name.
_CLOUD_TYPES = frozenset(
    {
        "azureblob",
        "azurefiles",
        "b2",
        "box",
        "drive",
        "dropbox",
        "ftp",
        "gcs",
        "googlecloudstorage",
        "hidrive",
        "iclouddrive",
        "jottacloud",
        "koofr",
        "mega",
        "onedrive",
        "pcloud",
        "protondrive",
        "s3",
        "seafile",
        "sftp",
        "smb",
        "storj",
        "swift",
        "webdav",
        "yandex",
    }
)
logger = logging.getLogger(__name__)
router = APIRouter(
    prefix="/api/cloud-transfer",
    tags=["cloud-transfer"],
    dependencies=[Depends(require_auth), Depends(require_csrf)],
)


class CloudTransferRequest(BaseModel):
    source: str = Field(min_length=1, max_length=4096)
    destination: str = Field(min_length=1, max_length=4096)


def _cloud_remotes() -> set[str]:
    _require_safe_rclone_config()
    process = subprocess.run(
        ["rclone", "listremotes", "--long"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=10,
        env=rclone_subprocess_env(),
    )
    if process.returncode != 0:
        raise HTTPException(502, "Cloud-Verbindungen konnten nicht geprüft werden")
    remotes = set()
    for line in process.stdout.splitlines():
        name, separator, details = line.partition(":")
        fields = details.split(maxsplit=1)
        if separator and fields and fields[0] in _CLOUD_TYPES:
            remotes.add(name + ":")
    return remotes


def _validated_endpoint(value: str, remotes: set[str], hidden: set[str]) -> str:
    name, delimiter, folder = value.partition(":")
    if (
        not delimiter
        or not re.fullmatch(r"[\w][\w. -]*", name)
        or name + ":" not in remotes
    ):
        raise HTTPException(
            400, "Nur direkt konfigurierte Cloud-Verbindungen sind zulässig"
        )
    if any(ord(char) < 32 or char in "\\:" for char in folder) or any(
        part in {".", ".."} for part in folder.split("/")
    ):
        raise HTTPException(400, "Ungültiger Cloud-Ordner")
    normalized = normalize_remote_path(value).casefold()
    if is_hidden_remote_path(value, hidden) or any(
        entry.startswith(
            normalized.rstrip("/") + ("" if normalized.endswith(":") else "/")
        )
        for entry in hidden
    ):
        raise HTTPException(
            403, "Der Ordner enthält ausgeblendete Pfade oder ist selbst ausgeblendet"
        )
    # Keep the leading slash semantics of the configured backend.
    return value.rstrip("/") if folder.strip("/") else name + ":"


def _run_phase(
    verb: str,
    flags: list[str],
    source: str,
    destination: str,
    log_file: Path,
    run_id: str,
) -> int:
    # Recheck the actual remote types and hidden folders before each phase.
    remotes, hidden = _cloud_remotes(), _hidden_remote_paths()
    _validated_endpoint(source, remotes, hidden)
    _validated_endpoint(destination, remotes, hidden)
    return rclone_sync._run_rclone_command(
        ["rclone", verb, *flags, "--stats", "10s", "--", source, destination],
        log_file,
        timeout_sec=4 * 3600,
        append=True,
        header=f"Cloud-Umzug: {verb}\n",
        pair_name="Cloud-Umzug",
        run_id=run_id,
    )


def _run_transfer(
    job_id: int, lock: HeldFileLock, source: str, destination: str
) -> None:
    handler = None
    run_id = ""
    result: dict[str, Any] = {
        "kind": KIND,
        "source": source,
        "destination": destination,
        "ok": False,
        "verified": False,
    }
    status = "error"
    try:
        db = get_db()
        log_file, handler = _setup_job_logger(job_id, KIND)
        db.job_set_log_file(job_id, str(log_file))
        run_id = runtime_state.begin_run(
            ["Cloud-Umzug"], dry_run=False, kind=KIND, job_id=job_id
        )
        runtime_state.update_pair(
            run_id, "Cloud-Umzug", "running", log_file=str(log_file)
        )
        copy_code = _run_phase(
            "copy",
            ["--immutable", "--create-empty-src-dirs"],
            source,
            destination,
            log_file,
            run_id,
        )
        if copy_code != 0:
            result.update(
                error="Die Kopie konnte nicht vollständig erstellt werden.",
                exit_code=copy_code,
            )
        else:
            check_code = _run_phase(
                "check",
                ["--one-way", "--download"],
                source,
                destination,
                log_file,
                run_id,
            )
            if check_code == 0 and not rclone_sync.is_cancelled():
                result.update(ok=True, verified=True)
            else:
                result.update(
                    error="Die Inhaltsprüfung ist fehlgeschlagen.", exit_code=check_code
                )
        status = _finish_status(result)
    except Exception:
        logger.exception("Cloud-Umzug #%s fehlgeschlagen", job_id)
        result["error"] = "Cloud-Umzug fehlgeschlagen. Details stehen im Laufprotokoll."
        status = _finish_status(result)
    finally:
        if status != "ok":
            result.update(ok=False, verified=False)
        try:
            _finish_external_result(get_db(), job_id, status, result)
        finally:
            try:
                if run_id:
                    _finish_runtime_for_job(job_id, status, error=result.get("error"))
            finally:
                _remove_job_logger(handler)
                lock.release()
                _locks["backup"].release()


@router.post("", status_code=202)
def start_cloud_transfer(
    body: CloudTransferRequest, user: str = Depends(require_auth)
) -> dict:
    if is_locked_down():
        raise HTTPException(423, "Lockdown aktiv")
    try:
        remotes = _cloud_remotes()
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(
            504, "Cloud-Verbindungen konnten nicht rechtzeitig geprüft werden"
        ) from exc
    except FileNotFoundError as exc:
        raise HTTPException(503, "rclone ist nicht verfügbar") from exc
    hidden = _hidden_remote_paths()
    source = _validated_endpoint(body.source, remotes, hidden)
    destination = _validated_endpoint(body.destination, remotes, hidden)
    if source.split(":", 1)[0].casefold() == destination.split(":", 1)[0].casefold():
        raise HTTPException(400, "Bitte zwei verschiedene Cloud-Verbindungen wählen")
    if not destination.partition(":")[2]:
        raise HTTPException(
            400, "Bitte einen Zielordner innerhalb der Cloud-Verbindung wählen"
        )

    revision = get_config().revision()
    if not _locks["backup"].acquire(blocking=False):
        raise HTTPException(409, "Backup oder Prüflauf läuft bereits")
    job_id, scope_lock = _reserve_backup_job(KIND, config_revision=revision)
    _audit_best_effort(
        "cloud_transfer_requested", actor=user, details={"job_id": job_id}
    )
    _start_thread(
        _run_transfer,
        job_id=job_id,
        name=f"cloud-transfer-{job_id}",
        scope_lock=scope_lock,
        args=(job_id, scope_lock, source, destination),
    )
    return {"ok": True, "job_id": job_id}
