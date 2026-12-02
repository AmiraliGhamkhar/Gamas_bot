"""Tests for cross-section booklet coherence, shared structural context, and contradiction detection."""

from __future__ import annotations

import json

from gamas_bot import notes as n
from gamas_bot._prompt_block import section_writer_system_prompt
from gamas_bot.booklet.merge import merge_structured_notes
from gamas_bot.booklet.models import NoteDefinition, NoteSection, StructuredNotes
from gamas_bot.document_model import ContentPlan, PlannedTopic


def _multi_topic_plan_with_outline() -> ContentPlan:
    t1 = PlannedTopic(
        topic_id="t001",
        title="مکانیسم اثر متفورمین",
        unit_ids=("b1",),
        critical_terms=("Metformin", "AMPK", "HbA1c"),
        important_numbers=("۵۰۰ میلی‌گرم",),
    )
    t2 = PlannedTopic(
        topic_id="t002",
        title="عوارض و منع مصرف متفورمین",
        unit_ids=("b2",),
        parent_id="t001",
        depends_on=("t001",),
        critical_terms=("Metformin", "eGFR", "اسیدوز لاکتیک"),
        important_numbers=("۳۰",),
    )
    t3 = PlannedTopic(
        topic_id="t003",
        title="مهارکننده‌های SGLT2",
        unit_ids=("b3",),
        depends_on=("t002",),
        critical_terms=("SGLT2", "HbA1c", "eGFR"),
    )
    outline_artifact = {
        "units": [
            {"id": "u0-100", "start": 0, "end": 100},
            {"id": "u100-200", "start": 100, "end": 200},
            {"id": "u200-300", "start": 200, "end": 300},
        ],
        "outline": {
            "chapters": [
                {
                    "id": "ch01",
                    "title": "داروهای خوراکی دیابت نوع ۲",
                    "topics": [
                        {"id": "t001", "title": "مکانیسم اثر متفورمین", "source_unit_ids": ["u0-100"]},
                        {"id": "t002", "title": "عوارض و منع مصرف متفورمین", "source_unit_ids": ["u100-200"]},
                        {"id": "t003", "title": "مهارکننده‌های SGLT2", "source_unit_ids": ["u200-300"]},
                    ],
                }
            ]
        },
    }
    return ContentPlan(
        document_id="doc-1",
        topics=(t1, t2, t3),
        metadata=(("global_outline", json.dumps(outline_artifact, ensure_ascii=False)),),
    )


def _parse_metadata(raw: str) -> dict:
    _, _, body = raw.partition(": ")
    return json.loads(body)


def test_terminology_consistency_shared_across_units_without_leaking_singletons() -> None:
    plan = _multi_topic_plan_with_outline()
    meta_raw = n._section_prompt_metadata(plan.topics[1], plan, position=2, strict=True)
    meta = _parse_metadata(meta_raw)
    shared = meta["plan"]["shared_terminology"]
    # Terms appearing in >= 2 topics are shared across units
    assert "Metformin" in shared
    assert "HbA1c" in shared
    assert "eGFR" in shared
    # Single-topic terms from other topics do NOT leak
    assert "AMPK" not in shared
    assert "SGLT2" not in shared
    assert "shared_terminology" in section_writer_system_prompt()


def test_topic_dependencies_and_chapter_context_projected() -> None:
    plan = _multi_topic_plan_with_outline()
    meta_raw = n._section_prompt_metadata(plan.topics[1], plan, position=2, strict=True)
    meta = _parse_metadata(meta_raw)
    assert meta["plan"]["chapter"] == {"id": "ch01", "title": "داروهای خوراکی دیابت نوع ۲"}
    assert meta["topic"]["depends_on"] == [{"id": "t001", "title": "مکانیسم اثر متفورمین"}]


def test_section_transitions_expose_neighboring_titles() -> None:
    plan = _multi_topic_plan_with_outline()
    meta_raw = n._section_prompt_metadata(plan.topics[1], plan, position=2, strict=True)
    meta = _parse_metadata(meta_raw)
    assert meta["plan"]["previous_id"] == "t001"
    assert meta["plan"]["previous_title"] == "مکانیسم اثر متفورمین"
    assert meta["plan"]["next_id"] == "t003"
    assert meta["plan"]["next_title"] == "مهارکننده‌های SGLT2"


def test_repeated_content_detected_without_losing_unique_information() -> None:
    repeated = "متفورمین داروی خط اول درمان دیابت نوع ۲ است و تولید گلوکز کبدی را کاهش می‌دهد."
    unique_1 = "دوز شروع متفورمین معمولاً ۵۰۰ میلی‌گرم همراه با غذا است."
    unique_2 = "در صورت کاهش eGFR به زیر ۳۰، مصرف متفورمین ممنوع است."

    piece_1 = StructuredNotes(
        title="داروشناسی دیابت",
        sections=(
            NoteSection(
                heading="مکانیسم اثر متفورمین",
                paragraphs=(repeated, unique_1),
                section_id="s1",
                topic_id="t001",
            ),
        ),
    )
    piece_2 = StructuredNotes(
        title="داروشناسی دیابت",
        sections=(
            NoteSection(
                heading="عوارض و منع مصرف متفورمین",
                paragraphs=(repeated, unique_2),
                section_id="s2",
                topic_id="t002",
            ),
        ),
    )
    merged = merge_structured_notes([piece_1, piece_2])
    assert len(merged.sections) == 2
    assert any(c.kind == "repeated_content" for c in merged.merge_conflicts)
    # Unique information in both sections is preserved
    assert unique_1 in merged.sections[0].paragraphs
    assert unique_2 in merged.sections[1].paragraphs


def test_contradictions_detected_for_values_and_definitions() -> None:
    piece_1 = StructuredNotes(
        title="داروشناسی دیابت",
        sections=(
            NoteSection(
                heading="بخش اول",
                paragraphs=("حداکثر دوز روزانه متفورمین ۲۰۰۰ میلی‌گرم است.",),
                definitions=(NoteDefinition(term="HbA1c", definition="هدف معمول زیر ۷ درصد است."),),
                section_id="s1",
                topic_id="t001",
            ),
        ),
    )
    piece_2 = StructuredNotes(
        title="داروشناسی دیابت",
        sections=(
            NoteSection(
                heading="بخش دوم",
                paragraphs=("حداکثر دوز روزانه متفورمین ۲۵۰۰ میلی‌گرم است.",),
                definitions=(NoteDefinition(term="HbA1c", definition="هدف معمول زیر ۹ درصد است."),),
                section_id="s2",
                topic_id="t002",
            ),
        ),
    )
    merged = merge_structured_notes([piece_1, piece_2])
    conflict_kinds = {c.kind for c in merged.merge_conflicts}
    assert "potential_value_conflict" in conflict_kinds
    assert "definition_conflict" in conflict_kinds
    # Both definitions are preserved (never silently discarded)
    assert len(merged.sections[0].definitions) == 1
    assert len(merged.sections[1].definitions) == 1


def test_complete_document_coherence_across_all_topics() -> None:
    plan = _multi_topic_plan_with_outline()
    for pos, topic in enumerate(plan.topics, 1):
        meta = _parse_metadata(n._section_prompt_metadata(topic, plan, position=pos, strict=True))
        assert meta["plan"]["chapter"]["title"] == "داروهای خوراکی دیابت نوع ۲"
        assert "shared_terminology" in meta["plan"]
        if pos > 1:
            assert meta["plan"]["previous_title"] == plan.topics[pos - 2].title
        if pos < len(plan.topics):
            assert meta["plan"]["next_title"] == plan.topics[pos].title
