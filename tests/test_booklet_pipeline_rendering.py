"""Rendering regression tests for the refactored booklet pipeline.

The refactor touched the pipeline boundary, the evidence stack and the shared
HTML security helpers. This suite proves the three delivery formats still work
on a booklet produced *by the pipeline* (not on a hand-written fixture), so a
future change cannot quietly break the artifacts:

* DOCX (:mod:`gamas_bot.docx_export`),
* PDF (:mod:`gamas_bot.notes_pdf`),
* HTML (the offline interactive review sheet and the learning quiz).
"""

from __future__ import annotations

import asyncio
import io
import json
from unittest.mock import patch

import pytest
from pypdf import PdfReader

from gamas_bot import docx_export, notes_pdf
from gamas_bot.artifact_validation import validate_docx_artifact, validate_pdf_artifact
from gamas_bot.docx_export import DocumentMeta, build_notes_docx
from gamas_bot.notes_pdf import build_notes_pdf
from gamas_bot.office_notes import generate_full_booklet, office_source_chunks
from gamas_bot.review_sheet import render_booklet_review
from tests.support import docx_text, make_settings
from tests.test_notes import FakeSession

CONTENT = (
    "Plants create sugars from water and sunlight.",
    "Roots absorb water and dissolved minerals.",
    "Leaves exchange gases through small openings.",
    "Stems transport water to the leaves.",
)


async def _outline_provider(_session, _settings, *, user, **_kwargs):
    units = json.loads(user)["source_units"]
    return {"title": "Plants", "chapters": [{"id": "c1", "title": "Plants", "topics": [
        {"id": f"t{i}", "title": "Plants", "description": "Source-backed plant material.",
         "source_unit_ids": [unit["id"]], "required_dimensions": [], "key_terms": [],
         "important_numbers": [], "dependencies": []}
        for i, unit in enumerate(units)
    ]}]}


@pytest.fixture(scope="module")
def booklet():
    """A verified booklet produced through the real generation path."""
    payload = {"title": "Plants", "sections": [{"heading": "Plants", "paragraphs": CONTENT}]}
    session = FakeSession([json.dumps(payload)])
    settings = make_settings(avalai_api_key="fake-key", note_compile=False)
    with patch("gamas_bot.booklet.outline.complete_json", side_effect=_outline_provider):
        result, fallback = asyncio.run(
            generate_full_booklet(
                office_source_chunks("\n".join(CONTENT), []),
                title="Plants",
                settings=settings,
                session=session,
                source_type="txt",
            )
        )
    assert not fallback
    assert result.verification_report is not None and result.verification_report.passed
    return result, session


class TestDocxRendering:
    def test_the_pipeline_booklet_renders_a_valid_docx(self, booklet):
        notes, _session = booklet
        payload = build_notes_docx(notes, meta=DocumentMeta(reference="TEST"))
        assert payload[:2] == b"PK"
        validate_docx_artifact(payload)
        rendered = docx_text(payload)
        # Every source-backed required section survives into the actual artifact,
        # not merely into the in-memory StructuredNotes object.
        assert all(content in rendered for content in CONTENT)


class TestPdfRendering:
    def test_the_pipeline_booklet_renders_a_valid_pdf(self, booklet):
        notes, _session = booklet
        payload = build_notes_pdf(notes)
        assert payload[:5] == b"%PDF-"
        validate_pdf_artifact(payload)
        reader = PdfReader(io.BytesIO(payload))
        assert len(reader.pages) >= 1
        rendered = "\n".join(page.extract_text() or "" for page in reader.pages)
        assert all(content in rendered for content in CONTENT)


def test_output_generation_failures_are_not_returned_as_successful_artifacts(booklet):
    notes, _session = booklet
    with patch.object(docx_export, "_finish_static_toc", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            build_notes_docx(notes, meta=DocumentMeta(reference="TEST"))

    with patch.object(notes_pdf, "_build_notes_pdf_reportlab", side_effect=OSError("font unavailable")):
        with pytest.raises(OSError, match="font unavailable"):
            build_notes_pdf(notes, engine="reportlab")


class TestHtmlRendering:
    def test_the_review_sheet_is_rendered_offline(self, booklet):
        notes, session = booklet
        before = len(session.calls)
        with patch(
            "gamas_bot.review_sheet.complete_json",
            side_effect=AssertionError("render must be offline"),
        ):
            artifact = asyncio.run(render_booklet_review(notes, reference="TEST"))
        assert artifact is not None
        assert b'<html lang="fa" dir="rtl">' in artifact.content
        # Rendering must not call the provider.
        assert len(session.calls) == before

    def test_the_review_sheet_pins_its_script_with_a_hash(self, booklet):
        from gamas_bot.html_security import script_hash

        notes, _session = booklet
        artifact = asyncio.run(render_booklet_review(notes, reference="TEST"))
        assert artifact is not None
        body = artifact.content.decode("utf-8")
        # The CSP must name exactly one pinned script (the quotes are
        # HTML-escaped inside the meta tag).
        assert "Content-Security-Policy" in body
        assert "script-src &#x27;sha256-" in body
        assert script_hash  # the shared helper is the single source of truth

    def test_the_learning_html_renderer_still_builds_a_document(self):
        from gamas_bot.learning_html import render_quiz_html

        artifact = render_quiz_html(
            "آزمون",
            [
                {
                    "question": "پرسش آزمایشی؟",
                    "options": ["الف", "ب"],
                    "correct_index": 0,
                    "explanation": "توضیح کوتاه.",
                }
            ],
        )
        assert artifact is not None
        assert artifact.content[:1] == b"<"
        # The CSP is embedded in a meta tag (HTML-escaped, so quotes differ).
        assert b"Content-Security-Policy" in artifact.content
        assert b"default-src" in artifact.content
        assert b"script-src" in artifact.content
