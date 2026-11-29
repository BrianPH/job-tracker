"""Tests for jobtracker/api.py (the token-protected /api/v1 JSON API used
by the browser extension). Same FastAPI TestClient pattern as
tests/test_webapp.py; see /workspace/plans/job-tracker-browser-extension.md
for the overall design this implements."""
import os

from fastapi.testclient import TestClient

from jobtracker import api, webapp


def _client() -> TestClient:
    return TestClient(webapp.app)


def test_health_requires_a_configured_token():
    os.environ.pop("JOBTRACKER_API_TOKEN", None)
    r = _client().get("/api/v1/health")
    assert r.status_code == 403
    print("PASS health 403s when no token is configured at all")


def test_health_rejects_a_missing_authorization_header():
    os.environ["JOBTRACKER_API_TOKEN"] = "s3cr3t"
    try:
        r = _client().get("/api/v1/health")
        assert r.status_code == 403
        print("PASS health 403s with no Authorization header")
    finally:
        os.environ.pop("JOBTRACKER_API_TOKEN", None)


def test_health_rejects_a_wrong_token():
    os.environ["JOBTRACKER_API_TOKEN"] = "s3cr3t"
    try:
        r = _client().get("/api/v1/health", headers={"Authorization": "Bearer wrong"})
        assert r.status_code == 403
        print("PASS health 403s with the wrong token")
    finally:
        os.environ.pop("JOBTRACKER_API_TOKEN", None)


def test_health_rejects_a_non_bearer_scheme():
    os.environ["JOBTRACKER_API_TOKEN"] = "s3cr3t"
    try:
        r = _client().get("/api/v1/health", headers={"Authorization": "Basic s3cr3t"})
        assert r.status_code == 403
        print("PASS health 403s on a non-Bearer scheme even with the right token value")
    finally:
        os.environ.pop("JOBTRACKER_API_TOKEN", None)


def test_health_accepts_the_correct_bearer_token():
    os.environ["JOBTRACKER_API_TOKEN"] = "s3cr3t"
    try:
        r = _client().get("/api/v1/health", headers={"Authorization": "Bearer s3cr3t"})
        assert r.status_code == 200
        assert r.json() == {"status": "ok"}
        print("PASS health 200s with the correct bearer token")
    finally:
        os.environ.pop("JOBTRACKER_API_TOKEN", None)


def test_require_api_token_uses_constant_time_comparison():
    # Not a timing assertion (hard to make reliable in CI) -- just confirms
    # the dependency goes through secrets.compare_digest rather than `==`,
    # so a future edit can't silently swap it back for a naive comparison.
    import inspect
    source = inspect.getsource(api.require_api_token)
    assert "secrets.compare_digest" in source
    print("PASS require_api_token uses secrets.compare_digest")


if __name__ == "__main__":
    test_health_requires_a_configured_token()
    test_health_rejects_a_missing_authorization_header()
    test_health_rejects_a_wrong_token()
    test_health_rejects_a_non_bearer_scheme()
    test_health_accepts_the_correct_bearer_token()
    test_require_api_token_uses_constant_time_comparison()
    print("\nAll api tests passed.")
