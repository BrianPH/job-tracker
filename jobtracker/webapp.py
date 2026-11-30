"""Phase 5: local web UI + daily scheduler.

Start with:  python run_web.py   (serves http://127.0.0.1:8000)

Features
- Job board: filter by status/company/source/min score/remote/search, sorted by
  fit score; every row links to the ORIGINAL vacancy.
- Setpoints page (/settings): edit keywords, excludes, locations, minimum salary,
  remote rule and the daily scrape hour — written back to config/profile.yaml.
- "Scrape nu" button: runs the pipeline in a background thread, live log shown.
- Per-job "Genereer CV + brief": runs the analyse/tailor Claude API pipeline
  (jobtracker/generation.py) in a background thread, producing a DRAFT --
  a review page (issue #12) lets you edit the profile/letter text and toggle
  which bullets render, re-run tailoring ("Regenerate"), and only then
  "Render" writes the .docx files; nothing is written until Render is
  clicked. On any unrecovered failure the job gets a JSON handoff instead
  (issue #11/M3b): download request.json, run `.claude/commands/tailor.md` or
  paste it into claude.ai, upload the resulting generation.json -- which
  also lands on the review page rather than rendering directly.
- APScheduler: runs the pipeline automatically once a day (hour configurable).
"""
from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlencode

import yaml
from fastapi import BackgroundTasks, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import api
from . import candidate_import
from . import candidate_store
from . import generation
from . import generation_records
from . import generator
from . import scorer
from . import tailor
from .generation_schema import ground_tailor_result
from .generator import OUTPUT_DIR
from .ingest import IngestInputError, ThinContentError, ingest_url
from .models import Job
from .pipeline import ROOT, load_env, load_profile, run_pipeline
from .storage import make_store

app = FastAPI(title="job-tracker")
app.include_router(api.router)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

STATUSES = ["New", "Reviewing", "Applied", "Rejected", generation.HANDOFF_STATUS]

# --- in-memory state (single local user) ------------------------------------ #
SCRAPE = {"running": False, "log": [], "last_summary": None}
# job_id -> {"state": "running"|"draft"|"done"|"handoff"|"error", "files": [...],
#            "error": str, "request_path": str (handoff only)}
GENERATION = {}
# job_id -> the dict jobtracker.generation.generate_or_handoff/apply_handoff_upload
# returns on a "draft" state ({"job","candidate","analysis","lang","style_example",
# "result"}) -- the review page (issue #12) reads/edits this; only Render clears it.
DRAFTS = {}
# /settings/candidate: a parsed-but-not-yet-saved draft, same "ephemeral
# in-memory state, cleared once saved" shape as DRAFTS above -- but a
# single slot, not keyed by job_id, since there's one local user and one
# profile. "yaml"/"text" is None when there's no pending (unsaved) draft,
# in which case the settings page falls back to the saved store value.
CANDIDATE_DRAFT = {"yaml": None, "error": ""}
LETTER_DRAFT = {"text": None, "error": ""}
_LOCK = threading.Lock()


def _store():
    load_env()
    return make_store()[0]


def _candidate_store():
    load_env()
    return candidate_store.make_candidate_store()


def _candidate_profile_row() -> Optional[dict]:
    """{} on an empty database (nothing uploaded yet -- a normal, confident
    state), None on a store failure (e.g. DATABASE_URL set but Postgres
    down) -- /settings/candidate must still render in either case (same
    "don't break the page over this" reasoning as
    generator._stored_candidate_data()), but the two cases are NOT the
    same thing to show the user: an empty profile is a plain fact, while
    "can't tell right now" should say so rather than presenting a blank
    page as if it confidently meant nothing has ever been uploaded."""
    try:
        return _candidate_store().get() or {}
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("candidate_profile store unavailable")
        return None


def _record_store():
    """Indirection around generation_records.make_generation_record_store()
    (issue #13) -- same reasoning as `_store()`/`OUTPUT_DIR`: tests patch
    this attribute (`patch.object(webapp, "_record_store", ...)`) instead of
    a real call constructing a LocalJSONGenerationRecordStore that writes
    into the real data/generation_records.json during a test run.

    Construction failure (e.g. DATABASE_URL set but Postgres unreachable --
    PostgresGenerationRecordStore.__init__ calls ensure_schema(), which opens
    a connection) is caught here, not left for the caller: this expression
    is evaluated as a plain call ARGUMENT at each of this function's call
    sites (`generation.generate_or_handoff(..., record_store=_record_store())`
    etc.), outside of any try/except those callers have around the actual
    generation -- an unreachable DB would otherwise fail the whole request
    before generation even starts, defeating the "a record-store failure
    must not break a working generation" design and turning a dead DB into
    a 500 on /jobs/{id}/generate, /review/regenerate, and /costs alike.
    Returns None on failure; callers treat that the same as "no record_store
    given" (don't record)."""
    try:
        return generation_records.make_generation_record_store()
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception(
            "generation_records store unavailable; not recording this request")
        return None


# --- scraping ---------------------------------------------------------------- #
def _scrape_worker(rescore: bool = False):
    SCRAPE["log"] = []
    try:
        summary = run_pipeline(rescore=rescore, log=lambda line: SCRAPE["log"].append(line))
        SCRAPE["last_summary"] = summary
    except Exception as e:  # noqa: BLE001
        SCRAPE["log"].append(f"ERROR: {e}")
    finally:
        SCRAPE["running"] = False


