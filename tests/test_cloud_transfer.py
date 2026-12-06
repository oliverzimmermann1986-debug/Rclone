import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.db import Database
from app.jobs import runtime_state
from app.routes import api_cloud_transfer as transfer


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("C:/local", 400),
        (":local:/var", 400),
        ("drive,root_folder_id=custom:Folder", 400),
        ("drive:/Folder/../other", 400),
        ("drive:/Folder\\other", 400),
        ("drive:/Private", 403),
        ("drive:/", 403),
    ],
)
def test_cloud_transfer_rejects_untrusted_paths(path, status):
    with pytest.raises(HTTPException) as error:
        transfer._validated_endpoint(path, {"drive:"}, {"drive:/private"})
    assert error.value.status_code == status


def test_only_direct_cloud_connections_are_eligible(monkeypatch):
    monkeypatch.setattr(transfer, "_require_safe_rclone_config", lambda: None)
    monkeypatch.setattr(
        transfer.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0,
            stdout="My Drive:  drive    documents\nmy-local: local\nsecret:    crypt\nms:        onedrive",
        ),
    )
    assert transfer._cloud_remotes() == {"My Drive:", "ms:"}


@pytest.mark.parametrize(
    ("return_codes", "expected_status", "expected_verification"),
    [([0, 0], "ok", True), ([0, 1], "error", False), ([1], "error", False)],
)
def test_cloud_transfer_reports_only_verified_success(
    tmp_path, monkeypatch, return_codes, expected_status, expected_verification
):
    database = Database(tmp_path / "db.sqlite")
    job_id = database.job_start(transfer.KIND)
    log = tmp_path / "transfer.log"
    active_lock = threading.Lock()
    active_lock.acquire()
    file_lock = SimpleNamespace(release=lambda: None)
    monkeypatch.setitem(transfer._locks, "backup", active_lock)
    monkeypatch.setattr(transfer, "get_db", lambda: database)
    monkeypatch.setattr(transfer, "_setup_job_logger", lambda *_args: (log, None))
    monkeypatch.setattr(transfer, "_cloud_remotes", lambda: {"drive:", "ms:"})
    monkeypatch.setattr(transfer, "_hidden_remote_paths", set)
    monkeypatch.setattr(transfer.rclone_sync, "is_cancelled", lambda: False)
    monkeypatch.setattr(runtime_state, "STATE_DIR", tmp_path)
    monkeypatch.setattr(runtime_state, "RUN_FILE", tmp_path / "current-run.json")
    monkeypatch.setattr(runtime_state, "PROCS_DIR", tmp_path / "processes")
    monkeypatch.setattr(runtime_state.os, "fchmod", lambda *_args: None, raising=False)
    calls = []
    codes = iter(return_codes)

    def run(command, *_args, **_kwargs):
        calls.append(command)
        return next(codes)

    monkeypatch.setattr(transfer.rclone_sync, "_run_rclone_command", run)
    transfer._run_transfer(job_id, file_lock, "drive:/Source", "ms:/Target")

    job = database.job_get(job_id)
    assert job["status"] == expected_status
    assert job["summary"]["verified"] is expected_verification
    assert runtime_state.load_run_state()["status"] == expected_status
    assert not active_lock.locked()
    assert calls[0][:3] == ["rclone", "copy", "--immutable"]
    assert calls[0][-3:] == ["--", "drive:/Source", "ms:/Target"]
    if len(return_codes) == 2:
        assert calls[1][:4] == ["rclone", "check", "--one-way", "--download"]
    else:
        assert len(calls) == 1
