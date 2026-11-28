"""Offline tests for the candidate.yaml import helper (issue #9): a fixed fake
LLM reply, never a live call, matching the acceptance criteria
("tested against a fixture, not a live LLM call")."""
import io
import json
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import docx
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import import_candidate  # noqa: E402  -- root-level CLI script
from jobtracker.candidate_import import (  # noqa: E402
    CandidateImportError,
    docx_bytes_to_text,
    draft_candidate_from_text,
    write_candidate_draft,
)

FIXTURE_CV_TEXT = (
    "Alex Example\n"
    "alex.example@example.com | +31 6 00000000\n\n"
    "EXPERIENCE\n"
    "Software Developer, Example Corp, 2023 - present\n"
    "- Built and maintained Python data pipelines processing thousands of records daily.\n\n"
    "EDUCATION\n"
    "BSc Computer Science, Example University, 2018 - 2022\n"
)

FIXTURE_REPLY = json.dumps({
    "personal": {"name": "Alex Example", "address": "Utrecht, NL",
                "email": "alex.example@example.com", "phone": "+31 6 00000000"},
    "experience": [{
        "id": "examplecorp", "title": "Software Ontwikkelaar", "title_en": "Software Developer",
        "company": "Example Corp", "period": "2023 - heden", "period_en": "2023 - present",
        "bullets": [{
            "id": "examplecorp-pipelines", "tags": ["python", "data"],
            "nl": "Bouwde en onderhield Python-datapipelines.",
            "en": "Built and maintained Python data pipelines.",
        }],
    }],
    "education": [{
        "id": "example-university", "degree": "BSc Informatica", "degree_en": "BSc Computer Science",
        "school": "Example University", "school_en": "Example University",
        "period": "2018 - 2022", "period_en": "2018 - 2022",
    }],
    "skills": [{"name": "Python", "level": "Uitgebreid", "level_en": "Extensive", "tags": ["python"]}],
    "languages": [{"name": "Engels", "name_en": "English", "level": "Vloeiend", "level_en": "Fluent"}],
    "highlights": [],
})


def _build_docx_bytes(paragraphs) -> bytes:
    doc = docx.Document()
    for text in paragraphs:
        doc.add_paragraph(text)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _build_docx_bytes_with_table(heading: str, table_rows) -> bytes:
    """A heading paragraph followed by a table -- the layout a two-column
    resume template typically uses, which `doc.paragraphs` alone cannot
    see into (it only walks top-level paragraphs, never table cells)."""
    doc = docx.Document()
    doc.add_paragraph(heading)
    table = doc.add_table(rows=len(table_rows), cols=len(table_rows[0]))
    for row_idx, row_values in enumerate(table_rows):
        for col_idx, value in enumerate(row_values):
            table.cell(row_idx, col_idx).text = value
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# docx_bytes_to_text: the /settings/candidate upload path's input prep       #
# --------------------------------------------------------------------------- #
def test_docx_bytes_to_text_extracts_paragraphs():
    data = _build_docx_bytes(["Alex Example", "", "Software Developer, Example Corp"])
    text = docx_bytes_to_text(data)
    assert "Alex Example" in text
    assert "Software Developer, Example Corp" in text
    print("PASS test_docx_bytes_to_text_extracts_paragraphs")


def test_docx_bytes_to_text_skips_blank_paragraphs():
    data = _build_docx_bytes(["First line.", "   ", "", "Second line."])
    text = docx_bytes_to_text(data)
    lines = text.split("\n")
    assert lines == ["First line.", "Second line."]
    print("PASS test_docx_bytes_to_text_skips_blank_paragraphs")


def test_docx_bytes_to_text_strips_padded_whitespace():
    # Pins the per-line .strip() specifically -- a test that only checks
    # blank lines are skipped would still pass if the strip were removed.
    data = _build_docx_bytes(["  Padded line  ", "Unpadded line"])
    text = docx_bytes_to_text(data)
    assert text.split("\n") == ["Padded line", "Unpadded line"]
    print("PASS test_docx_bytes_to_text_strips_padded_whitespace")


def test_docx_bytes_to_text_reads_table_content():
    # The layout risk this function exists to handle: a table-based resume
    # (two-column templates, including several of Word's own built-ins)
    # must not collapse to just the heading above the table.
    data = _build_docx_bytes_with_table(
        "Curriculum Vitae",
        [["Name", "Alex Example"],
         ["Role", "Software Developer, Example Corp"],
         ["Education", "BSc Computer Science"]])
    text = docx_bytes_to_text(data)
    assert "Curriculum Vitae" in text
    assert "Alex Example" in text
    assert "Software Developer, Example Corp" in text
    assert "BSc Computer Science" in text
    print("PASS test_docx_bytes_to_text_reads_table_content")