def start_scrape(rescore: bool = False) -> bool:
    with _LOCK:
        if SCRAPE["running"]:
            return False
        SCRAPE["running"] = True
    threading.Thread(target=_scrape_worker, kwargs={"rescore": rescore}, daemon=True).start()
    return True


# --- handoff recovery (survives a restart; GENERATION does not) -------------- #
def _handoff_view(job: Optional[dict], candidate: Optional[dict] = None) -> Optional[dict]:
    """Reconstructs a GENERATION-shaped "handoff" entry from the job's
    persisted status and request.json on disk. GENERATION is purely
    in-memory and empty again after a restart, but the job's status
    ("Wacht op generatie") and request.json both survive one -- without
    this, the download/upload UI would silently disappear on restart even
    though the job is still, correctly, waiting on a human (see deploy.yml,
    which restarts the container on every push).

    `candidate` lets a caller that's about to check several jobs (see
    _generation_view) load it once instead of once per job -- load_candidate()
    is not free (the Postgres-backed candidate store does a schema/connection
    round trip), and this used to only run for the rare handoff-status job;
    _rendered_view below made that assumption wrong (see its docstring),
    so both now take the same optional, lazily-defaulted parameter."""
    if job is None or job.get("status") != generation.HANDOFF_STATUS:
        return None
    if candidate is None:
        candidate = generator.load_candidate()
    lang = generator.detect_language(f"{job.get('title','')} {job.get('description','')}")
    path = generator.application_paths(job, candidate, lang, OUTPUT_DIR)[0].parent / "request.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = {}
    return {"state": "handoff", "error": payload.get("error", ""),
           "request_path": str(path), "files": []}


def _rendered_view(job: Optional[dict], candidate: Optional[dict] = None) -> Optional[dict]:
    """Reconstructs a GENERATION-shaped "done" entry from .docx files
    already on disk, the same "survives a restart via what's already on
    disk" reasoning as _handoff_view() above -- without this, a job that
    was successfully rendered before a restart would show no download
    links at all afterwards, as if it had never been generated.

    Unlike _handoff_view (only ever called for the rare handoff-status
    job), _generation_view calls this for every job on the board that
    isn't already in GENERATION -- i.e. most of them, on every page load
    -- so it takes the same optional pre-loaded `candidate` _handoff_view
    does, rather than each call paying load_candidate()'s own cost
    (a fresh PostgresCandidateProfileStore(), including ensure_schema(),
    on the Postgres backend).

    Tries both languages, not just generator.detect_language()'s guess:
    that guess is a simple keyword count over the vacancy text and can
    disagree with whichever language the job was actually tailored and
    rendered in -- cheap enough to check both application_paths() given
    there are only two, and silently guessing wrong here would make an
    actually-rendered job look ungenerated instead."""
    if job is None or job.get("status") == generation.HANDOFF_STATUS:
        return None
    if candidate is None:
        candidate = generator.load_candidate()
    for lang in ("nl", "en"):
        cv_path, letter_path = generator.application_paths(job, candidate, lang, OUTPUT_DIR)
        if cv_path.is_file() and letter_path.is_file():
            rel = [str(p.relative_to(OUTPUT_DIR)).replace("\\", "/")
                  for p in (cv_path, letter_path)]
            return {"state": "done", "files": rel, "lang": lang}
    return None


def _generation_view(jobs: list) -> dict:
    """GENERATION, with a synthesized handoff or done entry added for any
    job whose on-disk state (status + request.json, or already-rendered
    .docx files) says otherwise but has no (fresher) in-memory entry --
    e.g. right after a restart. A "running" or "draft" (reviewed but not
    yet rendered) generation has no on-disk trace to reconstruct from and
    is simply lost on restart -- out of scope here, same as before."""
    view = dict(GENERATION)
    pending = [job for job in jobs if job.get("job_id") and job["job_id"] not in view]
    if not pending:
        return view
    candidate = generator.load_candidate()
    for job in pending:
        synthesized = _handoff_view(job, candidate) or _rendered_view(job, candidate)
        if synthesized is not None:
            view[job["job_id"]] = synthesized
    return view


# --- routes ------------------------------------------------------------------ #
@app.get("/", response_class=HTMLResponse)
def index(request: Request, status: str = "", company: str = "", source: str = "",
          q: str = "", min_score: str = "", remote: int = 0):
    store = _store()
    try:
        min_score_val = int(min_score) if min_score.strip() else None
    except ValueError:
        min_score_val = None
    jobs = store.fetch(status=status or None, company=company or None,
                       min_score=min_score_val)
    if source:
        jobs = [j for j in jobs if (j.get("source") or "").lower() == source.lower()]
    if q:
        needle = q.lower()
        jobs = [j for j in jobs if needle in (j.get("title") or "").lower()
                or needle in (j.get("company") or "").lower()]
    if remote:
        jobs = [j for j in jobs if j.get("remote")]

    sources = sorted({j.get("source") or "" for j in store.fetch()} - {""})
    return templates.TemplateResponse(request, "index.html", {
        "jobs": jobs, "statuses": STATUSES, "sources": sources,
        "flt": {"status": status, "company": company, "source": source,
                "q": q, "min_score": min_score, "remote": remote},
        "scrape": SCRAPE, "generation": _generation_view(jobs),
        "bulk_updated": request.query_params.get("bulk_updated"),
        "bulk_total": request.query_params.get("bulk_total"),
    })


