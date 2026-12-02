"""The Global Outline is the authoritative structural plan for generation.

These tests pin the canonical-plan contract: the Global Outline is built over
exact normalized source units and directly materialized as the generation
``ContentPlan`` (and therefore semantic units, section writing, verification and
synthesis). No deterministic plan is created or passed as an outline seed.
Source coverage and provenance are preserved exactly, and a bad outline never
reaches generation unless deterministic fallback is explicitly selected.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from unittest.mock import patch

import pytest

from gamas_bot.booklet.coverage import build_coverage, notes_ranges
from gamas_bot.document_model import NormalizedDocument, plan_from_document
from gamas_bot.booklet.planning import _content_plan_from_outline
from gamas_bot.booklet.outline import _outline_source_units
from gamas_bot.notes import SectionCheckpoint, structure_document
from gamas_bot.semantic_segments import build_semantic_topics
from tests.support import make_settings


def _unit_id(unit) -> str:
    return f"u{unit.source_range.start_offset}-{unit.source_range.end_offset}"


def _source() -> str:
    """Four headed paragraphs so the deterministic plan yields four topics."""
    return "\n\n".join(
        f"# موضوع {i}\n\nمتن منبع دربارهٔ موضوع {i} با جزئیات و اصطلاحات مهم."
        for i in range(1, 5)
    )


def _document_and_units():
    document = NormalizedDocument.from_source_text(_source())
    return document, _outline_source_units(document)


def _reorganized_outline(units) -> dict:
    """A valid outline that MERGES the first two source units into one topic
    and splits the rest across two chapters — a structure the deterministic
    plan (one topic per heading) does not produce."""
    ids = [_unit_id(unit) for unit in units]
    return {
        "title": "طرح آزمایشی",
        "chapters": [
            {"id": "c1", "title": "مقدمه", "topics": [
                {"id": "o1", "title": "مفاهیم ادغام‌شده", "description": "محدودهٔ ادغام‌شده",
                 "source_unit_ids": ids[:2], "required_dimensions": [],
                 "key_terms": ["اصطلاح کلیدی"], "important_numbers": ["42"],
                 "dependencies": []}]},
            {"id": "c2", "title": "بحث", "topics": [
                {"id": "o2", "title": "موضوع میانی", "description": "محدودهٔ میانی",
                 "source_unit_ids": ids[2:3], "required_dimensions": [],
                 "key_terms": [], "important_numbers": [], "dependencies": ["o1"]},
                {"id": "o3", "title": "موضوع پایانی", "description": "محدودهٔ پایانی",
                 "source_unit_ids": ids[3:], "required_dimensions": [],
                 "key_terms": [], "important_numbers": [], "dependencies": ["o1", "o2"]}]},
        ],
    }


# ---------------------------------------------------------------------------
# Unit contracts: outline materialization into the canonical ContentPlan
# ---------------------------------------------------------------------------


class TestContentPlanFromOutline:
    def test_topics_are_derived_from_the_outline_not_the_deterministic_plan(self):
        document, units = _document_and_units()
        outline = _reorganized_outline(units)
        plan = _content_plan_from_outline(outline, units, document)
        # Three outline topics, not the four deterministic ones.
        assert [topic.id for topic in plan.topics] == ["o1", "o2", "o3"]
        assert [topic.title for topic in plan.topics] == [
            "مفاهیم ادغام‌شده", "موضوع میانی", "موضوع پایانی",
        ]
        assert [topic.description for topic in plan.topics] == [
            "محدودهٔ ادغام‌شده", "محدودهٔ میانی", "محدودهٔ پایانی",
        ]
        assert plan.planner == "llm"
        # The outline is authoritative and still canonical/valid.
        assert plan.schema_version == 2
        assert not plan.issues(document)

    def test_lineage_mapping_retains_multiple_outline_entries_coalesced_to_one_plan_topic(self):
        document, units = _document_and_units()
        source_unit_id = f"u{units[0].source_range.start_offset}-{units[0].source_range.end_offset}"
        outline = {
            "title": "درس",
            "chapters": [{"id": "c1", "title": "درس", "topics": [
                {"id": "o1", "title": "موضوع اول", "description": "بخش اول",
                 "source_unit_ids": [source_unit_id], "required_dimensions": [],
                 "key_terms": [], "important_numbers": [], "dependencies": []},
                {"id": "o2", "title": "موضوع مکمل", "description": "بخش مکمل",
                 "source_unit_ids": [source_unit_id], "required_dimensions": [],
                 "key_terms": [], "important_numbers": [], "dependencies": ["o1"]},
                {"id": "o3", "title": "ادامه", "description": "بخش بعدی",
                 "source_unit_ids": [f"u{unit.source_range.start_offset}-{unit.source_range.end_offset}"
                                     for unit in units[1:]],
                 "required_dimensions": [], "key_terms": [], "important_numbers": [],
                 "dependencies": ["o2"]},
            ]}],
        }
        events = []
        plan = _content_plan_from_outline(outline, units, document, lineage_events=events)
        mapping = next(event for event in events if event["event"] == "outline_topic_mapping")
        assert [topic.id for topic in plan.topics] == ["o1", "o3"]
        assert mapping["unit_id"] == "o1"
        assert mapping["topic_ids"] == ["o1", "o2"]
        assert mapping["source_block_ids"] == list(plan.topics[0].unit_ids)

    def test_chapters_become_parent_chain_roots(self):
        document, units = _document_and_units()
        plan = _content_plan_from_outline(_reorganized_outline(units), units, document)
        by_id = {topic.id: topic for topic in plan.topics}
        # Chapter roots have no parent; siblings parent back to their chapter root.
        assert by_id["o1"].parent_id is None
        assert by_id["o2"].parent_id is None
        assert by_id["o3"].parent_id == "o2"
        # The two distinct roots reproduce the two outline chapters.
        roots = {}
        for topic in plan.topics:
            roots[topic.id] = roots.get(topic.parent_id or "", topic.id)
        assert sorted(set(roots.values())) == ["o1", "o2"]

    def test_dependencies_come_from_the_outline(self):
        document, units = _document_and_units()
        plan = _content_plan_from_outline(_reorganized_outline(units), units, document)
        by_id = {topic.id: topic for topic in plan.topics}
        assert by_id["o1"].depends_on == ()
        assert by_id["o2"].depends_on == ("o1",)
        assert by_id["o3"].depends_on == ("o1", "o2")

    def test_source_ranges_partition_every_block_once_in_order(self):
        document, units = _document_and_units()
        plan = _content_plan_from_outline(_reorganized_outline(units), units, document)
        covered = [block_id for topic in plan.topics for block_id in topic.unit_ids]
        # The ordered coverage requirements are exactly every source block.
        assert tuple(covered) == tuple(block.id for block in document.source_blocks)
        assert plan.coverage_requirements == tuple(covered)
        # No block is repeated and there are no gaps.
        assert len(set(covered)) == len(covered)
        cursor = 0
        for topic in plan.topics:
            for item in topic.source_ranges:
                assert item.start_offset == cursor
                assert item.end_offset > cursor
                cursor = item.end_offset
        assert cursor == len(document.text)

    def test_outline_terminology_and_details_are_preserved(self):
        document, units = _document_and_units()
        plan = _content_plan_from_outline(_reorganized_outline(units), units, document)
        first = plan.topic("o1")
        # Outline key terms and important numbers are authoritative and retained.
        assert "اصطلاح کلیدی" in first.critical_terms
        assert "42" in first.important_numbers
        # Source-grounded facts back any formula/definition dimension safely.
        assert first.required_dimensions == tuple(sorted(first.required_dimensions))

    def test_semantic_units_map_one_to_one_to_outline_topics(self):
        document, units = _document_and_units()
        plan = _content_plan_from_outline(_reorganized_outline(units), units, document)
        derived = build_semantic_topics(document, plan)
        # One semantic unit per outline topic, carrying the outline topic id.
        assert [unit.topic_id for unit in derived] == ["o1", "o2", "o3"]
        # The merged topic spans exactly the two source units it references.
        merged_units = [u for u in units if _unit_id(u) in _reorganized_outline(units)["chapters"][0]["topics"][0]["source_unit_ids"]]
        assert derived[0].source_range.start_offset == merged_units[0].source_range.start_offset
        assert derived[0].source_range.end_offset == merged_units[-1].source_range.end_offset
        # The union of derived ranges covers the whole source exactly once.
        assert "".join(document.text[u.source_range.start_offset:u.source_range.end_offset] for u in derived) == document.text

    def test_an_outline_referencing_an_unknown_unit_is_rejected(self):
        document, units = _document_and_units()
        outline = _reorganized_outline(units)
        outline["chapters"][0]["topics"][0]["source_unit_ids"] = ["u0-9999"]
        with pytest.raises(ValueError):
            _content_plan_from_outline(outline, units, document)

    def test_an_incomplete_outline_that_drops_source_is_rejected(self):
        document, units = _document_and_units()
        outline = _reorganized_outline(units)
        # Drop the last topic so the source tail is no longer covered.
        outline["chapters"] = outline["chapters"][:1]
        with pytest.raises(ValueError):
            _content_plan_from_outline(outline, units, document)


# ---------------------------------------------------------------------------
# Integration contract: the pipeline follows the outline
# ---------------------------------------------------------------------------


def test_the_generation_plan_follows_the_global_outline_end_to_end():
    document = NormalizedDocument.from_source_text(_source())
    text = document.text
    plan_calls: list[dict] = []
    generation_users: list[str] = []
    saved: list[SectionCheckpoint] = []

    async def provider(_session, _settings, *, task, user, **_kwargs):
        if task == "BOOKLET_PLAN":
            data = json.loads(user)
            plan_calls.append(data)
            ids = [unit["id"] for unit in data["source_units"]]
            return {
                "title": "طرح آزمایشی", "chapters": [
                    {"id": "c1", "title": "مقدمه", "topics": [
                        {"id": "o1", "title": "مفاهیم ادغام‌شده", "description": "محدودهٔ ادغام‌شده",
                         "source_unit_ids": ids[:2], "required_dimensions": [],
                         "key_terms": [], "important_numbers": [], "dependencies": []}]},
                    {"id": "c2", "title": "بحث", "topics": [
                        {"id": "o2", "title": "موضوع میانی", "description": "محدودهٔ میانی",
                         "source_unit_ids": ids[2:3], "required_dimensions": [],
                         "key_terms": [], "important_numbers": [], "dependencies": ["o1"]},
                        {"id": "o3", "title": "موضوع پایانی", "description": "محدودهٔ پایانی",
                         "source_unit_ids": ids[3:], "required_dimensions": [],
                         "key_terms": [], "important_numbers": [], "dependencies": ["o1", "o2"]}]},
                ],
            }
        generation_users.append(user)
        return {"title": "جزوه", "sections": [{"heading": "بخش", "paragraphs": ["محتوای منبع."]}]}

    async def save(checkpoint):
        saved.append(checkpoint)

    async def run():
        settings = make_settings(avalai_api_key="synthetic-planner-key", note_compile=False, note_completeness_fill=False)
        with patch("gamas_bot.booklet_outline.complete_json", side_effect=provider), \
             patch("gamas_bot.notes.complete_json", side_effect=provider):
            result = await structure_document(document, settings, object(), on_section_checkpoint=save)
        return result

    result = asyncio.run(run())
    # The outline was generated exactly once.
    assert len(plan_calls) == 1 and "source_units" in plan_calls[0]
    # The generation plan stored on the checkpoint is the outline-derived plan.
    assert saved
    plan = saved[-1].plan
    assert [topic.id for topic in plan.topics] == ["o1", "o2", "o3"]
    assert plan.planner == "llm"
    assert plan.topic("o1").chapter_id == "c1"
    assert plan.topic("o2").chapter_id == "c2"
    # Every outline topic drove a section-writing request carrying its title.
    for title in ("مفاهیم ادغام‌شده", "موضوع میانی", "موضوع پایانی"):
        assert any(title in user for user in generation_users)
    # The booklet still covers the complete source exactly once.
    summary = build_coverage(notes_ranges(result), len(text))
    assert summary.complete is True and summary.missing_length == 0
    assert result.sections


def test_invalid_canonical_plan_is_rejected_before_any_generation_request():
    document = NormalizedDocument.from_source_text(_source())
    stale_plan = replace(plan_from_document(document), document_id="different-document")
    checkpoint = SectionCheckpoint(plan=stale_plan)
    model_calls = []

    async def provider(*_args, **_kwargs):
        model_calls.append("called")
        raise AssertionError("generation must not start with an invalid plan")

    async def run():
        with patch("gamas_bot.notes.complete_json", side_effect=provider):
            await structure_document(
                document, make_settings(note_compile=False), object(), section_checkpoint=checkpoint,
            )

    with pytest.raises(ValueError, match="different document"):
        asyncio.run(run())
    assert model_calls == []


def test_a_malformed_outline_uses_deterministic_fallback_before_generation():
    document = NormalizedDocument.from_source_text(_source())
    generation_called = []

    async def provider(_session, _settings, *, task, user, **_kwargs):
        if task == "BOOKLET_GENERATION":
            generation_called.append(user)
            return {"title": "x", "sections": [{"heading": "x", "paragraphs": ["x"]}]}
        return {"title": "invalid", "chapters": []}

    checkpoint = SectionCheckpoint()

    async def run():
        settings = make_settings(avalai_api_key="synthetic-planner-key", note_compile=False, note_completeness_fill=False)
        with patch("gamas_bot.booklet_outline.complete_json", side_effect=provider), \
             patch("gamas_bot.notes.complete_json", side_effect=provider):
            await structure_document(document, settings, object(), section_checkpoint=checkpoint)

    asyncio.run(run())
    assert checkpoint.plan is not None and checkpoint.plan.planner == "deterministic"
    assert generation_called


def test_pipeline_stages_share_the_identical_canonical_plan():
    """Generation, chunking, synthesis, verification and reporting share one object."""
    import hashlib

    import gamas_bot.notes as notes_module
    import gamas_bot.booklet.pipeline as booklet_pipeline
    import gamas_bot.booklet.verification as verification_module

    document = NormalizedDocument.from_source_text(_source())
    observed: dict[str, list] = {name: [] for name in (
        "chunking", "binding", "writing", "synthesis", "verification", "coverage", "reporting",
    )}
    original_chunk = notes_module.build_semantic_topics
    original_bind = notes_module.SectionWriter.bind
    original_write = notes_module.SectionWriter.write_unit
    original_verify = verification_module.verify_and_repair
    original_coverage = booklet_pipeline.build_coverage
    original_diagnose = booklet_pipeline.diagnose

    async def provider(_session, _settings, *, task, user, **_kwargs):
        if task == "BOOKLET_PLAN":
            data = json.loads(user)
            ids = [unit["id"] for unit in data["source_units"]]
            return {
                "title": "طرح آزمایشی", "chapters": [
                    {"id": "c1", "title": "مقدمه", "topics": [
                        {"id": f"o{i}", "title": f"موضوع {i}", "description": f"توضیح موضوع {i}",
                         "source_unit_ids": [ref], "required_dimensions": [], "key_terms": [],
                         "important_numbers": [], "dependencies": [f"o{i - 1}"] if i else []}
                        for i, ref in enumerate(ids)
                    ]}],
            }
        return {"title": "جزوه آموزشی", "sections": [
            {"heading": "بخش آموزشی", "paragraphs": ["محتوای منبع دربارهٔ موضوع آموزشی."]}
        ]}

    def chunk(document_arg, plan_arg):
        if plan_arg.planner == "llm":
            observed["chunking"].append(plan_arg)
        return original_chunk(document_arg, plan_arg)

    def bind(writer, document_arg, plan_arg, units=()):
        observed["binding"].append(plan_arg)
        return original_bind(writer, document_arg, plan_arg, units)

    async def write(writer, topic, source, unit, plan_arg, **kwargs):
        observed["writing"].append(plan_arg)
        return await original_write(writer, topic, source, unit, plan_arg, **kwargs)

    async def synthesize(sections, plan_arg, document_arg, router):
        observed["synthesis"].append(plan_arg)
        return sections

    async def verify(*args, **kwargs):
        observed["verification"].append(args[2])
        return await original_verify(*args, **kwargs)

    def coverage(ranges, source_length, **kwargs):
        observed["coverage"].append(tuple(ranges))
        return original_coverage(ranges, source_length, **kwargs)

    def diagnose(notes, normalized, plan_arg, **kwargs):
        observed["reporting"].append(plan_arg)
        return original_diagnose(notes, normalized, plan_arg, **kwargs)

    async def run():
        settings = make_settings(avalai_api_key="synthetic-planner-key", note_compile=True,
                                 note_completeness_fill=False, note_strict_grounding=False)
        trace = booklet_pipeline.PipelineTrace()
        with patch("gamas_bot.booklet_outline.complete_json", side_effect=provider), \
             patch("gamas_bot.notes.complete_json", side_effect=provider), \
             patch("gamas_bot.notes.build_semantic_topics", side_effect=chunk), \
             patch.object(notes_module.SectionWriter, "bind", bind), \
             patch.object(notes_module.SectionWriter, "write_unit", write), \
             patch("gamas_bot.notes.booklet_needs_compile", return_value=True), \
             patch("gamas_bot.notes.compile_will_run", return_value=True), \
             patch("gamas_bot.notes.synthesize_booklet", side_effect=synthesize), \
             patch("gamas_bot.booklet.verification.verify_and_repair", side_effect=verify), \
             patch("gamas_bot.booklet.pipeline.build_coverage", side_effect=coverage), \
             patch("gamas_bot.booklet.pipeline.diagnose", side_effect=diagnose):
            result = await booklet_pipeline.generate(document, settings, object(), trace=trace)
        return result, trace

    result, trace = asyncio.run(run())
    canonical = observed["binding"][0]
    assert canonical.planner == "llm"
    assert canonical.validate(document) is canonical
    assert observed["chunking"] and observed["writing"]
    assert observed["synthesis"] and observed["verification"] and observed["reporting"]
    for stage in ("chunking", "binding", "writing", "synthesis", "verification", "reporting"):
        assert observed[stage] and all(plan is canonical for plan in observed[stage]), stage
    planned_ranges = tuple(item for topic in canonical.topics for item in topic.source_ranges)
    assert observed["coverage"][0] == planned_ranges
    assert trace.canonical_plan_id == hashlib.sha256(canonical.to_json().encode("utf-8")).hexdigest()
    assert trace.canonical_plan == canonical.to_payload()
    assert trace.global_outline_generated is True
    assert result.sections
