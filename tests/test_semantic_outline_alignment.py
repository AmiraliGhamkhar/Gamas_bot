"""Tests for outline-aligned semantic segmentation and educational-unit cohesion."""

from __future__ import annotations

import json
from dataclasses import replace

from gamas_bot.document_model import NormalizedDocument, plan_from_document
from gamas_bot.semantic_segments import (
    SemanticSource,
    build_semantic_topics,
    chapter_map_for_plan,
    pack_semantic_units,
)


def _split_single_topic(text: str, *, limit: int) -> list[str]:
    doc = NormalizedDocument.from_source_text(text)
    plan = plan_from_document(doc)
    source = SemanticSource(doc)
    units = build_semantic_topics(doc, plan)
    fitted = source.fit(units, lambda body: len(body) <= limit, max_probe_chars=limit)
    # Provenance invariant: exact contiguous partition, zero discarded characters
    assert "".join(source.body(u) for u in fitted) == doc.text
    for unit in fitted:
        assert unit.source_range.block_ids
    return [source.body(u) for u in fitted]


def test_examples_after_definitions_stay_together() -> None:
    intro = "مقدمهٔ کلی دربارهٔ داروشناسی بالینی و اصول تجویز ایمن داروها در بیماران سرپایی.\n\n"
    definition = "تعریف: متفورمین داروی خط اول درمان دیابت نوع ۲ است که تولید گلوکز کبدی را کاهش می‌دهد.\n\n"
    example = "مثال: بیمار ۵۵ ساله با HbA1c برابر ۸ درصد درمان را با ۵۰۰ میلی‌گرم متفورمین آغاز می‌کند."
    text = intro + definition + example
    # Choose a limit where intro + definition fits, and naive rightmost cut
    # would split right before "مثال:". Cohesion-aware cut backs up to after intro,
    # keeping definition + example together in the second unit!
    limit = len(intro) + len(definition) + 15
    chunks = _split_single_topic(text, limit=limit)
    assert len(chunks) == 2
    assert "تعریف:" in chunks[1] and "مثال:" in chunks[1]


def test_multi_paragraph_concept_and_explanation_stay_together() -> None:
    first_topic = "بخش اول دربارهٔ تاریخچهٔ کشف آنتی‌بیوتیک‌ها و کاربردهای اولیهٔ آن‌ها در قرن بیستم است.\n\n"
    concept = "مقاومت آنتی‌بیوتیکی زمانی رخ می‌دهد که باکتری‌ها به داروی ضدباکتری پاسخ نمی‌دهند.\n\n"
    explanation = "به عبارت دیگر، جهش ژنتیکی یا دریافت پلاسمید باعث بی‌اثر شدن دارو روی باکتری می‌شود."
    text = first_topic + concept + explanation
    limit = len(first_topic) + len(concept) + 15
    chunks = _split_single_topic(text, limit=limit)
    assert len(chunks) == 2
    assert concept.strip() in chunks[1]
    assert explanation.strip() in chunks[1]


def test_multi_step_mechanism_not_split_between_steps() -> None:
    lead = "آشنایی کلی با ساختار غشای سلولی و نقش کانال‌های یونی در انتقال پیام عصبی.\n\n"
    step1 = "مرحله ۱: باز شدن کانال‌های سدیمی وابسته به ولتاژ و ورود سریع سدیم به داخل سلول.\n"
    step2 = "مرحله ۲: دپولاریزاسیون غشا و رسیدن پتانسیل عمل به قلهٔ مثبت.\n"
    step3 = "مرحله ۳: بسته شدن کانال‌های سدیمی و باز شدن کانال‌های پتاسیمی برای رپولاریزاسیون."
    text = lead + step1 + step2 + step3
    limit = len(step1) + len(step2) + len(step3)
    chunks = _split_single_topic(text, limit=limit)
    assert len(chunks) == 2
    assert "مرحله ۱" in chunks[1] and "مرحله ۲" in chunks[1] and "مرحله ۳" in chunks[1]


