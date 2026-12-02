"""Validation of the three independent booklet completeness dimensions.

The behaviour under test (and the reason the module exists): processing a source
range is not evidence that its educational content reached the booklet. Each
test below fixes one dimension and breaks another, so a passing suite proves the
dimensions are measured *separately* rather than folded into one number.

Covered cases:

* 100% range coverage with incomplete semantic coverage,
* 100% semantic coverage with missing details,
* missing source ranges (a dropped range *and* an unreferenced block),
* missing important terminology,
* missing important numerical information,
* correct section-level coverage,
* correct global aggregation,
* traceability of every defect (topic, section, source blocks),
* non-compensation: perfect range coverage never passes an incomplete booklet.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import patch

import pytest

from gamas_bot import notes as n
from gamas_bot.booklet.completeness import (
    DIMENSIONS,
    BookletCompleteness,
    DetailDefect,
    SemanticDefect,
    assess_booklet_completeness,
    section_completeness,
)
from gamas_bot.booklet.verification import diagnose
from gamas_bot.booklet.pipeline import PipelineTrace, generate
from gamas_bot.document_model import ContentPlan, NormalizedDocument, SourceRange, plan_from_document
from tests.support import make_settings

SOURCE = """# فشار خون بالا

فشار خون بالا به‌عنوان بیماری مزمن تعریف می‌شود و مقدار سیستولیک آن 140 mmHg است.

# متفورمین

داروی متفورمین (Metformin) با دوز 500 mg تجویز می‌شود و عارضهٔ آن تهوع است.

# پایش