def test_docx_bytes_to_text_dedupes_horizontally_merged_cells():
    # row.cells returns the SAME cell object once per grid position it
    # spans -- a full-width section header (the most common merge in a
    # resume template) must not be emitted once per column it spans.
    doc = docx.Document()
    table = doc.add_table(rows=2, cols=3)
    header = table.cell(0, 0).merge(table.cell(0, 1)).merge(table.cell(0, 2))
    header.text = "WORK EXPERIENCE"
    table.cell(1, 0).text = "2019"
    table.cell(1, 1).text = "Developer"
    table.cell(1, 2).text = "Example Corp"
    buf = io.BytesIO()
    doc.save(buf)
    text = docx_bytes_to_text(buf.getvalue())
    assert text.count("WORK EXPERIENCE") == 1, text
    assert "2019" in text and "Developer" in text and "Example Corp" in text
    print("PASS test_docx_bytes_to_text_dedupes_horizontally_merged_cells")


def test_docx_bytes_to_text_dedupes_vertically_merged_cells():
    # A vertically-merged label column (e.g. a date or category spanning
    # several role rows) must not get interleaved between every value in
    # the adjacent column -- that scrambles which value belongs to which
    # row in the text handed to the LLM, which is worse than the
    # horizontal case: it looks like a real (wrong) fact, not just noise.
    doc = docx.Document()
    table = doc.add_table(rows=3, cols=2)
    label = table.cell(0, 0).merge(table.cell(1, 0)).merge(table.cell(2, 0))
    label.text = "SKILLS"
    table.cell(0, 1).text = "Python"
    table.cell(1, 1).text = "FastAPI"
    table.cell(2, 1).text = "SQL"
    buf = io.BytesIO()
    doc.save(buf)
    text = docx_bytes_to_text(buf.getvalue())
    assert text.split("\n") == ["SKILLS", "Python", "FastAPI", "SQL"], text
    print("PASS test_docx_bytes_to_text_dedupes_vertically_merged_cells")


def test_docx_bytes_to_text_reads_nested_tables():
    # A table nested inside a cell is the same silent-partial-loss shape
    # as the original top-level bug, one level deeper.
    doc = docx.Document()
    outer = doc.add_table(rows=1, cols=1)
    outer.cell(0, 0).text = "OUTER"
    nested = outer.cell(0, 0).add_table(rows=1, cols=1)
    nested.cell(0, 0).text = "NESTED VALUE"
    buf = io.BytesIO()
    doc.save(buf)
    text = docx_bytes_to_text(buf.getvalue())
    assert "OUTER" in text and "NESTED VALUE" in text
    print("PASS test_docx_bytes_to_text_reads_nested_tables")


def test_docx_bytes_to_text_rejects_non_docx_bytes():
    try:
        docx_bytes_to_text(b"this is not a docx file at all")
    except CandidateImportError as e:
        # Pinned to the specific branch, not just ".docx" -- the OTHER
        # error message (empty document) also ends in "not actually a
        # .docx.", so asserting on that substring alone doesn't actually
        # confirm this is the "couldn't read it at all" branch.
        assert "Could not read" in str(e)
    else:
        raise AssertionError("expected CandidateImportError")
    print("PASS test_docx_bytes_to_text_rejects_non_docx_bytes")


def test_docx_bytes_to_text_rejects_non_bytes_input():
    # A caller bug (e.g. passing the str a file.read() in text mode would
    # give, instead of bytes) must raise TypeError directly -- not get
    # caught by the broad except and misreported as the user's fault.
    try:
        docx_bytes_to_text("not bytes")
    except TypeError:
        pass
    else:
        raise AssertionError("expected TypeError")
    print("PASS test_docx_bytes_to_text_rejects_non_bytes_input")


def test_docx_bytes_to_text_rejects_empty_document():
    # A real .docx with only blank/whitespace paragraphs (e.g. a template
    # the user forgot to fill in, or a scanned/image-only document opened
    # and re-saved as .docx) must not silently send an empty CV to the LLM.
    data = _build_docx_bytes(["", "   ", "\t"])
    try:
        docx_bytes_to_text(data)
    except CandidateImportError as e:
        assert "No text could be extracted" in str(e)
    else:
        raise AssertionError("expected CandidateImportError")
    print("PASS test_docx_bytes_to_text_rejects_empty_document")


def _fixed_caller(system, user):
    return FIXTURE_REPLY


def test_draft_candidate_from_text_parses_valid_reply():
    data = draft_candidate_from_text(FIXTURE_CV_TEXT, _fixed_caller)
    assert data["personal"]["name"] == "Alex Example"
    assert data["experience"][0]["id"] == "examplecorp"
    assert data["experience"][0]["bullets"][0]["id"] == "examplecorp-pipelines"
    print("PASS test_draft_candidate_from_text_parses_valid_reply")


