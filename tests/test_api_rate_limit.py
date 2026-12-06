"""Tests for strict CSP (no unsafe-inline styles) and sensitive API rate limits."""

from __future__ import annotations

from pathlib import Path
import re

from fastapi.testclient import TestClient
import pytest

from app import main as app_main
from app import rate_limit
from app.config_store import Config


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    rate_limit.reset_rate_limits()
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "web:\n  allowed_hosts: ['testserver', 'localhost', '127.0.0.1']\n",
        encoding="utf-8",
    )
    store = Config(cfg_path)
    monkeypatch.setattr(app_main, "get_config", lambda: store)
    monkeypatch.setattr("app.auth.get_config", lambda: store)
    yield TestClient(app_main.app)
    rate_limit.reset_rate_limits()


def test_csp_forbids_unsafe_inline_styles_and_html_has_no_inline_styles(
    client: TestClient,
):
    response = client.get("/login")
    csp = response.headers.get("content-security-policy", "")
    assert "style-src 'self'" in csp
    assert "unsafe-inline" not in csp

    static_dir = Path("app/static")
    for filename in ("index.html", "login.html", "security.html"):
        html = (static_dir / filename).read_text(encoding="utf-8")
        assert not re.findall(r'(?<!:)style="[^"]*"', html), filename
        assert not re.findall(r':style="`[^"]*"', html), filename


def test_rate_limit_policy_matches_expected_sensitive_endpoints():
    assert (
        rate_limit.policy_for_request("POST", "/api/webauthn/authentication/options")
        == rate_limit.WEBAUTHN_POLICY
    )
    assert (
        rate_limit.policy_for_request("POST", "/api/webauthn/reauth/verify")
        == rate_limit.WEBAUTHN_POLICY
    )
    assert (
        rate_limit.policy_for_request("GET", "/api/browse/local")
        == rate_limit.BROWSE_POLICY
    )
    assert (
        rate_limit.policy_for_request("POST", "/api/cloud-transfer")
        == rate_limit.CLOUD_TRANSFER_POLICY
    )
    assert (
        rate_limit.policy_for_request("POST", "/api/config/change-password")
        == rate_limit.REAUTH_POLICY
    )
    assert (
        rate_limit.policy_for_request("POST", "/api/lockdown/release")
        == rate_limit.REAUTH_POLICY
    )
    assert rate_limit.policy_for_request("GET", "/healthz") is None
    assert rate_limit.policy_for_request("GET", "/api/jobs/status") is None


def test_rate_limit_enforces_429_with_retry_after_and_security_headers(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    tight_policy = rate_limit.RateLimitPolicy(
        "browse", max_requests=2, window_seconds=60
    )
    monkeypatch.setattr(
        app_main,
        "policy_for_request",
        lambda method, path: tight_policy if path == "/api/browse/local" else None,
    )

    # First two requests pass the rate limiter (may return 401 unauthenticated).
    r1 = client.get("/api/browse/local")
    r2 = client.get("/api/browse/local")
    assert r1.status_code != 429
    assert r2.status_code != 429

    # Third request hits the sliding-window rate limit.
    r3 = client.get("/api/browse/local")
    assert r3.status_code == 429
    assert int(r3.headers["retry-after"]) >= 1
    assert "style-src 'self'" in r3.headers["content-security-policy"]
    assert "request_id" in r3.json()


def test_rate_limit_window_recovers_after_expiry():
    class _FakeClient:
        host = "198.51.100.10"

    class _FakeRequest:
        client = _FakeClient()
        headers = {}

    rate_limit.reset_rate_limits()
    policy = rate_limit.RateLimitPolicy("reauth", max_requests=2, window_seconds=30)
    req = _FakeRequest()

    assert rate_limit.check_rate_limit(req, policy, now=100.0) == (True, 0)
    assert rate_limit.check_rate_limit(req, policy, now=105.0) == (True, 0)
    allowed, retry_after = rate_limit.check_rate_limit(req, policy, now=110.0)
    assert allowed is False
    assert retry_after == 20

    # After the first hit expires (100 + 30 = 130), another request is allowed.
    assert rate_limit.check_rate_limit(req, policy, now=130.1) == (True, 0)
