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
from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from . import ingest as ingest_module
from .models import Job

# jobtracker/webapp.py does `from . import api` and mounts `router` on its
# FastAPI app -- importing it back here at module level would be a real
# circular import (webapp.py isn't finished executing yet at that point,
# so its names like `_store`/`GENERATION` don't exist). Every route below
# that needs webapp.py's state/helpers does `from . import webapp`
# INSIDE the function body instead: by the time a route actually runs,
# both modules have finished importing, so the attribute lookup is safe.
# This keeps webapp.py as the single owner of the in-memory
# GENERATION/DRAFTS state and the _store()/_get_job()/etc. seams tests
# already patch, rather than duplicating or relocating them.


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
    channel on the token comparison itself -- compared as utf-8 bytes, not
    str: Starlette decodes headers as latin-1, so a header containing a
    non-ASCII byte (e.g. `Authorization: Bearer \xe9`) makes `token` a str
    with non-ASCII characters, and compare_digest raises TypeError on that
    combination. Encoding both sides to bytes first means the comparison
    can never raise -- it just fails, like any other wrong token -- so a
    non-ASCII header can't crash into a 500 that would otherwise leak
    "the API is enabled" (403 vs. an unhandled exception) to an
    unauthenticated caller."""
    configured = _configured_token()
    scheme, _, token = authorization.partition(" ")
    valid = bool(configured) and scheme == "Bearer" and secrets.compare_digest(
        token.encode("utf-8"), configured.encode("utf-8"))
    if not valid:
        raise HTTPException(status_code=403, detail="Invalid or missing API token.")


# Dependency applied at the ROUTER level (not repeated on each @router.*
# decorator below) so a route added here in the future is protected by
# default -- forgetting the per-route `dependencies=[Depends(...)]` used
# to mean an unprotected route shipping silently.
router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_api_token)])


@router.get("/health")
def health() -> dict:
    return {"status": "ok"}


# --------------------------------------------------------------------------- #
# jobs/lookup -- is this URL already tracked?                                 #
# --------------------------------------------------------------------------- #
class LookupRequest(BaseModel):
    url: str


def _find_job_by_url(store, url: str) -> Optional[dict]:
    """O(1) for a job that was itself ingested (via /ingest or this API --
    its job_id is derived deterministically from the normalized URL, see
    ingest.normalize_url/_job_from_text), falling back to a linear scan
    (over store.fetch(), which the main board already loads in full
    anyway) for a job that came from the scrape pipeline instead -- a
    scraped job's id is derived from (source, company, title, url), not
    recoverable from the URL alone."""
    normalized = ingest_module.normalize_url(url)
    if not normalized:
        return None
    job = store.get(Job.make_id("ingest", normalized))
    if job is not None:
        return job
    return next((j for j in store.fetch()
                if ingest_module.normalize_url(j.get("url") or "") == normalized), None)


@router.post("/jobs/lookup")
def lookup_job(payload: LookupRequest) -> dict:
    from . import webapp
    job = _find_job_by_url(webapp._store(), payload.url)
    if job is None:
        return {"found": False}
    return {"found": True, "job_id": job["job_id"], "title": job.get("title", ""),
           "company": job.get("company", ""), "status": job.get("status", ""),
           "score": job.get("fit_score")}


# --------------------------------------------------------------------------- #
# ingest -- save the active tab's captured content as a job                   #
# --------------------------------------------------------------------------- #
class IngestRequest(BaseModel):
    url: str
    title: str = ""
    # Caps match the plan's request-limit note (job-tracker-browser-
    # extension.md, E0): generous for a single vacancy page, small enough
    # that a captured page can't blow up storage or an LLM prompt later.
    html: str = Field(default="", max_length=2_000_000)
    text: str = Field(default="", max_length=200_000)
    selection: str = Field(default="", max_length=200_000)


@router.post("/ingest")
def ingest_endpoint(payload: IngestRequest) -> dict:
    from . import webapp
    try:
        record = ingest_module.ingest_captured(
            payload.url, title=payload.title, html=payload.html,
            text=payload.text, selection=payload.selection)
    except ingest_module.IngestInputError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ingest_module.ThinContentError:
        raise HTTPException(
            status_code=422,
            detail="Could not extract enough vacancy text from the page. "
                   "Select the vacancy text and try again.")
    # ingest_captured() always derives job_id as make_id("ingest",
    # normalize_url(url)) -- correct for dedup against ANOTHER extension
    # capture of the same URL, but a job already tracked via the SCRAPE
    # pipeline has a different id (make_id(source, company, title, url),
    # see models.Job), so without this check re-capturing a scraped job's
    # page would upsert a second, separate row instead of updating the
    # one _find_job_by_url (and /api/v1/jobs/lookup) would find. Reusing
    # the existing row's job_id/source/url makes this an update of that
    # same row -- upsert()'s own COALESCE/preserve-if-empty handling
    # (see _persist_ingested_job) still protects its status/fit_score.
    # `url` is kept too: the captured URL may carry tracking params a
    # fresh browser visit picked up (normalize_url() only affects the id,
    # not the stored field), and the existing row's URL is the one every
    # other view of this job (the board, /jobs/{id}/review) already uses.
    existing = _find_job_by_url(webapp._store(), payload.url)
    if existing is not None:
        record = {**record, "job_id": existing["job_id"],
                 "source": existing.get("source") or record["source"],
                 "url": existing.get("url") or record["url"]}
    job = webapp._persist_ingested_job(record)
    return {"job_id": job["job_id"], "title": job.get("title", ""),
           "company": job.get("company", ""), "status": job.get("status", "")}


# --------------------------------------------------------------------------- #
# generate + poll                                                             #
# --------------------------------------------------------------------------- #
class GenerateRequest(BaseModel):
    # None (the default/omitted body) keeps generation.generate_or_handoff's
    # own model-guessed language, same as every pre-E3 caller -- an
    # explicit "nl"/"en" overrides it. The Literal rejects anything else
    # with a 422 before this ever reaches generate_or_handoff, which
    # trusts its `language` argument without re-validating it.
    language: Optional[Literal["nl", "en"]] = None
    # Free text, capped at ~300 chars per the plan's request-limit note
    # (job-tracker-browser-extension.md, E3) -- short style/emphasis
    # guidance, not another vacancy-text-sized field. See
    # tailor.tailor_application's docstring for why this can't add facts.
    instructions: str = Field(default="", max_length=300)


@router.post("/jobs/{job_id}/generate", status_code=202)
def generate_endpoint(job_id: str, background_tasks: BackgroundTasks,
                      payload: Optional[GenerateRequest] = None) -> dict:
    from . import webapp
    if payload is None:
        payload = GenerateRequest()
    job = webapp._get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job id.")
    started = webapp._start_generation(job_id, job, background_tasks,
                                       language=payload.language,
                                       instructions=payload.instructions)
    return {"job_id": job_id, "state": "running", "already_running": not started}


@router.get("/jobs/{job_id}/generation")
def generation_status_endpoint(job_id: str) -> dict:
    from . import webapp
    job = webapp._get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job id.")
    gen = webapp._generation_view([job]).get(job_id)
    state = gen.get("state") if gen else "not_started"
    response = {"job_id": job_id, "state": state, "review_url": f"/jobs/{job_id}/review"}
    if state == "handoff":
        response["error"] = gen.get("error", "")
    elif state == "error":
        response["error"] = gen.get("error", "")
    elif state == "done":
        response["lang"] = gen.get("lang", "")
        response["files"] = [f"/applications/{f}" for f in gen.get("files", [])]
    return response


# --------------------------------------------------------------------------- #
# status -- not wired into the extension panel until E4 (see the plan's      #
# "Decisions, round 2"), but built here since it is cheap and makes the      #
# endpoint table complete for curl-level testing.                            #
# --------------------------------------------------------------------------- #
class StatusRequest(BaseModel):
    status: str


@router.post("/jobs/{job_id}/status")
def set_status_endpoint(job_id: str, payload: StatusRequest) -> dict:
    from . import webapp
    if payload.status not in webapp.STATUSES:
        raise HTTPException(status_code=400, detail="Unknown status value.")
    job = webapp._get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job id.")
    webapp._set_status_fn(job_id)(payload.status)
    return {"job_id": job_id, "status": payload.status}
