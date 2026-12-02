"""The canonical render-boundary finalization entry point.

The job layer must not re-implement booklet normalization, evidence gating or
final acceptance; it delegates those decisions to
:func:`gamas_bot.booklet.pipeline.finalize` and only maps the result to job
metadata and user-facing delivery behavior.
"""

from __future__ import annotations

from unittest.mock import patch

from gamas_bot.booklet.pipeline import FinalizedBooklet, finalize
from gamas_bot.document_model import NormalizedDocument
from gamas_bot.notes import (
    NoteSection,
    StructuredNotes,
    ensure_structured_booklet,
)
from tests.support import make_settings


def _valid_notes() -> StructuredNotes:
    return StructuredNotes(
        title="فیزیولوژی قلب",
        summary="خلاصهٔ درس",
        sections=(
            NoteSection(
                heading="قلب",
                paragraphs=("قلب خون را به اندام‌ها می‌رساند.",),
            ),
        ),
        final_review=("قلب خون را به اندام‌ها می‌رساند.",),
    )


def test_finalize_returns_normalized_notes_and_quality_state() -> None:
    notes = _valid_notes()
    source = "قلب خون را به اندام‌ها می‌رساند."
    normalized = ensure_structured_booklet(notes, source)

    result = finalize(notes, source, settings=make_settings())

    assert isinstance(result, FinalizedBooklet)
    assert result.notes == normalized
    assert result.failure is None
    assert result.quality_state == "VERIFIED"


def test_finalize_withholds_structurally_invalid_booklet() -> None:
    result = finalize(StructuredNotes(title="", sections=()), "")

    assert result.notes is None
    assert result.failure == "structure"
    assert result.quality_state is None


def test_finalize_runs_the_strict_source_gate_when_available() -> None:
    source = "قلب خون را به اندام‌ها می‌رساند."
    settings = make_settings(note_strict_grounding=True)
    notes = _valid_notes()
    assert notes.verification_report is None

    with (
        patch("gamas_bot.notes.gate_notes", return_value=(notes, object())) as gate,
        patch(
            "gamas_bot.notes.enforce_final_acceptance", return_value=notes
        ) as acceptance,
    ):
        result = finalize(notes, source, settings=settings, mode="full")

    gate.assert_called_once()
    acceptance.assert_called_once()
    assert result.notes == notes
    assert result.failure is None


def test_finalize_skips_the_source_gate_when_source_is_missing() -> None:
    settings = make_settings(note_strict_grounding=True)
    notes = _valid_notes()

    with (
        patch("gamas_bot.notes.gate_notes") as gate,
        patch("gamas_bot.notes.enforce_final_acceptance") as acceptance,
    ):
        result = finalize(notes, "   ", settings=settings)

    gate.assert_not_called()
    acceptance.assert_not_called()
    assert result.notes is not None
    assert result.failure is None


def test_finalize_accepts_a_normalized_document_source() -> None:
    document = NormalizedDocument.from_source_text(
        "قلب خون را به اندام‌ها می‌رساند.", source_type="txt"
    )
    result = finalize(_valid_notes(), document.text, settings=make_settings())

    assert result.notes is not None
    assert result.failure is None
