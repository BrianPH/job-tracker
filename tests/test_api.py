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


def test_require_api_token_rejects_a_non_ascii_header_without_crashing():
    # Regression test: Starlette decodes headers as latin-1, so a
    # non-ASCII byte in the Authorization header makes `token` a str with
    # non-ASCII characters -- secrets.compare_digest raises TypeError on
    # that combination unless both sides are encoded to bytes first. A
    # 500 here would be worse than a wrong-token 403: it would let an
    # unauthenticated caller distinguish "token configured" (500) from
    # "token not configured" (403) by probing with a non-ASCII header.
    #
    # Passed as a raw (bytes, bytes) header pair, not a str value: httpx
    # encodes a str header value as ascii client-side and would raise
    # UnicodeEncodeError before the request is even sent, so a plain
    # `headers={"Authorization": "Bearer éclair"}` never reaches the
    # server-side code this test exists to exercise.
    os.environ["JOBTRACKER_API_TOKEN"] = "s3cr3t"
    try:
        r = _client().get("/api/v1/health",
                          headers=[(b"authorization", b"Bearer \xe9clair")])
        assert r.status_code == 403
        print("PASS a non-ASCII bearer token 403s instead of crashing")
    finally:
        os.environ.pop("JOBTRACKER_API_TOKEN", None)


def test_every_api_v1_route_requires_the_token():
    # The router-level `dependencies=[Depends(require_api_token)]` (not
    # one `dependencies=` per route) is what guarantees this for any
    # route added later too -- this test just confirms it holds today for
    # every route that currently exists.
    os.environ.pop("JOBTRACKER_API_TOKEN", None)
    client = _client()
    routes = [
        ("get", "/api/v1/health"),
        ("post", "/api/v1/jobs/lookup"),
        ("post", "/api/v1/ingest"),
        ("post", "/api/v1/jobs/x/generate"),
        ("get", "/api/v1/jobs/x/generation"),
        ("post", "/api/v1/jobs/x/status"),
    ]
    for method, path in routes:
        # httpx.Client.get() has no `json` kwarg at all (only post/put/
        # patch do) -- passing one unconditionally raised TypeError for
        # the two GET routes instead of exercising them.
        kwargs = {"json": {}} if method == "post" else {}
        r = getattr(client, method)(path, **kwargs)
        assert r.status_code == 403, f"{method.upper()} {path} did not 403 without a token"
    print("PASS every /api/v1 route 403s without a configured token")


if __name__ == "__main__":
    test_health_requires_a_configured_token()
    test_health_rejects_a_missing_authorization_header()
    test_health_rejects_a_wrong_token()
    test_health_rejects_a_non_bearer_scheme()
    test_health_accepts_the_correct_bearer_token()
    test_require_api_token_uses_constant_time_comparison()
    test_require_api_token_rejects_a_non_ascii_header_without_crashing()
    test_every_api_v1_route_requires_the_token()
    print("\nAll api tests passed.")
