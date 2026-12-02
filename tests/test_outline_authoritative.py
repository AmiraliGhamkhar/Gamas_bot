"""The Global Outline is the authoritative structural plan for generation.

These tests pin the Prompt 1 contract: after a validated Global Outline is
produced, the generation ``ContentPlan`` (and therefore semantic units, section
writing, verification and synthesis) is *derived from the outline* rather than
from the deterministic plan that only seeded outline generation. Source
coverage and provenance are preserved exactly, and a bad outline never reaches
generation.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import pytest

from gamas_bot.booklet.coverage import build_coverage, notes_ranges
from gamas_bot.document_model import NormalizedDocument, plan_from_document
from gamas_bot.note_planning import build_deterministic_plan, outline_to_plan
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
    plan = plan_from_document(document)
    units = build_semantic_topics(document, plan)
    return document, plan, units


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
# Unit contracts: outline_to_plan
# ---------------------------------------------------------------------------


class TestOutlineToPlan:
    def test_topics_are_derived_from_the_outline_not_the_deterministic_plan(self):
        document, base_plan, units = _document_and_units()
        outline = _reorganized_outline(units)
        plan = outline_to_plan(outline, units, document, base_plan)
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

    def test_chapters_become_parent_chain_roots(self):
        document, base_plan, units = _document_and_units()
        plan = outline_to_plan(_reorganized_outline(units), units, document, base_plan)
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
        document, base_plan, units = _document_and_units()
        plan = outline_to_plan(_reorganized_outline(units), units, document, base_plan)
        by_id = {topic.id: topic for topic in plan.topics}
        assert by_id["o1"].depends_on == ()
        assert by_id["o2"].depends_on == ("o1",)
        assert by_id["o3"].depends_on == ("o1", "o2")

    def test_source_ranges_partition_every_block_once_in_order(self):
        document, base_plan, units = _document_and_units()
        plan = outline_to_plan(_reorganized_outline(units), units, document, base_plan)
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
        document, base_plan, units = _document_and_units()
        plan = outline_to_plan(_reorganized_outline(units), units, document, base_plan)
        first = plan.topic("o1")
        # Outline key terms and important numbers are authoritative and retained.
        assert "اصطلاح کلیدی" in first.critical_terms
        assert "42" in first.important_numbers
        # Source-grounded facts back any formula/definition dimension safely.
        assert first.required_dimensions == tuple(sorted(first.required_dimensions))

    def test_semantic_units_map_one_to_one_to_outline_topics(self):
        document, base_plan, units = _document_and_units()
        plan = outline_to_plan(_reorganized_outline(units), units, document, base_plan)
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
        document, base_plan, units = _document_and_units()
        outline = _reorganized_outline(units)
        outline["chapters"][0]["topics"][0]["source_unit_ids"] = ["u0-9999"]
        with pytest.raises(ValueError):
            outline_to_plan(outline, units, document, base_plan)

    def test_an_incomplete_outline_that_drops_source_is_rejected(self):
        document, base_plan, units = _document_and_units()
        outline = _reorganized_outline(units)
        # Drop the last topic so the source tail is no longer covered.
        outline["chapters"] = outline["chapters"][:1]
        with pytest.raises(ValueError):
            outline_to_plan(outline, units, document, base_plan)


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
        settings = make_settings(note_llm_planner=True, note_compile=False, note_completeness_fill=False)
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
    assert "global_outline" in dict(plan.metadata)
    # Every outline topic drove a section-writing request carrying its title.
    for title in ("مفاهیم ادغام‌شده", "موضوع میانی", "موضوع پایانی"):
        assert any(title in user for user in generation_users)
    # The booklet still covers the complete source exactly once.
    summary = build_coverage(notes_ranges(result), len(text))
    assert summary.complete is True and summary.missing_length == 0
    assert result.sections


def test_a_malformed_outline_fails_before_any_generation_call():
    document = NormalizedDocument.from_source_text(_source())
    generation_called = []

    async def provider(_session, _settings, *, task, user, **_kwargs):
        if task == "BOOKLET_GENERATION":
            generation_called.append(user)
            return {"title": "x", "sections": [{"heading": "x", "paragraphs": ["x"]}]}
        return {"title": "invalid", "chapters": []}

    async def run():
        settings = make_settings(note_llm_planner=True, note_compile=False, note_completeness_fill=False)
        with patch("gamas_bot.booklet_outline.complete_json", side_effect=provider), \
             patch("gamas_bot.notes.complete_json", side_effect=provider):
            await structure_document(document, settings, object())

    with pytest.raises(ValueError):
        asyncio.run(run())
    assert not generation_called