کنترل هر 3 ماه با آزمون HbA1c انجام می‌شود و تاریخ ثبت 2024-05-17 است.
"""

#: Three paraphrase-preserving bodies: every planned topic, term and value is
#: present, so all three dimensions are complete.
COMPLETE = (
    ("فشار خون بالا بیماری مزمن است و مقدار سیستولیک آن 140 mmHg است.",),
    ("متفورمین با دوز 500 mg تجویز می‌شود و عارضهٔ آن تهوع است.",),
    ("کنترل هر 3 ماه با آزمون HbA1c انجام می‌شود و تاریخ ثبت 2024-05-17 است.",),
)

#: The same topics, discussed without their planned details.
VAGUE = (
    ("فشار خون موضوع مهمی است که در این درس بررسی می‌شود.",),
    ("متفورمین یک داروی رایج است که در درمان استفاده می‌شود.",),
    ("پایش منظم برای بیمار مفید است.",),
)


@pytest.fixture(scope="module")
def fixture() -> tuple[NormalizedDocument, ContentPlan]:
    document = NormalizedDocument.from_source_text(SOURCE)
    return document, plan_from_document(document)


def booklet(
    document: NormalizedDocument,
    plan: ContentPlan,
    bodies: tuple[tuple[str, ...], ...],
    *,
    topic_ids: tuple[str | None, ...] | None = None,
) -> n.StructuredNotes:
    """Build a booklet whose sections cite their own topic's source blocks.

    Provenance is exact: ``input_ranges`` is the processed partition, and each
    section cites the blocks of the topic it was written from.
    """
    ids = topic_ids if topic_ids is not None else tuple(topic.id for topic in plan.topics)
    sections = tuple(
        n.NoteSection(
            heading=topic.title,
            paragraphs=body,
            topic_id=topic_id or "",
            parent_topic_id=topic.parent_id,
            section_id=f"s{index + 1}",
            source_block_ids=topic.unit_ids,
        )
        for index, (topic, body, topic_id) in enumerate(zip(plan.topics, bodies, ids, strict=True))
    )
    ranges = tuple(
        SourceRange(block.start_offset, block.end_offset, (block.id,))
        for block in document.source_blocks
    )
    return n.StructuredNotes(
        title="جزوهٔ فشار خون",
        sections=sections,
        final_review=("بیماری مزمن و دوز دارو را مرور کنید.",),
        input_ranges=ranges,
    )


def report(
    document: NormalizedDocument,
    plan: ContentPlan,
    bodies: tuple[tuple[str, ...], ...],
    *,
    topic_ids: tuple[str | None, ...] | None = None,
) -> BookletCompleteness:
    return assess_booklet_completeness(booklet(document, plan, bodies, topic_ids=topic_ids), document, plan)


def codes(rows: tuple[SemanticDefect | DetailDefect, ...]) -> set[str]:
    return {row.code for row in rows}


# ---------------------------------------------------------------------------
# 1. Baseline: the three dimensions agree on a complete booklet
# ---------------------------------------------------------------------------


class TestCompleteBooklet:
    def test_all_three_dimensions_report_complete(self, fixture):
        document, plan = fixture
        result = report(document, plan, COMPLETE)
        assert result.range.complete is True
        assert result.range.processing.complete is True
        assert result.range.processing.missing_length == 0
        assert result.range.unreferenced_blocks == ()
        assert result.semantic.complete is True
        assert result.detail.complete is True
        assert result.passed is True
        assert result.defects() == ()

    def test_there_is_no_single_completeness_percentage(self, fixture):
        """The three dimensions are reported separately, never averaged."""
        document, plan = fixture
        result = report(document, plan, COMPLETE)
        assert DIMENSIONS == ("range", "semantic", "detail")
        payload = result.as_dict()
        assert "ratio" not in payload and "score" not in payload
        assert set(payload) >= {"range", "semantic", "detail", "sections", "passed"}
        # ``passed`` is a conjunction, not a threshold over a blend.
        assert payload["passed"] is (
            payload["range"]["complete"] and payload["semantic"]["complete"] and payload["detail"]["complete"]
        )


# ---------------------------------------------------------------------------
# 2. 100% range coverage, incomplete semantic coverage
# ---------------------------------------------------------------------------


class TestFullRangeIncompleteSemantics:
    def test_every_character_is_processed_while_concepts_are_missing(self, fixture):
        document, plan = fixture
        result = report(document, plan, VAGUE)

        # Range coverage is perfect: every block is cited and every character
        # of the source belongs to a processed range.
        assert result.range.complete is True
        assert result.range.processing.missing_length == 0
        assert result.range.ratio == 1.0
        # Semantic coverage is not: planned concepts never made it in.
        assert result.semantic.complete is False
        assert "missing_concept" in codes(result.semantic.defects)

    def test_full_range_coverage_cannot_compensate_for_missing_semantics(self, fixture):
        document, plan = fixture
        result = report(document, plan, VAGUE)

        assert result.range.complete is True
        assert result.semantic.complete is False
        assert result.passed is False                 # no compensation
        # There is no blended value that could outvote the semantic verdict.
        assert "ratio" not in result.as_dict()
        assert "score" not in result.as_dict()

    def test_a_missing_dimension_is_a_semantic_defect_with_a_source_location(self, fixture):
        document, plan = fixture
        # Keeps the term and the interval but never mentions the follow-up test,
        # the value or the recorded date.
        bodies = (COMPLETE[0], COMPLETE[1], ("کنترل هر 3 ماه با HbA1c انجام می‌شود.",))
        result = report(document, plan, bodies)
        dimension = next(item for item in result.semantic.defects if item.code == "missing_dimension")
        assert dimension.topic_id == plan.topics[2].id
        assert dimension.item in plan.topics[2].required_dimensions
        assert dimension.section_id == "s3"

    def test_missing_concept_is_traceable_to_topic_section_and_source(self, fixture):
        document, plan = fixture
        bodies = (("فشار خون بالا موضوع این جلسه است و مقدار آن اندازه‌گیری شد.",), COMPLETE[1], COMPLETE[2])
        result = report(document, plan, bodies)
        concept = next(item for item in result.semantic.defects if item.code == "missing_concept")
        assert concept.topic_id == plan.topics[0].id
        assert concept.section_id == "s1"
        assert concept.section_index == 0
        assert list(concept.source_blocks) == list(plan.topics[0].unit_ids)
        assert concept.source_ranges == tuple(
            (item.start_offset, item.end_offset) for item in plan.topics[0].source_ranges
        )
        assert concept.item


# ---------------------------------------------------------------------------
# 3. 100% semantic coverage, missing details
# ---------------------------------------------------------------------------


class TestFullSemanticsIncompleteDetails:
    def test_all_topics_present_while_values_and_terms_are_lost(self, fixture):
        document, plan = fixture
        result = report(document, plan, VAGUE)

        # Every planned topic has an educational node ...
        assert result.semantic.topics_present == result.semantic.topics == len(plan.topics)
        assert not any(item.code == "missing_topic" for item in result.semantic.defects)
        # ... but the measurement, the date and a term are gone.
        assert result.detail.complete is False
        assert "missing_number" in codes(result.detail.defects)
        assert "missing_term" in codes(result.detail.defects)
        assert result.passed is False

    def test_semantic_completeness_alone_is_not_a_complete_booklet(self, fixture):
        document, plan = fixture
        # Full semantic coverage (topics and their dimensions) with prose that
        # drops every value and definition.
        bodies = (
            ("فشار خون بالا بیماری مزمن است و در این درس تعریف می‌شود.",),
            ("متفورمین داروی رایجی است که برای درمان تجویز می‌شود.",),
            ("پایش منظم با آزمون HbA1c برای بیمار تجویز می‌شود.",),
        )
        result = report(document, plan, bodies)
        assert result.semantic.complete is True, [item.as_dict() for item in result.semantic.defects]
        assert result.detail.complete is False
        assert result.passed is False


# ---------------------------------------------------------------------------
# 4. Missing source ranges
# ---------------------------------------------------------------------------


class TestMissingSourceRanges:
    def test_a_dropped_input_range_is_reported_as_a_range_gap(self, fixture):
        document, plan = fixture
        draft = booklet(document, plan, COMPLETE)
        dropped = replace(draft, input_ranges=draft.input_ranges[:-1])
        result = assess_booklet_completeness(dropped, document, plan)

        assert result.range.complete is False
        assert result.range.processing.complete is False
        tail_start = document.source_blocks[-1].start_offset
        assert result.range.gaps == ((tail_start, len(document.text)),)
        assert "missing_range" in {row["code"] for row in result.defects()}

    def test_a_processed_but_unreferenced_block_is_a_provenance_gap(self, fixture):
        document, plan = fixture
        draft = booklet(document, plan, COMPLETE)
        unreferenced = document.source_blocks[-1].id
        sections = list(draft.sections)
        sections[2] = replace(sections[2], source_block_ids=tuple(
            block_id for block_id in sections[2].source_block_ids if block_id != unreferenced
        ))
        result = assess_booklet_completeness(replace(draft, sections=tuple(sections)), document, plan)

        # The range map is still complete: "processed" is not "covered".
        assert result.range.processing.complete is True
        assert result.range.unreferenced_blocks == (unreferenced,)
        assert result.range.complete is False
        assert result.range.ratio < 1.0

    def test_a_citation_outside_the_processed_ranges_is_invalid(self, fixture):
        document, plan = fixture
        draft = booklet(document, plan, COMPLETE)
        sections = list(draft.sections)
        sections[0] = replace(sections[0], source_block_ids=("not-a-block",))
        result = assess_booklet_completeness(replace(draft, sections=tuple(sections)), document, plan)
        assert "not-a-block" in result.range.invalid_references
        assert result.range.complete is False

    def test_a_booklet_without_provenance_is_never_complete(self, fixture):
        document, plan = fixture
        draft = replace(booklet(document, plan, COMPLETE), input_ranges=())
        result = assess_booklet_completeness(draft, document, plan)
        assert result.range.provenance_available is False
        assert result.range.complete is False
        assert "missing_provenance" in {row["code"] for row in result.defects()}


# ---------------------------------------------------------------------------
# 5. Missing important terminology
# ---------------------------------------------------------------------------


class TestMissingTerminology:
    def test_a_lost_term_is_named_and_located(self, fixture):
        document, plan = fixture
        draft = booklet(document, plan, (COMPLETE[0], ("دارویی رایج با دوز 500 mg تجویز می‌شود.",), COMPLETE[2]))
        # The heading names the drug; drop it too, so the term is truly gone.
        sections = list(draft.sections)
        sections[1] = replace(sections[1], heading="درمان دارویی")
        result = assess_booklet_completeness(replace(draft, sections=tuple(sections)), document, plan)

        term = next(item for item in result.detail.defects if item.code == "missing_term")
        assert term.label == "Metformin"
        assert term.topic_id == plan.topics[1].id
        assert term.section_id == "s2"
        assert term.source == "critical_terms"

    def test_a_registered_persian_spelling_satisfies_the_term(self, fixture):
        """Terminology is checked with the evidence layer's alias rules."""
        document, plan = fixture
        bodies = (
            COMPLETE[0],
            ("متفورمین با دوز 500 mg تجویز می‌شود و عارضهٔ آن تهوع است.",),
            COMPLETE[2],
        )
        result = report(document, plan, bodies)
        assert not any(item.code == "missing_term" for item in result.detail.defects)

    def test_a_typed_definition_field_satisfies_its_term(self, fixture):
        document, plan = fixture
        draft = booklet(document, plan, COMPLETE)
        sections = list(draft.sections)
        sections[1] = replace(
            sections[1],
            definitions=(n.NoteDefinition("متفورمین", "داروی کاهندهٔ قند خون است.", "Metformin"),),
            paragraphs=("دوز 500 mg تجویز می‌شود.",),
        )
        result = assess_booklet_completeness(replace(draft, sections=tuple(sections)), document, plan)
        assert not any(item.code == "missing_term" for item in result.detail.defects)


