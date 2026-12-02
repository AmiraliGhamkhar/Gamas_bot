"""End-to-end tests for the consolidated booklet verification and repair workflow.

Covers the 5-stage logical workflow:
  1. Structural Validation
  2. Range Coverage Validation
  3. Semantic/Detail Coverage Validation
  4. Targeted Repair (local, observable, bounded, non-repeating)
  5. Final Validation
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest

from gamas_bot import notes as n
from gamas_bot.booklet.coverage import SourceCoverageError
from gamas_bot.booklet.gate import structurally_valid_booklet
from gamas_bot.booklet.pipeline import PipelineTrace, generate
from gamas_bot.booklet.repair import (
    REPAIRABLE_ISSUE_CODES as REPAIR_MODULE_CODES,
    iterative_repair,
)
from gamas_bot.booklet.verification import diagnose
from gamas_bot.booklet_verification import (
    REPAIRABLE_ISSUE_CODES,
    verify_and_repair,
    verify_booklet,
)
from gamas_bot.config import Settings
from gamas_bot.document_model import NormalizedDocument, SourceRange, plan_from_document


from tests.support import make_settings


def _settings(*, strict: bool = True, fallback: bool = True, max_attempts: int = -1) -> Settings:
    return make_settings(
        note_strict_grounding=strict,
        note_quality_gate="repair",
        note_enable_deterministic_fallback=fallback,
        note_max_repair_attempts=max_attempts,
    )


def _two_topic_fixture() -> tuple[str, NormalizedDocument, object, n.StructuredNotes]:
    source = (
        "متفورمین داروی خط اول درمان دیابت نوع ۲ است و دوز معمول آن ۵۰۰ میلی‌گرم روزانه می‌باشد.\n\n"
        "سولفونیل‌اوره‌ها مانند گلی‌بنکلامید ترشح انسولین را افزایش می‌دهند و خطر افت قند خون دارند."
    )
    document = NormalizedDocument.from_source_text(source, source_type="audio", kind="transcript")
    plan = plan_from_document(document)
    topic = plan.topics[0]
    section_1 = n.NoteSection(
        heading=topic.title,
        paragraphs=(
            "متفورمین داروی خط اول درمان دیابت نوع ۲ است و دوز معمول آن ۵۰۰ میلی‌گرم روزانه می‌باشد.",
            "سولفونیل‌اوره‌ها مانند گلی‌بنکلامید ترشح انسولین را افزایش می‌دهند و خطر افت قند خون دارند.",
        ),
        section_id=f"sec:{topic.id}",
        topic_id=topic.id,
        parent_topic_id=topic.parent_id,
        source_block_ids=tuple(topic.unit_ids),
    )
    notes = n.StructuredNotes(
        title="داروشناسی دیابت نوع ۲",
        sections=(section_1,),
        final_review=("متفورمین داروی خط اول دیابت نوع ۲ با دوز ۵۰۰ میلی‌گرم است.",),
        input_ranges=(SourceRange(0, len(source), tuple(topic.unit_ids)),),
    )
    return source, document, plan, notes


class _DummyWriter:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.session = None
        self.semaphore = asyncio.Semaphore(1)
        self.mode = "full"


def test_repairable_issue_codes_single_source_of_truth() -> None:
    assert REPAIR_MODULE_CODES == REPAIRABLE_ISSUE_CODES


def test_valid_booklet_passes_all_stages() -> None:
    source, document, plan, notes = _two_topic_fixture()
    assert structurally_valid_booklet(notes)
    report = verify_booklet(notes, document, plan, strict=True)
    assert report.passed
    assert report.repair_attempts == ()
    answer = diagnose(notes, document, plan, source_text=source, report=report)
    assert answer.passed
    assert answer.source_processed
    assert answer.uncovered_ranges == []
    assert answer.repaired_sections == []


def test_structural_failure_detected() -> None:
    source, document, plan, notes = _two_topic_fixture()
    broken = replace(notes, title="", sections=())
    assert not structurally_valid_booklet(broken)
    report = verify_booklet(broken, document, plan, strict=True)
    assert not report.passed
    codes = {issue.code for issue in report.issues}
    assert "missing_title" in codes
    assert "empty_booklet" in codes


def test_missing_range_coverage_fails_explicitly() -> None:
    source, document, plan, notes = _two_topic_fixture()
    truncated_ranges = replace(notes, input_ranges=(SourceRange(0, 20, notes.sections[0].source_block_ids),))

    async def fake_structure(*args, **kwargs):
        return truncated_ranges

    trace = PipelineTrace()
    with pytest.raises(SourceCoverageError):
        asyncio.run(
            generate(
                source,
                _settings(),
                None,  # type: ignore[arg-type]
                trace=trace,
                structure_transcript_fn=fake_structure,
            )
        )
    assert trace.failure == "coverage:SourceCoverageError"


def test_missing_semantic_coverage_detected_independently() -> None:
    source, document, plan, notes = _two_topic_fixture()
    # Range coverage claims 100%, but the planned dosage detail (500 mg) is omitted.
    partial_section = replace(
        notes.sections[0],
        heading="درمان دیابت",
        paragraphs=("متفورمین داروی خط اول درمان دیابت نوع ۲ است.",),
    )
    partial_notes = replace(notes, sections=(partial_section,), final_review=("متفورمین داروی خط اول دیابت نوع ۲ است.",))
    answer = diagnose(partial_notes, document, plan, source_text=source)
    assert answer.source_processed  # Range coverage is complete
    assert answer.completeness is not None
    assert not answer.completeness.detail.complete


def test_local_repair_fixes_only_affected_section_and_is_observable() -> None:
    source, document, plan, notes = _two_topic_fixture()
    # Introduce a local factual error (wrong dose: 999 instead of 500)
    bad_section = replace(
        notes.sections[0],
        paragraphs=(
            "متفورمین داروی خط اول درمان دیابت نوع ۲ است و دوز معمول آن ۹۹۹ میلی‌گرم روزانه می‌باشد.",
            "سولفونیل‌اوره‌ها مانند گلی‌بنکلامید ترشح انسولین را افزایش می‌دهند و خطر افت قند خون دارند.",
        ),
    )
    draft = replace(notes, sections=(bad_section,))
    writer = _DummyWriter(_settings(strict=True, fallback=False))

    fixed_payload = {
        "sections": [
            {
                "heading": bad_section.heading,
                "paragraphs": [
                    "متفورمین داروی خط اول درمان دیابت نوع ۲ است و دوز معمول آن ۵۰۰ میلی‌گرم روزانه می‌باشد.",
                    "سولفونیل‌اوره‌ها مانند گلی‌بنکلامید ترشح انسولین را افزایش می‌دهند و خطر افت قند خون دارند.",
                ],
            }
        ]
    }

    with patch.object(n, "complete_json", new=AsyncMock(return_value=fixed_payload)):
        result = asyncio.run(verify_and_repair(draft, document, plan, writer, max_repair_rounds=2))

    assert result.verification_report is not None
    report = result.verification_report
    assert report.passed
    assert len(report.repair_attempts) == 1
    attempt = report.repair_attempts[0]
    assert attempt.status == "succeeded"
    assert attempt.round_index == 1
    assert attempt.target_kind == "section"
    assert report.repaired_targets == [bad_section.section_id]
    assert report.failed_repairs == []
    answer = diagnose(result, document, plan, source_text=source, report=report)
    assert bad_section.section_id in answer.repaired_sections


def test_failed_repair_is_observable_and_distinguished_from_success() -> None:
    source, document, plan, notes = _two_topic_fixture()
    bad_section = replace(
        notes.sections[0],
        paragraphs=(
            "متفورمین داروی خط اول درمان دیابت نوع ۲ است و دوز معمول آن ۹۹۹ میلی‌گرم روزانه می‌باشد.",
            "سولفونیل‌اوره‌ها مانند گلی‌بنکلامید ترشح انسولین را افزایش می‌دهند و خطر افت قند خون دارند.",
        ),
    )
    draft = replace(notes, sections=(bad_section,))
    writer = _DummyWriter(_settings(strict=True, fallback=True))

    # Provider returns invalid payload -> repair must fail observably
    with patch.object(n, "complete_json", new=AsyncMock(return_value={"sections": []})):
        result = asyncio.run(verify_and_repair(draft, document, plan, writer, max_repair_rounds=3))

    assert result.verification_report is not None
    report = result.verification_report
    assert len(report.repair_attempts) == 1
    assert report.repair_attempts[0].status == "failed"
    assert report.repair_attempts[0].reason == "invalid_payload"
    assert report.repaired_targets == []
    assert len(report.failed_repairs) == 1


def test_final_validation_failure_raises_when_fallback_disabled() -> None:
    source, document, plan, notes = _two_topic_fixture()
    # Fabricated number + fallback disabled + provider fails repair
    bad_section = replace(
        notes.sections[0],
        paragraphs=(
            "متفورمین داروی خط اول درمان دیابت نوع ۲ است و دوز معمول آن ۹۹۹ میلی‌گرم روزانه می‌باشد.",
        ),
    )
    draft = replace(notes, sections=(bad_section,))
    writer = _DummyWriter(_settings(strict=True, fallback=False))

    with patch.object(n, "complete_json", new=AsyncMock(return_value=None)):
        with pytest.raises((n.NoteQualityError, n.StructuringError)):
            asyncio.run(verify_and_repair(draft, document, plan, writer, max_repair_rounds=2))


def test_repeated_repair_prevention_and_single_loop_delegation() -> None:
    source, document, plan, notes = _two_topic_fixture()
    bad_section = replace(
        notes.sections[0],
        paragraphs=(
            "متفورمین داروی خط اول درمان دیابت نوع ۲ است و دوز معمول آن ۹۹۹ میلی‌گرم روزانه می‌باشد.",
            "سولفونیل‌اوره‌ها مانند گلی‌بنکلامید ترشح انسولین را افزایش می‌دهند و خطر افت قند خون دارند.",
        ),
    )
    draft = replace(notes, sections=(bad_section,))
    writer = _DummyWriter(_settings(strict=True, fallback=True))

    # Attach an initial failing report so iterative_repair triggers
    initial_report = verify_booklet(draft, document, plan, strict=True)
    draft_with_report = replace(draft, verification_report=initial_report)

    mock_complete = AsyncMock(return_value={"sections": []})
    with patch.object(n, "complete_json", new=mock_complete):
        result = asyncio.run(
            iterative_repair(
                draft_with_report,
                document,
                plan,
                writer,
                max_repair_rounds=4,
            )
        )

    # Even with max_repair_rounds=4, the failing target is only attempted ONCE
    # (no nested loop and no repeated retries on zero progress).
    assert mock_complete.await_count == 1
    assert result.verification_report is not None
    assert len(result.verification_report.repair_attempts) == 1
    assert result.verification_report.repair_attempts[0].status == "failed"