def test_draft_candidate_from_text_tolerates_markdown_fence():
    fenced = f"```json\n{FIXTURE_REPLY}\n```"
    data = draft_candidate_from_text(FIXTURE_CV_TEXT, lambda s, u: fenced)
    assert data["personal"]["name"] == "Alex Example"
    print("PASS test_draft_candidate_from_text_tolerates_markdown_fence")


def test_draft_candidate_from_text_rejects_invalid_json():
    try:
        draft_candidate_from_text(FIXTURE_CV_TEXT, lambda s, u: "not json at all")
    except CandidateImportError:
        pass
    else:
        raise AssertionError("expected CandidateImportError")
    print("PASS test_draft_candidate_from_text_rejects_invalid_json")


def test_draft_candidate_from_text_rejects_missing_top_level_key():
    bad = json.loads(FIXTURE_REPLY)
    del bad["education"]

    try:
        draft_candidate_from_text(FIXTURE_CV_TEXT, lambda s, u: json.dumps(bad))
    except CandidateImportError as e:
        assert "education" in str(e)
    else:
        raise AssertionError("expected CandidateImportError")
    print("PASS test_draft_candidate_from_text_rejects_missing_top_level_key")


def test_draft_candidate_from_text_rejects_experience_without_id():
    bad = json.loads(FIXTURE_REPLY)
    del bad["experience"][0]["id"]

    try:
        draft_candidate_from_text(FIXTURE_CV_TEXT, lambda s, u: json.dumps(bad))
    except CandidateImportError as e:
        assert "experience[0]" in str(e)
    else:
        raise AssertionError("expected CandidateImportError")
    print("PASS test_draft_candidate_from_text_rejects_experience_without_id")


def test_draft_candidate_from_text_rejects_bullet_without_id():
    bad = json.loads(FIXTURE_REPLY)
    del bad["experience"][0]["bullets"][0]["id"]

    try:
        draft_candidate_from_text(FIXTURE_CV_TEXT, lambda s, u: json.dumps(bad))
    except CandidateImportError as e:
        assert "bullets[0]" in str(e)
    else:
        raise AssertionError("expected CandidateImportError")
    print("PASS test_draft_candidate_from_text_rejects_bullet_without_id")


def test_draft_candidate_from_text_rejects_duplicate_experience_ids():
    bad = json.loads(FIXTURE_REPLY)
    bad["experience"].append(dict(bad["experience"][0]))  # same id, duplicated

    try:
        draft_candidate_from_text(FIXTURE_CV_TEXT, lambda s, u: json.dumps(bad))
    except CandidateImportError as e:
        assert "Duplicate id" in str(e) and "examplecorp" in str(e)
    else:
        raise AssertionError("expected CandidateImportError")
    print("PASS test_draft_candidate_from_text_rejects_duplicate_experience_ids")


def test_draft_candidate_from_text_rejects_duplicate_bullet_ids():
    bad = json.loads(FIXTURE_REPLY)
    bad["experience"][0]["bullets"].append(dict(bad["experience"][0]["bullets"][0]))

    try:
        draft_candidate_from_text(FIXTURE_CV_TEXT, lambda s, u: json.dumps(bad))
    except CandidateImportError as e:
        assert "Duplicate id" in str(e)
    else:
        raise AssertionError("expected CandidateImportError")
    print("PASS test_draft_candidate_from_text_rejects_duplicate_bullet_ids")


def test_draft_candidate_from_text_rejects_bullet_with_no_text():
    bad = json.loads(FIXTURE_REPLY)
    bad["experience"][0]["bullets"][0]["nl"] = ""
    bad["experience"][0]["bullets"][0]["en"] = ""

    try:
        draft_candidate_from_text(FIXTURE_CV_TEXT, lambda s, u: json.dumps(bad))
    except CandidateImportError as e:
        assert "no nl or en text" in str(e)
    else:
        raise AssertionError("expected CandidateImportError")
    print("PASS test_draft_candidate_from_text_rejects_bullet_with_no_text")


def test_draft_candidate_from_text_rejects_non_list_skills():
    # A model replying with skills as a bare string (e.g. "Python, SQL")
    # instead of a list of {name: ...} objects must be caught here, not
    # crash much later in cv_render_context.
    bad = json.loads(FIXTURE_REPLY)
    bad["skills"] = "Python, SQL"

    try:
        draft_candidate_from_text(FIXTURE_CV_TEXT, lambda s, u: json.dumps(bad))
    except CandidateImportError as e:
        assert "skills" in str(e)
    else:
        raise AssertionError("expected CandidateImportError")
    print("PASS test_draft_candidate_from_text_rejects_non_list_skills")


