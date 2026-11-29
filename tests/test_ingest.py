"""Offline tests for jobtracker/ingest.py (no real network: requests.get is
monkeypatched with an in-memory fake, matching the pattern in
tests/test_smartrecruiters.py)."""
import ipaddress
import socket
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from jobtracker import ingest
from jobtracker.ingest import (
    IngestInputError,
    ThinContentError,
    UnsafeURLError,
    _clean_title,
    _company_from_domain,
    _strip_company_boilerplate,
    detect_platform,
    ingest_captured,
    ingest_url,
    normalize_url,
)
from jobtracker.snapshots import LocalJSONSnapshotStore, snapshot_id

FIXTURES = Path(__file__).resolve().parent / "fixtures"

# issue #19: every test in this file that doesn't specifically test the SSRF
# validation itself needs host resolution to NOT depend on real DNS (these
# tests use made-up domains like spa-example.com that would either fail to
# resolve in a network-restricted sandbox or be flaky if one happened to be
# registered for real) -- permanently replacing _resolve_host with a safe
# public IP is the same pattern tests/test_webapp.py uses for webapp._store.
# Tests that exercise the SSRF checks themselves override this locally via
# `with patch.object(ingest, "_resolve_host", ...)`. Saved BEFORE the stub
# replaces it, so the one test that needs the REAL resolver (a literal IP
# in the URL, no DNS involved) can restore it.
_REAL_RESOLVE_HOST = ingest._resolve_host
ingest._resolve_host = lambda hostname: [ipaddress.ip_address("8.8.8.8")]


class FakeSnapshotStore:
    """Records save() calls in memory so tests can assert on them without touching disk."""
    def __init__(self):
        self.saved = []

    def save(self, url, job_id="", platform="", raw_source="", extracted_text=""):
        row = {"url": url, "job_id": job_id, "platform": platform,
               "raw_source": raw_source, "extracted_text": extracted_text}
        self.saved.append(row)
        return {"snapshot_id": "fake", "url": url}

    def get(self, url):
        for row in reversed(self.saved):
            if row["url"] == url:
                return row
        return None


def _fake_get(responses, calls=None):
    """responses: dict EXACT url -> (json_body or None, text_body, status_or_none).
    `calls`, if given, collects every requested URL so tests can assert on it.

    issue #19: safe_fetch (used by fetch_generic) reads the body via
    resp.iter_content()/resp.encoding (stream=True) instead of the old bare
    resp.text, and checks resp.is_redirect before that -- every entry here
    gets those wired up too, in addition to the pre-existing
    json/text/raise_for_status, so this ONE helper change covers all ~15
    existing callers rather than touching each test."""
    def fake_get(url, headers=None, timeout=None, **kwargs):
        if calls is not None:
            calls.append(url)
        if url not in responses:
            raise AssertionError(f"unexpected URL in test: {url}\nexpected one of: "
                                 f"{sorted(responses)}")
        json_body, text_body, status = responses[url]
        resp = MagicMock()
        if status and status >= 400:
            resp.raise_for_status = MagicMock(side_effect=requests.HTTPError(f"{status} error"))
        else:
            resp.raise_for_status = lambda: None
        resp.json = (lambda jb=json_body: jb) if json_body is not None else (lambda: {})
        resp.text = text_body
        resp.is_redirect = False
        resp.encoding = "utf-8"
        body_bytes = (text_body or "").encode("utf-8")
        resp.iter_content = lambda chunk_size=65536, _b=body_bytes: iter(
            [_b[i:i + chunk_size] for i in range(0, len(_b), chunk_size)] or [b""])
        resp.close = MagicMock()
        return resp
    return fake_get


# --------------------------------------------------------------------------- #
# Platform detection                                                           #
# --------------------------------------------------------------------------- #
def test_detect_platform():
    cases = {
        "https://job-boards.greenhouse.io/acme/jobs/1234567": "greenhouse",
        "https://jobs.lever.co/acme/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee": "lever",
        "https://jobs.ashbyhq.com/mollie/d056f390-1d70-408e-8f85-2360d41eaa84": "ashby",
        "https://jobs.smartrecruiters.com/Acme/744000143139580": "smartrecruiters",
        "https://acme.teamtailor.com/jobs/123456-data-engineer": "teamtailor",
        "https://amgen.wd1.myworkdayjobs.com/Careers/job/NL/Role_R-200123": "workday",
        "https://acme.recruitee.com/o/data-engineer": "recruitee",
        "https://example.com/careers/data-engineer": None,
    }
    for url, expected in cases.items():
        assert detect_platform(url) == expected, f"{url} -> expected {expected}"
    print("PASS test_detect_platform")


# --------------------------------------------------------------------------- #
# Known-platform detail re-fetch: each test asserts the EXACT detail URL      #
# that was requested, not just a substring -- this is what catches a regex    #
# that extracts the wrong path (e.g. dropping "/job" for Workday).            #
# --------------------------------------------------------------------------- #
def test_ingest_greenhouse_detail():
    url = "https://job-boards.greenhouse.io/acme/jobs/1234567"
    detail_url = "https://boards-api.greenhouse.io/v1/boards/acme/jobs/1234567?content=true"
    detail = {
        "id": 1234567, "title": "Data Engineer", "absolute_url": url,
        "location": {"name": "Amsterdam"}, "content": "<p>Build pipelines.</p>",
        "updated_at": "2026-01-10T00:00:00Z",
    }
    store, calls = FakeSnapshotStore(), []
    with patch("jobtracker.ingest.requests.get", _fake_get({detail_url: (detail, "{}", None)}, calls)):
        job = ingest_url(url, snapshot_store=store)
    assert calls == [detail_url]
    assert job["title"] == "Data Engineer"
    assert job["source"] == "Greenhouse"
    assert job["job_id"] == "greenhouse:1234567"
    assert "Build pipelines" in job["description"]
    assert store.saved[0]["platform"] == "greenhouse"
    print("PASS test_ingest_greenhouse_detail")


