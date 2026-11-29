"""Import helper (issue #9, extended by the candidate-profile-upload plan):
draft a candidate.yaml-shaped dict from raw CV text via an LLM, for manual
review before it becomes the candidate's real profile.

Two callers:
- import_candidate.py (the original one-time CLI bootstrap): reads a
  plain-text CV file, writes the draft to a file for manual review, then
  you rename/copy it to config/candidate.yaml by hand. write_candidate_draft
  never writes to config/candidate.yaml itself, on purpose.
- /settings/candidate (the web upload path, see
  /workspace/plans/job-tracker-candidate-profile-upload.md): the resume
  arrives as an uploaded .docx, not a plain-text file -- docx_bytes_to_text()
  below is the only new piece that caller needs; draft_candidate_from_text()
  and the validation it does are unchanged and shared by both.
"""
from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Callable

import yaml

IMPORT_SYSTEM = (
    "You convert a CV/resume's plain text into a structured JSON object matching "
    "this schema EXACTLY:\n"
    "{\n"
    '  "personal": {"name": str, "address": str, "email": str, "phone": str},\n'
    '  "experience": [{"id": slug, "title": str, "title_en": str, "company": str,\n'
    '                  "period": str, "period_en": str,\n'
    '                  "bullets": [{"id": slug, "tags": [str], "nl": str, "en": str}]}],\n'
    '  "education": [{"id": slug, "degree": str, "degree_en": str, "school": str,\n'
    '                 "school_en": str, "period": str, "period_en": str}],\n'
    '  "skills": [{"name": str, "level": str, "level_en": str, "tags": [str]}],\n'
    '  "languages": [{"name": str, "name_en": str, "level": str, "level_en": str}],\n'
    '  "highlights": [str]\n'
    "}\n"
    "Every \"id\" is a short lowercase slug (letters, digits, hyphens), stable and "
    "unique within its own list -- e.g. a role id from company+role, a bullet id "
    "from role+topic.\n"
    "HARD RULES:\n"
    "- Extract ONLY facts stated or clearly implied in the given text. NEVER invent "
    "employers, dates, degrees, skills, or achievements.\n"
    "- If the text doesn't give an English or Dutch version of a bilingual field "
    "(title/title_en, degree/degree_en, a bullet's nl/en, ...), translate the one "
    "you have rather than leaving the other blank -- but mark nothing as invented "
    "that isn't in the source text.\n"
    "- If a field truly has no information in the text, omit it (object fields) or "
    "leave it an empty string/list, never a placeholder like \"N/A\" or \"Unknown\".\n"
    "Output ONLY the JSON object. No markdown, no commentary, no code fence."
)

REQUIRED_TOP_LEVEL = ("personal", "experience", "education", "skills", "languages")


class CandidateImportError(ValueError):
    """Raised for any input problem that's safe to show verbatim to the
    person uploading: the LLM reply can't be parsed into the candidate.yaml
    shape, OR (docx_bytes_to_text() below) the uploaded file can't be read
    as a .docx, or has no extractable text."""


def _iter_block_items(doc):
    """Yields each top-level paragraph/table child of a docx.Document's body,
    IN DOCUMENT ORDER -- `doc.paragraphs` alone only sees top-level
    paragraphs and silently skips anything inside a table. A resume is the
    document type most likely to be table-laid-out (two-column templates,
    including several of Word's own built-ins), so a reader that only
    walks .paragraphs can drop almost the entire document while still
    returning SOME text -- e.g. a one-line heading above a 3-row table
    holding the real contact/experience/education content -- which looks
    like success, not failure. This is the standard python-docx recipe for
    document-order iteration (its own FAQ: "Iterating through tables and
    paragraphs in document order")."""
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    for child in doc.element.body.iterchildren():
        if child.tag == qn("w:p"):
            yield Paragraph(child, doc)
        elif child.tag == qn("w:tbl"):
            yield Table(child, doc)


