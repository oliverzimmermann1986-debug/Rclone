"""Remote output budgets must be enforced while reading the child pipe."""

from __future__ import annotations

import io
import subprocess

import pytest

from app import rclone_bounded


class _MeasuredPipe(io.BytesIO):
    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.requested: list[int] = []

    def read(self, size: int = -1) -> bytes:
        self.requested.append(size)
        return super().read(size)


class _FakeProcess:
    def __init__(self, data: bytes, stderr: bytes = b"") -> None:
        self.stdout = _MeasuredPipe(data)
        self.stderr = _MeasuredPipe(stderr)
        self.returncode: int | None = None
        self.killed = False

    def poll(self) -> int | None:
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: int) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


def test_output_over_budget_stops_after_one_extra_byte(monkeypatch):
    process = _FakeProcess(b"0123456789" * 100)
    monkeypatch.setattr(rclone_bounded.subprocess, "Popen", lambda *_a, **_kw: process)
    monkeypatch.setattr(rclone_bounded, "rclone_subprocess_env", lambda: {})

    with pytest.raises(rclone_bounded.RcloneOutputTooLarge):
        rclone_bounded.bounded_rclone_capture(
            ["rclone", "cat", "--", "dummy:file"], max_bytes=8, timeout=60
        )

    assert process.stdout.requested == [9]
    assert process.killed is True
    assert process.stdout.closed is True
    assert process.stderr.closed is True


def test_small_binary_output_is_preserved(monkeypatch):
    process = _FakeProcess(b"\xff\x00", b"directory not found")
    monkeypatch.setattr(rclone_bounded.subprocess, "Popen", lambda *_a, **_kw: process)
    monkeypatch.setattr(rclone_bounded, "rclone_subprocess_env", lambda: {})

    result = rclone_bounded.bounded_rclone_capture(
        ["rclone", "cat", "--", "dummy:file"],
        max_bytes=8,
        timeout=60,
        text=False,
    )

    assert result.stdout == b"\xff\x00"
    assert result.stderr == b"directory not found"
    assert result.returncode == 0
    assert process.killed is False


def test_long_stderr_keeps_bounded_final_error(monkeypatch):
    process = _FakeProcess(b"{}", b"notice\n" * 2000 + b"ERROR : directory not found\n")
    monkeypatch.setattr(rclone_bounded.subprocess, "Popen", lambda *_a, **_kw: process)
    monkeypatch.setattr(rclone_bounded, "rclone_subprocess_env", lambda: {})

    result = rclone_bounded.bounded_rclone_capture(
        ["rclone", "size", "--json", "--", "dummy:"], max_bytes=8, timeout=60
    )

    assert len(result.stderr) <= 4096
    assert result.stderr.endswith("ERROR : directory not found\n")


def test_watchdog_timeout_is_reported(monkeypatch):
    process = _FakeProcess(b"")
    monkeypatch.setattr(rclone_bounded.subprocess, "Popen", lambda *_a, **_kw: process)
    monkeypatch.setattr(rclone_bounded, "rclone_subprocess_env", lambda: {})

    class ImmediateTimer:
        def __init__(self, _seconds, callback):
            self.callback = callback
            self.daemon = False

        def start(self):
            self.callback()

        def cancel(self):
            pass

    monkeypatch.setattr(rclone_bounded.threading, "Timer", ImmediateTimer)
    with pytest.raises(subprocess.TimeoutExpired):
        rclone_bounded.bounded_rclone_capture(
            ["rclone", "cat", "--", "dummy:file"], max_bytes=8, timeout=1
        )
    assert process.killed is True