def test_ingest_lever_detail():
    url = "https://jobs.lever.co/acme/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    detail_url = "https://api.lever.co/v0/postings/acme/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee?mode=json"
    detail = {
        "id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "text": "Backend Engineer", "hostedUrl": url,
        "categories": {"location": "Remote"}, "descriptionPlain": "Build APIs.",
    }
    store, calls = FakeSnapshotStore(), []
    with patch("jobtracker.ingest.requests.get", _fake_get({detail_url: (detail, "{}", None)}, calls)):
        job = ingest_url(url, snapshot_store=store)
    assert calls == [detail_url]
    assert job["title"] == "Backend Engineer"
    assert job["source"] == "Lever"
    assert store.saved[0]["platform"] == "lever"
    print("PASS test_ingest_lever_detail")


def test_ingest_ashby_detail():
    url = "https://jobs.ashbyhq.com/mollie/d056f390-1d70-408e-8f85-2360d41eaa84"
    board_url = "https://api.ashbyhq.com/posting-api/job-board/mollie"
    board = {"jobs": [
        {"id": "other-id", "title": "Other role"},
        {"id": "d056f390-1d70-408e-8f85-2360d41eaa84", "title": "Support Engineer",
         "jobUrl": url, "descriptionHtml": "<p>Help customers.</p>"},
    ]}
    store, calls = FakeSnapshotStore(), []
    with patch("jobtracker.ingest.requests.get", _fake_get({board_url: (board, "{}", None)}, calls)):
        job = ingest_url(url, snapshot_store=store)
    assert calls == [board_url]
    assert job["title"] == "Support Engineer"
    assert job["job_id"] == "ashby:d056f390-1d70-408e-8f85-2360d41eaa84"
    assert store.saved[0]["platform"] == "ashby"
    print("PASS test_ingest_ashby_detail")


def test_ingest_smartrecruiters_detail():
    url = "https://jobs.smartrecruiters.com/Acme/744000143139580"
    detail_url = "https://api.smartrecruiters.com/v1/companies/Acme/postings/744000143139580"
    detail = {
        "id": "744000143139580", "name": "Principal Engineer",
        "company": {"identifier": "Acme", "name": "Acme"},
        "location": {"fullLocation": "London"},
        "postingUrl": url,
        "jobAd": {"sections": {"jobDescription": {"text": "<p>Lead the platform.</p>"}}},
    }
    store, calls = FakeSnapshotStore(), []
    with patch("jobtracker.ingest.requests.get", _fake_get({detail_url: (detail, "{}", None)}, calls)):
        job = ingest_url(url, snapshot_store=store)
    assert calls == [detail_url]
    assert job["title"] == "Principal Engineer"
    assert job["company"] == "Acme"
    assert "Lead the platform" in job["description"]
    assert store.saved[0]["platform"] == "smartrecruiters"
    print("PASS test_ingest_smartrecruiters_detail")


def test_ingest_teamtailor_detail():
    url = "https://acme.teamtailor.com/jobs/123456-data-engineer"
    list_url = "https://acme.teamtailor.com/jobs.json"
    listing = {"items": [
        {"id": "x", "title": "Other role", "url": "https://acme.teamtailor.com/jobs/999999-other"},
        {"id": "y", "title": "Data Engineer", "url": url, "content_text": "Build data pipelines."},
    ]}
    store, calls = FakeSnapshotStore(), []
    with patch("jobtracker.ingest.requests.get", _fake_get({list_url: (listing, "{}", None)}, calls)):
        job = ingest_url(url, snapshot_store=store)
    assert calls == [list_url]
    assert job["title"] == "Data Engineer"
    assert store.saved[0]["platform"] == "teamtailor"
    print("PASS test_ingest_teamtailor_detail")


def test_ingest_workday_detail():
    # Regression test for the "/job" segment bug: a wrong regex dropped "/job"
    # from the captured external path, so the built CXS URL 404s against the
    # real API. Asserting the exact detail_url is what catches that class of
    # bug -- a substring match on just the host would pass either way.
    url = "https://amgen.wd1.myworkdayjobs.com/en-US/Careers/job/Netherlands-Breda/Scientist_R-200123"
    detail_url = ("https://amgen.wd1.myworkdayjobs.com/wday/cxs/amgen/Careers"
                  "/job/Netherlands-Breda/Scientist_R-200123")
    detail = {"jobPostingInfo": {
        "title": "Scientist, Bioinformatics",
        "jobDescription": "<p>Build NGS pipelines.</p>",
        "location": "Netherlands - Breda",
    }}
    store, calls = FakeSnapshotStore(), []
    with patch("jobtracker.ingest.requests.get", _fake_get({detail_url: (detail, "{}", None)}, calls)):
        job = ingest_url(url, snapshot_store=store)
    assert calls == [detail_url]
    assert job["title"] == "Scientist, Bioinformatics"
    assert job["source"] == "Workday"
    assert job["url"] == ("https://amgen.wd1.myworkdayjobs.com/Careers"
                          "/job/Netherlands-Breda/Scientist_R-200123")
    assert "Build NGS pipelines" in job["description"]
    assert store.saved[0]["platform"] == "workday"
    print("PASS test_ingest_workday_detail")