def _block_text_lines(block) -> list[str]:
    """Non-blank text lines from one block item. A table has no single
    "text" -- flattened cell by cell, row by row, which is the right shape
    for a resume table (each cell is usually one field or one bullet).

    A merged cell (horizontal OR vertical) is NOT a separate object per
    grid position it spans -- `row.cells` returns the SAME cell once per
    position, so a naive walk emits a horizontally-merged section header
    N times (noise) and interleaves a vertically-merged label between
    every value in the column next to it (data corruption: a date column
    merged alongside several role rows scrambles date/role adjacency in
    the text handed to draft_candidate_from_text, which the "extract ONLY
    stated facts" LLM prompt then treats as a real fact). Deduped on the
    cell's underlying XML element (`cell._tc`), which keeps a reference
    alive -- NOT on `id(cell._tc)`: `cell._tc` constructs a fresh Python
    wrapper each access, so CPython can recycle that id() after the
    wrapper is garbage-collected and silently collide with (and drop) an
    unrelated later cell. Recurses into any table nested inside a cell for
    the same reason -- a table-within-a-cell is the same silent-partial-loss
    shape one level deeper."""
    from docx.table import Table
    if isinstance(block, Table):
        lines, seen = [], set()
        for row in block.rows:
            for cell in row.cells:
                if cell._tc in seen:
                    continue
                seen.add(cell._tc)
                lines += [p.text.strip() for p in cell.paragraphs if p.text.strip()]
                for nested_table in cell.tables:
                    lines += _block_text_lines(nested_table)
        return lines
    return [block.text.strip()] if block.text.strip() else []