def test_write_candidate_draft_refuses_to_overwrite_real_candidate_yaml():
    from jobtracker.generator import CANDIDATE_PATH
    data = draft_candidate_from_text(FIXTURE_CV_TEXT, _fixed_caller)
    try:
        write_candidate_draft(data, CANDIDATE_PATH)
    except CandidateImportError as e:
        assert "Refusing" in str(e)
    else:
        raise AssertionError("expected CandidateImportError")
    print("PASS test_write_candidate_draft_refuses_to_overwrite_real_candidate_yaml")


def test_write_candidate_draft_roundtrips_as_yaml():
    tmp = Path(tempfile.mkdtemp(prefix="jt_import_"))
    try:
        data = draft_candidate_from_text(FIXTURE_CV_TEXT, _fixed_caller)
        out_path = write_candidate_draft(data, tmp / "candidate.draft.yaml")
        assert out_path.exists()
        reloaded = yaml.safe_load(out_path.read_text(encoding="utf-8"))
        assert reloaded == data
        print("PASS test_write_candidate_draft_roundtrips_as_yaml")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- #
# CLI entry point (import_candidate.py), LLM call mocked -- no live network   #
# --------------------------------------------------------------------------- #
def test_cli_writes_draft_with_mocked_caller():
    tmp = Path(tempfile.mkdtemp(prefix="jt_import_cli_"))
    try:
        cv_file = tmp / "cv.txt"
        cv_file.write_text(FIXTURE_CV_TEXT, encoding="utf-8")
        out_file = tmp / "candidate.draft.yaml"

        with patch.object(import_candidate, "make_caller", lambda **kwargs: _fixed_caller), \
             patch.object(import_candidate, "load_env", lambda: None):
            code = import_candidate.main([str(cv_file), "--out", str(out_file)])
        assert code == 0
        assert out_file.exists()
        data = yaml.safe_load(out_file.read_text(encoding="utf-8"))
        assert data["personal"]["name"] == "Alex Example"
        print("PASS test_cli_writes_draft_with_mocked_caller")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cli_exits_nonzero_when_no_backend_available():
    tmp = Path(tempfile.mkdtemp(prefix="jt_import_cli_"))
    try:
        cv_file = tmp / "cv.txt"
        cv_file.write_text(FIXTURE_CV_TEXT, encoding="utf-8")

        with patch.object(import_candidate, "make_caller", lambda **kwargs: None), \
             patch.object(import_candidate, "load_env", lambda: None):
            code = import_candidate.main([str(cv_file)])
        assert code == 1
        print("PASS test_cli_exits_nonzero_when_no_backend_available")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cli_exits_nonzero_for_missing_input_file():
    with patch.object(import_candidate, "load_env", lambda: None):
        code = import_candidate.main(["/no/such/file.txt"])
    assert code == 2
    print("PASS test_cli_exits_nonzero_for_missing_input_file")


if __name__ == "__main__":
    test_docx_bytes_to_text_extracts_paragraphs()
    test_docx_bytes_to_text_skips_blank_paragraphs()
    test_docx_bytes_to_text_strips_padded_whitespace()
    test_docx_bytes_to_text_reads_table_content()
    test_docx_bytes_to_text_dedupes_horizontally_merged_cells()
    test_docx_bytes_to_text_dedupes_vertically_merged_cells()
    test_docx_bytes_to_text_reads_nested_tables()
    test_docx_bytes_to_text_rejects_non_docx_bytes()
    test_docx_bytes_to_text_rejects_non_bytes_input()
    test_docx_bytes_to_text_rejects_empty_document()
    test_draft_candidate_from_text_parses_valid_reply()
    test_draft_candidate_from_text_tolerates_markdown_fence()
    test_draft_candidate_from_text_rejects_invalid_json()
    test_draft_candidate_from_text_rejects_missing_top_level_key()
    test_draft_candidate_from_text_rejects_experience_without_id()
    test_draft_candidate_from_text_rejects_bullet_without_id()
    test_draft_candidate_from_text_rejects_duplicate_experience_ids()
    test_draft_candidate_from_text_rejects_duplicate_bullet_ids()
    test_draft_candidate_from_text_rejects_bullet_with_no_text()
    test_draft_candidate_from_text_rejects_non_list_skills()
    test_write_candidate_draft_refuses_to_overwrite_real_candidate_yaml()
    test_write_candidate_draft_roundtrips_as_yaml()
    test_cli_writes_draft_with_mocked_caller()
    test_cli_exits_nonzero_when_no_backend_available()
    test_cli_exits_nonzero_for_missing_input_file()
    print("\nAll candidate_import tests passed.")