# ---------------------------------------------------------------------------
# 6. Missing important numerical information
# ---------------------------------------------------------------------------


class TestMissingNumbers:
    def test_a_lost_measurement_is_named_with_its_unit(self, fixture):
        document, plan = fixture
        bodies = (("فشار خون بالا بیماری مزمن است و مقدار سیستولیک آن اندازه‌گیری شد.",), COMPLETE[1], COMPLETE[2])
        result = report(document, plan, bodies)
        numbers = [item.label for item in result.detail.defects if item.code == "missing_number"]
        assert "140 mmHg" in numbers
        checked, total = result.detail.counts("number")
        assert total == 4 and checked == 3

    def test_a_lost_date_is_reported_as_a_number_defect(self, fixture):
        document, plan = fixture
        bodies = (COMPLETE[0], COMPLETE[1], ("کنترل هر 3 ماه با آزمون HbA1c انجام می‌شود.",))
        result = report(document, plan, bodies)
        numbers = [item.label for item in result.detail.defects if item.code == "missing_number"]
        assert numbers == ["2024-05-17"]

    def test_an_equivalent_unit_spelling_still_counts(self, fixture):
        document, plan = fixture
        bodies = (("فشار خون بالا بیماری مزمن است و مقدار سیستولیک آن 140 میلی‌متر جیوه است.",),
                  COMPLETE[1], COMPLETE[2])
        result = report(document, plan, bodies)
        assert not any(item.code == "missing_number" for item in result.detail.defects)

    def test_a_wrong_value_does_not_count_as_the_planned_value(self, fixture):
        document, plan = fixture
        bodies = (("فشار خون بالا بیماری مزمن است و مقدار سیستولیک آن 120 mmHg است.",),
                  COMPLETE[1], COMPLETE[2])
        result = report(document, plan, bodies)
        numbers = [item.label for item in result.detail.defects if item.code == "missing_number"]
        assert numbers == ["140 mmHg"]