def docx_bytes_to_text(data: bytes) -> str:
    """Plain text from an in-memory .docx file -- an uploaded resume or
    cover letter arrives from /settings/candidate as uploaded bytes, never
    written to disk, so this takes bytes rather than a Path. Walks the
    document in order via _iter_block_items(), including tables -- NOT the
    same approach as generator.example_letter_text()'s plain `doc.paragraphs`
    join for Solliciteren/Motivatie.docx, which is flowing prose (a cover
    letter), not the tabular layout a resume typically has; kept as its own
    function since the two inputs' shape and failure handling genuinely
    differ (a missing style-example file there is normal and silent; a
    user explicitly chose this file, so failure here must be loud).

    Known limitation: headers and footers are NOT read (some resume
    templates put name/contact info there) -- a deliberate choice, since
    footers are mostly page-number noise and this only matters for
    personal.email/personal.phone, neither of which is required for a
    valid import (only personal.name is). A paragraph wrapped in a
    content control (w:sdt) is also skipped -- the same blind spot
    `doc.paragraphs` itself has, not something this function introduces;
    a document built entirely from content controls still fails loudly
    (CandidateImportError), never silently."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"docx_bytes_to_text() expects bytes, got {type(data).__name__}")
    import docx
    try:
        doc = docx.Document(io.BytesIO(data))
    except Exception as e:  # noqa: BLE001 - python-docx's own exception types
        # aren't part of its public API; any failure here means "this isn't
        # a valid .docx", which is the one thing worth telling the user.
        # (The `import docx` above is OUTSIDE this try -- a missing
        # python-docx dependency must surface as ImportError, not get
        # misreported as "not a valid .docx".)
        raise CandidateImportError(
            f"Could not read the uploaded file as a .docx document: {e}") from e
    lines = [line for block in _iter_block_items(doc) for line in _block_text_lines(block)]
    text = "\n".join(lines)
    if not text:
        raise CandidateImportError(
            "No text could be extracted from the uploaded file -- it may be empty, "
            "image-only, or not actually a .docx.")
    return text


def _parse_json_reply(reply: str) -> dict:
    text = (reply or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text[:4].lower() == "json":
            text = text[4:]
        text = text.strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise CandidateImportError(f"Import reply is not valid JSON: {e}") from e
    if not isinstance(data, dict):
        raise CandidateImportError("Import reply must be a JSON object.")
    return data


def _require_list_of_dicts(data: dict, key: str) -> list:
    value = data.get(key) or []
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise CandidateImportError(f"{key} must be a list of objects.")
    return value


def validate_shape(data: dict) -> None:
    """Raises CandidateImportError for anything that would either make a
    later bullet-id lookup ambiguous (duplicate ids -- the entire point of
    giving bullets ids) or crash/misrender at .docx render time (wrong
    field types, a bullet with no usable text in either language).

    Public (not `_`-prefixed) because it has two callers with different
    inputs: draft_candidate_from_text() below, on an LLM reply already
    parsed from JSON, and webapp.py's /settings/candidate/save route, on
    YAML the user hand-edited in the review textarea -- the same shape
    checks must apply to both, since a user edit can introduce exactly
    the same problems (a duplicate id, a bullet with no text) an LLM
    reply can."""
    missing = [k for k in REQUIRED_TOP_LEVEL if k not in data]
    if missing:
        raise CandidateImportError(f"Import reply is missing required keys: {', '.join(missing)}")
    if not isinstance(data.get("personal"), dict) or not data["personal"].get("name"):
        raise CandidateImportError("Import reply is missing personal.name.")

    experience = _require_list_of_dicts(data, "experience")
    education = _require_list_of_dicts(data, "education")
    _require_list_of_dicts(data, "skills")
    _require_list_of_dicts(data, "languages")

    role_ids = []
    for i, role in enumerate(experience):
        role_id = _require_string_id(role.get("id"), f"experience[{i}]")
        role_ids.append(role_id)

        bullets = role.get("bullets") or []
        if not isinstance(bullets, list) or any(not isinstance(b, dict) for b in bullets):
            raise CandidateImportError(f"experience[{i}].bullets must be a list of objects.")
        bullet_ids = []
        for j, bullet in enumerate(bullets):
            bullet_id = _require_string_id(bullet.get("id"), f"experience[{i}].bullets[{j}]")
            if not (bullet.get("nl") or bullet.get("en")):
                raise CandidateImportError(
                    f"experience[{i}].bullets[{j}] (id={bullet_id!r}) has no nl or en text.")
            bullet_ids.append(bullet_id)
        _check_no_duplicates(bullet_ids, f"experience[{i}].bullets")

    _check_no_duplicates(role_ids, "experience")

    edu_ids = []
    for i, edu in enumerate(education):
        edu_ids.append(_require_string_id(edu.get("id"), f"education[{i}]"))
    _check_no_duplicates(edu_ids, "education")


def _require_string_id(id_value, where: str) -> str:
    """An id must be a string (the schema calls for a short lowercase
    slug) -- enforced here, at the one place every id enters validation,
    rather than left for `_check_no_duplicates`'s `in seen` to discover.
    An unhashable id (a hand-edited YAML list or dict where a slug
    belongs, e.g. `id: [oops]`) would otherwise raise a bare, uncaught
    TypeError there instead of the CandidateImportError every OTHER shape
    problem raises -- on the /settings/candidate/save route that TypeError
    escapes as an unhandled 500 and loses the user's edit, exactly the
    failure mode that route's own docstring promises can't happen."""
    if not id_value:
        raise CandidateImportError(f"{where} is missing an id.")
    if not isinstance(id_value, str):
        raise CandidateImportError(
            f"{where}.id must be a string, got {type(id_value).__name__}: {id_value!r}.")
    return id_value


def _check_no_duplicates(ids: list, where: str) -> None:
    seen = set()
    for id_ in ids:
        if id_ in seen:
            raise CandidateImportError(f"Duplicate id {id_!r} in {where}.")
        seen.add(id_)


def draft_candidate_from_text(cv_text: str, caller: Callable[[str, str], str]) -> dict:
    """Call `caller(system, user) -> str` and parse the reply into a
    candidate.yaml-shaped dict. Raises CandidateImportError if the reply isn't
    valid JSON or is missing a required field -- never returns a partial/guessed
    structure silently."""
    user = f"CV TEXT:\n{cv_text.strip()}\n\nConvert this to the JSON schema now."
    reply = caller(IMPORT_SYSTEM, user)
    data = _parse_json_reply(reply)
    validate_shape(data)
    return data


def write_candidate_draft(data: dict, path: Path) -> Path:
    """Write the draft for manual review. Refuses to write to
    config/candidate.yaml itself -- the rename/copy from a reviewed draft is
    a deliberate manual step, not something this function should do even if
    asked to via --out, since an unreviewed LLM draft would otherwise
    silently overwrite the user's real (git-ignored, unrecoverable) facts
    file with no backup."""
    from .generator import CANDIDATE_PATH
    if path.resolve() == CANDIDATE_PATH.resolve():
        raise CandidateImportError(
            f"Refusing to write the draft directly to {CANDIDATE_PATH} -- "
            "write it to a different path, review it, then copy it over yourself.")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=100),
        encoding="utf-8",
    )
    return path