def test_comparison_stays_together_with_compared_subjects() -> None:
    lead = "مرور کلی بر دسته‌های اصلی داروهای کاهندهٔ قند خون در بیماران دیابتی.\n\n"
    subj_a = "متفورمین باعث کاهش تولید گلوکز کبدی می‌شود و معمولاً باعث افت قند خون نمی‌شود.\n\n"
    subj_b = "در مقایسه با متفورمین، سولفونیل‌اوره‌ها ترشح انسولین را افزایش می‌دهند و خطر هیپوگلیسمی دارند."
    text = lead + subj_a + subj_b
    limit = len(subj_a) + len(subj_b)
    chunks = _split_single_topic(text, limit=limit)
    assert len(chunks) == 2
    assert "متفورمین" in chunks[1] and "در مقایسه با متفورمین" in chunks[1]


def test_markdown_table_not_split_mid_table() -> None:
    lead = "خلاصهٔ مشخصات داروهای خط اول در مدیریت فشار خون بالا برای مرور سریع.\n\n"
    table = (
        "| دارو | مکانیسم | عارضه |\n"
        "| --- | --- | --- |\n"
        "| انالاپریل | مهار ACE | سرفه خشک |\n"
        "| لوزارتان | مهار ARB | هایپرکالمی |"
    )
    text = lead + table
    # Naive cut would slice mid-table; cohesion-aware cut splits before the table.
    limit = len(lead) + 55
    chunks = _split_single_topic(text, limit=limit)
    assert len(chunks) == 2
    assert "| دارو |" in chunks[1]
    assert "| لوزارتان |" in chunks[1]


def test_long_section_splits_within_outline_topic_preserving_provenance() -> None:
    para = "پاراگراف آموزشی مستقل دربارهٔ فیزیولوژی کلیه و فیلتراسیون گلومرولی.\n\n"
    text = para * 12
    doc = NormalizedDocument.from_source_text(text)
    plan = plan_from_document(doc)
    source = SemanticSource(doc)
    units = build_semantic_topics(doc, plan)
    assert len(units) == 1
    fitted = source.fit(units, lambda body: len(body) <= 220, max_probe_chars=220)
    assert len(fitted) > 1
    # Every split unit maps to the same Outline topic and preserves exact coverage
    assert all(u.topic_id == units[0].topic_id for u in fitted)
    assert "".join(source.body(u) for u in fitted) == doc.text
    for prev, curr in zip(fitted, fitted[1:], strict=False):
        assert prev.source_range.end_offset == curr.source_range.start_offset


def test_pack_semantic_units_respects_global_outline_chapters_and_handles_malformed_outline() -> None:
    text = "# فصل اول\nمحتوای فصل اول.\n\n# فصل دوم\nمحتوای فصل دوم."
    doc = NormalizedDocument.from_source_text(text)
    plan = plan_from_document(doc)
    assert len(plan.topics) >= 2
    t1, t2 = plan.topics[0], plan.topics[1]

    outline_artifact = {
        "units": [],
        "outline": {
            "chapters": [
                {"id": "ch01", "title": "فصل اول", "topics": [{"id": t1.id, "title": t1.title}]},
                {"id": "ch02", "title": "فصل دوم", "topics": [{"id": t2.id, "title": t2.title}]},
            ]
        },
    }
    plan_with_outline = replace(
        plan,
        metadata=(("global_outline", json.dumps(outline_artifact, ensure_ascii=False)),),
    )
    source = SemanticSource(doc)
    units = build_semantic_topics(doc, plan_with_outline)
    cmap = chapter_map_for_plan(plan_with_outline)
    assert cmap[t1.id] == "ch01"
    assert cmap[t2.id] == "ch02"

    # Even with a huge target_chars, units in different Outline chapters are NOT packed together
    packed = pack_semantic_units(source, units, target_chars=10_000, chapter_by_topic=cmap)
    assert len(packed) == len(units)
    assert "".join(source.body(u) for u in packed) == doc.text

    # Malformed global_outline JSON falls back safely without raising
    malformed_plan = replace(
        plan,
        metadata=(("global_outline", "{not-valid-json"),),
    )
    fallback_map = chapter_map_for_plan(malformed_plan)
    assert set(fallback_map) == {t.id for t in plan.topics}
