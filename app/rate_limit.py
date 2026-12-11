"""Sliding-window API rate limiting for sensitive and expensive endpoints."""

from __future__ import annotations

from collections import deque
import math
import threading
import time
from typing import NamedTuple

from fastapi import Request

from .auth import client_host


class RateLimitPolicy(NamedTuple):
    bucket: str
    max_requests: int
    window_seconds: int


_MAX_TRACKED_KEYS = 4096
_lock = threading.Lock()
_hits: dict[tuple[str, str], deque[float]] = {}

# Policies keyed by route match in security_middleware.
WEBAUTHN_POLICY = RateLimitPolicy("webauthn", max_requests=30, window_seconds=60)
BROWSE_POLICY = RateLimitPolicy("browse", max_requests=60, window_seconds=60)
CLOUD_TRANSFER_POLICY = RateLimitPolicy(
    "cloud_transfer", max_requests=15, window_seconds=60
)
REAUTH_POLICY = RateLimitPolicy("reauth", max_requests=15, window_seconds=60)

_WEBAUTHN_RATE_LIMITED_PREFIXES = (
    "/api/webauthn/authentication/",
    "/api/webauthn/native/exchange",
    "/api/webauthn/native/registration/",
    "/api/webauthn/registration/",
    "/api/webauthn/reauth/",
)
_REAUTH_RATE_LIMITED_PATHS = frozenset(
    {
        "/api/config/change-password",
        "/api/lockdown/release",
    }
)


def policy_for_request(method: str, path: str) -> RateLimitPolicy | None:
    """Return the rate-limit policy for a sensitive/expensive endpoint, if any."""
    verb = method.upper()
    if verb == "OPTIONS":
        return None
    if path.startswith(_WEBAUTHN_RATE_LIMITED_PREFIXES):
        return WEBAUTHN_POLICY
    if path.startswith("/api/browse/"):
        return BROWSE_POLICY
    if verb == "POST" and path == "/api/cloud-transfer":
        return CLOUD_TRANSFER_POLICY
    if verb == "POST" and path in _REAUTH_RATE_LIMITED_PATHS:
        return REAUTH_POLICY
    return None


def _prune_locked(now: float) -> None:
    if len(_hits) <= _MAX_TRACKED_KEYS:
        return
    # Drop empty buckets first, then evict the stalest keys.
    stale = sorted(
        _hits.items(),
        key=lambda item: item[1][-1] if item[1] else 0.0,
    )
    remove_count = len(_hits) - (_MAX_TRACKED_KEYS // 2)
    for key, _ in stale[:remove_count]:
        _hits.pop(key, None)


def check_rate_limit(
    request: Request,
    policy: RateLimitPolicy,
    *,
    now: float | None = None,
) -> tuple[bool, int]:
    """Record a hit for ``(policy.bucket, client_ip)`` and return ``(allowed, retry_after)``."""
    ts = time.monotonic() if now is None else float(now)
    key = (policy.bucket, client_host(request))
    cutoff = ts - policy.window_seconds

    with _lock:
        window = _hits.get(key)
        if window is None:
            window = deque()
            _hits[key] = window
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= policy.max_requests:
            oldest = window[0]
            retry_after = max(1, math.ceil((oldest + policy.window_seconds) - ts))
            return False, retry_after
        window.append(ts)
        _prune_locked(ts)
        return True, 0


def reset_rate_limits() -> None:
    """Clear all in-memory rate-limit windows (for tests)."""
    with _lock:
        _hits.clear()