# ---------------------------------------------------------------------------
# 7. Section-level coverage
# ---------------------------------------------------------------------------


class TestSectionCoverage:
    def test_each_section_reports_only_its_own_obligations(self, fixture):
        document, plan = fixture
        draft = booklet(document, plan, COMPLETE)
        sections = list(draft.sections)
        sections[1] = replace(sections[1], paragraphs=VAGUE[1])
        result = assess_booklet_completeness(replace(draft, sections=tuple(sections)), document, plan)

        first = result.section("s1")
        second = result.section("s2")
        third = result.section("s3")
        assert first is not None and second is not None and third is not None

        # s1 and s3 stay complete; only s2 lost its details.
        assert first.passed is True
        assert third.passed is True
        assert second.passed is False
        assert {item.code for item in second.detail.defects} >= {"missing_number", "missing_detail"}
        # A section never inherits another section's defects.
        assert not any(item.section_id == "s2" for item in first.detail.defects)

        # Global aggregation is the union of the sections plus plan-level checks.
        assert result.semantic.complete is True
        assert result.detail.complete is False
        section_numbers = sum(len(item.semantic.defects) for item in result.sections)
        assert section_numbers == 0

    def test_section_source_ranges_come_from_cited_blocks(self, fixture):
        document, plan = fixture
        result = report(document, plan, COMPLETE)
        expected = tuple(
            sorted({(block.start_offset, block.end_offset) for block in document.source_blocks
                    if block.id in plan.topics[0].unit_ids})
        )
        assert result.section("s1") is not None
        assert result.section("s1").source_ranges == expected
        assert result.section("s1").topic_ids == (plan.topics[0].id,)

    def test_section_coverage_ignores_plan_level_vocabulary(self, fixture):
        """A booklet-level requirement is not attributed to any one section."""
        document, plan = fixture
        result = report(document, plan, COMPLETE)
        global_checks = [item for item in result.detail.obligations if item.global_scope]
        for item in result.sections:
            assert not any(row.global_scope for row in item.detail.obligations)
        assert all(item.topic_id for item in result.detail.obligations if not item.global_scope)
        # The plan's own vocabulary is checked once, at booklet scope.
        assert all(item.topic_id == "" for item in global_checks)

    def test_section_alone_does_not_claim_the_booklet_is_complete(self, fixture):
        document, plan = fixture
        sections = section_completeness(booklet(document, plan, COMPLETE), document, plan)
        assert [item.key for item in sections] == ["s1", "s2", "s3"]
        assert all(item.passed for item in sections)


