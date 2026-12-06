"""Tests for device sessions, idle timeout, security warnings, and SSE log stream."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
import yaml

from app import auth, config_store, db as db_mod, main as app_main, rate_limit
from app.config_store import Config
from app.db import Database
from app.routes import api_diagnostics, api_jobs


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    rate_limit.reset_rate_limits()
    cfg_path = tmp_path / "config.yaml"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    cfg_data = {
        "web": {
            "username": "admin",
            "secret_key": "test-secret-which-is-long-enough-1234567890",
            "session_version": 1,
            "allowed_hosts": ["testserver", "localhost"],
            "secure_cookie": False,
            "hsts_seconds": 0,
            "session_idle_timeout_seconds": 0,
        },
        "paths": {
            "data_dir": str(tmp_path),
            "logs_dir": str(logs_dir),
            "temp_dir": str(tmp_path),
        },
        "backup": {"enabled": True, "pairs": [], "default_schedule": "manual"},
    }
    cfg_path.write_text(yaml.safe_dump(cfg_data), encoding="utf-8")
    store = Config(cfg_path)
    database = Database(tmp_path / "state.db")

    monkeypatch.setattr(config_store, "_config", store)
    monkeypatch.setattr(app_main, "get_config", lambda: store)
    monkeypatch.setattr(auth, "get_config", lambda: store)
    monkeypatch.setattr(auth, "get_db", lambda: database)
    monkeypatch.setattr(db_mod, "_db", database)
    monkeypatch.setattr(api_diagnostics, "get_config", lambda: store)
    monkeypatch.setattr(api_diagnostics, "get_db", lambda: database)
    api_diagnostics._OVERVIEW_CACHE = None

    yield store, database, logs_dir, TestClient(app_main.app)
    rate_limit.reset_rate_limits()


def test_device_sessions_list_and_single_revoke(env):
    _store, _database, _logs_dir, _client = env
    t1 = auth.create_session("admin", label="MacBook Safari")
    t2 = auth.create_session("admin", label="iPhone App")

    sessions = auth.list_active_sessions(t1)
    assert len(sessions) == 2
    by_label = {item["device"]: item for item in sessions}
    assert by_label["MacBook Safari"]["current"] is True
    assert by_label["iPhone App"]["current"] is False

    # Revoking only iPhone keeps MacBook active.
    assert auth.revoke_session(by_label["iPhone App"]["sid"]) is True
    assert auth.session_user(t2) is None
    assert auth.session_user(t1) == "admin"


def test_session_idle_timeout_expires_inactive_session(env):
    store, database, _logs_dir, _client = env
    store.update(lambda d: d["web"].update({"session_idle_timeout_seconds": 300}))
    token = auth.create_session("admin", label="Idle Browser")
    sid = auth.session_id_from_token(token)
    assert sid is not None
    assert auth.session_user(token) == "admin"

    # Simulate inactivity older than 300s.
    old_ts = time.time() - 600

    def _age(raw):
        raw["active"][sid]["last_seen"] = old_ts
        return raw

    database.runtime_update(auth._ACTIVE_SESSIONS_KEY, _age, default={})
    assert auth.session_user(token) is None


def test_web_security_warnings_surfaced_in_overview_and_doctor(env):
    store, _database, _logs_dir, _client = env
    warnings = api_diagnostics._web_security_warnings(store.snapshot())
    assert any("secure_cookie" in item for item in warnings)
    assert any("hsts_seconds" in item for item in warnings)

    overview = api_diagnostics._build_overview()
    assert overview["security_warnings"] == warnings
    assert any(alert.get("source") == "web_security" for alert in overview["alerts"])
    assert "trends" in overview["jobs"]


def test_job_log_stream_returns_initial_redacted_chunk_and_closes(env):
    _store, database, logs_dir, client = env
    log_path = logs_dir / "job-42.log"
    log_path.write_text("2026-11-26 INFO Sync gestartet\n", encoding="utf-8")
    job_id = database.job_start("backup", dry_run=True, log_file=str(log_path))
    database.job_finish(job_id, "ok", {"ok": True})

    token = auth.create_session("admin", label="Test")
    client.cookies.set(auth.SESSION_COOKIE, token)
    with client.stream("GET", f"/api/jobs/{job_id}/log/stream?tail=100") as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]
        body = "".join(resp.iter_text())
    assert "Sync gestartet" in body
    assert '"done": true' in body


def test_live_log_redacts_full_lines_and_drains_completed_job(env, monkeypatch):
    _store, database, logs_dir, _client = env
    log_path = logs_dir / "job-active.log"
    log_path.write_bytes(b"Start\nDatenweg: Gr")
    job_id = database.job_start("backup", dry_run=True, log_file=str(log_path))
    token = auth.create_session("admin", label="Test")
    seen_lines = []

    def redact(line):
        seen_lines.append(line)
        return line.replace("Größe gültig", "geprüft")

    async def connected():
        return False

    async def collect():
        request = SimpleNamespace(
            cookies={auth.SESSION_COOKIE: token}, is_disconnected=connected
        )
        response = await api_jobs.job_log_stream(job_id, request, tail=100)
        stream = response.body_iterator
        first = await anext(stream)
        with log_path.open("ab") as handle:
            handle.write(
                "öße gültig\nZwischenstand\nEnde ohne Zeilenumbruch".encode("utf-8")
            )
        database.job_finish(job_id, "ok", {"ok": True})
        return [
            json.loads(frame.removeprefix("data: "))
            for frame in [first, *[item async for item in stream]]
            if frame.startswith("data: ")
        ]

    monkeypatch.setattr(api_jobs, "_LIVE_LOG_READ_BYTES", 5)
    monkeypatch.setattr(api_jobs, "redact_command_text", redact)
    frames = asyncio.run(collect())
    assert frames[0]["chunk"] == "Start\n"
    assert "".join(frame.get("chunk", "") for frame in frames) == (
        "Start\nDatenweg: geprüft\nZwischenstand\nEnde ohne Zeilenumbruch"
    )
    assert seen_lines == [
        "Start",
        "Datenweg: Größe gültig",
        "Zwischenstand",
        "Ende ohne Zeilenumbruch",
    ]
    assert frames[-1]["done"] is True
