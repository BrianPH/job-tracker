"""Webapp tests with FastAPI TestClient against a temp JSON store (no network)."""
import datetime
import io
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import docx
import requests
import yaml


def _seed_store(path: Path):
    jobs = {
        "test:1": {"job_id": "test:1", "title": "Bioinformatician", "company": "GenomeScan",
                   "source": "Recruitee", "url": "https://example.com/1", "location": "Leiden",
                   "remote": False, "salary": "", "description": "NGS pipelines",
                   "posted_date": "2026-07-01", "status": "New", "fit_score": 85,
                   "fit_reason": "Core bioinformatics role."},
        "test:2": {"job_id": "test:2", "title": "Remote Python Dev", "company": "RemoteCo",
                   "source": "Remotive", "url": "https://example.com/2", "location": "Worldwide",
                   "remote": True, "salary": "", "description": "APIs",
                   "posted_date": "2026-07-02", "status": "New", "fit_score": 60,
                   "fit_reason": "Backend Python work."},
    }
    path.write_text(json.dumps(jobs), encoding="utf-8")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="jt_web_"))
    store_path = tmp / "jobs.json"
    _seed_store(store_path)

    # Force the JSON backend at a temp location BEFORE importing the app.
    for var in ("DATABASE_URL", "PGHOST", "PGDATABASE", "AIRTABLE_TOKEN", "AIRTABLE_BASE_ID"):
        os.environ.pop(var, None)
    os.environ["JOBTRACKER_SKIP_ENV"] = "1"

    from fastapi.testclient import TestClient
    from jobtracker import generator, webapp
    from jobtracker.models import Job
    from jobtracker.storage import LocalJSONStore

    webapp._store = lambda: LocalJSONStore(str(store_path))  # patch store factory

    # generator.load_candidate() falls back to config/candidate.example.yaml
    # ONLY when config/candidate.yaml doesn't exist on disk -- true in a
    # fresh checkout, but FALSE on a host that has ever run this app for
    # real (a real candidate.yaml exists there, git-ignored, and docker
    # compose run/up both bind-mount config/ unconditionally). Several
    # tests below exercise the real (unmocked) generate/upload routes end
    # to end with hardcoded ids that only exist in the EXAMPLE candidate
    # ("examplecorp", "examplecorp-pipelines") -- against a real
    # candidate.yaml those ids don't exist, validate_tailor_result rejects
    # them, and the route silently takes its "invalid" branch instead of
    # "draft", which also means the handoff-status-restore code is never
    # reached. That's exactly the bug that broke CI/deploys on the real
    # host while passing in every clean sandbox: load_candidate() must be
    # pinned to the example file here, not left to depend on whether a
    # real candidate.yaml happens to exist on whatever machine runs this.
    _example_candidate = generator.load_candidate(
        generator.ROOT / "config" / "candidate.example.yaml")
    generator.load_candidate = lambda path=None: _example_candidate

    # Same reasoning as the load_candidate pin above, for the OTHER half of
    # the candidate_profile store: generator.example_letter_text() is called
    # unconditionally by the real generate/regenerate pipeline (no "skip if
    # given" like load_candidate has), and without this pin it would consult
    # candidate_store.make_candidate_store() -- a LocalJSONCandidateProfileStore
    # pointed at the real, CWD-relative data/candidate_profile.json once this
    # feature is actually used, leaking the real style example into this
    # test run. An empty store here makes it fall through to the
    # Solliciteren/Motivatie.docx file path exactly as before this store
    # existed -- "" in this sandbox (that directory is gitignored and
    # absent here), but the REAL docx text on a host where it's bind-mounted
    # (docker-compose.yml). Nothing in this file asserts on the style
    # example's content either way, so either result is fine; the point of
    # this pin is only to stop reading whatever the real upload holds.
    from jobtracker.candidate_store import LocalJSONCandidateProfileStore
    _empty_candidate_store = LocalJSONCandidateProfileStore(str(tmp / "candidate_profile.json"))
    generator._get_candidate_store = lambda: _empty_candidate_store
    # /settings/candidate (webapp.py) has its OWN store seam, separate from
    # generator.py's -- same tmp-backed store, so a test that saves a
    # profile through the web route and a later real generation call both
    # see consistent (if not asserted-on) state, and neither touches the
    # real data/candidate_profile.json.
    webapp._candidate_store = lambda: _empty_candidate_store

    class _FakeRecordStore:
        """issue #13: generate/regenerate now pass a record_store through
        webapp._record_store() -- patched here (same reasoning as _store()
        above) so no test writes into the real data/generation_records.json
        on disk. .calls is asserted by the "real generate() run" test below,
        which drives a full analyse+tailor call through a fake Anthropic
        client (most other tests mock generation.* entirely, so .calls
        would stay empty for them regardless)."""
        def __init__(self):
            self.calls = []

        def record(self, **kwargs):
            self.calls.append(kwargs)
            return {"record_id": "fake-id"}

        def list_all(self):
            return []

    fake_record_store = _FakeRecordStore()
    real_record_store_fn = webapp._record_store  # saved for the "DB down" test below
    webapp._record_store = lambda: fake_record_store
    client = TestClient(webapp.app)

    r = client.get("/")
    assert r.status_code == 200
    assert "Bioinformatician" in r.text and "Remote Python Dev" in r.text
    assert "https://example.com/1" in r.text  # link to original vacancy
    print("PASS index lists jobs with original links")

    r = client.get("/?min_score=70")
    assert "Bioinformatician" in r.text and "Remote Python Dev" not in r.text
    print("PASS min_score filter")

    r = client.get("/?status=&company=&source=&q=&min_score=&remote=0")
    assert r.status_code == 200
    assert "Bioinformatician" in r.text and "Remote Python Dev" in r.text
    print("PASS empty min_score does not error")

    r = client.get("/?remote=1")
    assert "Remote Python Dev" in r.text and "Bioinformatician" not in r.text
    print("PASS remote filter")

    r = client.post("/jobs/test:1/status", data={"status": "Applied"}, follow_redirects=False)
    assert r.status_code == 303
    assert json.loads(store_path.read_text())["test:1"]["status"] == "Applied"
    print("PASS status update persists")

    r = client.post("/jobs/test:2/status", data={
        "status": "Rejected", "f_min_score": "50", "f_remote": "1",
    }, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/?min_score=50&remote=1"
    assert json.loads(store_path.read_text())["test:2"]["status"] == "Rejected"
    print("PASS status update preserves active filters")

    r = client.post("/jobs/bulk-status",
                    data={"job_ids": ["test:1", "test:2"], "status": "Reviewing"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert "bulk_updated=2" in r.headers["location"] and "bulk_total=2" in r.headers["location"]
    data = json.loads(store_path.read_text())
    assert data["test:1"]["status"] == "Reviewing" and data["test:2"]["status"] == "Reviewing"
    print("PASS bulk status update applies to every given job")

    r = client.post("/jobs/bulk-status",
                    data={"job_ids": ["test:1", "no-such-job"], "status": "Applied"},
                    follow_redirects=False)
    assert r.status_code == 303
    # one of the two ids doesn't exist -- must report 1 of 2, not silently claim success
    assert "bulk_updated=1" in r.headers["location"] and "bulk_total=2" in r.headers["location"]
    assert json.loads(store_path.read_text())["test:1"]["status"] == "Applied"
    print("PASS bulk status update reports partial success for a stale job id")

    r = client.post("/jobs/bulk-status", data={"job_ids": [], "status": "Applied"},
                    follow_redirects=False)
    assert r.status_code == 303 and "bulk_updated" not in r.headers["location"]
    print("PASS bulk status update with no job_ids is a no-op")

    before = json.loads(store_path.read_text())["test:1"]["status"]
    r = client.post("/jobs/bulk-status", data={"job_ids": ["test:1"], "status": "NotAStatus"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert json.loads(store_path.read_text())["test:1"]["status"] == before
    print("PASS bulk status update rejects a status outside STATUSES")

    r = client.get("/settings")
    assert r.status_code == 200 and "Minimum salaris" in r.text
    print("PASS settings page renders setpoints")

    r = client.get("/scrape/log")
    assert r.status_code == 200
    print("PASS scrape log endpoint")

    assert "Herscoor alles" in client.get("/").text
    print("PASS rescore button present")

    # --- /ingest: generate a CV + brief from a bare URL or pasted text --- #
    r = client.get("/ingest")
    assert r.status_code == 200 and "Vacature-URL" in r.text
    print("PASS ingest form renders")

    r = client.post("/ingest", data={"url": "", "paste_text": ""}, follow_redirects=True)
    assert r.status_code == 200
    assert "A vacancy URL or pasted text is required." in r.text
    print("PASS ingest with neither url nor paste shows the input-error message")

    # A schemeless URL ("acme.com/careers/1", no "https://") raises
    # requests.exceptions.MissingSchema, which also subclasses ValueError --
    # this must land in the generic/sanitized branch, not be reflected as the
    # raw library message (the bug finding C described).
    r = client.post("/ingest", data={"url": "acme.com/careers/1", "paste_text": ""},
                    follow_redirects=True)
    assert r.status_code == 200
    assert "MissingSchema" not in r.text and "Invalid URL" not in r.text
    assert "mislukt" in r.text.lower()
    print("PASS ingest schemeless url does not leak the raw requests exception text")

    fake_job = {"job_id": "ingest:abc123", "title": "Data Engineer", "company": "Acme",
               "source": "Ingested", "url": "https://acme.example/careers/1",
               "description": "Build things.", "location": "", "remote": False,
               "salary": "", "posted_date": "", "status": "New", "fit_score": None,
               "fit_reason": "", "fit_persona": ""}
    with patch("jobtracker.webapp.ingest_url", lambda url, paste_text=None: fake_job), \
         patch("jobtracker.webapp._generate_worker",
              lambda job_id, job, language=None, instructions="": webapp.GENERATION.update(
                  {job_id: {"state": "done", "files": [], "llm_used": False, "lang": "en"}})):
        r = client.post("/ingest", data={"url": "https://acme.example/careers/1",
                                         "paste_text": ""}, follow_redirects=True)
    assert r.status_code == 200
    assert "Data Engineer" in r.text and "Acme" in r.text
    stored = json.loads(store_path.read_text())["ingest:abc123"]
    assert stored["title"] == "Data Engineer" and stored["company"] == "Acme"
    assert stored["source"] == "Ingested"
    print("PASS ingest success path shows the generated job and persists it in the job store")

    # --- issue #11/M3b: JSON handoff routes ------------------------------- #
    from jobtracker.generation import HANDOFF_STATUS
    assert HANDOFF_STATUS in webapp.STATUSES
    print("PASS handoff status is a selectable job status")

    request_json_path = tmp / "request.json"
    request_json_path.write_text('{"job": {"title": "x"}}', encoding="utf-8")
    webapp.GENERATION["test:1"] = {"state": "handoff", "error": "no credit",
                                   "request_path": str(request_json_path), "files": []}

    r = client.get("/jobs/test:1/request.json")
    assert r.status_code == 200 and '"title": "x"' in r.text
    print("PASS request.json download serves the handoff file")

    r = client.get("/")
    assert r.status_code == 200
    assert "download request.json" in r.text and "upload generation.json" in r.text
    print("PASS index page renders the handoff download/upload block without error")

    webapp._store().upsert([Job(**{**fake_job, "job_id": "adhoc:handoff"})])
    webapp.GENERATION["adhoc:handoff"] = {"state": "handoff", "error": "no credit",
                                          "request_path": str(request_json_path), "files": []}
    r = client.get("/ingest?job_id=adhoc:handoff")
    assert r.status_code == 200
    assert "Upload generation.json" in r.text
    webapp.GENERATION.pop("adhoc:handoff", None)
    data = json.loads(store_path.read_text())
    data.pop("adhoc:handoff", None)
    store_path.write_text(json.dumps(data), encoding="utf-8")
    print("PASS ingest page renders the handoff download/upload block without error")

    r = client.get("/jobs/unknown-job/request.json")
    assert r.status_code == 404
    print("PASS request.json download 404s for a job with no handoff state")

    webapp.GENERATION.pop("test:1", None)
    r = client.get("/jobs/test:1/request.json")
    assert r.status_code == 404
    print("PASS request.json download 404s once there is no handoff state at all")

    # The routes/tests below render or write request.json for real (not
    # mocked) -- _generate_worker and the upload route both pass
    # out_dir=OUTPUT_DIR explicitly (webapp's own module global, read at
    # call time), so patching webapp.OUTPUT_DIR redirects every one of
    # them at a throwaway tmp dir instead of the repo's real applications/
    # (which docker-compose bind-mounts into the running container --
    # writing or deleting folders there in a test would touch the user's
    # actual generated documents).
    test_out_dir = tmp / "applications"
    with patch.object(webapp, "OUTPUT_DIR", test_out_dir):
        # GENERATION is purely in-memory and would be empty right after a
        # restart -- the job's persisted status + request.json on disk must
        # be enough on their own to keep the download/upload UI reachable.
        handoff_folder = test_out_dir / "GenomeScan_Bioinformatician"
        handoff_folder.mkdir(parents=True)
        (handoff_folder / "request.json").write_text(
            json.dumps({"error": "no credit left", "previous_status": "New"}), encoding="utf-8")
        webapp._store().update_status("test:1", HANDOFF_STATUS)
        try:
            r = client.get("/")
            assert r.status_code == 200 and "download request.json" in r.text
            r = client.get("/jobs/test:1/request.json")
            assert r.status_code == 200 and "no credit left" in r.text
            print("PASS handoff UI and download survive a restart via status + request.json on disk")
        finally:
            webapp._store().update_status("test:1", "New")

        # Same "GENERATION is empty right after a restart" scenario, but
        # for a job that was already successfully RENDERED before the
        # restart (not a handoff) -- the .docx files on disk are the only
        # surviving trace, no status flag or request.json involved.
        job_test1 = webapp._store().get("test:1")
        cv_path, letter_path = generator.application_paths(
            job_test1, generator.load_candidate(), "en", test_out_dir)
        cv_path.parent.mkdir(parents=True, exist_ok=True)
        cv_path.write_text("fake cv", encoding="utf-8")
        letter_path.write_text("fake letter", encoding="utf-8")
        try:
            r = client.get("/")
            assert r.status_code == 200
            assert f"/applications/{cv_path.relative_to(test_out_dir)}".replace("\\", "/") in r.text
            print("PASS rendered-files UI survives a restart via .docx files already on disk")
        finally:
            cv_path.unlink()
            letter_path.unlink()

        fake_draft = {"state": "draft", "job": {"job_id": "test:1"}, "candidate": {},
                     "analysis": None, "lang": "en", "style_example": "",
                     "result": object()}

        with patch("jobtracker.webapp.generation.apply_handoff_upload",
                  lambda job, data, **kw: fake_draft):
            files = {"generation_file": ("generation.json", b'{"language": "en"}',
                                         "application/json")}
            r = client.post("/jobs/test:1/generation-upload", files=files, follow_redirects=False)
        assert r.status_code == 303
        assert webapp.GENERATION["test:1"]["state"] == "draft"
        assert webapp.DRAFTS["test:1"] is fake_draft
        print("PASS valid generation.json upload produces a draft and clears the handoff state")

        # A stale draft (e.g. from an EARLIER successful upload/generate for
        # this job_id) must not survive a now-failed re-upload either.
        webapp.DRAFTS["test:1"] = {"result": "stale"}
        webapp.GENERATION["test:1"] = {"state": "handoff", "error": "no credit", "files": []}
        with patch("jobtracker.webapp.generation.apply_handoff_upload",
                  lambda job, data, **kw: {"state": "invalid", "errors": ["bad bullet id"]}):
            files = {"generation_file": ("generation.json", b'{"language": "en"}',
                                         "application/json")}
            r = client.post("/jobs/test:1/generation-upload", files=files, follow_redirects=False)
        assert r.status_code == 303
        assert webapp.GENERATION["test:1"]["state"] == "handoff"
        assert "bad bullet id" in webapp.GENERATION["test:1"]["error"]
        assert "test:1" not in webapp.DRAFTS
        print("PASS invalid generation.json upload stays in the handoff state and clears any stale draft")

        files = {"generation_file": ("generation.json", b"not json at all", "application/json")}
        r = client.post("/jobs/test:1/generation-upload", files=files, follow_redirects=False)
        assert r.status_code == 303
        assert "not valid JSON" in webapp.GENERATION["test:1"]["error"]
        print("PASS a non-JSON upload is rejected without calling the validator")

        r = client.post("/jobs/unknown-job/generation-upload",
                        files={"generation_file": ("g.json", b"{}", "application/json")},
                        follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/"
        print("PASS generation-upload for an unknown job redirects without error")

        # --- _set_status_fn always goes through the store now -- exercised
        # through the real (unmocked) upload route for both a scraped job
        # and a persisted ingested job, so this proves the actual wiring,
        # not just the helper in isolation.
        valid_generation_json = {
            "language": "en", "profile": "A tailored profile. " * 10,
            "experience_order": ["examplecorp"],
            "bullets": {"examplecorp": ["examplecorp-pipelines"]},
            "skills": ["Python"],
            "letter_paragraphs": ["Paragraph one. " * 20, "Paragraph two. " * 20],
        }

        webapp._store().update_status("test:2", HANDOFF_STATUS)
        try:
            files = {"generation_file": ("generation.json",
                                         json.dumps(valid_generation_json).encode(),
                                         "application/json")}
            r = client.post("/jobs/test:2/generation-upload", files=files, follow_redirects=False)
            assert r.status_code == 303
            assert json.loads(store_path.read_text())["test:2"]["status"] == "New"
            assert webapp.GENERATION["test:2"]["state"] == "draft"
            assert webapp.DRAFTS["test:2"]["result"].profile == valid_generation_json["profile"]
            print("PASS generation-upload for a DB-backed job restores status via store.update_status")
        finally:
            webapp._store().update_status("test:2", "New")

        webapp._store().update_status("ingest:abc123", HANDOFF_STATUS)
        files = {"generation_file": ("generation.json",
                                     json.dumps(valid_generation_json).encode(),
                                     "application/json")}
        r = client.post("/jobs/ingest:abc123/generation-upload", files=files, follow_redirects=False)
        assert r.status_code == 303
        assert json.loads(store_path.read_text())["ingest:abc123"]["status"] == "New"
        print("PASS generation-upload for a persisted ingested job restores status via the store")
        webapp.DRAFTS.clear()

        # --- review page (issue #12): GET/regenerate/render ---------------- #
        from jobtracker.generation_schema import TailorResult

        def _sample_result(**overrides):
            base = dict(
                language="en", profile="A tailored profile. " * 10,
                experience_order=["examplecorp"], bullets={"examplecorp": ["examplecorp-pipelines"]},
                skills=["Python"], letter_paragraphs=["Paragraph one. " * 20, "Paragraph two. " * 20],
            )
            base.update(overrides)
            return TailorResult(**base)

        job1 = webapp._get_job("test:1")
        draft = {"job": job1, "candidate": webapp.generator.load_candidate(), "analysis": None,
                "lang": "en", "style_example": "", "result": _sample_result()}
        webapp.DRAFTS["test:1"] = draft
        webapp.GENERATION["test:1"] = {"state": "draft", "files": []}

        r = client.get("/jobs/test:1/review")
        assert r.status_code == 200
        assert "A tailored profile." in r.text
        assert 'value="examplecorp::examplecorp-pipelines"' in r.text
        assert "checked" in r.text
        print("PASS review page renders the draft's profile, letter, and bullet checkboxes")

        r = client.get("/")
        assert r.status_code == 200 and f'/jobs/test:1/review">' in r.text
        print("PASS job board links to the review page while a draft is pending")

        r = client.get("/jobs/unknown-job/review", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/"
        print("PASS review page redirects for a job with no draft")

        # Regenerate: no analysis on this draft -> must be a no-op, not call
        # generation.regenerate at all (it needs the SAME analysis; there
        # isn't one here).
        with patch("jobtracker.webapp.generation.regenerate") as mock_regen:
            r = client.post("/jobs/test:1/review/regenerate", follow_redirects=False)
        assert r.status_code == 303
        mock_regen.assert_not_called()
        print("PASS regenerate without an analysis is a no-op")

        draft["analysis"] = object()  # just needs to be not-None for this check
        regenerated = _sample_result(profile="A regenerated profile. " * 10)
        with patch("jobtracker.webapp.generation.regenerate",
                  lambda *a, **kw: {"state": "draft", "result": regenerated, "errors": []}):
            r = client.post("/jobs/test:1/review/regenerate", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/jobs/test:1/review"
        assert webapp.DRAFTS["test:1"]["result"] is regenerated
        print("PASS regenerate updates the stored draft")

        # A second regenerate while one is already in flight for this job
        # must not fire a second paid API call (double-click race).
        webapp._REGENERATING.add("test:1")
        try:
            with patch("jobtracker.webapp.generation.regenerate") as mock_regen:
                r = client.post("/jobs/test:1/review/regenerate", follow_redirects=False)
            mock_regen.assert_not_called()
        finally:
            webapp._REGENERATING.discard("test:1")
        assert r.status_code == 303
        print("PASS a regenerate already in flight for this job blocks a second one")

        with patch("jobtracker.webapp.generation.regenerate",
                  lambda *a, **kw: {"state": "handoff", "request_path": Path("/tmp/x.json"),
                                    "error": "no credit"}):
            r = client.post("/jobs/test:1/review/regenerate", follow_redirects=False)
        assert r.status_code == 303
        assert "test:1" not in webapp.DRAFTS
        assert webapp.GENERATION["test:1"]["state"] == "handoff"
        print("PASS regenerate hitting an SDK failure hands off instead of leaving a stale draft")

        draft["analysis"] = None  # reset the earlier sentinel object() back to a real value

        # Render: edits + bullet selection actually reach generation.render_draft,
        # and the draft is cleared afterward.
        webapp.DRAFTS["test:1"] = draft
        webapp.GENERATION["test:1"] = {"state": "draft", "files": []}
        r = client.post("/jobs/test:1/review/render", data={
            "profile": "An edited profile.",
            "letter": "Edited paragraph one.\n\nEdited paragraph two.",
            "bullets": ["examplecorp::examplecorp-cicd"],
        }, follow_redirects=False)
        assert r.status_code == 303
        assert webapp.GENERATION["test:1"]["state"] == "done"
        assert "test:1" not in webapp.DRAFTS
        cv_path, letter_path = [test_out_dir / p for p in webapp.GENERATION["test:1"]["files"]]
        letter_text = "\n".join(p.text for p in docx.Document(str(letter_path)).paragraphs)
        assert "Edited paragraph one." in letter_text
        cv_text = "\n".join(p.text for p in docx.Document(str(cv_path)).paragraphs)
        assert "An edited profile." in cv_text
        # the central claim of the review page: the CHECKED bullet (CI/CD)
        # reaches the document, and the draft's ORIGINAL bullet (pipelines
        # -- unchecked in this submission) does not.
        assert "Set up CI/CD pipelines with Docker and GitHub Actions" in cv_text
        assert "Built and maintained Python data pipelines" not in cv_text
        print("PASS review render applies edits, writes .docx, and clears the draft")

        # Real browsers normalize textarea newlines to CRLF on submit --
        # the paragraph split must not leave literal \r\n embedded.
        webapp.DRAFTS["test:1"] = draft
        webapp.GENERATION["test:1"] = {"state": "draft", "files": []}
        r = client.post("/jobs/test:1/review/render", data={
            "profile": "An edited profile.",
            "letter": "Para one.\r\n\r\nPara two.\r\n\r\nPara three.",
            "bullets": [],
        }, follow_redirects=False)
        assert r.status_code == 303 and webapp.GENERATION["test:1"]["state"] == "done"
        cv_path, letter_path = [test_out_dir / p for p in webapp.GENERATION["test:1"]["files"]]
        letter_text = "\n".join(p.text for p in docx.Document(str(letter_path)).paragraphs)
        assert "\r" not in letter_text
        assert "Para one." in letter_text and "Para two." in letter_text
        assert "Para three." in letter_text
        print("PASS review render splits CRLF-normalized textarea input into separate paragraphs")

        # A "blank" line with a stray space/tab (easy to pick up editing in
        # a textarea) must still count as the paragraph break.
        webapp.DRAFTS["test:1"] = draft
        webapp.GENERATION["test:1"] = {"state": "draft", "files": []}
        r = client.post("/jobs/test:1/review/render", data={
            "profile": "An edited profile.",
            "letter": "Para one.\n \nPara two.",
            "bullets": [],
        }, follow_redirects=False)
        assert r.status_code == 303 and webapp.GENERATION["test:1"]["state"] == "done"
        cv_path, letter_path = [test_out_dir / p for p in webapp.GENERATION["test:1"]["files"]]
        body_paragraphs = [p.text.strip() for p in docx.Document(str(letter_path)).paragraphs
                           if p.text.strip() in ("Para one.", "Para two.")]
        assert body_paragraphs == ["Para one.", "Para two."]  # two SEPARATE paragraphs, not merged
        print("PASS a whitespace-only blank line still splits paragraphs")

        # Empty profile/letter must not 422 or silently render a bodyless
        # document -- redirect back to the review page with the draft intact.
        webapp.DRAFTS["test:1"] = draft
        webapp.GENERATION["test:1"] = {"state": "draft", "files": []}
        r = client.post("/jobs/test:1/review/render",
                        data={"profile": "", "letter": "", "bullets": []},
                        follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/jobs/test:1/review")
        assert "test:1" in webapp.DRAFTS  # draft survives, nothing was rendered
        assert webapp.GENERATION["test:1"]["state"] == "draft"
        r = client.get(r.headers["location"])
        assert r.status_code == 200 and "niet leeg zijn" in r.text
        print("PASS an empty render submission is rejected instead of 422ing or rendering nothing")

        # A stale draft from a previous (now-superseded) generation must not
        # survive a fresh "Genereer CV + brief" click -- otherwise GET
        # /jobs/{id}/review (or Render) could still serve/write it during
        # the window before the new background run finishes.
        webapp.DRAFTS["test:1"] = draft
        webapp.GENERATION["test:1"] = {"state": "draft", "files": []}
        with patch("jobtracker.webapp._generate_worker"):  # don't actually run it
            r = client.post("/jobs/test:1/generate", follow_redirects=False)
        assert r.status_code == 303
        assert "test:1" not in webapp.DRAFTS
        print("PASS a new generate() call clears any stale draft immediately")

        # --- /costs (issue #13) --------------------------------------------- #
        r = client.get("/costs")
        assert r.status_code == 200
        assert "Nog geen generaties geregistreerd" in r.text  # fake store starts empty
        print("PASS /costs renders with no generation records yet")

        fake_record_store.list_all = lambda: [
            {"job_id": "test:1", "stage": "tailor", "model": "claude-sonnet-5",
             "input_tokens": 1000, "output_tokens": 500,
             "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
             "created_at": "2026-11-20T09:00:00+00:00"},
        ]
        r = client.get("/costs")
        assert r.status_code == 200 and "2026-11" in r.text
        print("PASS /costs renders a monthly summary from recorded rows")

        fake_record_store.list_all = lambda: [
            {"job_id": "test:1", "stage": "tailor", "model": "some-future-model",
             "input_tokens": 1000, "output_tokens": 500,
             "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
             "created_at": "2026-11-20T09:00:00+00:00"},
        ]
        r = client.get("/costs")
        assert r.status_code == 200 and "—" in r.text  # unpriced model, not "$0.00"
        print("PASS /costs renders an em-dash for a model missing from MODEL_PRICING")
        fake_record_store.list_all = lambda: []

        # --- issue #13 (review fix): a dead generation_records backend must
        # not break generation or /costs, and a real end-to-end generation
        # must actually populate the record store ------------------------- #
        from jobtracker.generation_schema import AnalysisResult

        class _FakeTailorMessages:
            # generate_or_handoff doesn't thread one client object between
            # the analyse and tailor calls -- each calls make_client() on
            # its own, so a fresh _FakeTailorClient is built per call.
            # Dispatching by output_format (rather than a shared queue
            # index) is what makes a NEW client instance still answer the
            # tailor call correctly, not just the first call it happens to
            # receive.
            def __init__(self, analysis, tailor_result):
                self._analysis = analysis
                self._tailor_result = tailor_result

            def parse(self, **kwargs):
                parsed = (self._analysis if kwargs.get("output_format") is AnalysisResult
                         else self._tailor_result)
                class _Resp:
                    pass
                resp = _Resp()
                resp.parsed_output = parsed
                resp.stop_reason = "end_turn"
                resp.usage = type("U", (), {
                    "input_tokens": 100, "output_tokens": 200,
                    "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0})()
                resp.to_dict = lambda: {}
                return resp

        class _FakeTailorClient:
            def __init__(self, analysis, tailor_result):
                self.messages = _FakeTailorMessages(analysis, tailor_result)

        def _fake_client(analysis, tailor_result):
            return _FakeTailorClient(analysis, tailor_result)

        job1 = webapp._get_job("test:1")
        analysis = AnalysisResult(language="en", requirements=["Python"])
        tailor_result = _sample_result()

        with patch("jobtracker.tailor.make_client",
                  lambda: _fake_client(analysis, tailor_result)):
            fake_record_store.calls = []
            webapp.GENERATION.pop("test:1", None)  # clear leftover "running" state
            r = client.post("/jobs/test:1/generate", follow_redirects=False)
            assert r.status_code == 303
            assert webapp.GENERATION["test:1"]["state"] == "draft"
            assert {c["stage"] for c in fake_record_store.calls} == {"analyse", "tailor"}
            print("PASS a real generate() run records both API calls via _record_store()")
            webapp.DRAFTS.pop("test:1", None)

            # webapp._record_store is globally replaced with the fake above
            # (so no OTHER test writes real files) -- this specific test
            # needs the REAL _record_store() back, so its own try/except
            # (the fix under test) actually runs, with
            # generation_records.make_generation_record_store (what it
            # calls internally) raising to simulate an unreachable DB.
            with patch.object(webapp, "_record_store", real_record_store_fn), \
                patch("jobtracker.webapp.generation_records.make_generation_record_store",
                     side_effect=RuntimeError("DB down")):
                webapp.GENERATION.pop("test:1", None)
                r = client.post("/jobs/test:1/generate", follow_redirects=False)
                assert r.status_code == 303
                assert webapp.GENERATION["test:1"]["state"] == "draft"  # NOT "error"
                print("PASS a dead generation_records backend does not break generation")
                webapp.DRAFTS.pop("test:1", None)

        with patch.object(webapp, "_record_store", real_record_store_fn), \
            patch("jobtracker.webapp.generation_records.make_generation_record_store",
                 side_effect=RuntimeError("DB down")):
            r = client.get("/costs")
            assert r.status_code == 200
            assert "niet bereiken" in r.text  # degrades to a message, not a 500
            print("PASS a dead generation_records backend degrades /costs instead of 500ing")

    # --- /settings/candidate: candidate profile upload ------------------- #
    def _build_test_docx_bytes(paragraphs):
        doc = docx.Document()
        for text in paragraphs:
            doc.add_paragraph(text)
        buf = io.BytesIO()
        doc.save(buf)
        return buf.getvalue()

    DOCX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

    r = client.get("/settings/candidate")
    assert r.status_code == 200
    assert "Nog geen profiel opgeslagen" in r.text
    print("PASS /settings/candidate renders on an empty database")

    with patch.object(webapp, "_candidate_store", side_effect=RuntimeError("DB down")):
        r = client.get("/settings/candidate")
        assert r.status_code == 200
        assert "onbereikbaar" in r.text  # distinct from "nothing uploaded yet"
        print("PASS /settings/candidate degrades to a message instead of 500ing when the store is down")

    CANDIDATE_FIXTURE_REPLY = json.dumps({
        "personal": {"name": "Jamie Upload", "address": "", "email": "jamie@example.com", "phone": ""},
        "experience": [{
            "id": "uploadco", "title": "Developer", "title_en": "Developer",
            "company": "UploadCo", "period": "2020 - heden", "period_en": "2020 - present",
            "bullets": [{"id": "uploadco-bullet", "tags": [], "nl": "Deed dingen.", "en": "Did things."}],
        }],
        "education": [], "skills": [], "languages": [], "highlights": [],
    })
    resume_bytes = _build_test_docx_bytes(["Jamie Upload", "Developer, UploadCo"])

    # parse-resume failure (no backend) must set an error -- proven BEFORE the
    # success case below, so that case's "error cleared" assertion can fail.
    with patch.object(webapp.scorer, "make_caller", lambda **kwargs: None):
        r = client.post("/settings/candidate/parse-resume",
                        files={"resume_file": ("cv.docx", resume_bytes, DOCX_CONTENT_TYPE)},
                        follow_redirects=False)
        assert r.status_code == 303
    assert webapp.CANDIDATE_DRAFT["error"]  # confirmed set, not just "truthy by default"
    r = client.get("/settings/candidate")
    assert "No LLM backend configured" in r.text
    print("PASS parse-resume surfaces a clear error when no LLM backend is configured")

    with patch.object(webapp.scorer, "make_caller",
                      lambda **kwargs: (lambda s, u: CANDIDATE_FIXTURE_REPLY)):
        r = client.post("/settings/candidate/parse-resume",
                        files={"resume_file": ("cv.docx", resume_bytes, DOCX_CONTENT_TYPE)},
                        follow_redirects=False)
        assert r.status_code == 303
    # the stale error from the no-backend attempt above must be gone, not
    # just absent because this assertion happens to run first
    assert webapp.CANDIDATE_DRAFT["error"] == ""
    assert "uploadco" in webapp.CANDIDATE_DRAFT["yaml"]
    r = client.get("/settings/candidate")
    assert "Jamie Upload" in r.text and "uploadco" in r.text
    print("PASS a successful parse-resume clears a stale error from a previous failed attempt")

    assert _empty_candidate_store.get() is None  # not saved yet
    draft_yaml = webapp.CANDIDATE_DRAFT["yaml"]
    r = client.post("/settings/candidate/save", data={"candidate_yaml": draft_yaml},
                    follow_redirects=False)
    assert r.status_code == 303
    saved = _empty_candidate_store.get()
    assert saved["candidate_data"]["personal"]["name"] == "Jamie Upload"
    assert webapp.CANDIDATE_DRAFT["yaml"] is None
    print("PASS save writes the reviewed YAML to the candidate store")

    r = client.get("/settings/candidate?saved=resume")
    assert "Profiel opgeslagen." in r.text
    assert "Jamie Upload" in r.text  # now reflects the SAVED value, draft cleared
    print("PASS /settings/candidate reflects the saved profile after the draft is cleared")

    r = client.post("/settings/candidate/parse-resume",
                    files={"resume_file": ("cv.docx", b"not a docx at all", "application/octet-stream")},
                    follow_redirects=False)
    assert r.status_code == 303
    r = client.get("/settings/candidate")
    assert "Could not read" in r.text
    print("PASS parse-resume surfaces a clear error for a non-docx upload")

    # save: an unreachable LLM/network failure (not CandidateImportError) must
    # not escape as a 500 -- draft_candidate_from_text itself isn't reached
    # here, so simulate the failure one level up, inside docx_bytes_to_text's
    # caller chain -- representative of the single most likely real failure
    # on this deployment (Ollama not running), not just "any Exception".
    def _connection_refused(s, u):
        raise requests.exceptions.ConnectionError("Connection refused")

    with patch.object(webapp.scorer, "make_caller", lambda **kwargs: _connection_refused):
        r = client.post("/settings/candidate/parse-resume",
                        files={"resume_file": ("cv.docx", resume_bytes, DOCX_CONTENT_TYPE)},
                        follow_redirects=False)
        assert r.status_code == 303
    r = client.get("/settings/candidate")
    assert "Could not generate a draft" in r.text
    print("PASS parse-resume surfaces a non-CandidateImportError failure (Ollama down) inline instead of 500ing")

    before = _empty_candidate_store.get()["candidate_data"]
    invalid_yaml_edit = "not: valid: yaml: :"
    r = client.post("/settings/candidate/save", data={"candidate_yaml": invalid_yaml_edit},
                    follow_redirects=False)
    assert r.status_code == 303
    # the user's actual (invalid) edit is what's in the draft now -- not
    # silently reverted to the last good save (that's what makes this
    # assertion resistant to deleting the CANDIDATE_DRAFT["yaml"]=... line
    # on the failure path, unlike only checking the store is unchanged)
    assert webapp.CANDIDATE_DRAFT["yaml"] == invalid_yaml_edit
    r = client.get("/settings/candidate")
    assert "Could not parse as YAML" in r.text
    assert invalid_yaml_edit in r.text
    assert "Jamie Upload" not in r.text  # NOT showing the old saved value
    assert _empty_candidate_store.get()["candidate_data"] == before
    print("PASS save rejects invalid YAML, preserves the user's edit, and leaves the saved profile untouched")

    bad_yaml = yaml.safe_dump({"personal": {}, "experience": [], "education": [],
                              "skills": [], "languages": []})
    r = client.post("/settings/candidate/save", data={"candidate_yaml": bad_yaml},
                    follow_redirects=False)
    assert r.status_code == 303
    assert webapp.CANDIDATE_DRAFT["yaml"] == bad_yaml
    r = client.get("/settings/candidate")
    assert "personal.name" in r.text
    assert "Jamie Upload" not in r.text
    assert _empty_candidate_store.get()["candidate_data"] == before
    print("PASS save rejects a shape-invalid profile, preserves the user's edit, and leaves the saved profile untouched")

    unquoted_date_yaml = yaml.safe_dump({
        "personal": {"name": "Jamie Upload"},
        "experience": [{"id": "r1", "period": datetime.date(2020, 1, 15), "bullets": []}],
        "education": [], "skills": [], "languages": [],
    })
    r = client.post("/settings/candidate/save", data={"candidate_yaml": unquoted_date_yaml},
                    follow_redirects=False)
    assert r.status_code == 303
    # Checked server-side (unescaped), not via r.text -- Jinja2 autoescaping
    # turns the apostrophe in "isn't" into &#39; in the rendered HTML, so a
    # raw substring check on r.text for "isn't" can never match even though
    # the page is correct and a browser renders it fine.
    assert "isn't valid here" in webapp.CANDIDATE_DRAFT["error"]
    assert "date" in webapp.CANDIDATE_DRAFT["error"]
    r = client.get("/settings/candidate")
    assert "valid here" in r.text and "date" in r.text  # apostrophe-free substring, safe against escaping
    assert _empty_candidate_store.get()["candidate_data"] == before
    print("PASS save gives a clear error for an unquoted date (parsed as a date, not text), not a bare TypeError")

    unhashable_id_yaml = yaml.safe_dump({
        "personal": {"name": "Jamie Upload"},
        "experience": [{"id": ["oops"], "bullets": []}],
        "education": [], "skills": [], "languages": [],
    })
    r = client.post("/settings/candidate/save", data={"candidate_yaml": unhashable_id_yaml},
                    follow_redirects=False)
    assert r.status_code == 303  # NOT a 500 -- the id-must-be-a-string guard catches this
    r = client.get("/settings/candidate")
    assert "must be a string" in r.text
    assert _empty_candidate_store.get()["candidate_data"] == before
    print("PASS save rejects a non-string (unhashable) id instead of crashing with a raw TypeError")

    # Regression guard: an EMPTY submission must NOT wipe a genuine unsaved
    # draft sitting in CANDIDATE_DRAFT (e.g. the user just parsed a resume,
    # then accidentally cleared the textarea before clicking save) -- unlike
    # every OTHER failure above, which correctly echoes back the user's
    # actual (non-empty) edit.
    with patch.object(webapp.scorer, "make_caller",
                      lambda **kwargs: (lambda s, u: CANDIDATE_FIXTURE_REPLY)):
        r = client.post("/settings/candidate/parse-resume",
                        files={"resume_file": ("cv.docx", resume_bytes, DOCX_CONTENT_TYPE)},
                        follow_redirects=False)
        assert r.status_code == 303
    pending_draft = webapp.CANDIDATE_DRAFT["yaml"]
    assert pending_draft  # a real unsaved draft is sitting here
    r = client.post("/settings/candidate/save", data={"candidate_yaml": ""}, follow_redirects=False)
    assert r.status_code == 303
    assert webapp.CANDIDATE_DRAFT["error"]
    assert webapp.CANDIDATE_DRAFT["yaml"] == pending_draft  # NOT overwritten with ""
    r = client.get("/settings/candidate")
    assert "cannot be empty" in r.text
    assert "uploadco" in r.text  # the pending draft, not a blank textarea
    assert _empty_candidate_store.get()["candidate_data"] == before  # store still untouched
    print("PASS save rejects an empty submission WITHOUT destroying a pending unsaved draft")

    # re-save the good draft so the remaining tests have a known-good saved
    # profile again (none of the failures above ever touched the store).
    r = client.post("/settings/candidate/save", data={"candidate_yaml": draft_yaml}, follow_redirects=False)
    assert r.status_code == 303
    assert webapp.CANDIDATE_DRAFT["error"] == ""  # the prior failures' stale error is gone

    letter_bytes = _build_test_docx_bytes(["Geachte heer/mevrouw,", "Dit is mijn motivatie."])
    r = client.post("/settings/candidate/parse-letter",
                    files={"letter_file": ("x.docx", b"not a docx either", "application/octet-stream")},
                    follow_redirects=False)
    assert r.status_code == 303
    assert webapp.LETTER_DRAFT["error"]
    r = client.post("/settings/candidate/parse-letter",
                    files={"letter_file": ("brief.docx", letter_bytes, DOCX_CONTENT_TYPE)},
                    follow_redirects=False)
    assert r.status_code == 303
    assert webapp.LETTER_DRAFT["error"] == ""  # cleared by the successful parse above
    assert "Dit is mijn motivatie." in webapp.LETTER_DRAFT["text"]
    r = client.get("/settings/candidate")
    assert "Dit is mijn motivatie." in r.text
    print("PASS a successful parse-letter clears a stale error and drafts the extracted text")

    letter_draft_text = webapp.LETTER_DRAFT["text"]
    r = client.post("/settings/candidate/save-letter", data={"style_example": ""}, follow_redirects=False)
    assert r.status_code == 303
    assert webapp.LETTER_DRAFT["error"]
    assert webapp.LETTER_DRAFT["text"] == letter_draft_text  # the unsaved draft is NOT wiped by the empty submit
    r = client.get("/settings/candidate")
    assert "cannot be empty" in r.text
    assert "Dit is mijn motivatie." in r.text  # the pending draft, not a blank textarea
    assert _empty_candidate_store.get().get("style_example") in (None, "")  # store never touched
    print("PASS save-letter rejects an empty submission WITHOUT destroying a pending unsaved draft")

    # Save it for real now. Deliberately re-read LETTER_DRAFT["text"] here
    # rather than reusing letter_draft_text from above: this is what makes
    # "save-letter success clears a stale error" a REAL assertion below --
    # LETTER_DRAFT["error"] is non-empty going in (from the empty-submit
    # rejection just above), and nothing else has cleared it since.
    assert webapp.LETTER_DRAFT["error"]  # confirmed still set, going into the successful save
    r = client.post("/settings/candidate/save-letter",
                    data={"style_example": webapp.LETTER_DRAFT["text"]}, follow_redirects=False)
    assert r.status_code == 303
    assert webapp.LETTER_DRAFT["text"] is None
    assert webapp.LETTER_DRAFT["error"] == ""  # the stale error from the empty-submit rejection is gone
    saved = _empty_candidate_store.get()
    assert "Dit is mijn motivatie." in saved["style_example"]
    print("PASS save-letter writes the reviewed text, clears the draft, and clears a stale error")

    # save-letter must now reject empty even with a real saved example in
    # place, and must not touch it -- this is the asymmetric-with-resume
    # case: the resume side already rejects a non-mapping/empty submission.
    # LETTER_DRAFT["text"] is None at this point (just cleared above), so
    # the rejection correctly leaves it at None, not the empty submission.
    r = client.post("/settings/candidate/save-letter", data={"style_example": "   "},
                    follow_redirects=False)
    assert r.status_code == 303
    assert webapp.LETTER_DRAFT["text"] is None  # still untouched, not overwritten with "   "
    r = client.get("/settings/candidate")
    assert "cannot be empty" in r.text
    assert _empty_candidate_store.get()["style_example"] == saved["style_example"]  # untouched
    print("PASS save-letter rejects a whitespace-only submission without clobbering the saved example")

    # --- /api/v1: token-protected JSON API for the browser extension ----- #
    os.environ["JOBTRACKER_API_TOKEN"] = "test-token"
    auth = {"Authorization": "Bearer test-token"}
    # test:1 accumulates GENERATION/DRAFTS state across every section above
    # (handoff, review, regenerate, render...) -- start this section from a
    # clean slate rather than depending on whatever the last one left behind.
    webapp.GENERATION.pop("test:1", None)
    webapp.DRAFTS.pop("test:1", None)
    try:
        r = client.post("/api/v1/jobs/lookup", json={"url": "https://example.com/1"})
        assert r.status_code == 403
        print("PASS /api/v1/jobs/lookup requires the bearer token like every other API route")

        r = client.post("/api/v1/jobs/lookup", json={"url": "https://example.com/1"},
                        headers=auth)
        assert r.status_code == 200
        body = r.json()
        assert body == {"found": True, "job_id": "test:1", "title": "Bioinformatician",
                        "company": "GenomeScan", "status": "New", "score": 85}
        print("PASS lookup finds a scraped job by its exact URL")

        r = client.post("/api/v1/jobs/lookup",
                        json={"url": "https://example.com/1?utm_source=linkedin&gclid=x"},
                        headers=auth)
        assert r.status_code == 200 and r.json()["found"] is True
        assert r.json()["job_id"] == "test:1"
        print("PASS lookup matches a scraped job's URL regardless of tracking params")

        r = client.post("/api/v1/jobs/lookup", json={"url": "https://example.com/no-such-job"},
                        headers=auth)
        assert r.status_code == 200 and r.json() == {"found": False}
        print("PASS lookup reports not-found for an untracked URL")

        fake_captured = {"job_id": "ingest:api1", "title": "Platform Engineer",
                         "company": "ApiCo", "source": "Extension",
                         "url": "https://apico.example/careers/9", "description": "Build things.",
                         "location": "", "remote": False, "salary": "", "posted_date": "",
                         "status": "New", "fit_score": None, "fit_reason": "", "fit_persona": ""}
        with patch("jobtracker.api.ingest_module.ingest_captured",
                  lambda url, **kw: fake_captured):
            r = client.post("/api/v1/ingest",
                            json={"url": "https://apico.example/careers/9",
                                  "title": "Platform Engineer", "html": "<html></html>"},
                            headers=auth)
        assert r.status_code == 200
        assert r.json() == {"job_id": "ingest:api1", "title": "Platform Engineer",
                            "company": "ApiCo", "status": "New"}
        assert json.loads(store_path.read_text())["ingest:api1"]["source"] == "Extension"
        print("PASS /api/v1/ingest persists the captured job into the real job store")

        # Regression test: /api/v1/ingest must UPDATE a job _find_job_by_url
        # can already locate by URL, not create a second row under the
        # ingest_captured()-derived id -- test:1 is a SCRAPED job (fixture
        # above) tracked at https://example.com/1; re-capturing that same
        # vacancy via the extension (a differently-tracked link to it) must
        # land on test:1's row, preserving its status/fit_score, not spawn
        # an "ingest:..." duplicate the main board would then show twice.
        before = dict(json.loads(store_path.read_text())["test:1"])
        fake_recapture = {"job_id": "ingest:should-not-be-used", "title": "Bioinformatician II",
                         "company": "GenomeScan", "source": "Extension",
                         "url": "https://example.com/1?utm_source=newsletter",
                         "description": "Updated vacancy text.", "location": "", "remote": False,
                         "salary": "", "posted_date": "", "status": "New", "fit_score": None,
                         "fit_reason": "", "fit_persona": ""}
        with patch("jobtracker.api.ingest_module.ingest_captured",
                  lambda url, **kw: fake_recapture):
            r = client.post("/api/v1/ingest",
                            json={"url": "https://example.com/1?utm_source=newsletter"},
                            headers=auth)
        assert r.status_code == 200
        assert r.json()["job_id"] == "test:1"
        data = json.loads(store_path.read_text())
        assert "ingest:should-not-be-used" not in data
        assert data["test:1"]["title"] == "Bioinformatician II"
        assert data["test:1"]["source"] == before["source"]
        assert data["test:1"]["status"] == before["status"]
        assert data["test:1"]["fit_score"] == before["fit_score"]
        # The existing row's clean URL wins over the freshly-captured,
        # tracking-tagged one -- every other view of this job already uses it.
        assert data["test:1"]["url"] == before["url"]
        print("PASS /api/v1/ingest updates an already-tracked scraped job instead of duplicating it")

        from jobtracker.ingest import IngestInputError, ThinContentError
        with patch("jobtracker.api.ingest_module.ingest_captured",
                  lambda url, **kw: (_ for _ in ()).throw(IngestInputError("bad input"))):
            r = client.post("/api/v1/ingest", json={"url": ""}, headers=auth)
        assert r.status_code == 400
        print("PASS /api/v1/ingest maps IngestInputError to 400")

        with patch("jobtracker.api.ingest_module.ingest_captured",
                  lambda url, **kw: (_ for _ in ()).throw(ThinContentError(url, "<html></html>"))):
            r = client.post("/api/v1/ingest", json={"url": "https://spa.example/1"}, headers=auth)
        assert r.status_code == 422
        print("PASS /api/v1/ingest maps ThinContentError to 422")

        r = client.get("/api/v1/jobs/test:1/generation", headers=auth)
        assert r.status_code == 200
        assert r.json() == {"job_id": "test:1", "state": "not_started",
                            "review_url": "/jobs/test:1/review"}
        print("PASS generation status for a never-generated job reports not_started")

        with patch("jobtracker.webapp._generate_worker",
                  lambda job_id, job, language=None, instructions="": webapp.GENERATION.update(
                      {job_id: {"state": "draft", "files": []}})):
            r = client.post("/api/v1/jobs/test:1/generate", headers=auth)
        assert r.status_code == 202
        assert r.json() == {"job_id": "test:1", "state": "running", "already_running": False}
        print("PASS /api/v1/jobs/{id}/generate starts generation and returns 202")

        # --- E3: language override + instructions passed through to the
        # background worker, not silently dropped by the route. ---------- #
        captured_worker_args = []

        def _fake_worker(job_id, job, language=None, instructions=""):
            captured_worker_args.append((language, instructions))
            webapp.GENERATION[job_id] = {"state": "draft", "files": []}

        with patch("jobtracker.webapp._generate_worker", _fake_worker):
            r = client.post("/api/v1/jobs/test:1/generate",
                            json={"language": "nl", "instructions": "Keep it short."},
                            headers=auth)
        assert r.status_code == 202
        assert captured_worker_args == [("nl", "Keep it short.")]
        print("PASS /api/v1/jobs/{id}/generate passes language/instructions to the worker")

        # A 422 from the request body's own validation (Pydantic) happens
        # before _start_generation ever runs, so GENERATION/DRAFTS must
        # stay exactly as the previous (successful) call left them --
        # confirmed by the "reports the generation state" check right
        # after, which still expects "draft" from the call above.
        r = client.post("/api/v1/jobs/test:1/generate", json={"language": "fr"}, headers=auth)
        assert r.status_code == 422
        print("PASS /api/v1/jobs/{id}/generate rejects a language outside nl/en")

        r = client.post("/api/v1/jobs/test:1/generate",
                        json={"instructions": "x" * 301}, headers=auth)
        assert r.status_code == 422
        print("PASS /api/v1/jobs/{id}/generate rejects instructions over 300 chars")

        r = client.get("/api/v1/jobs/test:1/generation", headers=auth)
        assert r.status_code == 200 and r.json()["state"] == "draft"
        print("PASS /api/v1/jobs/{id}/generation reports the generation state after it finishes")

        webapp.GENERATION["test:1"] = {"state": "running", "files": []}
        r = client.post("/api/v1/jobs/test:1/generate", headers=auth)
        assert r.status_code == 202 and r.json()["already_running"] is True
        print("PASS a second /generate call while one is running reports already_running")
        webapp.GENERATION.pop("test:1", None)
        webapp.DRAFTS.pop("test:1", None)

        r = client.post("/api/v1/jobs/no-such-job/generate", headers=auth)
        assert r.status_code == 404
        r = client.get("/api/v1/jobs/no-such-job/generation", headers=auth)
        assert r.status_code == 404
        print("PASS generate/generation 404 for an unknown job id")

        r = client.post("/api/v1/jobs/test:1/status", json={"status": "Applied"}, headers=auth)
        assert r.status_code == 200
        assert json.loads(store_path.read_text())["test:1"]["status"] == "Applied"
        r = client.post("/api/v1/jobs/test:1/status", json={"status": "New"}, headers=auth)
        assert r.status_code == 200
        print("PASS /api/v1/jobs/{id}/status updates the store")

        r = client.post("/api/v1/jobs/test:1/status", json={"status": "NotAStatus"}, headers=auth)
        assert r.status_code == 400
        print("PASS /api/v1/jobs/{id}/status rejects a status outside STATUSES")

        r = client.post("/api/v1/jobs/no-such-job/status", json={"status": "Applied"},
                        headers=auth)
        assert r.status_code == 404
        print("PASS /api/v1/jobs/{id}/status 404s for an unknown job id")
    finally:
        os.environ.pop("JOBTRACKER_API_TOKEN", None)

    print("\nAll webapp tests passed.")


if __name__ == "__main__":
    main()