# ---------------------------------------------------------------------------
# 8. Global aggregation
# ---------------------------------------------------------------------------


class TestGlobalAggregation:
    def test_global_semantics_are_the_union_of_plan_obligations(self, fixture):
        document, plan = fixture
        complete = report(document, plan, COMPLETE)
        # One topic obligation per planned topic, plus concept/dimension/
        # dependency checks: the aggregation must count every planned topic.
        assert complete.semantic.topics == len(plan.topics)
        assert complete.semantic.topics_present == len(plan.topics)

        partial = report(document, plan, (COMPLETE[0], VAGUE[1], COMPLETE[2]))
        assert partial.semantic.topics_present == len(plan.topics)
        assert partial.detail.complete is False
        assert partial.range.complete is True

    def test_one_broken_section_makes_exactly_one_global_defect_family(self, fixture):
        document, plan = fixture
        bodies = (COMPLETE[0], COMPLETE[1], VAGUE[2])
        result = report(document, plan, bodies)
        global_defects = [item for item in result.detail.defects if item.section_id == "s3"]
        assert global_defects, "the third topic's lost details must be reported globally"
        assert {item.topic_id for item in global_defects} == {plan.topics[2].id}

    def test_absent_topics_are_global_but_not_attributed_to_a_section(self, fixture):
        document, plan = fixture
        draft = replace(booklet(document, plan, COMPLETE), sections=booklet(document, plan, COMPLETE).sections[:2])
        result = assess_booklet_completeness(draft, document, plan)
        missing = [item for item in result.semantic.defects if item.code == "missing_topic"]
        assert [item.topic_id for item in missing] == [plan.topics[2].id]
        # A topic with no node has no section: the source location is the answer.
        assert missing[0].section_id == "" and missing[0].section_index == -1
        assert missing[0].source_blocks == plan.topics[2].unit_ids
        assert result.section("s3") is None
        # The same root cause is *also* visible as lost provenance, reported
        # under its own dimension instead of being folded into "missing topic".
        assert set(plan.topics[2].unit_ids) <= set(result.range.unreferenced_blocks)
        assert result.range.complete is False