def _filter_redirect_target(f_status: str, f_company: str, f_source: str,
                            f_q: str, f_min_score: str, f_remote: str) -> str:
    params = {k: v for k, v in {
        "status": f_status, "company": f_company, "source": f_source,
        "q": f_q, "min_score": f_min_score, "remote": f_remote,
    }.items() if v}
    return f"/?{urlencode(params)}" if params else "/"


@app.post("/jobs/{job_id}/status")
def set_status(job_id: str, status: str = Form(...),
               f_status: str = Form(""), f_company: str = Form(""), f_source: str = Form(""),
               f_q: str = Form(""), f_min_score: str = Form(""), f_remote: str = Form("")):
    if status in STATUSES:
        _store().update_status(job_id, status)
    target = _filter_redirect_target(f_status, f_company, f_source, f_q, f_min_score, f_remote)
    return RedirectResponse(target, status_code=303)


@app.post("/jobs/bulk-status")
def bulk_set_status(job_ids: list = Form([]), status: str = Form(...),
                    f_status: str = Form(""), f_company: str = Form(""), f_source: str = Form(""),
                    f_q: str = Form(""), f_min_score: str = Form(""), f_remote: str = Form("")):
    # Each update_status() is its own independent write (a fresh Postgres
    # connection, or a full-file local-JSON rewrite, per call) -- there is no
    # single transaction spanning the whole batch. A mid-batch failure (or a
    # stale job_id that no longer exists -- update_status returns False, not
    # an exception) must not look identical to a clean bulk update behind
    # the blind 303, so count actual successes and surface "n of m" on the
    # redirect rather than assuming every id in job_ids landed.
    updated = 0
    if status in STATUSES:
        store = _store()
        for job_id in job_ids:
            if store.update_status(job_id, status):
                updated += 1
    target = _filter_redirect_target(f_status, f_company, f_source, f_q, f_min_score, f_remote)
    if job_ids:
        sep = "&" if "?" in target else "?"
        target = f"{target}{sep}{urlencode({'bulk_updated': updated, 'bulk_total': len(job_ids)})}"
    return RedirectResponse(target, status_code=303)


@app.post("/scrape")
def scrape():
    start_scrape()
    return RedirectResponse("/", status_code=303)


@app.post("/rescore")
def rescore():
    """Full re-score: run the pipeline scoring ALL kept jobs again. Use after
    changing the model (OLLAMA_MODEL) or the personas in profile.yaml —
    existing scores are otherwise preserved on re-scrapes by design."""
    start_scrape(rescore=True)
    return RedirectResponse("/", status_code=303)


@app.get("/scrape/log", response_class=HTMLResponse)
def scrape_log():
    state = "bezig..." if SCRAPE["running"] else "klaar"
    lines = "\n".join(SCRAPE["log"][-60:])
    return HTMLResponse(f"<pre>status: {state}\n{lines}</pre>")


# --- CV / letter generation --------------------------------------------------- #
def _set_status_fn(job_id: str) -> Callable[[str], None]:
    def _set(status: str) -> None:
        _store().update_status(job_id, status)
    return _set


# Jobs ingested via /ingest or /api/v1/ingest (see _persist_ingested_job
# below) are rows in the real store like any scraped job, but still
# tagged with one of these three `source` values -- used ONLY to decide
# where to redirect after a generate/upload action, not for anything
# storage-related (that distinction disappeared once these jobs started
# living in the real store instead of the old in-memory ADHOC_JOBS dict).
_INGEST_SOURCES = {"Ingested", "Pasted", "Extension"}


def _redirect_target(job_id: str) -> str:
    """An ingested job's generate/upload actions redirect back to its
    focused /ingest?job_id=... view (title/company/generation status,
    without the rest of the board) -- a scraped job's redirect to "/"
    instead."""
    job = _get_job(job_id)
    if job and job.get("source") in _INGEST_SOURCES:
        return f"/ingest?job_id={job_id}"
    return "/"


def _generate_worker(job_id: str, job: dict, language: Optional[str] = None,
                     instructions: str = ""):
    try:
        result = generation.generate_or_handoff(
            job, out_dir=OUTPUT_DIR, set_status=_set_status_fn(job_id),
            record_store=_record_store(), language=language, instructions=instructions)
    except Exception as e:  # noqa: BLE001
        GENERATION[job_id] = {"state": "error", "error": str(e), "files": []}
        return
    if result["state"] == "handoff":
        GENERATION[job_id] = {"state": "handoff", "error": result["error"],
                              "request_path": str(result["request_path"]), "files": []}
    else:
        DRAFTS[job_id] = result
        GENERATION[job_id] = {"state": "draft", "files": []}


def _get_job(job_id: str) -> Optional[dict]:
    return _store().get(job_id)


