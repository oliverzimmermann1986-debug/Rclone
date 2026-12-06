"""Capture a small rclone response without buffering untrusted output without limit."""

from __future__ import annotations

import subprocess
import threading
from typing import Any, Sequence

from .rclone_args import rclone_subprocess_env


class RcloneOutputTooLarge(ValueError):
    """The remote response exceeded the caller's explicit byte budget."""


def bounded_rclone_capture(
    command: Sequence[str], *, max_bytes: int, timeout: int, text: bool = True
) -> subprocess.CompletedProcess[Any]:
    """Read at most ``max_bytes + 1`` bytes and reap the child on every path.

    A watchdog covers a pipe read blocked by a slow remote. stderr is drained
    concurrently; only its last few KiB are retained for error classification.
    """
    if max_bytes < 0 or timeout <= 0:
        raise ValueError("Ungültiges rclone-Ausgabelimit")
    args = list(command)
    process = subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=rclone_subprocess_env(),
    )
    expired = threading.Event()
    stderr_tail = bytearray()

    def drain_stderr() -> None:
        assert process.stderr is not None
        try:
            while True:
                chunk = process.stderr.read(8192)
                if not chunk:
                    break
                stderr_tail.extend(chunk)
                if len(stderr_tail) > 4096:
                    del stderr_tail[:-4096]
        except OSError:
            pass

    stderr_reader = threading.Thread(target=drain_stderr, daemon=True)

    def stop() -> None:
        expired.set()
        try:
            process.kill()
        except OSError:
            pass

    watchdog = threading.Timer(timeout, stop)
    watchdog.daemon = True
    try:
        watchdog.start()
        stderr_reader.start()
        assert process.stdout is not None
        with process.stdout:
            output = process.stdout.read(max_bytes + 1)
        if len(output) > max_bytes:
            raise RcloneOutputTooLarge("rclone-Ausgabe überschreitet das Datenlimit")
        process.wait(timeout=10)
        stderr_reader.join(timeout=10)
        if expired.is_set():
            raise subprocess.TimeoutExpired(args, timeout)
        stderr_data = bytes(stderr_tail)
        return subprocess.CompletedProcess(
            args,
            process.returncode,
            output.decode("utf-8", errors="replace") if text else output,
            stderr_data.decode("utf-8", errors="replace") if text else stderr_data,
        )
    finally:
        watchdog.cancel()
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()
