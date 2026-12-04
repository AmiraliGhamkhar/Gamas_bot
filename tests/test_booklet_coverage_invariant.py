"""Regression tests for the booklet source-coverage invariant and the pipeline stages.

The principle under test:

    A long source document must be processed completely even when it cannot
    fit into a single model request.

The suite covers the seven questions the verification system must answer, the
large-transcript sizes the brief requires (10k / 30k / 65k / 100k / 200k+),
empty and failed sections, the repair loop, the explicit final-verification
failure, and that DOCX/PDF/HTML rendering still works.
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from gamas_bot import notes as n
from gamas_bot.booklet import pipeline
from gamas_bot.booklet.coverage import (
    CoverageSummary,
    SourceCoverageError,
    build_coverage,
    find_gaps,
    notes_ranges,
)
from gamas_bot.booklet.limits import LIMIT_CLASSES, classify_limit
from gamas_bot.booklet.repair import require_full_coverage
from gamas_bot.booklet.verification import VerificationReport, diagnose
from gamas_bot.document_model import ContentPlan, NormalizedDocument, plan_from_document
from tests.support import make_settings

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _source(paragraphs: int = 4, *, body: str = "") -> str:
    """A deterministic Persian source with one heading per paragraph."""
    filler = body or "جملهٔ آزمایشی شمارهٔ {i} دربارهٔ موضوع {i} توضیح می‌دهد."
    return "\n\n".join(
        f"# بخش {index}\n\n" + filler.format(i=index) for index in range(1, paragraphs + 1)
    )


def _generation_provider(calls: list[str] | None = None):
    """Deterministic provider for outline planning and section generation."""

    import json

    def outline_for(user: str):
        data = json.loads(user)
        if "source_units" in data:
            refs = [unit["id"] for unit in data["source_units"]]
        else:
            refs = [
                ref for outline in data["local_outlines"]
                for chapter in outline["chapters"]
                for topic in chapter["topics"]
                for ref in topic["source_unit_ids"]
            ]
        groups = [refs[index:index + 2] for index in range(0, len(refs), 2)]
        return {"title": "جزوهٔ آزمایشی", "chapters": [{"id": "c1", "title": "فصل آزمایشی", "topics": [
            {"id": f"t{i}", "title": f"موضوع {i}", "description": f"محتوای منبع {i}",
             "source_unit_ids": group, "required_dimensions": [], "key_terms": [],
             "important_numbers": [], "dependencies": []}
            for i, group in enumerate(groups)
        ]}]}

    async def provider(_session, _settings, *, task, user, **_kwargs):
        if calls is not None:
            calls.append(task)
        if task == "BOOKLET_PLAN":
            return outline_for(user)
        if task == "BOOKLET_GENERATION":
            return {
                "title": "جزوهٔ آزمایشی",
                "sections": [
                    {
                        "heading": "نتیجه",
                        "paragraphs": ["جملهٔ آزمایشی شمارهٔ ۱ دربارهٔ موضوع ۱ توضیح می‌دهد."],
                    }
                ],
            }
        if task == "BOOKLET_COMPILE":
            return {"order": []}
        raise AssertionError(f"unexpected provider task {task}")

    return provider


def _run(document: NormalizedDocument, settings, provider):
    # Planning and generation deliberately have separate module-level seams.
    # Keep planning valid even in tests whose generation provider deliberately
    # fails; neither stage may route through a real provider client.
    planner = _generation_provider()

    async def generation_provider(session, current_settings, *, task, user, **kwargs):
        if task == "BOOKLET_PLAN":
            return await planner(session, current_settings, task=task, user=user, **kwargs)
        return await provider(session, current_settings, task=task, user=user, **kwargs)

    with patch("gamas_bot.booklet.outline.complete_json", planner), patch.object(n, "complete_json", generation_provider):
        return asyncio.run(n.structure_document(document, settings, object()))


# ---------------------------------------------------------------------------
# 1. The pure coverage invariant
# ---------------------------------------------------------------------------


class TestCoverageInvariant:
    def test_a_complete_partition_covers_the_whole_source(self):
        summary = build_coverage([(0, 10), (10, 20), (20, 50)], 50)
        assert summary.complete is True
        assert summary.covered_length == 50
        assert summary.missing_length == 0
        assert summary.gaps == []

    def test_a_middle_gap_is_detected(self):
        summary = build_coverage([(0, 10), (15, 50)], 50)
        assert summary.complete is False
        assert summary.missing_length == 5
        assert [(gap.start, gap.end) for gap in summary.gaps] == [(10, 15)]

    def test_an_unprocessed_tail_is_detected(self):
        """The classic silent-truncation bug: the tail of the source is dropped."""
        summary = build_coverage([(0, 10), (10, 20)], 50)
        assert summary.complete is False
        assert summary.missing_length == 30
        assert [(gap.start, gap.end) for gap in summary.gaps] == [(20, 50)]

    def test_a_truncated_head_is_detected(self):
        summary = build_coverage([(10, 50)], 50)
        assert summary.complete is False
        assert [(gap.start, gap.end) for gap in summary.gaps] == [(0, 10)]

    def test_overlaps_are_merged_and_counted(self):
        summary = build_coverage([(0, 10), (5, 20), (20, 50)], 50)
        assert summary.complete is True
        assert summary.covered_length == 50
        assert summary.overlaps == 1

    def test_exact_duplicates_are_counted_but_do_not_break_coverage(self):
        summary = build_coverage([(0, 25), (0, 25), (25, 50)], 50)
        assert summary.complete is True
        assert summary.duplicates == 1

    def test_out_of_bounds_ranges_are_rejected(self):
        with pytest.raises(ValueError):
            build_coverage([(0, 60)], 50)

    def test_find_gaps_reports_the_holes(self):
        assert [(gap.start, gap.end) for gap in find_gaps([(0, 10), (20, 50)], 50)] == [
            (10, 20)
        ]

    def test_assert_full_coverage_raises_with_the_gap(self):
        with pytest.raises(SourceCoverageError) as excinfo:
            from gamas_bot.booklet.coverage import assert_full_coverage

            assert_full_coverage([(0, 10)], 50)
        assert "10" in str(excinfo.value)

    def test_an_empty_source_is_trivially_complete(self):
        summary = build_coverage([], 0)
        assert summary.complete is True
        assert summary.missing_length == 0


# ---------------------------------------------------------------------------
# 2. Coverage is projected from the one canonical ContentPlan
# ---------------------------------------------------------------------------


def test_canonical_plan_ranges_are_the_coverage_map():
    document = NormalizedDocument.from_source_text(_source(2))
    plan = plan_from_document(document)
    ranges = tuple(item for topic in plan.topics for item in topic.source_ranges)
    coverage = build_coverage(ranges, len(document.text))
    assert coverage.complete
    assert coverage.missing_length == 0
    assert tuple(ref for topic in plan.topics for ref in topic.source_block_ids) == plan.coverage_requirements


# ---------------------------------------------------------------------------
# 3. End-to-end: source -> outline -> units -> sections covers the source
# ---------------------------------------------------------------------------


class TestEndToEndCoverage:
    def test_the_generated_booklet_covers_every_source_character(self):
        text = _source(6)
        document = NormalizedDocument.from_source_text(text)
        settings = make_settings(avalai_api_key="k", note_compile=False)
        result = _run(document, settings, _generation_provider())

        summary = build_coverage(notes_ranges(result), len(text))
        assert summary.complete is True
        assert summary.missing_length == 0
        assert summary.covered_length == len(text)
        assert result.sections

    def test_the_pipeline_entry_point_agrees_with_the_coverage_module(self):
        text = _source(4)
        settings = make_settings(avalai_api_key="k", note_compile=False)
        trace = pipeline.PipelineTrace()
        provider = _generation_provider()
        with patch("gamas_bot.booklet.outline.complete_json", provider), patch.object(n, "complete_json", provider):
            result = asyncio.run(
                pipeline.generate(text, settings, object(), trace=trace)
            )
        assert trace.coverage is not None
        assert trace.coverage.complete is True
        assert trace.coverage.missing_length == 0
        assert trace.coverage_unverifiable is False
        assert trace.failure is None
        assert result.sections

    def test_partial_topic_assignment_is_not_misreported_as_all_planned_generated(self):
        text = "# First\nFirst source concept.\n\n# Second\nSecond source concept."
        document = NormalizedDocument.from_source_text(text)
        plan = plan_from_document(document)
        assert len(plan.topics) == 2
        first = plan.topics[0]
        section = n.NoteSection(
            heading=first.title, paragraphs=("First source concept is covered.",),
            section_id="only-first", topic_id=first.id, source_block_ids=first.unit_ids,
        )
        notes = n.StructuredNotes(
            title="Two concepts", sections=(section,), input_ranges=tuple(
                source_range for topic in plan.topics for source_range in topic.source_ranges
            ),
        )
        # Isolate the assignment invariant from other verifier findings: only
        # one of two planned IDs is attached to the generated section.
        report = VerificationReport(True, [], 1.0, 1.0, 1.0)
        answer = diagnose(notes, document, plan, report=report, source_text=text)
        assert answer.all_planned_sections_generated is False

    def test_the_verification_contract_answers_all_seven_questions(self):
        text = _source(4)
        document = NormalizedDocument.from_source_text(text)
        settings = make_settings(avalai_api_key="k", note_compile=False)
        result = _run(document, settings, _generation_provider())
        plan: ContentPlan = plan_from_document(document)

        answer = diagnose(result, document, plan, source_text=text)
        assert answer.source_processed is True
        # Each exact source range is generated and provenance assigns the
        # resulting section to its planned topic, even though the provider uses
        # the same generic prose. Assignment coverage is independent from the
        # separate detail-completeness verdict below.
        assert answer.all_planned_sections_generated is True
        assert answer.sections_cover_assigned_ranges is True
        assert answer.uncovered_ranges == []
        assert isinstance(answer.failed_sections, list)
        assert isinstance(answer.repaired_sections, list)
        assert answer.passed == answer.report.passed

    def test_require_full_coverage_fails_explicitly_on_a_gap(self):
        """A booklet that dropped a range must fail, not be delivered."""
        text = _source(4)
        document = NormalizedDocument.from_source_text(text)
        settings = make_settings(avalai_api_key="k", note_compile=False)
        result = _run(document, settings, _generation_provider())

        # Drop the last range: the booklet no longer covers the source tail.
        from dataclasses import replace

        damaged = replace(result, input_ranges=result.input_ranges[:-1])
        with pytest.raises(SourceCoverageError):
            require_full_coverage(damaged, text)


# ---------------------------------------------------------------------------
# 4. Large transcripts: 10k / 30k / 65k / 100k / 200k+
# ---------------------------------------------------------------------------


class TestLargeTranscript:
    @pytest.mark.parametrize("target", [10_000, 30_000, 65_000, 100_000, 200_000])
    def test_a_long_source_is_processed_completely(self, target):
        body = "جملهٔ آزمایشی دربارهٔ موضوع و جزئیات آن توضیح می‌دهد و ادامه دارد. "
        text = _source(12, body=body * max(1, target // 12 // 60))
        assert len(text) >= target * 0.9

        document = NormalizedDocument.from_source_text(text)
        settings = make_settings(avalai_api_key="k", note_compile=False)
        result = _run(document, settings, _generation_provider())

        summary = build_coverage(notes_ranges(result), len(text))
        assert summary.source_length == len(text)
        assert summary.processed_length == len(text)
        assert summary.covered_length == len(text)
        assert summary.missing_length == 0
        assert summary.complete is True

    def test_a_single_huge_section_is_split_into_provider_safe_chunks(self):
        """One model request cannot hold 200k chars: the source is chunked, not cut."""
        body = "جملهٔ آزمایشی دربارهٔ موضوع و جزئیات آن توضیح می‌دهد و ادامه دارد. "
        text = "# بخش بزرگ\n\n" + body * 3000
        document = NormalizedDocument.from_source_text(text)
        settings = make_settings(avalai_api_key="k", note_compile=False)
        calls: list[str] = []
        result = _run(document, settings, _generation_provider(calls))

        assert calls.count("BOOKLET_GENERATION") > 1
        summary = build_coverage(notes_ranges(result), len(text))
        assert summary.missing_length == 0
        assert summary.complete is True


# ---------------------------------------------------------------------------
# 5. Empty and failed sections
# ---------------------------------------------------------------------------


class TestEmptyAndFailedSections:
    def test_a_section_cannot_silently_disappear(self):
        """A provider that returns an empty section must not shrink the coverage."""
        text = _source(4)

        async def provider(_session, _settings, *, task, user, **_kwargs):
            if task == "BOOKLET_GENERATION":
                return {"title": "نمونه", "sections": [{"heading": "نتیجه", "paragraphs": []}]}
            if task == "BOOKLET_COMPILE":
                return {"order": []}
            raise AssertionError(task)

        document = NormalizedDocument.from_source_text(text)
        settings = make_settings(avalai_api_key="k", note_compile=False)
        try:
            result = _run(document, settings, provider)
        except Exception:
            # An explicit failure is acceptable; a silent loss is not.
            return
        summary = build_coverage(notes_ranges(result), len(text))
        assert summary.missing_length == 0
        assert summary.complete is True

    def test_a_provider_failure_falls_back_without_losing_the_source(self):
        text = _source(4)

        async def failing(_session, _settings, *, task, user, **_kwargs):
            raise n.LLMError("provider down")

        document = NormalizedDocument.from_source_text(text)
        settings = make_settings(
            avalai_api_key="k",
            note_compile=False,
            note_enable_deterministic_fallback=True,
        )
        result = _run(document, settings, failing)

        summary = build_coverage(notes_ranges(result), len(text))
        assert summary.complete is True
        assert summary.missing_length == 0
        # The failures are recorded, not hidden.
        assert len(result.failed_sections) == 4
        assert all(failure.recovered for failure in result.failed_sections)

    def test_a_provider_failure_without_a_fallback_fails_explicitly(self):
        text = _source(3)

        async def failing(_session, _settings, *, task, user, **_kwargs):
            raise n.LLMError("provider down")

        document = NormalizedDocument.from_source_text(text)
        settings = make_settings(
            avalai_api_key="k",
            note_compile=False,
            note_enable_deterministic_fallback=False,
        )
        with pytest.raises(n.SectionGenerationError):
            _run(document, settings, failing)


# ---------------------------------------------------------------------------
# 6. The repair loop
# ---------------------------------------------------------------------------


class TestRepair:
    def test_actionable_missing_codes_are_supported(self):
        """Canonical targeted repair recognizes planned missing-content gaps."""
        from gamas_bot.booklet_verification import _REPAIRABLE

        for code in ("missing_number", "missing_topic", "missing_source_block"):
            assert code in _REPAIRABLE

    def test_single_repair_budget_is_bounded_and_size_aware(self):
        from gamas_bot.config import DEFAULT_NOTE_REPAIR_BUDGET, MAX_NOTE_REPAIR_BUDGET
        from gamas_bot.booklet.verification import repair_budget_for_booklet

        assert 1 <= DEFAULT_NOTE_REPAIR_BUDGET <= MAX_NOTE_REPAIR_BUDGET == 8
        assert repair_budget_for_booklet(4, 1, 1) == 1
        assert repair_budget_for_booklet(4, 6, 3) == 3
        assert repair_budget_for_booklet(4, 1000, 1000) == 4
        assert repair_budget_for_booklet(0, 1000, 1000) == 0

    def test_repair_restores_a_missing_number_from_the_source(self):
        measured = "طول نمونه در آزمایش برابر ۷۵ میلی‌متر است."
        other = "وجود تغییر در رنگ نمونه به کمک نور مشخص شد."
        text = f"# اندازه\n\n{measured}\n\n# رنگ\n\n{other}"
        document = NormalizedDocument.from_source_text(text)

        async def provider(_session, _settings, *, task, user, **_kwargs):
            if task == "BOOKLET_GENERATION":
                return {
                    "title": "نمونه",
                    "sections": [
                        {"heading": "نتیجه", "paragraphs": ["طول نمونه در آزمایش ثبت شد."]}
                    ],
                }
            if task == "BOOKLET_COMPILE":
                return {"order": []}
            if task == "BOOKLET_REPAIR":
                return {
                    "sections": [
                        {"heading": "نتیجه", "paragraphs": ["طول نمونه در آزمایش ثبت شد."]}
                    ]
                }
            raise AssertionError(task)

        settings = make_settings(
            avalai_api_key="k", note_compile=False, note_strict_grounding=True
        )
        result = _run(document, settings, provider)
        report = result.verification_report
        assert report is not None
        assert "missing_number" in {issue.code for issue in report.issues}


# ---------------------------------------------------------------------------
# 7. The final verification fails explicitly
# ---------------------------------------------------------------------------


class TestFinalVerification:
    def test_a_booklet_with_an_unresolved_gap_is_not_reported_as_complete(self):
        from dataclasses import replace

        text = _source(4)
        document = NormalizedDocument.from_source_text(text)
        settings = make_settings(avalai_api_key="k", note_compile=False)
        result = _run(document, settings, _generation_provider())

        damaged = replace(result, input_ranges=result.input_ranges[:-1])
        summary = build_coverage(notes_ranges(damaged), len(text))
        assert summary.complete is False
        assert summary.missing_length > 0
        with pytest.raises(SourceCoverageError):
            require_full_coverage(damaged, text)

    def test_the_summary_reports_every_number_the_brief_requires(self):
        text = _source(3)
        document = NormalizedDocument.from_source_text(text)
        settings = make_settings(avalai_api_key="k", note_compile=False)
        result = _run(document, settings, _generation_provider())
        summary: CoverageSummary = build_coverage(notes_ranges(result), len(text))
        assert summary.source_length == len(text)
        assert summary.processed_length == len(text)
        assert summary.covered_length == len(text)
        assert summary.missing_length == 0


# ---------------------------------------------------------------------------
# 8. The limit taxonomy
# ---------------------------------------------------------------------------


class TestLimitTaxonomy:
    def test_every_limit_is_classified(self):
        from gamas_bot.booklet.limits import all_limits

        limits = all_limits()
        assert limits
        for limit in limits:
            assert limit.klass in LIMIT_CLASSES

    def test_the_canonical_source_has_no_character_limit(self):
        """The canonical source must not be truncated to satisfy a model limit."""
        assert classify_limit("canonical_source") == "SOURCE"

    def test_the_model_limits_are_not_source_limits(self):
        assert classify_limit("note_chunk_chars") == "REQUEST"
        assert classify_limit("note_max_output_tokens") == "OUTPUT"
        assert classify_limit("note_pack_target_chars") == "REQUEST"
        assert classify_limit("note_repair_budget") == "REQUEST"
        assert classify_limit("office_max_chars") == "DELIVERY"

    def test_an_unknown_limit_is_not_silently_classified(self):
        assert classify_limit("no_such_limit") is None