def test_ingest_workday_detail_strips_tracking_query_string():
    # Pasted vacancy URLs commonly carry apply-tracking query params; they
    # must not leak into the CXS detail URL or the job_id.
    url = ("https://amgen.wd1.myworkdayjobs.com/en-US/Careers/job/NL/"
          "Role_R-200123?source=LinkedIn&utm_campaign=x")
    detail_url = "https://amgen.wd1.myworkdayjobs.com/wday/cxs/amgen/Careers/job/NL/Role_R-200123"
    detail = {"jobPostingInfo": {"title": "Role", "jobDescription": "<p>Do things.</p>"}}
    store, calls = FakeSnapshotStore(), []
    with patch("jobtracker.ingest.requests.get", _fake_get({detail_url: (detail, "{}", None)}, calls)):
        job = ingest_url(url, snapshot_store=store)
    assert calls == [detail_url]
    assert job["job_id"] == "workday:amgen:Role_R-200123"
    assert "?" not in job["url"]
    print("PASS test_ingest_workday_detail_strips_tracking_query_string")


def test_ingest_recruitee_detail():
    url = "https://acme.recruitee.com/o/data-engineer"
    detail_url = "https://acme.recruitee.com/api/offers/data-engineer"
    detail = {"offer": {
        "title": "Data Engineer", "careers_url": url,
        "description": "<p>Build data infra.</p>", "guid": "abc123",
    }}
    store, calls = FakeSnapshotStore(), []
    with patch("jobtracker.ingest.requests.get", _fake_get({detail_url: (detail, "{}", None)}, calls)):
        job = ingest_url(url, snapshot_store=store)
    assert calls == [detail_url]
    assert job["title"] == "Data Engineer"
    assert store.saved[0]["platform"] == "recruitee"
    print("PASS test_ingest_recruitee_detail")


# --------------------------------------------------------------------------- #
# Known-platform fetch failure falls through to the generic path              #
# --------------------------------------------------------------------------- #
def test_ingest_falls_back_to_generic_when_known_platform_404s():
    # A SmartRecruiters "Apply" link matches the jobs.smartrecruiters.com/<a>/<b>
    # pattern but with the wrong path shape (oneclick-ui/company/<slug>/...) --
    # the resulting detail call 404s. That must fall through to the generic
    # trafilatura path instead of surfacing a raw request error.
    url = "https://jobs.smartrecruiters.com/oneclick-ui/company/Acme/publication/abc-123"
    bad_detail_url = "https://api.smartrecruiters.com/v1/companies/oneclick-ui/postings/company"
    html = (FIXTURES / "generic_vacancy.html").read_text(encoding="utf-8")
    store, calls = FakeSnapshotStore(), []
    responses = {
        bad_detail_url: (None, "", 404),
        url: (None, html, None),
    }
    with patch("jobtracker.ingest.requests.get", _fake_get(responses, calls)):
        job = ingest_url(url, snapshot_store=store)
    assert calls == [bad_detail_url, url]
    assert job["source"] == "Ingested"
    assert store.saved[0]["platform"] == "html"
    print("PASS test_ingest_falls_back_to_generic_when_known_platform_404s")


# --------------------------------------------------------------------------- #
# Generic fallback (trafilatura) + pasted text + thin-content                 #
# --------------------------------------------------------------------------- #
def test_ingest_generic_page_uses_trafilatura():
    url = "https://example-institute.org/careers/research-software-engineer"
    html = (FIXTURES / "generic_vacancy.html").read_text(encoding="utf-8")
    store = FakeSnapshotStore()
    with patch("jobtracker.ingest.requests.get", _fake_get({url: (None, html, None)})):
        job = ingest_url(url, snapshot_store=store)
    assert job["source"] == "Ingested"
    assert job["title"] == "Research Software Engineer"  # boilerplate site-name tail stripped
    assert job["company"] == "Example Institute"  # domain-derived fallback (no og:site_name)
    assert "genomic" in job["description"].lower()
    assert "cookie" not in job["description"].lower()  # chrome stripped by trafilatura
    assert store.saved[0]["platform"] == "html"
    assert store.saved[0]["raw_source"] == html
    print("PASS test_ingest_generic_page_uses_trafilatura")


def test_ingest_pasted_text_skips_network():
    store = FakeSnapshotStore()
    text = ("Senior Developer at Acme. "
           + ("Relevant responsibilities and requirements. " * 10).strip())
    job = ingest_url("https://example.com/vacancy/1", paste_text=text, snapshot_store=store)
    assert job["source"] == "Pasted"
    assert job["description"] == text
    assert store.saved[0]["platform"] == "paste"
    print("PASS test_ingest_pasted_text_skips_network")