def _persist_ingested_job(record: dict) -> dict:
    """Upserts a job dict (ingest.ingest_url()/ingest_captured()'s return
    value) into the real job store -- replaces the old in-memory
    ADHOC_JOBS dict, so an ingested job now shows on the main board like
    any scraped job and survives a restart. Returns the STORED row, not
    the raw `record`: on a re-ingest of a URL that is already a row (same
    job_id -- ingest.py's job ids are derived from the URL, not from this
    call), upsert() preserves that row's status/fit_score/fit_reason
    (same conflict handling every scraped job gets, see storage.py's
    CONFLICT_UPDATE_COLUMNS/COALESCE_COLUMNS) rather than resetting them
    to the ingest path's fresh defaults (status="New", fit_score=None)."""
    store = _store()
    store.upsert([Job(**record)])
    return store.get(record["job_id"]) or record


def _start_generation(job_id: str, job: dict, background_tasks: BackgroundTasks,
                      language: Optional[str] = None, instructions: str = "") -> bool:
    """Starts generation for `job` in the background unless one is already
    running for this job_id (returns False, a no-op, in that case).
    Shared by the HTML /jobs/{id}/generate and /ingest routes AND the
    JSON /api/v1/jobs/{id}/generate route below, so the three can't drift
    out of sync with each other. `language`/`instructions` (E3) are only
    ever passed by the JSON route today -- the HTML routes call this with
    neither, same as before E3."""
    if GENERATION.get(job_id, {}).get("state") == "running":
        return False
    # Drop any stale draft from a PRIOR generation of this job now,
    # synchronously -- not in the background worker -- so a GET
    # /jobs/{id}/review in the window before the worker finishes can't
    # still serve (or Render) a superseded draft.
    DRAFTS.pop(job_id, None)
    GENERATION[job_id] = {"state": "running", "files": []}
    background_tasks.add_task(_generate_worker, job_id, job, language, instructions)
    return True


@app.post("/jobs/{job_id}/generate")
def generate(job_id: str, background_tasks: BackgroundTasks):
    job = _get_job(job_id)
    if job is None:
        return RedirectResponse("/", status_code=303)
    _start_generation(job_id, job, background_tasks)
    return RedirectResponse(_redirect_target(job_id), status_code=303)


@app.get("/jobs/{job_id}/request.json")
def download_request_json(job_id: str):
    gen = GENERATION.get(job_id) or {}
    path_str = gen.get("request_path") if gen.get("state") == "handoff" else None
    if not path_str:
        synthesized = _handoff_view(_get_job(job_id))
        path_str = synthesized.get("request_path") if synthesized else None
    if not path_str:
        return HTMLResponse("Not found", status_code=404)
    path = Path(path_str)
    if not path.is_file():
        return HTMLResponse("Not found", status_code=404)
    return FileResponse(str(path), filename="request.json")


@app.post("/jobs/{job_id}/generation-upload")
async def generation_upload(job_id: str, generation_file: UploadFile = File(...)):
    job = _get_job(job_id)
    if job is None:
        return RedirectResponse("/", status_code=303)

    raw = await generation_file.read()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        current = GENERATION.get(job_id, {})
        DRAFTS.pop(job_id, None)  # a stale draft must not survive a failed re-upload either
        GENERATION[job_id] = {**current, "state": "handoff",
                              "error": "Uploaded file is not valid JSON."}
        return RedirectResponse(_redirect_target(job_id), status_code=303)

    result = generation.apply_handoff_upload(job, data, out_dir=OUTPUT_DIR,
                                             set_status=_set_status_fn(job_id))
    if result["state"] == "invalid":
        current = GENERATION.get(job_id, {})
        DRAFTS.pop(job_id, None)
        GENERATION[job_id] = {**current, "state": "handoff",
                              "error": "; ".join(result["errors"])}
    else:
        DRAFTS[job_id] = result
        GENERATION[job_id] = {"state": "draft", "files": []}
    return RedirectResponse(_redirect_target(job_id), status_code=303)


# --- generation review page (issue #12) --------------------------------------- #
_REGENERATING: set = set()  # job_ids currently mid-regenerate -- blocks a double-click race


def _bullet_text(bullet: dict, lang: str) -> str:
    return bullet.get(lang) or bullet.get("en") or bullet.get("nl") or ""


