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
import json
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
from gamas_bot.llm import LLMError


from tests.support import make_settings


def _settings(*, strict: bool = True, fallback: bool = True, repair_budget: int = 4) -> Settings:
    return make_settings(
        note_global_outline=True,
        note_strict_grounding=strict,
        note_quality_gate="repair",
        note_enable_deterministic_fallback=fallback,
        note_repair_budget=repair_budget,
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
    assert answer.as_dict()["verification_calls"] == 0
    assert answer.as_dict()["repair_calls"] == 0
    assert answer.source_processed
    assert answer.uncovered_ranges == []
    assert answer.repaired_sections == []


def test_diagnostics_serialize_the_four_acceptance_dimensions_independently() -> None:
    source, document, plan, notes = _two_topic_fixture()
    structurally_broken = replace(notes, title="")
    report = verify_booklet(structurally_broken, document, plan, strict=True)
    answer = diagnose(structurally_broken, document, plan, source_text=source, report=report)
    dimensions = answer.as_dict()["verification_dimensions"]

    assert dimensions["source_coverage"]["complete"] is True
    assert "semantic" in dimensions["semantic_completeness"]
    assert "detail" in dimensions["semantic_completeness"]
    assert dimensions["structural_validity"]["score"] < 1
    assert dimensions["content_correctness"]["score"] == report.evidence_score
    assert answer.passed is False


def test_structural_failure_detected() -> None:
    source, document, plan, notes = _two_topic_fixture()
    broken = replace(notes, title="", sections=())
    assert not structurally_valid_booklet(broken)
    report = verify_booklet(broken, document, plan, strict=True)
    assert not report.passed
    codes = {issue.code for issue in report.issues}
    assert "missing_title" in codes
    assert "empty_booklet" in codes


def test_missing_planned_section_is_reported_as_a_missing_topic() -> None:
    _source, document, plan, notes = _two_topic_fixture()
    report = verify_booklet(replace(notes, sections=()), document, plan, strict=True)
    assert "missing_topic" in {issue.code for issue in report.issues}


def test_incomplete_concept_is_reported_without_collapsing_semantic_checks() -> None:
    _source, document, plan, notes = _two_topic_fixture()
    section = replace(notes.sections[0], paragraphs=("متفورمین داروی خط اول درمان دیابت نوع ۲ است.",))
    report = verify_booklet(replace(notes, sections=(section,)), document, plan, strict=True)
    codes = {issue.code for issue in report.issues}
    assert codes & {"missing_number", "missing_term", "missing_dimension", "semantic_unverified"}


def test_duplicated_content_and_invalid_table_are_structural_findings() -> None:
    _source, document, plan, notes = _two_topic_fixture()
    section = replace(
        notes.sections[0],
        paragraphs=notes.sections[0].paragraphs + (notes.sections[0].paragraphs[0],),
        table=n.NoteTable(headers=["مقدار", "واحد"], rows=[["۵۰۰"]]),
    )
    report = verify_booklet(replace(notes, sections=(section,)), document, plan, strict=True)
    codes = {issue.code for issue in report.issues}
    assert "duplicate_content" in codes
    assert "invalid_table_shape" in codes
    assert "invalid_table_shape" in REPAIRABLE_ISSUE_CODES
    assert "duplicate_content" not in REPAIRABLE_ISSUE_CODES


def test_repair_that_repeats_the_bad_section_is_rejected_and_not_accepted() -> None:
    _source, document, plan, notes = _two_topic_fixture()
    target = replace(notes.sections[0], paragraphs=(
        "متفورمین داروی خط اول درمان دیابت نوع ۲ است و دوز معمول آن ۹۹۹ میلی‌گرم روزانه می‌باشد.",
        notes.sections[0].paragraphs[1],
    ))
    broken = replace(notes, sections=(target,))
    writer = _DummyWriter(_settings(strict=True, fallback=False))
    bad_response = {"sections": [n.section_payload(target)]}
    with patch.object(n, "complete_json", new=AsyncMock(return_value=bad_response)):
        result = asyncio.run(verify_and_repair(broken, document, plan, writer))
    assert result.verification_report is not None
    assert not result.verification_report.passed
    assert result.verification_report.repair_attempts[0].status == "failed"
    assert result.verification_report.repair_attempts[0].reason == "no_improvement"
    assert result.verification_report.repair_calls == 1
    with patch.object(n, "complete_json", new=AsyncMock(side_effect=AssertionError("target already attempted"))):
        retried = asyncio.run(verify_and_repair(result, document, plan, writer))
    assert retried.verification_report is not None
    assert retried.verification_report.repair_calls == 1
    assert len(retried.verification_report.repair_attempts) == 1


def test_missing_range_coverage_fails_explicitly() -> None:
    source, document, plan, notes = _two_topic_fixture()
    truncated_ranges = replace(notes, input_ranges=(SourceRange(0, 20, notes.sections[0].source_block_ids),))

    async def fake_structure(*args, **kwargs):
        # The pipeline pre-binds the canonical plan into this checkpoint before
        # invoking a collaborator.
        assert kwargs["section_checkpoint"].plan is not None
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


def test_section_checkpoint_round_trips_only_safe_lineage_metadata() -> None:
    checkpoint = n.SectionCheckpoint("fixture-fingerprint")
    checkpoint.record_event(
        stage="model_request", event="generation_request", status="started",
        unit_id="semantic:t001:0-12", request_id="generation:1", topic_ids=("t001",),
        source_range=(0, 12), source_block_ids=("b001",), reason="",
    )
    payload = checkpoint.to_payload()
    assert "private source text" not in str(payload)
    restored = n.SectionCheckpoint.from_payload(payload)
    assert restored.lineage_events == checkpoint.lineage_events
    legacy = dict(payload, version=1)
    legacy.pop("lineage_events")
    assert n.SectionCheckpoint.from_payload(legacy).lineage_events == []


def test_real_generation_path_traces_source_through_final_sections(caplog) -> None:
    source = "# Optics\n\nThe lens bends light."
    trace = PipelineTrace()

    async def provider(_session, _settings, *, task, user, **_kwargs):
        if task == "BOOKLET_PLAN":
            outline_request = json.loads(user)
            source_unit_ids = [unit["id"] for unit in outline_request["source_units"]]
            return {
                "title": "Optics",
                "chapters": [{"id": "chapter-optics", "title": "Optics", "topics": [{
                    "id": "outline-optics", "title": "Optics",
                    "description": "The lens bends light.",
                    "source_unit_ids": source_unit_ids,
                    "required_dimensions": [], "key_terms": [], "important_numbers": [],
                    "dependencies": [],
                }]}],
            }
        assert task == "BOOKLET_GENERATION"
        assert "The lens bends light." in user
        return {
            "title": "Optics",
            "sections": [{"heading": "Optics", "paragraphs": ["The lens bends light."]}],
        }

    settings = make_settings(
        avalai_api_key="trace-fixture-key", note_global_outline=True, note_compile=False,
        note_strict_grounding=False, note_completeness_fill=False,
    )
    caplog.set_level("INFO", logger="gamas_bot.booklet_telemetry")
    with patch("gamas_bot.booklet.outline.complete_json", new=provider), patch.object(
        n, "complete_json", new=provider,
    ):
        notes = asyncio.run(generate(source, settings, object(), trace=trace))

    assert notes.sections
    events = trace.lineage_events or []
    stages = {event["stage"] for event in events}
    assert {
        "source", "normalized_source", "global_outline", "content_plan", "semantic_units",
        "chunks", "model_request", "model_response", "generated_sections", "merged_booklet",
        "verification", "final_output",
    } <= stages
    outline_request = next(event for event in events if event["event"] == "outline_request")
    outline_response = next(event for event in events if event["event"] == "outline_response")
    assert outline_request["source_block_ids"]
    assert outline_request["source_block_ids"] == outline_response["source_block_ids"]
    assert outline_request["topic_ids"] == []
    generation_request = next(
        event for event in events
        if event["stage"] == "model_request" and event["event"] == "generation_request"
    )
    generated = next(event for event in events if event["event"] == "section_generated")
    assert generation_request["unit_id"] == generated["unit_id"]
    assert generation_request["source_range"] == generated["source_range"]
    assert generation_request["source_block_ids"] == generated["source_block_ids"]
    assert generation_request["topic_ids"] == generated["topic_ids"]

    report = trace.final_coverage_report
    assert report is not None and report["source_range_complete"] and report["verified"]
    lineage = report["section_lineage"][0]
    assert lineage["section_id"] == notes.sections[0].section_id
    assert lineage["source_block_ids"] == list(notes.sections[0].source_block_ids)
    assert lineage["source_ranges"]
    assert lineage["plan_topic_ids"] == ["outline-optics"]
    assert lineage["outline_entry_ids"] == lineage["plan_topic_ids"]
    # Logs/events carry ranges and identifiers, never source bodies or keys.
    assert source not in str(events)
    assert settings.avalai_api_key not in str(events)
    assert source not in caplog.text
    assert settings.avalai_api_key not in caplog.text


def test_generation_failure_and_fallback_are_linked_to_the_source_unit() -> None:
    source = "# Optics\n\nThe lens bends light."
    trace = PipelineTrace()

    async def provider(_session, _settings, *, task, user, **_kwargs):
        if task == "BOOKLET_PLAN":
            source_unit_ids = [unit["id"] for unit in json.loads(user)["source_units"]]
            return {
                "title": "Optics",
                "chapters": [{"id": "chapter-optics", "title": "Optics", "topics": [{
                    "id": "outline-optics", "title": "Optics", "description": "The lens bends light.",
                    "source_unit_ids": source_unit_ids, "required_dimensions": [], "key_terms": [],
                    "important_numbers": [], "dependencies": [],
                }]}],
            }
        assert task == "BOOKLET_GENERATION"
        raise LLMError("synthetic provider failure")

    settings = make_settings(
        avalai_api_key="trace-fixture-key", note_global_outline=True, note_compile=False,
        note_strict_grounding=False, note_enable_deterministic_fallback=True,
    )
    with patch("gamas_bot.booklet.outline.complete_json", new=provider), patch.object(
        n, "complete_json", new=provider,
    ):
        notes = asyncio.run(generate(source, settings, object(), trace=trace))

    events = trace.lineage_events or []
    failed = next(event for event in events
                  if event["event"] == "generation_response" and event["status"] == "failed")
    fallback = next(event for event in events if event["event"] == "deterministic_fallback")
    assert failed["unit_id"] == fallback["unit_id"]
    assert failed["source_range"] == fallback["source_range"]
    assert failed["source_block_ids"] == fallback["source_block_ids"]
    assert fallback["section_ids"] == [section.section_id for section in notes.sections]
    assert trace.final_coverage_report["source_range_complete"]


def test_repair_request_and_result_retain_target_lineage() -> None:
    source = "# Length\n\nLength is 75 mm."
    trace = PipelineTrace()

    async def provider(_session, _settings, *, task, user, **_kwargs):
        if task == "BOOKLET_PLAN":
            source_unit_ids = [unit["id"] for unit in json.loads(user)["source_units"]]
            return {
                "title": "Length",
                "chapters": [{"id": "chapter-length", "title": "Length", "topics": [{
                    "id": "outline-length", "title": "Length", "description": "Length is 75 mm.",
                    "source_unit_ids": source_unit_ids, "required_dimensions": [], "key_terms": [],
                    "important_numbers": ["75 mm"], "dependencies": [],
                }]}],
            }
        if task == "BOOKLET_GENERATION":
            return {"title": "Length", "sections": [
                {"heading": "Length", "paragraphs": ["Length is 99 mm."]},
            ]}
        assert task == "BOOKLET_REPAIR"
        return {"sections": [{"heading": "Length", "paragraphs": ["Length is 75 mm."]}]}

    settings = make_settings(
        avalai_api_key="trace-fixture-key", note_global_outline=True, note_compile=False,
        note_strict_grounding=True, note_quality_gate="repair", note_completeness_fill=False,
    )
    with patch("gamas_bot.booklet.outline.complete_json", new=provider), patch.object(
        n, "complete_json", new=provider,
    ):
        notes = asyncio.run(generate(source, settings, object(), trace=trace))

    repair_request = next(
        event for event in trace.lineage_events
        if event["stage"] == "model_request" and event["event"] == "booklet_repair_request"
    )
    repair_attempt = next(event for event in trace.lineage_events if event["event"] == "repair_attempt")
    assert repair_request["unit_id"] == repair_attempt["unit_id"] == notes.sections[0].section_id
    assert repair_request["section_ids"] == [notes.sections[0].section_id]
    assert repair_request["topic_ids"] == ["outline-length"]
    assert repair_request["source_range"] == repair_attempt["source_range"]
    assert repair_request["source_block_ids"] == repair_attempt["source_block_ids"]
    assert repair_attempt["status"] == "succeeded"
    assert notes.verification_report.passed
    assert trace.final_coverage_report["repair_attempts"][0]["status"] == "succeeded"


def test_packed_generation_links_each_section_to_its_outline_topic() -> None:
    source = "# Lens\nThe lens bends light.\n\n# Mirror\nThe mirror reflects light."
    trace = PipelineTrace()

    async def provider(_session, _settings, *, task, user, **_kwargs):
        if task == "BOOKLET_PLAN":
            source_units = json.loads(user)["source_units"]
            lens_ids = [item["id"] for item in source_units if "lens" in item["source"].casefold()]
            mirror_ids = [item["id"] for item in source_units if "mirror" in item["source"].casefold()]
            return {
                "title": "Optics",
                "chapters": [{"id": "chapter-optics", "title": "Optics", "topics": [
                    {"id": "outline-lens", "title": "Lens", "description": "The lens bends light.",
                     "source_unit_ids": lens_ids, "required_dimensions": [], "key_terms": [],
                     "important_numbers": [], "dependencies": []},
                    {"id": "outline-mirror", "title": "Mirror", "description": "The mirror reflects light.",
                     "source_unit_ids": mirror_ids, "required_dimensions": [], "key_terms": [],
                     "important_numbers": [], "dependencies": []},
                ]}],
            }
        assert task == "BOOKLET_GENERATION"
        assert '"Lens"' in user and '"Mirror"' in user
        return {"title": "Optics", "sections": [
            {"heading": "Lens", "paragraphs": ["The lens bends light."]},
            {"heading": "Mirror", "paragraphs": ["The mirror reflects light."]},
        ]}

    settings = make_settings(
        avalai_api_key="trace-fixture-key", note_global_outline=True, note_compile=False,
        note_strict_grounding=False, note_completeness_fill=False,
        note_pack_target_chars=4000,
    )
    with patch("gamas_bot.booklet.outline.complete_json", new=provider), patch.object(
        n, "complete_json", new=provider,
    ):
        notes = asyncio.run(generate(source, settings, object(), trace=trace))

    rows = trace.final_coverage_report["section_lineage"]
    assert {row["plan_topic_ids"][0] for row in rows} == {"outline-lens", "outline-mirror"}
    assert {row["outline_entry_ids"][0] for row in rows} == {"outline-lens", "outline-mirror"}
    assert trace.final_coverage_report["represented_topic_count"] == 2
    assert trace.final_coverage_report["omitted_topic_ids"] == []
    assert {section.topic_id for section in notes.sections} == {"outline-lens", "outline-mirror"}
    packed_event = next(event for event in trace.lineage_events if event["event"] == "section_generated")
    assert packed_event["topic_ids"] == ["outline-lens", "outline-mirror"]
    assert set(packed_event["section_ids"]) == {section.section_id for section in notes.sections}


def test_pipeline_emits_content_free_end_to_end_lineage_and_coverage_report() -> None:
    source, _document, _plan, notes = _two_topic_fixture()

    async def fake_structure(*args, **kwargs):
        checkpoint = kwargs["section_checkpoint"]
        assert checkpoint.plan is not None
        # Emulate a completed generation event without retaining any prompt text.
        checkpoint.record_event(
            stage="section_generation", event="generation_response", status="validated",
            unit_id="semantic:test:0-1", topic_ids=(checkpoint.plan.topics[0].id,),
            source_range=(0, 1), section_ids=(notes.sections[0].section_id,),
        )
        checkpoint.record_event(
            stage="generated_sections", event="section_generated", status="generated",
            unit_id="semantic:test:0-1", topic_ids=(checkpoint.plan.topics[0].id,),
            source_range=(0, 1), section_ids=(notes.sections[0].section_id,),
        )
        return notes

    trace = PipelineTrace()
    result = asyncio.run(generate(
        source, _settings(strict=False), None, trace=trace,
        structure_transcript_fn=fake_structure,
    ))
    assert result is notes
    assert trace.final_coverage_report is not None
    report = trace.final_coverage_report
    assert report["source_range_complete"]
    assert report["section_lineage"][0]["section_id"] == notes.sections[0].section_id
    stages = {event["stage"] for event in trace.lineage_events or []}
    assert {"source", "normalized_source", "global_outline", "content_plan",
            "semantic_units", "section_generation", "generated_sections", "merged_booklet",
            "verification", "final_output"} <= stages
    # Lineage contains metadata only; neither source text nor prompt content.
    serialized = str(trace.as_dict())
    assert source not in serialized
    assert "generation_response" in serialized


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
        result = asyncio.run(verify_and_repair(draft, document, plan, writer))

    assert result.verification_report is not None
    report = result.verification_report
    assert report.passed
    assert len(report.repair_attempts) == 1
    attempt = report.repair_attempts[0]
    assert attempt.status == "succeeded"
    assert attempt.target_kind == "section"
    assert report.repaired_targets == [bad_section.section_id]
    assert report.failed_repairs == []
    assert report.verification_calls == 0
    assert report.repair_calls == 1
    assert report.repair_budget == 1
    assert report.repair_budget_exhausted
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
        result = asyncio.run(verify_and_repair(draft, document, plan, writer))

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
            asyncio.run(verify_and_repair(draft, document, plan, writer))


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
            )
        )

    # The failing target is attempted only once
    # (no nested loop and no repeated retries on zero progress).
    assert mock_complete.await_count == 1
    assert result.verification_report is not None
    assert len(result.verification_report.repair_attempts) == 1
    assert result.verification_report.repair_attempts[0].status == "failed"
    assert result.verification_report.repair_calls == 1
    assert result.verification_report.repair_budget_exhausted