def test_ingest_pasted_text_takes_precedence_over_url():
    # Pasted text is an explicit override: even a URL that WOULD resolve via a
    # known-platform adapter must not be fetched when text is also pasted.
    store, calls = FakeSnapshotStore(), []
    with patch("jobtracker.ingest.requests.get", _fake_get({}, calls)):
        job = ingest_url("https://jobs.lever.co/acme/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                         paste_text="Pasted override text.", snapshot_store=store)
    assert calls == []
    assert job["source"] == "Pasted"
    print("PASS test_ingest_pasted_text_takes_precedence_over_url")


def test_ingest_thin_content_raises_and_still_saves_snapshot():
    url = "https://spa-example.com/careers/1"
    html = "<html><body><div id='app'></div></body></html>"
    store = FakeSnapshotStore()
    with patch("jobtracker.ingest.requests.get", _fake_get({url: (None, html, None)})):
        try:
            ingest_url(url, snapshot_store=store)
        except ThinContentError as e:
            assert e.url == url
        else:
            raise AssertionError("expected ThinContentError")
    assert store.saved[0]["platform"] == "thin"
    assert store.saved[0]["raw_source"] == html
    print("PASS test_ingest_thin_content_raises_and_still_saves_snapshot")


def test_ingest_requires_url_or_paste():
    try:
        ingest_url("", snapshot_store=FakeSnapshotStore())
    except IngestInputError:
        pass
    else:
        raise AssertionError("expected IngestInputError")
    print("PASS test_ingest_requires_url_or_paste")


def test_ingest_pasted_text_fills_company_and_title_from_url():
    # Regression test: the paste path used to ship company="" and the raw
    # (uncleaned) first line as title, producing "Dear  team," and "...bij ."
    # in the generated letter/CV for every pasted vacancy.
    store = FakeSnapshotStore()
    job = ingest_url("https://werkenbij.acme.com/vacancy/1",
                     paste_text="Senior Developer - Careers | Acme\n\nFull vacancy text.",
                     snapshot_store=store)
    assert job["company"] == "Acme"
    assert job["title"] == "Senior Developer"
    print("PASS test_ingest_pasted_text_fills_company_and_title_from_url")


def test_ingest_pasted_text_without_url_has_no_company():
    # No URL at all (pure copy-paste, no "fetch failed" context) -> no domain
    # to derive a company from; empty is the honest answer, not a guess.
    store = FakeSnapshotStore()
    job = ingest_url("", paste_text="Some vacancy text here.", snapshot_store=store)
    assert job["company"] == ""
    print("PASS test_ingest_pasted_text_without_url_has_no_company")


def test_ingest_pasted_text_without_url_gets_a_distinct_id_per_paste():
    # Regression test: a no-URL paste used to always job_id =
    # make_id("ingest", "pasted-text") -- the SAME id for every such
    # paste. Harmless while ingested jobs lived only in the ephemeral
    # ADHOC_JOBS dict (each one overwrote the last in memory, cleared on
    # restart anyway), but now that ingest_submit()/_persist_ingested_job
    # persist into the real job store, that collision would silently
    # overwrite a DIFFERENT vacancy's row on every subsequent paste.
    job_a = ingest_url("", paste_text="First vacancy text, about role A.",
                       snapshot_store=FakeSnapshotStore())
    job_b = ingest_url("", paste_text="Second vacancy text, about role B.",
                       snapshot_store=FakeSnapshotStore())
    assert job_a["job_id"] != job_b["job_id"]
    print("PASS test_ingest_pasted_text_without_url_gets_a_distinct_id_per_paste")


def test_ingest_pasted_text_without_url_is_idempotent_on_identical_text():
    # Same pasted text resubmitted (e.g. a retried form submission) should
    # upsert the SAME row rather than creating a new one each time.
    job_a = ingest_url("", paste_text="Identical vacancy text.",
                       snapshot_store=FakeSnapshotStore())
    job_b = ingest_url("", paste_text="Identical vacancy text.",
                       snapshot_store=FakeSnapshotStore())
    assert job_a["job_id"] == job_b["job_id"]
    print("PASS test_ingest_pasted_text_without_url_is_idempotent_on_identical_text")


# --------------------------------------------------------------------------- #
# ingest_captured(): browser extension, no fetch at all (job-tracker browser  #
# extension plan, E0)                                                        #
# --------------------------------------------------------------------------- #
def test_ingest_captured_extracts_from_html_with_no_network_call():
    url = "https://example-institute.org/careers/research-software-engineer"
    html = (FIXTURES / "generic_vacancy.html").read_text(encoding="utf-8")
    store, calls = FakeSnapshotStore(), []
    with patch("jobtracker.ingest.requests.get", _fake_get({}, calls)):
        job = ingest_captured(url, html=html, snapshot_store=store)
    assert calls == []  # never fetches -- the extension already rendered the page
    assert job["source"] == "Extension"
    assert job["title"] == "Research Software Engineer"
    assert job["company"] == "Example Institute"
    assert "genomic" in job["description"].lower()
    assert store.saved[0]["platform"] == "extension"
    assert store.saved[0]["raw_source"] == html
    print("PASS test_ingest_captured_extracts_from_html_with_no_network_call")


def test_ingest_captured_prefers_captured_document_title_over_html_title():
    # document.title (captured live, post client-render) is preferred over
    # whatever's in the <title> tag of the captured outerHTML -- cleaned
    # the same way as any other title (pipe-tail stripped unconditionally).
    url = "https://example-institute.org/careers/research-software-engineer"
    html = (FIXTURES / "generic_vacancy.html").read_text(encoding="utf-8")
    store = FakeSnapshotStore()
    job = ingest_captured(url, title="Lead Research Engineer | Example Institute Careers",
                          html=html, snapshot_store=store)
    assert job["title"] == "Lead Research Engineer"
    print("PASS test_ingest_captured_prefers_captured_document_title_over_html_title")


def test_ingest_captured_selection_takes_precedence_over_html_and_text():
    url = "https://example-institute.org/careers/research-software-engineer"
    html = (FIXTURES / "generic_vacancy.html").read_text(encoding="utf-8")
    selection = ("Selected vacancy text, different from the page body. "
                + ("Specific requirements the user highlighted by hand. " * 6).strip())
    store = FakeSnapshotStore()
    job = ingest_captured(url, html=html, text="irrelevant innerText dump",
                          selection=selection, snapshot_store=store)
    assert job["description"] == selection
    assert store.saved[0]["extracted_text"] == selection
    print("PASS test_ingest_captured_selection_takes_precedence_over_html_and_text")


def test_ingest_captured_falls_back_to_innertext_for_a_client_rendered_page():
    # The whole point of ingest_captured(): a page whose static HTML (or,
    # here, whose trafilatura extraction) yields nothing useful -- the exact
    # shape ingest_url() can only raise ThinContentError on -- still works
    # when the extension's captured innerText (post-JS-render) has the text.
    url = "https://spa-example.com/careers/1"
    html = "<html><body><div id='app'></div></body></html>"
    inner_text = ("Senior Platform Engineer at SpaExample. "
                 + ("Responsibilities rendered client-side by React. " * 6).strip())
    store = FakeSnapshotStore()
    job = ingest_captured(url, title="SpaExample Careers", html=html, text=inner_text,
                          snapshot_store=store)
    assert job["description"] == inner_text
    assert job["source"] == "Extension"
    assert store.saved[0]["platform"] == "extension"
    print("PASS test_ingest_captured_falls_back_to_innertext_for_a_client_rendered_page")


def test_ingest_captured_strips_script_and_style_before_storing():
    url = "https://example.com/vacancy/1"
    body_text = ("Senior Developer at Acme. "
                + ("Relevant responsibilities and requirements. " * 10).strip())
    html = (f"<html><head><style>.x{{color:red}}</style></head>"
           f"<body><script>evil()</script><p>{body_text}</p></body></html>")
    store = FakeSnapshotStore()
    ingest_captured(url, html=html, snapshot_store=store)
    assert "<script>" not in store.saved[0]["raw_source"]
    assert "<style>" not in store.saved[0]["raw_source"]
    assert "evil()" not in store.saved[0]["raw_source"]
    print("PASS test_ingest_captured_strips_script_and_style_before_storing")


def test_ingest_captured_thin_content_raises_and_still_saves_snapshot():
    url = "https://spa-example.com/careers/2"
    html = "<html><body><div id='app'></div></body></html>"
    store = FakeSnapshotStore()
    try:
        ingest_captured(url, html=html, text="Too short.", snapshot_store=store)
    except ThinContentError as e:
        assert e.url == url
    else:
        raise AssertionError("expected ThinContentError")
    assert store.saved[0]["platform"] == "extension-thin"
    print("PASS test_ingest_captured_thin_content_raises_and_still_saves_snapshot")


def test_ingest_captured_requires_a_url():
    try:
        ingest_captured("", html="<html></html>", snapshot_store=FakeSnapshotStore())
    except IngestInputError:
        pass
    else:
        raise AssertionError("expected IngestInputError")
    print("PASS test_ingest_captured_requires_a_url")


def test_normalize_url_strips_tracking_params_and_fragment():
    url = "https://Example.com/Careers/1?utm_source=linkedin&gclid=abc&ref=xyz&id=42#apply"
    assert normalize_url(url) == "https://example.com/Careers/1?id=42"
    print("PASS test_normalize_url_strips_tracking_params_and_fragment")


def test_normalize_url_is_idempotent_on_an_already_clean_url():
    url = "https://example.com/careers/1?id=42"
    assert normalize_url(url) == url
    print("PASS test_normalize_url_is_idempotent_on_an_already_clean_url")


def test_normalize_url_empty_is_unchanged():
    assert normalize_url("") == ""
    print("PASS test_normalize_url_empty_is_unchanged")


def test_ingest_captured_job_id_is_stable_across_tracking_params():
    # The same vacancy, visited via two differently-tagged links, must
    # resolve to the SAME job_id -- otherwise /api/v1/jobs/lookup and the
    # job store's own dedup would silently create a duplicate row per link.
    html = (FIXTURES / "generic_vacancy.html").read_text(encoding="utf-8")
    job_a = ingest_captured("https://example-institute.org/careers/research-software-engineer"
                            "?utm_source=linkedin",
                            html=html, snapshot_store=FakeSnapshotStore())
    job_b = ingest_captured("https://example-institute.org/careers/research-software-engineer"
                            "?utm_source=twitter&gclid=xyz",
                            html=html, snapshot_store=FakeSnapshotStore())
    assert job_a["job_id"] == job_b["job_id"]
    print("PASS test_ingest_captured_job_id_is_stable_across_tracking_params")


def test_ingest_captured_with_no_html_falls_back_to_domain_company():
    url = "https://werkenbij.acme.com/vacancy/1"
    inner_text = ("Senior Developer at Acme. "
                 + ("Full vacancy text from innerText only. " * 6).strip())
    store = FakeSnapshotStore()
    job = ingest_captured(url, text=inner_text, snapshot_store=store)
    assert job["company"] == "Acme"
    assert job["description"] == inner_text
    print("PASS test_ingest_captured_with_no_html_falls_back_to_domain_company")


# --------------------------------------------------------------------------- #
# Finding B: trafilatura's sitename falls back to a bare-domain form (and     #
# strips a leading "www."), which must not be mistaken for a real signal.     #
# --------------------------------------------------------------------------- #
def test_ingest_generic_page_www_prefix_no_sitename_uses_domain_fallback():
    url = "https://www.acme-labs.com/careers/data-engineer"
    html = ("<html><head><title>Data Engineer</title></head><body><p>"
           + ("Build data pipelines and own the platform. " * 15) + "</p></body></html>")
    store = FakeSnapshotStore()
    with patch("jobtracker.ingest.requests.get", _fake_get({url: (None, html, None)})):
        job = ingest_url(url, snapshot_store=store)
    # trafilatura's sitename fallback for this URL is "acme-labs.com" (www
    # stripped) -- without the bare-domain guard this would be used as-is.
    assert job["company"] == "Acme Labs"
    print("PASS test_ingest_generic_page_www_prefix_no_sitename_uses_domain_fallback")


def test_ingest_generic_page_with_real_sitename_is_kept():
    url = "https://www.acme-labs.com/careers/data-engineer"
    html = ("<html><head><title>Data Engineer</title>"
           "<meta property=\"og:site_name\" content=\"Acme Labs Careers\"></head>"
           "<body><p>" + ("Build data pipelines and own the platform. " * 15)
           + "</p></body></html>")
    store = FakeSnapshotStore()
    with patch("jobtracker.ingest.requests.get", _fake_get({url: (None, html, None)})):
        job = ingest_url(url, snapshot_store=store)
    # A genuine og:site_name routinely carries the same "Careers" boilerplate
    # a <title> tag does -- it must be stripped here too, same as for titles.
    assert job["company"] == "Acme Labs"
    print("PASS test_ingest_generic_page_with_real_sitename_is_kept")


# --------------------------------------------------------------------------- #
# Finding D: a thin-content snapshot's raw HTML must survive a later paste    #
# save for the SAME url (the documented recovery path), not get blanked.      #
# --------------------------------------------------------------------------- #
def test_thin_snapshot_survives_later_paste_save():
    tmp = Path(tempfile.mkdtemp(prefix="jt_snap_")) / "vacancy_snapshots.json"
    store = LocalJSONSnapshotStore(str(tmp))
    url = "https://spa-example.com/careers/1"
    # A prior successful ingest established a real job_id; a later transient
    # thin-content failure for the same URL must not erase it.
    store.save(url, job_id="html:abc", platform="html", raw_source="<html>full page</html>",
              extracted_text="full extracted text")
    store.save(url, job_id="", platform="thin", raw_source="<html>shell</html>",
              extracted_text="")
    row = store.get(url)
    assert row["job_id"] == "html:abc"  # not erased by the thin save's job_id=""
    assert row["platform"] == "thin"    # non-empty fields still update normally

    store.save(url, job_id="", platform="paste", raw_source="", extracted_text="pasted text")
    row = store.get(url)
    assert row["raw_source"] == "<html>shell</html>"  # not wiped by the empty paste save
    assert row["extracted_text"] == "pasted text"      # the new non-empty value DID apply
    assert row["platform"] == "paste"
    print("PASS test_thin_snapshot_survives_later_paste_save")


# --------------------------------------------------------------------------- #
# Findings G, H: direct unit coverage for the two heuristics                  #
# --------------------------------------------------------------------------- #
def test_company_from_domain_handles_second_level_suffixes():
    assert _company_from_domain("https://www.jobs.ox.ac.uk/vacancy/1") == "Ox"
    assert _company_from_domain("https://careers.acme.co.uk/role/1") == "Acme"
    assert _company_from_domain("https://acme.io/careers/1") == "Acme"
    print("PASS test_company_from_domain_handles_second_level_suffixes")


def test_clean_title_keeps_legitimate_dash_titles():
    # A dash/em-dash tail that is neither boilerplate nor the company name
    # must be kept -- these are real, especially in Dutch postings.
    assert _clean_title("Data Engineer - Clinical Genomics", "Acme") == \
        "Data Engineer - Clinical Genomics"
    assert _clean_title("Senior Onderzoeker — afdeling Genomics", "UMC Utrecht") == \
        "Senior Onderzoeker — afdeling Genomics"
    print("PASS test_clean_title_keeps_legitimate_dash_titles")


def test_clean_title_strips_boilerplate_or_company_tail():
    assert _clean_title("Data Engineer - Careers | Acme", "Acme") == "Data Engineer"
    assert _clean_title("Role Title | Acme Careers", "Acme") == "Role Title"
    assert _clean_title("Backend Developer - Werken bij Acme", "Acme") == "Backend Developer"
    print("PASS test_clean_title_strips_boilerplate_or_company_tail")


def test_clean_title_strips_pipe_tail_unconditionally():
    # "|" is essentially never part of a real job title, so this must split
    # even when the domain-derived company doesn't textually match how the
    # title spells the organisation's name -- the common case for Dutch
    # institutions (e.g. company="Umcutrecht" from the domain vs. "UMC
    # Utrecht" as actually written in the title).
    assert _clean_title("Datamanager | UMC Utrecht", "Umcutrecht") == "Datamanager"
    assert _clean_title("Senior Developer | Stichting Sanquin", "Sanquin-Bloedvoorziening") == \
        "Senior Developer"
    assert _clean_title("Data Engineer | Koninklijke Acme N.V.", "Acme-Group") == "Data Engineer"
    print("PASS test_clean_title_strips_pipe_tail_unconditionally")


def test_strip_company_boilerplate():
    assert _strip_company_boilerplate("Jobs at Acme") == "Acme"
    assert _strip_company_boilerplate("Werken bij Acme") == "Acme"
    assert _strip_company_boilerplate("Acme | Careers") == "Acme"
    assert _strip_company_boilerplate("Acme Labs Careers") == "Acme Labs"
    assert _strip_company_boilerplate("Acme") == "Acme"  # no boilerplate -- unchanged
    print("PASS test_strip_company_boilerplate")


# --------------------------------------------------------------------------- #
# issue #19: SSRF hardening -- scheme/host validation, redirect              #
# re-validation, response-size cap.                                          #
# --------------------------------------------------------------------------- #
def test_validate_fetch_url_rejects_disallowed_schemes():
    for bad_url in ("ftp://example.com/x", "file:///etc/passwd", "javascript:alert(1)"):
        try:
            ingest._validate_fetch_url(bad_url)
        except UnsafeURLError:
            pass
        else:
            raise AssertionError(f"expected UnsafeURLError for {bad_url}")
    print("PASS test_validate_fetch_url_rejects_disallowed_schemes")


def test_validate_fetch_url_rejects_private_loopback_and_link_local_hosts():
    # Covers RFC1918 private (10.x), loopback (both families), and the
    # cloud-metadata-endpoint link-local address specifically called out
    # in the issue.
    for ip_str in ("127.0.0.1", "10.0.0.1", "192.168.1.5", "169.254.169.254", "::1"):
        with patch.object(ingest, "_resolve_host",
                          lambda h, _ip=ip_str: [ipaddress.ip_address(_ip)]):
            try:
                ingest._validate_fetch_url("http://malicious-host.example/x")
            except UnsafeURLError:
                pass
            else:
                raise AssertionError(f"expected UnsafeURLError for resolved ip {ip_str}")
    print("PASS test_validate_fetch_url_rejects_private_loopback_and_link_local_hosts")


def test_validate_fetch_url_rejects_unresolvable_host():
    def _raise(hostname):
        raise socket.gaierror("nodename nor servname provided")
    with patch.object(ingest, "_resolve_host", _raise):
        try:
            ingest._validate_fetch_url("http://does-not-exist.invalid/x")
        except UnsafeURLError:
            pass
        else:
            raise AssertionError("expected UnsafeURLError")
    print("PASS test_validate_fetch_url_rejects_unresolvable_host")


def test_validate_fetch_url_rejects_literal_private_ip_without_mocked_dns():
    # A literal IP in the URL doesn't need a DNS round-trip -- getaddrinfo
    # resolves a numeric host immediately. This restores the REAL
    # _resolve_host (not this file's module-level safe-IP stub) to confirm
    # the literal-IP path is genuinely checked end-to-end, not just
    # accepted because the stub ignores its hostname argument.
    with patch.object(ingest, "_resolve_host", _REAL_RESOLVE_HOST):
        try:
            ingest._validate_fetch_url("http://192.168.1.1/careers")
        except UnsafeURLError:
            pass
        else:
            raise AssertionError("expected UnsafeURLError for a literal private IP")
    print("PASS test_validate_fetch_url_rejects_literal_private_ip_without_mocked_dns")


def test_validate_fetch_url_rejects_cgnat_addresses():
    # 100.64.0.0/10 (CGNAT/Tailscale) is NOT flagged "private" by Python's
    # ipaddress module, but it's a plausible internal-service range on the
    # kind of home/small-office server this tool runs on -- the explicit
    # _EXTRA_DENIED_NETWORKS list closes that gap.
    with patch.object(ingest, "_resolve_host",
                      lambda h: [ipaddress.ip_address("100.64.0.1")]):
        try:
            ingest._validate_fetch_url("http://tailscale-host.example/x")
        except UnsafeURLError:
            pass
        else:
            raise AssertionError("expected UnsafeURLError for a CGNAT address")
    print("PASS test_validate_fetch_url_rejects_cgnat_addresses")


def test_safe_fetch_closes_the_connection_on_a_failing_status():
    # stream=True means the connection stays open until closed; a 4xx/5xx
    # that raise_for_status() turns into an exception must still close it,
    # or every failing generic fetch leaks a pooled connection.
    def fake_get(url, headers=None, timeout=None, **kwargs):
        resp = MagicMock()
        resp.is_redirect = False
        resp.raise_for_status = MagicMock(side_effect=requests.HTTPError("404 error"))
        resp.close = MagicMock()
        fake_get.last_resp = resp
        return resp

    with patch("jobtracker.ingest.requests.get", fake_get):
        try:
            ingest.safe_fetch("https://external.example/missing")
        except requests.HTTPError:
            pass
        else:
            raise AssertionError("expected requests.HTTPError to propagate")
    fake_get.last_resp.close.assert_called_once()
    print("PASS test_safe_fetch_closes_the_connection_on_a_failing_status")


def test_safe_fetch_revalidates_each_redirect_hop():
    # The core "re-validate after redirects" requirement: the ORIGINAL url
    # resolves safely, but the Location it redirects to resolves to a
    # private address -- requests' own allow_redirects=True would follow
    # it without re-checking, since only the original URL was ever
    # validated under the old (pre-#19) code.
    calls = []

    def fake_get(url, headers=None, timeout=None, **kwargs):
        calls.append(url)
        if url == "https://external.example/start":
            resp = MagicMock()
            resp.is_redirect = True
            resp.headers = {"Location": "https://internal.example/secret"}
            resp.close = MagicMock()
            return resp
        raise AssertionError(f"should never actually fetch the internal target: {url}")

    def fake_resolve(hostname):
        if hostname == "internal.example":
            return [ipaddress.ip_address("10.0.0.5")]
        return [ipaddress.ip_address("8.8.8.8")]

    with patch("jobtracker.ingest.requests.get", fake_get), \
        patch.object(ingest, "_resolve_host", fake_resolve):
        try:
            ingest.safe_fetch("https://external.example/start")
        except UnsafeURLError:
            pass
        else:
            raise AssertionError("expected UnsafeURLError")
    assert calls == ["https://external.example/start"]  # the internal hop was never requested
    print("PASS test_safe_fetch_revalidates_each_redirect_hop")


def test_safe_fetch_rejects_response_exceeding_max_bytes():
    big_chunk = b"x" * 1000

    def fake_get(url, headers=None, timeout=None, **kwargs):
        resp = MagicMock()
        resp.is_redirect = False
        resp.raise_for_status = lambda: None
        resp.encoding = "utf-8"
        resp.iter_content = lambda chunk_size=65536: iter([big_chunk] * 10)  # 10,000 bytes
        resp.close = MagicMock()
        return resp

    with patch("jobtracker.ingest.requests.get", fake_get):
        try:
            ingest.safe_fetch("https://external.example/big", max_bytes=5000)
        except UnsafeURLError:
            pass
        else:
            raise AssertionError("expected UnsafeURLError for an oversized response")
    print("PASS test_safe_fetch_rejects_response_exceeding_max_bytes")


def test_safe_fetch_rejects_too_many_redirects():
    def fake_get(url, headers=None, timeout=None, **kwargs):
        resp = MagicMock()
        resp.is_redirect = True
        resp.headers = {"Location": url + "/next"}  # redirects forever, never terminates
        resp.close = MagicMock()
        return resp

    with patch("jobtracker.ingest.requests.get", fake_get):
        try:
            ingest.safe_fetch("https://external.example/start", max_redirects=3)
        except UnsafeURLError:
            pass
        else:
            raise AssertionError("expected UnsafeURLError for too many redirects")
    print("PASS test_safe_fetch_rejects_too_many_redirects")


def test_ingest_url_propagates_unsafe_url_error_for_a_bad_scheme():
    # End-to-end: ingest_url's generic fallback must actually surface the
    # rejection (webapp.py's existing generic except-Exception handler
    # degrades this safely already -- confirmed by reading that code, no
    # change needed there).
    store = FakeSnapshotStore()
    try:
        ingest_url("ftp://example.com/careers/1", snapshot_store=store)
    except UnsafeURLError:
        pass
    else:
        raise AssertionError("expected UnsafeURLError")
    print("PASS test_ingest_url_propagates_unsafe_url_error_for_a_bad_scheme")


# --------------------------------------------------------------------------- #
# snapshot_id: host is normalized, but path case is kept significant          #
# --------------------------------------------------------------------------- #
def test_snapshot_id_normalizes_host_case_only():
    assert snapshot_id("https://Example.COM/careers/Role") == \
        snapshot_id("https://example.com/careers/Role")
    assert snapshot_id("https://example.com/careers/Role") != \
        snapshot_id("https://example.com/careers/role")
    print("PASS test_snapshot_id_normalizes_host_case_only")


# --------------------------------------------------------------------------- #
# vacancy_snapshots durability: write, then read back as if the original      #
# posting had since been removed (the store never re-fetches the live URL).   #
# --------------------------------------------------------------------------- #
def test_snapshot_survives_posting_removed():
    tmp = Path(tempfile.mkdtemp(prefix="jt_snap_")) / "vacancy_snapshots.json"
    store = LocalJSONSnapshotStore(str(tmp))
    url = "https://example.com/careers/now-offline"
    store.save(url, job_id="html:abc", platform="html",
              raw_source="<html>...</html>", extracted_text="Full vacancy text here.")

    # Simulate the posting being gone: a fresh store instance reading from disk,
    # with no network access at all, must still return the saved snapshot.
    reloaded = LocalJSONSnapshotStore(str(tmp))
    row = reloaded.get(url)
    assert row is not None
    assert row["extracted_text"] == "Full vacancy text here."
    assert row["job_id"] == "html:abc"
    print("PASS test_snapshot_survives_posting_removed")


if __name__ == "__main__":
    test_detect_platform()
    test_ingest_greenhouse_detail()
    test_ingest_lever_detail()
    test_ingest_ashby_detail()
    test_ingest_smartrecruiters_detail()
    test_ingest_teamtailor_detail()
    test_ingest_workday_detail()
    test_ingest_workday_detail_strips_tracking_query_string()
    test_ingest_recruitee_detail()
    test_ingest_falls_back_to_generic_when_known_platform_404s()
    test_ingest_generic_page_uses_trafilatura()
    test_ingest_pasted_text_skips_network()
    test_ingest_pasted_text_takes_precedence_over_url()
    test_ingest_thin_content_raises_and_still_saves_snapshot()
    test_ingest_requires_url_or_paste()
    test_ingest_pasted_text_fills_company_and_title_from_url()
    test_ingest_pasted_text_without_url_has_no_company()
    test_ingest_pasted_text_without_url_gets_a_distinct_id_per_paste()
    test_ingest_pasted_text_without_url_is_idempotent_on_identical_text()
    test_ingest_captured_extracts_from_html_with_no_network_call()
    test_ingest_captured_prefers_captured_document_title_over_html_title()
    test_ingest_captured_selection_takes_precedence_over_html_and_text()
    test_ingest_captured_falls_back_to_innertext_for_a_client_rendered_page()
    test_ingest_captured_strips_script_and_style_before_storing()
    test_ingest_captured_thin_content_raises_and_still_saves_snapshot()
    test_ingest_captured_requires_a_url()
    test_normalize_url_strips_tracking_params_and_fragment()
    test_normalize_url_is_idempotent_on_an_already_clean_url()
    test_normalize_url_empty_is_unchanged()
    test_ingest_captured_job_id_is_stable_across_tracking_params()
    test_ingest_captured_with_no_html_falls_back_to_domain_company()
    test_ingest_generic_page_www_prefix_no_sitename_uses_domain_fallback()
    test_ingest_generic_page_with_real_sitename_is_kept()
    test_thin_snapshot_survives_later_paste_save()
    test_company_from_domain_handles_second_level_suffixes()
    test_clean_title_keeps_legitimate_dash_titles()
    test_clean_title_strips_boilerplate_or_company_tail()
    test_clean_title_strips_pipe_tail_unconditionally()
    test_strip_company_boilerplate()
    test_validate_fetch_url_rejects_disallowed_schemes()
    test_validate_fetch_url_rejects_private_loopback_and_link_local_hosts()
    test_validate_fetch_url_rejects_unresolvable_host()
    test_validate_fetch_url_rejects_literal_private_ip_without_mocked_dns()
    test_validate_fetch_url_rejects_cgnat_addresses()
    test_safe_fetch_closes_the_connection_on_a_failing_status()
    test_safe_fetch_revalidates_each_redirect_hop()
    test_safe_fetch_rejects_response_exceeding_max_bytes()
    test_safe_fetch_rejects_too_many_redirects()
    test_ingest_url_propagates_unsafe_url_error_for_a_bad_scheme()
    test_snapshot_id_normalizes_host_case_only()
    test_snapshot_survives_posting_removed()
    print("\nAll ingest tests passed.")