# ---------------------------------------------------------------------------
# 9. The verification contract exposes the dimensions beside the range answer
# ---------------------------------------------------------------------------


def test_diagnose_reports_semantic_and_detail_beside_the_range_answer(fixture):
    document, plan = fixture
    draft = booklet(document, plan, (COMPLETE[0], VAGUE[1], COMPLETE[2]))

    answer = diagnose(draft, document, plan, source_text=document.text, strict=False)

    assert answer.source_processed is True            # range question: unchanged
    assert answer.completeness is not None
    assert answer.completeness.range.complete is True
    assert answer.completeness.semantic.complete is True
    assert answer.completeness.detail.complete is False
    payload = answer.as_dict()
    assert payload["coverage"]["complete"] is True
    assert payload["completeness"]["detail"]["complete"] is False
    assert "detail=incomplete" in answer.summary


# ---------------------------------------------------------------------------
# 10. A real pipeline artifact: processed ranges, empty educational content
# ---------------------------------------------------------------------------


def _generic_provider():
    """Offline planner plus a deliberately vague generation response."""
    import json

    def plan(user):
        data = json.loads(user)
        if "source_units" in data:
            refs = [unit["id"] for unit in data["source_units"]]
        else:
            refs = [ref for outline in data["local_outlines"] for chapter in outline["chapters"]
                    for topic in chapter["topics"] for ref in topic["source_unit_ids"]]
        return {"title": "جزوه", "chapters": [{"id": "c1", "title": "فصل", "topics": [
            {"id": f"t{i}", "title": f"موضوع {i}", "description": f"محتوای منبع {i}",
             "source_unit_ids": [ref], "required_dimensions": [], "key_terms": [],
             "important_numbers": [], "dependencies": []}
            for i, ref in enumerate(refs)
        ]}]}

    async def provider(_session, _settings, *, task, user, **_kwargs):
        if task == "BOOKLET_PLAN":
            return plan(user)
        if task == "BOOKLET_GENERATION":
            return {"title": "جزوهٔ فشار خون", "sections": [{"heading": "بخش ۱", "paragraphs": ["متن نمونه"]}]}
        if task == "BOOKLET_COMPILE":
            return {"order": []}
        raise AssertionError(f"unexpected provider task {task}")

    return provider


def test_a_fully_processed_but_contentless_booklet_is_incomplete(fixture):
    """The original defect: every range processed, nothing educational kept."""
    document, plan = fixture
    settings = make_settings(avalai_api_key="k", note_compile=False)
    provider = _generic_provider()
    with patch("gamas_bot.booklet.outline.complete_json", provider), patch.object(n, "complete_json", provider):
        notes = asyncio.run(n.structure_document(document, settings, object()))

    result = assess_booklet_completeness(notes, document, plan)

    assert result.range.complete is True          # the range invariant passes
    assert result.range.provenance_available is True
    assert result.semantic.complete is False      # ... and completeness does not
    assert result.detail.complete is False
    assert result.passed is False
    assert "missing_number" in codes(result.detail.defects)
    assert "missing_term" in codes(result.detail.defects)


def test_the_pipeline_trace_carries_the_three_dimensions(fixture):
    document, _plan = fixture
    settings = make_settings(avalai_api_key="k", note_compile=False)
    trace = PipelineTrace()
    provider = _generic_provider()
    with patch("gamas_bot.booklet.outline.complete_json", provider), patch.object(n, "complete_json", provider):
        asyncio.run(generate(document.text, settings, object(), trace=trace))

    assert trace.coverage is not None and trace.coverage.complete is True
    assert trace.completeness is not None
    assert trace.completeness.range.complete is True
    assert trace.completeness.semantic.complete is False
    payload = trace.as_dict()
    assert payload["coverage"]["complete"] is True
    assert payload["completeness"]["semantic"]["complete"] is False


def test_diagnose_can_skip_the_extra_measurement(fixture):
    document, plan = fixture
    draft = booklet(document, plan, COMPLETE)
    answer = diagnose(draft, document, plan, measure_completeness=False)
    assert answer.completeness is None
    assert answer.source_processed is True