def _split_letter_paragraphs(text: str) -> list:
    """Splits the review page's letter textarea into paragraphs on a blank
    line. Browsers normalize textarea line endings to CRLF on submit (per
    the HTML spec), so a plain `"\\n\\n"` split leaves every paragraph
    carrying literal "\\r\\n" instead of actually splitting -- normalize
    first, then split on one-or-more blank lines regardless of which line
    ending was used -- a "blank" line containing stray spaces/tabs (easy to
    pick up editing in a textarea) still counts as the break."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return [p.strip() for p in re.split(r"\n[ \t]*\n+", normalized) if p.strip()]


def _review_context(job_id: str, job: dict, draft: dict) -> dict:
    result = draft["result"]
    candidate = draft["candidate"]
    analysis = draft.get("analysis")
    lang = draft["lang"]

    roles_by_id = {r["id"]: r for r in candidate.get("experience", [])
                  if isinstance(r, dict) and r.get("id")}
    selected_bullet_ids = set()
    for ids in result.bullets.values():
        selected_bullet_ids.update(ids)

    role_views = []
    for role_id in result.experience_order:
        role = roles_by_id.get(role_id)
        if role is None:
            continue
        bullets = [b for b in (role.get("bullets") or []) if isinstance(b, dict) and b.get("id")]
        role_views.append({
            "role_id": role_id,
            "title": role.get(f"title_{lang}") or role.get("title", ""),
            "company": role.get("company", ""),
            "bullets": [{"id": b["id"], "text": _bullet_text(b, lang),
                        "checked": b["id"] in selected_bullet_ids} for b in bullets],
        })

    allowed_terms = tailor.allowed_terms(job, analysis) if analysis is not None else []
    warnings = ground_tailor_result(result, candidate, extra_allowed_terms=allowed_terms)

    return {
        "job": job, "job_id": job_id, "result": result, "roles": role_views,
        "profile_text": result.profile, "letter_text": "\n\n".join(result.letter_paragraphs),
        "requirement_map": result.requirement_map, "notes": result.notes_for_candidate,
        "warnings": warnings, "can_regenerate": analysis is not None, "error": "",
    }


@app.get("/jobs/{job_id}/review", response_class=HTMLResponse)
def review_page(request: Request, job_id: str, error: str = ""):
    job = _get_job(job_id)
    draft = DRAFTS.get(job_id)
    if job is None or draft is None:
        return RedirectResponse("/", status_code=303)
    ctx = _review_context(job_id, job, draft)
    ctx["error"] = error
    return templates.TemplateResponse(request, "review.html", ctx)


@app.post("/jobs/{job_id}/review/regenerate")
def review_regenerate(job_id: str):
    job = _get_job(job_id)
    draft = DRAFTS.get(job_id)
    if job is None or draft is None or draft.get("analysis") is None:
        return RedirectResponse(f"/jobs/{job_id}/review", status_code=303)

    with _LOCK:
        if job_id in _REGENERATING:
            # Already mid-regenerate (a double submit) -- don't fire a
            # second paid API call that would race the first one's write
            # to this same draft.
            return RedirectResponse(f"/jobs/{job_id}/review", status_code=303)
        _REGENERATING.add(job_id)
    try:
        result = generation.regenerate(
            job, draft["analysis"], draft["candidate"], draft.get("style_example", ""),
            out_dir=OUTPUT_DIR, set_status=_set_status_fn(job_id),
            record_store=_record_store())
    finally:
        with _LOCK:
            _REGENERATING.discard(job_id)

    if result["state"] == "handoff":
        DRAFTS.pop(job_id, None)
        GENERATION[job_id] = {"state": "handoff", "error": result["error"],
                              "request_path": str(result["request_path"]), "files": []}
        return RedirectResponse(_redirect_target(job_id), status_code=303)

    draft["result"] = result["result"]
    return RedirectResponse(f"/jobs/{job_id}/review", status_code=303)


@app.post("/jobs/{job_id}/review/render")
def review_render(job_id: str, profile: str = Form(""), letter: str = Form(""),
                  bullets: list = Form([])):
    job = _get_job(job_id)
    draft = DRAFTS.get(job_id)
    if job is None or draft is None:
        return RedirectResponse("/", status_code=303)

    profile = profile.strip()
    letter_paragraphs = _split_letter_paragraphs(letter)
    if not profile or not letter_paragraphs:
        # Same blocking condition validate_tailor_result enforces on a live
        # reply (empty letter_paragraphs) -- an empty submission must not
        # silently render a document with no body/profile.
        params = urlencode({"error": "Profieltekst en brief mogen niet leeg zijn."})
        return RedirectResponse(f"/jobs/{job_id}/review?{params}", status_code=303)

    bullets_by_role: dict = {}
    for item in bullets:
        role_id, _, bullet_id = item.partition("::")
        if role_id and bullet_id:
            bullets_by_role.setdefault(role_id, []).append(bullet_id)

    result = generation.render_draft(draft, profile, letter_paragraphs,
                                     bullets_by_role, out_dir=OUTPUT_DIR)
    rel = [str(p.relative_to(OUTPUT_DIR)).replace("\\", "/") for p in
           (result["cv"], result["letter"])]
    GENERATION[job_id] = {"state": "done", "files": rel, "lang": result["lang"]}
    DRAFTS.pop(job_id, None)
    return RedirectResponse(_redirect_target(job_id), status_code=303)


# --- generate from a bare URL / pasted text ----------------------------------- #
@app.get("/ingest", response_class=HTMLResponse)
def ingest_form(request: Request, job_id: str = ""):
    job = _get_job(job_id) if job_id else None
    return templates.TemplateResponse(request, "ingest.html", {
        "job": job, "job_id": job_id, "generation": _generation_view([job] if job else []),
        "error": "", "url": "",
    })


@app.post("/ingest")
def ingest_submit(background_tasks: BackgroundTasks,
                  url: str = Form(""), paste_text: str = Form("")):
    try:
        job = ingest_url(url, paste_text or None)
    except ThinContentError as e:
        print(f"  [ingest] thin content for {e.url} ({len(e.raw_html)} raw chars fetched)")
        params = urlencode({"error": "thin", "url": url})
        return RedirectResponse(f"/ingest/error?{params}", status_code=303)
    except IngestInputError as e:
        # user input error (neither url nor paste_text given) -- safe to show as-is.
        # Deliberately NOT a bare `except ValueError`: several requests.exceptions
        # classes (MissingSchema, InvalidSchema, InvalidURL -- e.g. a URL pasted
        # without "https://") also subclass ValueError, and their messages are
        # library-internal wording that must go through the generic branch below.
        params = urlencode({"error": str(e), "url": url})
        return RedirectResponse(f"/ingest/error?{params}", status_code=303)
    except Exception as e:  # noqa: BLE001 - don't reflect raw exception text into the page
        print(f"  [ingest] fetch failed for {url}: {e}")
        params = urlencode({"error": "fetch_failed", "url": url})
        return RedirectResponse(f"/ingest/error?{params}", status_code=303)

    job = _persist_ingested_job(job)
    job_id = job["job_id"]
    _start_generation(job_id, job, background_tasks)
    return RedirectResponse(f"/ingest?job_id={job_id}", status_code=303)


@app.get("/ingest/error", response_class=HTMLResponse)
def ingest_error(request: Request, error: str = "", url: str = ""):
    if error == "thin":
        message = ("Kon de vacaturetekst niet automatisch ophalen (waarschijnlijk een "
                  "client-rendered pagina). Plak de vacaturetekst hieronder en probeer opnieuw.")
    elif error == "fetch_failed":
        message = ("Ophalen van de URL is mislukt. Controleer de URL, of plak de "
                  "vacaturetekst hieronder.")
    else:
        message = error  # a safe, user-input-level ValueError message
    return templates.TemplateResponse(request, "ingest.html", {
        "job": None, "job_id": "", "generation": GENERATION, "error": message, "url": url,
    })


@app.get("/applications/{path:path}")
def download(path: str):
    target = (OUTPUT_DIR / path).resolve()
    if not str(target).startswith(str(OUTPUT_DIR.resolve())) or not target.is_file():
        return HTMLResponse("Not found", status_code=404)
    return FileResponse(str(target), filename=target.name)


# --- settings (setpoints) ------------------------------------------------------ #
def _profile_path() -> Path:
    return ROOT / "config" / "profile.yaml"


@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request):
    profile = load_profile()
    rules = profile.get("rules", {}) or {}
    appcfg = profile.get("app", {}) or {}
    return templates.TemplateResponse(request, "settings.html", {
        "keywords": "\n".join(rules.get("keywords_any", [])),
        "excludes": "\n".join(rules.get("exclude_any", [])),
        "locations": "\n".join(rules.get("locations_any", [])),
        "always_keep_remote": rules.get("always_keep_remote", True),
        "min_salary": rules.get("min_salary", 0) or 0,
        "scrape_hour": appcfg.get("scrape_hour", 8),
        "summary": (profile.get("profile", {}) or {}).get("summary", ""),
        "saved": request.query_params.get("saved") == "1",
    })


def _lines(text: str) -> list:
    return [l.strip() for l in (text or "").splitlines() if l.strip()]


@app.post("/settings")
def save_settings(keywords: str = Form(""), excludes: str = Form(""),
                  locations: str = Form(""), always_keep_remote: Optional[str] = Form(None),
                  min_salary: int = Form(0), scrape_hour: int = Form(8),
                  summary: str = Form("")):
    profile = load_profile()
    profile.setdefault("rules", {})
    profile["rules"]["keywords_any"] = _lines(keywords)
    profile["rules"]["exclude_any"] = _lines(excludes)
    profile["rules"]["locations_any"] = _lines(locations)
    profile["rules"]["always_keep_remote"] = always_keep_remote is not None
    profile["rules"]["min_salary"] = max(0, int(min_salary))
    profile.setdefault("app", {})["scrape_hour"] = min(23, max(0, int(scrape_hour)))
    if summary.strip():
        profile.setdefault("profile", {})["summary"] = summary.strip()
    _profile_path().write_text(
        yaml.safe_dump(profile, allow_unicode=True, sort_keys=False, width=100),
        encoding="utf-8")
    _reschedule()
    return RedirectResponse("/settings?saved=1", status_code=303)


# --- candidate profile upload (replaces config/candidate.yaml +            #
# Solliciteren/Motivatie.docx as files on the Pi) -------------------------- #
def _dump_candidate_yaml(candidate_data: Optional[dict]) -> str:
    if not candidate_data:
        return ""
    return yaml.safe_dump(candidate_data, allow_unicode=True, sort_keys=False, width=100)


@app.get("/settings/candidate", response_class=HTMLResponse)
def candidate_settings(request: Request):
    row = _candidate_profile_row()
    store_unavailable = row is None
    row = row or {}
    candidate_yaml = (CANDIDATE_DRAFT["yaml"] if CANDIDATE_DRAFT["yaml"] is not None
                      else _dump_candidate_yaml(row.get("candidate_data")))
    style_example = (LETTER_DRAFT["text"] if LETTER_DRAFT["text"] is not None
                     else row.get("style_example") or "")
    return templates.TemplateResponse(request, "candidate.html", {
        "candidate_yaml": candidate_yaml,
        "style_example": style_example,
        "candidate_error": CANDIDATE_DRAFT["error"],
        "letter_error": LETTER_DRAFT["error"],
        "store_unavailable": store_unavailable,
        "saved": request.query_params.get("saved"),  # "resume" | "letter" | None
    })


@app.post("/settings/candidate/parse-resume")
def candidate_parse_resume(resume_file: UploadFile = File(...)):
    """Upload -> extract text -> draft via Claude -- NEVER saves. The
    drafted YAML lands in CANDIDATE_DRAFT for review; only
    /settings/candidate/save writes it to the store.

    Deliberately a SYNC route, not async: the LLM call inside
    draft_candidate_from_text() is blocking network I/O (an Ollama request
    can run for minutes). An async route runs ON the event loop, so that
    call would freeze every other request to this single-process app for
    its entire duration -- confirmed against a live server: a concurrent
    GET / took 3s instead of 10ms while an async version of this route was
    mid-call. A sync `def` route lets FastAPI run it in its worker thread
    pool instead, same as every other LLM-touching route in this file
    (generate() goes further and backgrounds it, but that's for a
    multi-minute two-call pipeline; one LLM call here doesn't warrant the
    extra DRAFTS/polling machinery). `resume_file.file.read()` is the sync
    equivalent of `await resume_file.read()`."""
    load_env()
    raw = resume_file.file.read()
    try:
        text = candidate_import.docx_bytes_to_text(raw)
        caller = scorer.make_caller(json_format=False, temperature=0.2,
                                    backend_env="GENERATOR_BACKEND")
        if caller is None:
            # make_caller() never checks reachability -- it returns None
            # ONLY for GENERATOR_BACKEND=anthropic with no ANTHROPIC_API_KEY,
            # or an unrecognised backend name. The default (ollama) always
            # returns a caller; an unreachable Ollama fails inside
            # draft_candidate_from_text() instead, caught by the broad
            # except below.
            raise candidate_import.CandidateImportError(
                "No LLM backend configured -- set GENERATOR_BACKEND in .env "
                "(and ANTHROPIC_API_KEY if it's 'anthropic').")
        data = candidate_import.draft_candidate_from_text(text, caller)
    except candidate_import.CandidateImportError as e:
        CANDIDATE_DRAFT["error"] = str(e)
        return RedirectResponse("/settings/candidate", status_code=303)
    except Exception as e:  # noqa: BLE001 - any LLM/network failure (Ollama down,
        # a 4xx/5xx from Anthropic, a truncated reply) must show inline,
        # per the plan's "On any failure... show the error inline" --
        # not escape as an unhandled 500.
        logging.getLogger(__name__).exception("candidate CV draft failed")
        CANDIDATE_DRAFT["error"] = f"Could not generate a draft: {e}"
        return RedirectResponse("/settings/candidate", status_code=303)
    CANDIDATE_DRAFT["yaml"] = _dump_candidate_yaml(data)
    CANDIDATE_DRAFT["error"] = ""
    return RedirectResponse("/settings/candidate", status_code=303)


@app.post("/settings/candidate/save")
def candidate_save(candidate_yaml: str = Form("")):
    """Validates the review textarea's current YAML with the SAME shape
    checks the LLM-drafted path goes through (candidate_import.validate_shape
    -- duplicate ids, missing bullet text, etc.), so a hand-edit can't
    introduce a problem the upload path would have caught. Only a
    successfully validated+saved profile clears CANDIDATE_DRAFT; any OTHER
    failure leaves the user's edited text in the textarea (not the
    previously-saved value) so they don't lose their edit -- EXCEPT an
    empty submission (see the guard below), which is handled separately
    on purpose: echoing "" back would overwrite a genuine unsaved draft
    sitting in CANDIDATE_DRAFT (e.g. the user just parsed a resume, then
    accidentally select-all-deleted the textarea before clicking save) --
    destroying the only in-memory copy of that parse, recoverable only by
    re-uploading and re-running the LLM call."""
    if not candidate_yaml.strip():
        CANDIDATE_DRAFT["error"] = ("The profile cannot be empty -- upload a CV first, "
                                    "or edit the YAML instead of clearing it.")
        return RedirectResponse("/settings/candidate", status_code=303)
    try:
        data = yaml.safe_load(candidate_yaml)
        if not isinstance(data, dict):
            raise candidate_import.CandidateImportError(
                "The profile must be a YAML mapping (an object), not a list or scalar.")
        candidate_import.validate_shape(data)
        # YAML's type domain is wider than JSON's (dates, sets, binary, ...)
        # -- validate_shape accepts a bare date like 2020-01-15 (it only
        # checks ids/structure, not every field's type), but the store
        # can't serialize one. Caught HERE, before touching the store, so
        # the message names the actual problem (an unquoted value parsed
        # as something other than text) instead of blaming "the database"
        # for what's really a content issue.
        json.dumps(data)
    except yaml.YAMLError as e:
        CANDIDATE_DRAFT["yaml"] = candidate_yaml
        CANDIDATE_DRAFT["error"] = f"Could not parse as YAML: {e}"
        return RedirectResponse("/settings/candidate", status_code=303)
    except candidate_import.CandidateImportError as e:
        CANDIDATE_DRAFT["yaml"] = candidate_yaml
        CANDIDATE_DRAFT["error"] = str(e)
        return RedirectResponse("/settings/candidate", status_code=303)
    except TypeError as e:
        CANDIDATE_DRAFT["yaml"] = candidate_yaml
        CANDIDATE_DRAFT["error"] = (
            f"The profile contains a value that isn't valid here ({e}) -- "
            'quote any date-like values (e.g. "2020-01-15") so they stay text.')
        return RedirectResponse("/settings/candidate", status_code=303)
    try:
        _candidate_store().save_candidate_data(data)
    except Exception as e:  # noqa: BLE001
        CANDIDATE_DRAFT["yaml"] = candidate_yaml
        CANDIDATE_DRAFT["error"] = f"Could not save: {e}"
        return RedirectResponse("/settings/candidate", status_code=303)
    CANDIDATE_DRAFT["yaml"] = None
    CANDIDATE_DRAFT["error"] = ""
    return RedirectResponse("/settings/candidate?saved=resume", status_code=303)


@app.post("/settings/candidate/parse-letter")
def candidate_parse_letter(letter_file: UploadFile = File(...)):
    """Upload -> extract text only -- no LLM call, since the style example
    is used verbatim as a style guide, never parsed into structured data.
    Sync for the same reason as candidate_parse_resume (consistency; this
    route's own work is cheap, but there's no reason for it to be the odd
    one out)."""
    raw = letter_file.file.read()
    try:
        text = candidate_import.docx_bytes_to_text(raw)
    except candidate_import.CandidateImportError as e:
        LETTER_DRAFT["error"] = str(e)
        return RedirectResponse("/settings/candidate", status_code=303)
    LETTER_DRAFT["text"] = text
    LETTER_DRAFT["error"] = ""
    return RedirectResponse("/settings/candidate", status_code=303)


@app.post("/settings/candidate/save-letter")
def candidate_save_letter(style_example: str = Form("")):
    # This store is the ONLY copy once Solliciteren/Motivatie.docx's bind
    # mount is gone (the whole point of this feature) -- an empty/blank
    # submission must be rejected, not silently overwrite a real saved
    # example with nothing recoverable. Deliberately does NOT write
    # LETTER_DRAFT["text"] = style_example here (unlike every other
    # failure branch in this file) -- doing so would overwrite a genuine
    # unsaved draft (e.g. a letter just parsed, not yet saved) with "",
    # destroying the only in-memory copy; leaving the slot untouched means
    # a real pending draft survives, and if there was none, the page falls
    # back to showing the last SAVED value instead -- never a blank slate
    # that could itself get saved-over-nothing on a repeat click.
    if not style_example.strip():
        LETTER_DRAFT["error"] = ("The style example cannot be empty -- upload a letter "
                                 "first, or leave the previously saved one in place.")
        return RedirectResponse("/settings/candidate", status_code=303)
    try:
        _candidate_store().save_style_example(style_example)
    except Exception as e:  # noqa: BLE001
        LETTER_DRAFT["text"] = style_example
        LETTER_DRAFT["error"] = f"Could not save: {e}"
        return RedirectResponse("/settings/candidate", status_code=303)
    LETTER_DRAFT["text"] = None
    LETTER_DRAFT["error"] = ""
    return RedirectResponse("/settings/candidate?saved=letter", status_code=303)


# --- generation cost overview (issue #13) ---------------------------------------- #
@app.get("/costs", response_class=HTMLResponse)
def costs(request: Request):
    store = _record_store()
    store_unavailable = store is None
    records = store.list_all() if store is not None else []
    months = generation_records.monthly_cost_summary(records)
    return templates.TemplateResponse(request, "costs.html", {
        "months": months,
        "total_cost": sum(m["cost_usd"] for m in months),
        "total_calls": sum(m["calls"] for m in months),
        "store_unavailable": store_unavailable,
    })


# --- daily scheduler ------------------------------------------------------------ #
_scheduler = None


def _scrape_job():
    start_scrape()


def _reschedule():
    global _scheduler
    if _scheduler is None:
        return
    hour = (load_profile().get("app", {}) or {}).get("scrape_hour", 8)
    _scheduler.remove_all_jobs()
    _scheduler.add_job(_scrape_job, "cron", hour=int(hour), minute=0,
                       id="daily_scrape", replace_existing=True)


@app.on_event("startup")
def _start_scheduler():
    global _scheduler
    # Every other env-dependent read in this file goes through a lazy
    # load_env() buried inside _store()/_candidate_store() (called on the
    # FIRST request that happens to need one of those) -- api.py's
    # require_api_token reads JOBTRACKER_API_TOKEN directly via os.getenv,
    # with no such store indirection, so it would see "" (API disabled)
    # for every request up until whichever lazy call happens to fire
    # first. Calling it here, unconditionally, at startup (not inside the
    # try/except below, which returns early when apscheduler isn't
    # installed) guarantees .env is loaded before the app ever serves a
    # request.
    load_env()
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
    except ImportError:
        print("APScheduler niet geïnstalleerd — dagelijkse run uitgeschakeld "
              "(pip install apscheduler).")
        return
    _scheduler = BackgroundScheduler()
    _scheduler.start()
    _reschedule()
    hour = (load_profile().get("app", {}) or {}).get("scrape_hour", 8)
    print(f"Dagelijkse scrape gepland om {int(hour):02d}:00 (zolang de webapp draait).")
