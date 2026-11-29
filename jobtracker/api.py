"""Token-protected JSON API (`/api/v1/*`) for the browser extension (see
/workspace/plans/job-tracker-browser-extension.md).

A deliberately separate module/router from jobtracker/webapp.py's HTML
routes: those have no auth at all (documented in README's `--lan`
warning) and that's an accepted risk for a same-user HTML form on a
trusted LAN -- but this API lets a browser extension trigger paid
Anthropic calls programmatically, which is a different threat model and
must not inherit that assumption silently. Every route here requires
`Authorization: Bearer <JOBTRACKER_API_TOKEN>`; webapp.py mounts
`router` with `app.include_router(api.router)`.

CORS is deliberately left closed (no CORSMiddleware added anywhere) --
the extension reaches this API via its `host_permissions`, not via CORS,
so an ordinary website open in the same browser can't call it even with
a stolen bearer token out of band (the token is also same-origin-only,
stored in `chrome.storage.local`, but closed CORS is the belt to that
suspenders).
"""
from __future__ import annotations

import os
import secrets

from fastapi import APIRouter, Depends, Header, HTTPException

router = APIRouter(prefix="/api/v1")


def _configured_token() -> str:
    """"" (never a real token) when unconfigured, matching
    os.getenv's own un-set sentinel -- callers compare against this
    directly rather than needing a second is-configured check."""
    return os.getenv("JOBTRACKER_API_TOKEN") or ""


def require_api_token(authorization: str = Header(default="")) -> None:
    """FastAPI dependency: `Authorization: Bearer <token>`. Raises 403 for
    every failure mode -- no token configured, no header, wrong scheme, or
    a wrong token -- with the SAME status/detail in each case, so a
    request can't distinguish "this API is disabled" from "it's enabled
    and I guessed wrong", which would otherwise leak whether the API is
    even turned on to anything that can reach the LAN. Uses
    secrets.compare_digest rather than `==` to avoid a timing side
    channel on the token comparison itself."""
    configured = _configured_token()
    scheme, _, token = authorization.partition(" ")
    if not configured or scheme != "Bearer" or not secrets.compare_digest(token, configured):
        raise HTTPException(status_code=403, detail="Invalid or missing API token.")


@router.get("/health", dependencies=[Depends(require_api_token)])
def health() -> dict:
    return {"status": "ok"}