def test_pipeline_rejects_a_collaborator_that_replaces_the_canonical_plan() -> None:
    source, _document, plan, notes = _two_topic_fixture()

    async def conflicting_structure(*args, **kwargs):
        kwargs["section_checkpoint"].plan = plan
        return notes

    with pytest.raises(RuntimeError, match="replaced the canonical ContentPlan"):
        asyncio.run(generate(
            source,
            _settings(),
            None,  # type: ignore[arg-type]
            structure_transcript_fn=conflicting_structure,
        ))


def test_pipeline_reports_a_canonical_outline_artifact_on_deterministic_fallback() -> None:
    source, document, _expected_plan, notes = _two_topic_fixture()
    trace = PipelineTrace()

    async def structure_with_shared_plan(*args, **kwargs):
        checkpoint = kwargs["section_checkpoint"]
        assert checkpoint.plan is not None
        assert checkpoint.plan.planner == "deterministic"
        return notes

    asyncio.run(generate(
        source,
        _settings(),
        None,  # type: ignore[arg-type]
        trace=trace,
        structure_transcript_fn=structure_with_shared_plan,
    ))
    assert trace.canonical_plan is not None
    assert trace.canonical_plan["schema_version"] == 2
    assert trace.canonical_plan["topics"]
    assert trace.global_outline_generated is True
    assert trace.canonical_plan_id
    assert trace.as_dict()["canonical_plan"] == trace.canonical_plan


def test_presentation_pipeline_plans_the_same_normalized_source_as_generation() -> None:
    from gamas_bot.booklet.pipeline import PipelineTrace
    from gamas_bot.notes import build_presentation_document

    outline = "### اسلاید ۱ — معرفی\nگیاهان نور خورشید را جذب می‌کنند."
    source_text = build_presentation_document(outline, "")
    trace = PipelineTrace()

    async def provider(_session, _settings, *, task, user, **_kwargs):
        assert task == "BOOKLET_GENERATION"
        return {"title": "گیاهان", "sections": [
            {"heading": "معرفی", "paragraphs": ["گیاهان نور خورشید را جذب می‌کنند."]}
        ]}

    async def run():
        from unittest.mock import patch
        from gamas_bot.booklet.pipeline import generate

        with patch("gamas_bot.notes.complete_json", side_effect=provider):
            return await generate(
                "", _settings(), None, presentation=True,
                document=source_text, outline=outline, trace=trace,
            )

    notes = asyncio.run(run())
    assert trace.canonical_plan is not None
    assert trace.canonical_plan["document_id"]
    assert trace.coverage is not None and trace.coverage.complete
    assert notes.sections
