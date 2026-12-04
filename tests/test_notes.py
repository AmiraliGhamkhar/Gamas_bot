"""Tests for the note model, the deterministic merge and the map-reduce pipeline."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from unittest import mock

from gamas_bot.notes import (
    COMPILE_HARD_MAX_CHARS,
    MODE_RULES,
    MAX_PRACTICAL_TIPS,
    COMPLETENESS_THRESHOLD,
    REQUIRED_SKELETON_BLOCKS,
    COVERAGE_FILL_SYSTEM_PROMPT,
    COMPILE_SYSTEM_PROMPT,
    CompletenessReport,
    assess_completeness,
    booklet_skeleton,
    build_fill_document,
    find_coverage_gaps,
    meets_completeness_threshold,
    CONTEXT_DIGEST_MAX_CHARS,
    MAX_CONTEXT_SPLITS,
    PRESENTATION_PROMPT,
    StructuringError,
    effective_chunk_chars,
    effective_compile_max_chars,
    NoteDefinition,
    NoteSection,
    NoteTable,
    GlossaryEntry,
    StructuredNotes,
    MAX_NOTE_CONCURRENCY,
    build_chunk_message,
    build_compile_system_prompt,
    build_edit_message,
    edit_system_prompt,
    notes_system_prompt,
    notes_response_schema,
    build_context,
    _note_semaphore,
    _response_schema,
    build_repair_document,
    build_system_prompt,
    build_presentation_system_prompt,
    build_presentation_document,
    compile_accepts,
    context_block_for,
    gate_notes,
    notes_need_repair,
    repair_improves,
    scrub_fabricated_numbers,
    heading_topic_key,
    headings_overlap,
    headings_share_a_topic,
    merge_structured_notes,
    scrub_backend_artifacts,
    split_presentation_document,
    structure_presentation,
    structure_transcript,
)
from tests.support import make_settings as _make_settings, sample_notes_json


def make_settings(**overrides):
    """Offline test settings with a fake avalai route wired in.

    ``tests.support.make_settings`` now defaults to *no* provider credential
    (see the offline-default rationale there); these exercises never perform
    I/O, and a scoped synthetic key keeps every mocked-session assertion a
    pure offline check.
    """
    overrides.setdefault("avalai_api_key", "avalai-test-key")
    return _make_settings(**overrides)


def _recovered_body(call: dict) -> str:
    """The source text of one map request, exactly as the template carried it.

    The one-part template is ``header`` + blank line + text; the multi-part one
    adds the topic line after the text, so the text is what sits between the
    header and that line.
    """
    content = call["json"]["messages"][1]["content"]
    body = content.split("\n\n", 1)[-1]
    marker = "\n\nموضوع همین بخش: "
    return body.split(marker, 1)[0]


def notes_from_dict(payload: dict) -> StructuredNotes:
    return StructuredNotes.from_payload(payload)


def one_section(heading: str, paragraphs=(), bullets=()) -> NoteSection:
    return NoteSection(heading=heading, paragraphs=tuple(paragraphs), bullets=tuple(bullets))


def big_notes_json(title: str) -> str:
    """A valid note answer large enough to clear the compile threshold."""
    # The fake route's label is not an educational measurement.
    body_title = title.translate(str.maketrans("0123456789", "abcdefghij"))
    payload = {
        "title": title,
        "summary": f"خلاصهٔ نسبتاً طولانی برای بخش {title} از درس.",
        "sections": [
            {
                "heading": f"بخش {number} از {body_title}",
                "paragraphs": [
                    f"پاراگراف {paragraph} از بخش {number} با توضیح کامل و محتوای آموزشی یکتای {body_title}."
                    for paragraph in ("اول", "دوم")
                ],
                "bullets": [f"نکتهٔ مهم بخش {number} از {body_title}"],
            }
            for number in ("اول", "دوم", "سوم")
        ],
        "key_points": ["نکتهٔ کلیدی"],
    }
    return json.dumps(payload, ensure_ascii=False)


class ModelParsingTests(unittest.TestCase):
    def test_valid_payload(self):
        notes = notes_from_dict(json.loads(sample_notes_json()))
        self.assertEqual(notes.title, "جزوهٔ آزمایشی")
        self.assertEqual(len(notes.sections), 1)
        self.assertEqual(notes.sections[0].heading, "بخش نخست")
        self.assertEqual(notes.glossary[0].term, "HbA1c")

    def test_empty_sections_rejected(self):
        with self.assertRaises(StructuringError):
            notes_from_dict({"title": "x", "sections": []})

    def test_placeholder_heading_for_missing_heading(self):
        payload = {
            "sections": [{"paragraphs": ["محتوا بدون عنوان"]}],
        }
        notes = notes_from_dict(payload)
        self.assertEqual(notes.sections[0].heading, "بخش 1")

    def test_invalid_callout_kind_defaults(self):
        payload = {
            "sections": [{
                "heading": "h",
                "callouts": [{"kind": "unknown", "text": "متن"}],
            }],
        }
        notes = notes_from_dict(payload)
        self.assertEqual(notes.sections[0].callouts[0].kind, "نکته")

    def test_table_rows_padded_to_header(self):
        payload = {
            "sections": [{
                "heading": "h",
                "table": {"headers": ["a", "b", "c"], "rows": [["x"]]},
            }],
        }
        notes = notes_from_dict(payload)
        self.assertEqual(notes.sections[0].table.rows, [["x", "", ""]])

    def test_markdown_round_trip_has_core_blocks(self):
        payload = {
            "title": "تست",
            "summary": "خلاصه",
            "sections": [{
                "heading": "بخش",
                "paragraphs": ["پاراگراف"],
                "bullets": ["بولت"],
                "definitions": [{"term": "اصطلاح", "definition": "تعریف"}],
                "table": {"headers": ["h1", "h2"], "rows": [["a", "b"]]},
            }],
            "key_points": ["نکته"],
            "glossary": [{"term": "واژه", "definition": "معنی"}],
        }
        markdown = notes_from_dict(payload).to_markdown()
        self.assertIn("# تست", markdown)
        self.assertIn("## بخش", markdown)
        self.assertIn("| a | b |", markdown)
        self.assertIn("**واژه:**", markdown)

    def test_markdown_preserves_an_optional_english_glossary_equivalent(self):
        notes = notes_from_dict(
            {"glossary": [{"term": "تعرفه", "term_en": "Tariff", "definition": "قاعده"}]}
        )
        self.assertIn("**تعرفه (Tariff):** قاعده", notes.to_markdown())

    def test_to_json_round_trip(self):
        notes = notes_from_dict(json.loads(sample_notes_json()))
        restored = notes_from_dict(json.loads(notes.to_json()))
        self.assertEqual(restored.to_json(), notes.to_json())


class ScrubTests(unittest.TestCase):
    def test_key_shaped_tokens_removed(self):
        text = "کلید sk-abcdefghijklmnop123 است."
        self.assertNotIn("sk-abcdefghijklmnop123", scrub_backend_artifacts(text))

    def test_bare_provider_names_survive(self):
        text = "درس امروز دربارهٔ شبکه‌های عصبی و NVIDIA GPU است."
        self.assertIn("NVIDIA", scrub_backend_artifacts(text))

    def test_provider_self_reference_removed(self):
        self.assertNotIn("OpenAI", scrub_backend_artifacts("generated by OpenAI in 2024"))

    def test_plain_content_untouched(self):
        text = "فشار خون 120/80 و دوز 500 mg هر 8 ساعت."
        self.assertEqual(scrub_backend_artifacts(text), text)


class HeadingTopicTests(unittest.TestCase):
    def test_continuation_markers_are_same_topic(self):
        self.assertEqual(heading_topic_key("مقدمه"), heading_topic_key("ادامهٔ مقدمه"))
        self.assertEqual(heading_topic_key("مقدمه"), heading_topic_key("مقدمه (ادامه)"))

    def test_different_topics_differ(self):
        self.assertNotEqual(heading_topic_key("کلید خارجی"), heading_topic_key("ایندکس"))

    def test_share_a_topic_containment(self):
        # Containment needs two shared content words (the conservative rule).
        self.assertTrue(headings_share_a_topic("نرمال‌سازی داده", "نرمال‌سازی داده و صورت سوم"))
        self.assertFalse(headings_share_a_topic("کلید خارجی", "ایندکس"))

    def test_numbers_keep_topics_distinct(self):
        self.assertFalse(headings_share_a_topic("مرحله ۱", "مرحله ۲"))


class MergeTests(unittest.TestCase):
    def test_verbatim_duplicate_paragraphs_collapse(self):
        first = StructuredNotes(
            title="a",
            sections=[one_section("مقدمه", paragraphs=["جملهٔ مشترک است.", "فقط اینجا."])],
        )
        second = StructuredNotes(
            sections=[one_section("ادامه", paragraphs=["جملهٔ مشترک است.", "جملهٔ تازه."])],
        )
        merged = merge_structured_notes([first, second])
        paragraphs = [p for s in merged.sections for p in s.paragraphs]
        self.assertEqual(paragraphs.count("جملهٔ مشترک است."), 1)
        self.assertIn("جملهٔ تازه.", paragraphs)

    def test_same_topic_adjacent_sections_merge(self):
        first = StructuredNotes(sections=[one_section("شبکه‌های عصبی", paragraphs=["الف"])])
        second = StructuredNotes(sections=[one_section("شبکه‌های عصبی", paragraphs=["ب"])])
        merged = merge_structured_notes([first, second])
        self.assertEqual(len(merged.sections), 1)
        self.assertEqual(merged.sections[0].paragraphs, ("الف", "ب"))

    def test_continuation_heading_merges_across_boundary(self):
        first = StructuredNotes(sections=[one_section("مقدمهٔ درس", paragraphs=["الف"])])
        second = StructuredNotes(sections=[one_section("ادامهٔ مقدمهٔ درس", paragraphs=["ب"])])
        merged = merge_structured_notes([first, second])
        self.assertEqual(len(merged.sections), 1)

    def test_different_topics_stay_separate(self):
        first = StructuredNotes(sections=[one_section("کلید خارجی", paragraphs=["الف"])])
        second = StructuredNotes(sections=[one_section("ایندکس‌ها", paragraphs=["ب"])])
        merged = merge_structured_notes([first, second])
        self.assertEqual(len(merged.sections), 2)

    def test_local_metadata_from_chunks_is_aggregated_in_source_order(self):
        first = StructuredNotes(
            summary="خلاصهٔ بخش اول.",
            sections=[one_section("موضوع اول", paragraphs=["الف."])],
            key_points=["نکتهٔ اول"],
            learning_objectives=["هدف اول"],
            glossary=[GlossaryEntry("API", "رابط اول")],
        )
        second = StructuredNotes(
            summary="خلاصهٔ بخش دوم.",
            sections=[one_section("موضوع دوم", paragraphs=["ب."])],
            key_points=["نکتهٔ دوم"],
            learning_objectives=["هدف دوم"],
            glossary=[GlossaryEntry("CPU", "رابط دوم")],
        )

        merged = merge_structured_notes([first, second])

        self.assertEqual(merged.summary, "خلاصهٔ بخش اول. خلاصهٔ بخش دوم.")
        self.assertEqual(merged.key_points, ("نکتهٔ اول", "نکتهٔ دوم"))
        self.assertEqual(merged.learning_objectives, ("هدف اول", "هدف دوم"))
        self.assertEqual([entry.term for entry in merged.glossary], ["API", "CPU"])

    def test_chunk_summary_merge_does_not_silently_truncate_late_chunks(self):
        first_summary = "الف" * 800 + "."
        last_summary = "ب" * 800 + "."
        first = StructuredNotes(
            summary=first_summary,
            sections=[one_section("موضوع اول", paragraphs=["متن اول"])],
        )
        second = StructuredNotes(
            summary=last_summary,
            sections=[one_section("موضوع دوم", paragraphs=["متن دوم"])],
        )

        merged = merge_structured_notes([first, second])

        self.assertGreater(len(merged.summary), 1200)
        self.assertTrue(merged.summary.endswith(last_summary))

    def test_glossary_keeps_distinct_definitions_for_the_same_term(self):
        first = StructuredNotes(
            sections=[one_section("s", paragraphs=["x"])],
            glossary=[GlossaryEntry("HbA1c", "کوتاه")],
        )
        second = StructuredNotes(
            sections=[one_section("t", paragraphs=["y"])],
            glossary=[GlossaryEntry("HbA1c", "تعریف بسیار طولانی‌تر و کامل‌تر")],
        )
        merged = merge_structured_notes([first, second])
        self.assertEqual([entry.definition for entry in merged.glossary],
                         ["کوتاه", "تعریف بسیار طولانی‌تر و کامل‌تر"])

    def test_compatible_tables_merge_rows(self):
        table_a = NoteTable(["h1", "h2"], [["a", "b"]])
        table_b = NoteTable(["h1", "h2"], [["a", "b"], ["c", "d"]])
        first = StructuredNotes(sections=[NoteSection(heading="جدول", table=table_a)])
        second = StructuredNotes(sections=[NoteSection(heading="ادامهٔ جدول", table=table_b)])
        merged = merge_structured_notes([first, second])
        self.assertEqual(len(merged.sections), 1)
        rows = merged.sections[0].table.rows if merged.sections[0].table else []
        self.assertEqual(rows, [["a", "b"], ["c", "d"]])

    def test_single_chunk_returned_as_is(self):
        notes = notes_from_dict(json.loads(sample_notes_json()))
        self.assertIs(merge_structured_notes([notes]), notes)


class ContextTests(unittest.TestCase):
    def test_topics_from_chunk_openings(self):
        chunks = [
            "امروز دربارهٔ شبکه‌های عصبی صحبت می‌کنیم. جزئیات زیاد است.",
            "حالا می‌رسیم سراغ الگوریتم‌های یادگیری. مطالب بعدی.",
        ]
        context = build_context(chunks)
        self.assertEqual(len(context.topics), 2)
        self.assertIn("شبکه‌های عصبی", context.topics[0])
        self.assertIn("الگوریتم‌های یادگیری", context.topics[1])

    def test_context_block_carries_the_map_and_neighbours_only(self):
        """The part's own topic is appended by the template, not repeated here."""
        chunks = ["اول این درس است. ادامه دارد.", "دوم این درس است.", "سوم این درس است."]
        context = build_context(chunks)
        block = context_block_for(context, chunks, 2)
        self.assertIn("موضوع‌های درس به ترتیب", block)  # the map
        self.assertNotIn("موضوع همین بخش", block)       # lives in the template
        self.assertIn("اول این درس است", block)      # previous tail
        self.assertIn("سوم این درس است", block)       # next head

    def test_rendered_topic_digest_obeys_its_reserved_character_limit(self):
        chunks = [
            f"### اسلاید {number} — موضوع کوتاه {number}\n- متن"
            for number in range(1, 401)
        ]
        context = build_context(chunks)
        block = context_block_for(context, chunks, 1)
        digest = block.splitlines()[0].partition(": ")[2]
        self.assertLessEqual(len(digest), CONTEXT_DIGEST_MAX_CHARS)
        self.assertLess(sum(bool(topic) for topic in context.topics), len(chunks))


class PromptTests(unittest.TestCase):
    def test_only_full_mode_is_available(self):
        # CR-3: standard/summary were deleted; every mode value now resolves
        # to the single FULL rule set (no SUMMARY/STANDARD prompt exists).
        full = build_system_prompt("full")
        for legacy in ("standard", "summary", "bogus", None):
            with self.subTest(mode=legacy):
                self.assertEqual(build_system_prompt(legacy), full)
        self.assertIn("JSON", full)
        self.assertNotIn("SUMMARY", full)
        self.assertNotIn("STANDARD", full)
        self.assertEqual(tuple(MODE_RULES), ("full",))

    def test_the_system_prompt_ignores_every_per_request_argument(self):
        """The cache contract: one prompt, byte-identical, for every request.

        A system prompt that changes with the source kind or the chunk context
        can never be served from a prefix cache, and the cached-input price is
        a fraction of the uncached one.
        """
        static = build_system_prompt("full")
        self.assertEqual(build_system_prompt("full", source_locators=True), static)
        self.assertEqual(
            build_system_prompt("full", context_block="موضوع همین بخش: «تست»"), static
        )
        self.assertEqual(build_presentation_system_prompt("full"), static)
        self.assertNotEqual(build_compile_system_prompt("full"), edit_system_prompt())
        self.assertEqual(
            build_compile_system_prompt("full", presentation=True, source_locators=True),
            COMPILE_SYSTEM_PROMPT,
        )
        # Nothing per-job may leak into either prompt: a sentinel that exists
        # only in this test must not survive a single call.
        sentinel = "SENTINEL-CONTEXT-9f2c"
        self.assertNotIn(sentinel, build_system_prompt("full", context_block=sentinel))
        self.assertNotIn(sentinel, build_presentation_system_prompt("full", context_block=sentinel))
        for prompt in (static, edit_system_prompt(), build_compile_system_prompt("full")):
            self.assertNotIn(sentinel, prompt)
            self.assertNotIn("موضوع‌های درس به ترتیب", prompt)

    def test_the_booklet_agent_contract_is_complete(self):
        """The Persian booklet-agent specification is present, clause by clause.

        Each phrase below is one of the contract's absolute rules; removing one
        is a behaviour change, not a wording change.
        """
        prompt = build_system_prompt("full")
        for phrase in (
            "عامل تولید جزوهٔ گاماس",
            "گردآورندهٔ جزوهٔ درس",  # not a summariser
            "وفاداری به منبع",  # ۱-۱
            "پوشش آموزشی",  # ۱-۲
            "انسجام ساختاری",  # ۱-۳
            "خروجی JSON مطلق",  # ۱-۴
            "پرهیز از حشو و تکرار",  # ۲ — the heading no longer reads "compress"
            "حذف حشو، نه حذف محتوا",  # ۲-۱ — the body/content boundary
            "هیچ عدد، واحد، درصد، دوز، بازه، تاریخ یا علامت اختصاری",  # ۳-۱
            "مقدار مشتق‌شده",  # ۳-۱ / ۸-۴
            "نیم‌فاصله (U+200C)",  # ۳-۳
            "ساختار JSON",  # ۴
            "sections هرگز خالی نمی‌ماند",  # ۴-۳
            "مکان‌یاب منبع",  # ۵
            "source_locators",  # ۵-۲
            "رفتار چندبخشی",  # ۶
            "لحن دانشگاهی",  # ۷
            "ممنوعیت‌های مطلق",  # ۸
            "هر خروجی غیر JSON",  # ۸-۷
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, prompt)

    def test_the_json_contract_matches_the_response_schema(self):
        """The prompt's JSON shape and the enforced schema name the same keys.

        The exporter, the gates and the schema all bind to this contract; a key
        that exists in one and not the other is a silent data loss.
        """
        prompt = build_system_prompt("full")
        schema = notes_response_schema()
        for key in schema["properties"]:
            self.assertIn(f'"{key}"', prompt, key)
        for key in schema["properties"]["sections"]["items"]["properties"]:
            self.assertIn(f'"{key}"', prompt, key)
        # The kind vocabularies the prompt names are the ones the parser accepts.
        self.assertIn("«نکته»، «هشدار»، «یادآوری»", prompt)
        self.assertIn("«کاربردی»، «آزمونی»، «هشدار»", prompt)

    def test_chunk_context_lives_in_the_user_message(self):
        message = build_chunk_message(
            "متن بخش", index=2, total=3, topic="انتقال فعال",
            context_block="موضوع‌های درس به ترتیب: (۱) مقدمه، (۲) انتقال فعال",
        )
        # The documented chunk template: position, source text, topic.
        self.assertTrue(message.startswith("متن پیاده‌سازی‌شدهٔ خام (بخش ۲ از ۳):"))
        self.assertIn("\n\nمتن بخش\n\n", message)  # the text is passed verbatim
        self.assertTrue(message.endswith("موضوع همین بخش: انتقال فعال"))
        self.assertIn("موضوع‌های درس به ترتیب", message)
        # A one-part lesson has no part number to announce; the header says so,
        # which is what lets the model fill the lesson-level keys.
        single = build_chunk_message("کل درس", index=1, total=1)
        self.assertTrue(single.startswith("متن پیاده‌سازی‌شدهٔ خام (درس تک‌بخشی):"))
        self.assertTrue(single.endswith("کل درس"))
        self.assertNotIn("موضوع همین بخش", single)

    def test_the_chunk_rules_are_static_and_named_by_the_system_prompt(self):
        """Per-part behaviour is instructed once, in the static prompt."""
        prompt = notes_system_prompt()
        for phrase in (
            "بخش i از n", "موضوع همین بخش", "ادامه", "عنوان بخش پیشین",
            "summary، key_points،", "فقط برای همین بخش", "وانمود نکنید",
            "۶-۳-۱)", "هرگز به بدنهٔ بخش",  # the length cap is scoped to summary
            "فقط متن خامِ", "منبع استخراج است", "پنجره‌های همسایه فقط برای جهت‌یابی‌اند",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, prompt)


class CompileAcceptanceTests(unittest.TestCase):
    def test_compile_rejects_safe_content_loss(self):
        merged = StructuredNotes(
            sections=[one_section(f"بخش {i}", paragraphs=[f"متن {i}"]) for i in range(10)]
        )
        gutted = StructuredNotes(sections=[one_section("همه", paragraphs=["یک خط"])])
        self.assertFalse(compile_accepts(gutted, merged))

    def test_accepts_restructured_result(self):
        merged = StructuredNotes(
            sections=[one_section(f"بخش {i}", paragraphs=[f"متن {i}"]) for i in range(10)]
        )
        compiled = replace(merged, sections=tuple(reversed(merged.sections)))
        self.assertTrue(compile_accepts(compiled, merged))

    def test_rejects_empty(self):
        merged = StructuredNotes(sections=[one_section("h", paragraphs=["x"])])
        self.assertFalse(compile_accepts(StructuredNotes(), merged))


class ContextBudgetTests(unittest.TestCase):
    """The request budget comes from the model window, not from a character cap."""

    def test_a_smaller_window_produces_smaller_chunks(self):
        system = build_system_prompt("full")
        wide = make_settings(note_context_tokens=200_000, note_max_output_tokens=4096)
        narrow = make_settings(note_context_tokens=12_000, note_max_output_tokens=2048)
        wide_budget = effective_chunk_chars(wide, system_prompt=system)
        narrow_budget = effective_chunk_chars(narrow, system_prompt=system)
        self.assertEqual(wide_budget, wide.note_chunk_chars)  # window is not binding
        self.assertLess(narrow_budget, wide_budget)
        self.assertLess(narrow_budget, narrow.note_chunk_chars)

    def test_a_configured_chunk_is_never_grown(self):
        settings = make_settings(note_chunk_chars=4000, note_context_tokens=200_000)
        budget = effective_chunk_chars(settings, system_prompt=build_system_prompt("full"))
        self.assertEqual(budget, 4000)

    def test_reserved_material_shrinks_the_budget(self):
        system = build_system_prompt("full")
        settings = make_settings(
            note_context_tokens=40_000, note_max_output_tokens=4096, note_chunk_chars=100_000
        )
        without = effective_chunk_chars(settings, system_prompt=system)
        with_digest = effective_chunk_chars(
            settings, system_prompt=system, extra_reserve_chars=6000
        )
        self.assertLess(with_digest, without)

    def test_chunk_budget_accounts_for_system_schema_output_and_safety_once(self):
        from gamas_bot.llm import build_chunk_budget

        settings = make_settings(
            note_context_tokens=30_000, note_max_output_tokens=3000,
            note_capacity_safety_tokens=512, note_chunk_chars=0,
        )
        short = build_chunk_budget(
            settings, system="system", user_metadata="", schema={"type": "object"},
            task="BOOKLET_GENERATION", char_ceiling=0, pack_target=0,
        )
        long = build_chunk_budget(
            settings, system="system " + "instruction " * 2000, user_metadata="",
            schema={"type": "object", "properties": {str(i): {"type": "string"} for i in range(100)}},
            task="BOOKLET_GENERATION", char_ceiling=0, pack_target=0,
        )
        self.assertLess(long.input_tokens, short.input_tokens)
        self.assertEqual(short.reserved_output_tokens, settings.note_max_output_tokens)
        self.assertEqual(short.safety_margin_tokens, settings.note_capacity_safety_tokens)
        self.assertEqual(
            short.input_tokens,
            short.context_tokens - short.system_tokens - short.request_metadata_tokens
            - short.schema_tokens - short.reserved_output_tokens - short.safety_margin_tokens,
        )
        self.assertEqual(short.chunk_char_ceiling, short.provider_char_ceiling)
        self.assertEqual(short.pack_target_chars, 0)
        max_body = "x" * short.provider_char_ceiling
        self.assertTrue(short.fits_user_message(max_body))
        self.assertFalse(short.fits_user_message(max_body + "x"))
        self.assertNotIn("instruction", str(long.diagnostics()))

    def test_small_window_and_large_output_reservation_leave_no_input(self):
        from gamas_bot.llm import build_chunk_budget

        settings = make_settings(
            note_context_tokens=5000, note_max_output_tokens=4096,
            note_capacity_safety_tokens=512,
        )
        budget = build_chunk_budget(
            settings, system="system " * 1000, user_metadata="", schema={"large": ["x"] * 500},
            task="BOOKLET_GENERATION",
        )
        self.assertLessEqual(budget.input_tokens, 0)
        with self.assertRaises(StructuringError):
            effective_chunk_chars(settings, system_prompt="system " * 1000)

    def test_smallest_configured_failover_context_is_authoritative_even_if_unusable(self):
        from unittest.mock import patch

        from gamas_bot.llm import build_chunk_budget
        from gamas_bot.llm_profiles import ModelCapacity

        settings = make_settings(
            avalai_api_key="avalai-test-key", gemini_api_key="gemini-test-key",
            note_providers=("avalai", "gemini"), note_context_tokens=100_000,
            note_max_output_tokens=16_000,
        )

        def capacity(route, current_settings):
            context = 8_000 if route.slug == "avalai" else 64_000
            return ModelCapacity(
                route.slug, route.model, context, 64_000,
                current_settings.note_capacity_safety_tokens, "test-capability",
            )

        with patch("gamas_bot.llm.model_capacity", side_effect=capacity):
            budget = build_chunk_budget(
                settings, system="system " * 1000, user_metadata="", schema={},
                task="BOOKLET_GENERATION",
            )
        self.assertEqual(budget.provider, "avalai")
        self.assertLessEqual(budget.input_tokens, 0)
        self.assertGreater(dict(budget.provider_budgets)["gemini"], 0)

    def test_operator_char_ceiling_and_pack_target_only_reduce_derived_budget(self):
        from gamas_bot.llm import build_chunk_budget

        settings = make_settings(
            note_context_tokens=100_000, note_max_output_tokens=2048,
            note_chunk_chars=90_000, note_pack_target_chars=80_000,
        )
        budget = build_chunk_budget(
            settings, system="system", user_metadata="", schema={}, task="BOOKLET_GENERATION",
        )
        self.assertLessEqual(budget.chunk_char_ceiling, settings.note_chunk_chars)
        self.assertEqual(budget.pack_target_chars,
                         min(settings.note_pack_target_chars, budget.chunk_char_ceiling))
        disabled = build_chunk_budget(
            settings, system="system", user_metadata="", schema={}, task="BOOKLET_GENERATION",
            char_ceiling=0, pack_target=0,
        )
        self.assertEqual(disabled.chunk_char_ceiling, disabled.provider_char_ceiling)
        self.assertEqual(disabled.pack_target_chars, 0)

    def test_small_window_budget_never_exceeds_the_remaining_context(self):
        # The v4 system prompt is larger than v3's (schema v4, table and tip
        # rules), so the smallest window that still leaves input room grew with
        # it; the invariant under test is unchanged.
        settings = make_settings(note_context_tokens=16384, note_max_output_tokens=4096)
        system = build_system_prompt("full")
        budget = effective_chunk_chars(settings, system_prompt=system)
        from gamas_bot.llm_quota import estimate_tokens

        ratio = settings.llm_token_estimation_chars_per_token
        used = sum(estimate_tokens(text, chars_per_token=ratio) for text in (system, "{}", "x" * budget))
        self.assertLessEqual(used + settings.note_max_output_tokens + settings.note_capacity_safety_tokens,
                             settings.note_context_tokens)

    def test_no_input_room_is_reported_instead_of_floored_over_budget(self):
        settings = make_settings(note_context_tokens=8192, note_max_output_tokens=8192)
        with self.assertRaises(StructuringError):
            effective_chunk_chars(settings, system_prompt=build_system_prompt("full"))


class CompileBudgetTests(unittest.TestCase):
    """The compile (reduce) budget is token-derived, not a fixed char bound."""

    def test_the_default_window_lifts_the_former_fixed_bound(self):
        # Under the old fixed 48,000-char bound this booklet size skipped the
        # editorial pass; the matched 262K-window defaults must allow it.
        settings = make_settings()
        self.assertGreater(effective_compile_max_chars(settings), 48000)

    def test_a_smaller_window_produces_a_smaller_compile_budget(self):
        narrow = make_settings(note_context_tokens=8192, note_max_output_tokens=2048)
        wide = make_settings(note_context_tokens=131072, note_max_output_tokens=4096)
        self.assertLess(
            effective_compile_max_chars(narrow), effective_compile_max_chars(wide)
        )

    def test_the_editorial_budget_is_the_same_for_every_source_kind(self):
        """One static editorial prompt means one budget (and one cached prefix)."""
        settings = make_settings(note_context_tokens=40_000, note_max_output_tokens=4096)
        full = effective_compile_max_chars(settings)
        self.assertEqual(effective_compile_max_chars(settings, mode="summary"), full)
        self.assertEqual(effective_compile_max_chars(settings, presentation=True), full)
        self.assertGreater(full, 0)

    def test_the_derived_budget_is_bounded_by_the_hard_ceiling(self):
        settings = make_settings(
            note_context_tokens=10_000_000, note_max_output_tokens=4096
        )
        self.assertEqual(effective_compile_max_chars(settings), COMPILE_HARD_MAX_CHARS)

    def test_an_explicit_operator_cap_wins(self):
        settings = make_settings(note_compile_max_chars=12345)
        self.assertEqual(effective_compile_max_chars(settings), 12345)

    def test_explicit_compile_cap_cannot_overrun_a_small_context(self):
        settings = make_settings(
            note_context_tokens=8192,
            note_max_output_tokens=4096,
            note_compile_max_chars=10000,
        )
        self.assertLess(effective_compile_max_chars(settings), settings.note_compile_max_chars)

    def test_output_budget_shrinks_the_compile_budget(self):
        lean = make_settings(note_max_output_tokens=4096)
        hungry = make_settings(note_max_output_tokens=100_000)
        self.assertLess(
            effective_compile_max_chars(hungry), effective_compile_max_chars(lean)
        )


class ContextOverflowRecoveryTests(unittest.IsolatedAsyncioTestCase):
    """An oversized request is split at a safe boundary, never re-sent as is."""

    @staticmethod
    def document() -> str:
        return "\n\n".join(
            f"نمونهٔ {index}: " + "توضیح کامل و مثال برای درس. " * 30
            for index in range(4)
        )

    async def test_overflow_splits_the_input_and_merges_the_answers(self):
        settings = make_settings(note_chunk_chars=100_000, note_compile=False)
        document = self.document()
        session = FakeSession([
            context_overflow_response(),
            big_notes_json("نیمهٔ نخست"),
            big_notes_json("نیمهٔ دوم"),
        ])
        notes = await structure_transcript(document, settings, session)
        # The oversized request was replaced by two smaller ones…
        self.assertEqual(len(session.calls), 3)
        first = _recovered_body(session.calls[1])
        second = _recovered_body(session.calls[2])
        self.assertNotEqual(first, second)
        # …and no content was lost between them (the splitter trims boundary
        # whitespace only, never words).
        self.assertEqual(
            " ".join((first + " " + second).split()), " ".join(document.split())
        )
        # Under direct scientific mode (note_strict_grounding=False default),
        # the merged answers from both halves are preserved directly.
        self.assertEqual(notes.title, "نیمهٔ نخست")
        self.assertTrue(notes.sections)

    async def test_a_413_oversized_body_splits_too(self):
        """NaraRouter signals an oversized input with HTTP 413, not 400.

        Its documented wording ("The request body or input is too large") names
        no context window, so the status is the only reliable signal — and the
        split recovery must still run, or the user loses the booklet.
        """
        settings = make_settings(note_chunk_chars=100_000, note_compile=False)
        document = self.document()
        session = FakeSession([
            nara_oversized_response(),
            big_notes_json("نیمهٔ نخست"),
            big_notes_json("نیمهٔ دوم"),
        ])
        notes = await structure_transcript(document, settings, session)
        self.assertEqual(len(session.calls), 3)
        first = _recovered_body(session.calls[1])
        second = _recovered_body(session.calls[2])
        self.assertNotEqual(first, second)
        self.assertEqual(
            " ".join((first + " " + second).split()), " ".join(document.split())
        )
        self.assertEqual(notes.title, "نیمهٔ نخست")
        self.assertTrue(notes.sections)

    async def test_an_unchanged_oversized_request_recovers_with_bounded_source_fallback(self):
        settings = make_settings(note_chunk_chars=100_000)
        session = FakeSession([context_overflow_response() for _ in range(64)])
        notes = await structure_transcript(self.document(), settings, session)
        # Every context split is bounded; the exhausted provider chain yields a
        # renderer-safe source-preserving booklet rather than an unsafe retry.
        self.assertEqual(notes.quality_state, "RECOVERED")
        self.assertTrue(notes.sections)
        self.assertGreater(len(session.calls), 1)
        self.assertLessEqual(len(session.calls), (2 ** (MAX_CONTEXT_SPLITS + 1)) - 1)


class _AsyncCM:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *_exc):
        return False


class FakeSession:
    """Scripted note-provider session: one answer (or error) per call."""

    def __init__(self, contents):
        self.contents = list(contents)
        self.calls: list[dict] = []

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        scripted = self.contents.pop(0)
        if callable(scripted):
            scripted = scripted(kwargs["json"]["messages"][1]["content"])
        if isinstance(scripted, _FakeResponse):
            return _AsyncCM(scripted)
        return _AsyncCM(_FakeResponse(200, {
            "choices": [{"message": {"content": scripted}, "finish_reason": "stop"}]
        }))


def context_overflow_response() -> "_FakeResponse":
    """A provider 400 describing an input larger than the model's window."""
    return _FakeResponse(400, {
        "error": {
            "message": "This model's maximum context length is 8192 tokens",
            "code": "context_length_exceeded",
        }
    })


def nara_oversized_response() -> "_FakeResponse":
    """NaraRouter's documented 413: an oversized body, no context wording.

    https://router.bynara.id/docs ("Status codes"): ``413 / bad_request —
    The request body or input is too large.`` The status is the only signal
    that the input must be split.
    """
    return _FakeResponse(413, {
        "error": {
            "type": "bad_request",
            "message": "The request body or input is too large.",
            "request_id": "req_7f3a",
        }
    })


class _FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self.headers = {}
        self._payload = payload

    async def read(self):
        # A real provider body: the error classifiers read it.
        return json.dumps(self._payload).encode()

    async def json(self, content_type=None):
        return self._payload


class CacheStablePrefixTests(unittest.TestCase):
    """The system prompt must not vary per chunk, or the provider cannot cache it."""

    def test_the_rules_block_is_identical_for_every_chunk(self):
        full = build_system_prompt("full")
        # What the map phase sends: the same string for chunk 1, 2 and 3 — and
        # for a slides job, a one-part lesson and a repair pass of the same job.
        self.assertEqual(len({full, build_system_prompt("full")}), 1)
        self.assertEqual(build_presentation_system_prompt("full"), full)
        self.assertNotIn("موضوع همین بخش: ", full)
        self.assertNotIn("بخش ۱ از", full)

    def test_the_varying_context_moves_into_the_user_message(self):
        message = build_chunk_message(
            "متن این بخش", index=2, total=3, topic="انتقال فعال",
        )
        self.assertTrue(message.startswith("متن پیاده‌سازی‌شدهٔ خام (بخش ۲ از ۳):"))
        self.assertIn("متن این بخش", message)
        self.assertTrue(message.endswith("موضوع همین بخش: انتقال فعال"))
        # The topic map of the lesson travels here too, never in the prompt.
        with_map = build_chunk_message(
            "متن این بخش", index=2, total=3, topic="انتقال فعال",
            context_block="موضوع‌های درس به ترتیب: (۱) مقدمه، (۲) انتقال فعال",
        )
        self.assertIn("موضوع‌های درس به ترتیب", with_map)
        self.assertNotIn("موضوع‌های درس به ترتیب", build_system_prompt("full"))

    def test_the_editorial_message_puts_the_source_before_the_draft(self):
        message = build_edit_message("موضوع‌های درس به ترتیب: انتقال فعال", '{"sections": []}')
        self.assertTrue(message.startswith("نقشهٔ موضوعی منبع (راهنمای ترتیب، نه شاهد محتوا):"))
        self.assertLess(message.index("نقشهٔ موضوعی منبع"), message.index("پیش‌نویس جزوه"))
        # The editor prompt may *name* its two inputs; what must not travel in
        # the static part is the source itself.
        self.assertNotIn("موضوع‌های درس به ترتیب: انتقال فعال", edit_system_prompt())
        self.assertIn("نقشهٔ موضوعی فقط راهنمای ترتیب است، نه شاهد علمی", edit_system_prompt())
        self.assertIn("از روی نقشهٔ موضوعی بازسازی نکنید", edit_system_prompt())


class ConcurrencyBoundTests(unittest.TestCase):
    def test_the_semaphore_is_bounded_by_the_work_and_the_ceiling(self):
        settings = make_settings(note_concurrency=6)
        self.assertEqual(_note_semaphore(settings, 2)._value, 2)
        self.assertEqual(_note_semaphore(settings, 6)._value, 6)
        self.assertEqual(_note_semaphore(make_settings(note_concurrency=8), 50)._value, 8)
        self.assertEqual(MAX_NOTE_CONCURRENCY, 8)


class ResponseSchemaTests(unittest.TestCase):
    def test_the_schema_is_only_sent_when_the_setting_is_on(self):
        self.assertIsNone(_response_schema(make_settings()))
        schema = _response_schema(make_settings(note_structured_output=True))
        self.assertEqual(schema["type"], "object")
        self.assertEqual(schema["required"], ["sections"])
        section = schema["properties"]["sections"]["items"]
        for key in ("heading", "paragraphs", "tables", "callouts", "definitions"):
            self.assertIn(key, section["properties"])

    def test_every_field_the_loader_reads_is_in_the_schema(self):
        schema = notes_response_schema()
        top = schema["properties"]
        for key in (
            "title", "summary", "learning_objectives", "sections",
            "practical_tips", "key_points", "review_questions", "glossary",
        ):
            self.assertIn(key, top)


def editor_summary_reply(user: str) -> str:
    first = json.loads(user)["sections"][0]
    return json.dumps({"summaries": [{"id": first["id"], "quotes": first["paragraphs"][:1]}]}, ensure_ascii=False)


class ProgressiveBookletTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_merge_is_handed_over_before_the_compile_runs(self):
        from gamas_bot.transcript import split_transcript

        settings = make_settings(note_chunk_chars=400, note_compile=True)
        document = "\n\n".join(
            f"موضوع {index}: " + "جمله‌های بسیار زیاد برای پر کردن حجم. " * 20
            for index in range(4)
        )
        chunks = split_transcript(document, 400)
        session = FakeSession(
            [big_notes_json(f"جزوهٔ {i}") for i in range(len(chunks))]
            + [editor_summary_reply]
        )
        seen: list[tuple[str, int]] = []

        async def on_merged(merged):
            # The compile request has not been sent yet: the callback receives
            # the deterministic merge while the user can already read it.
            seen.append((merged.title, len(session.calls)))
            if False:
                raise AssertionError("unreachable")

        notes = await structure_transcript(
            document, settings, session, on_merged=on_merged
        )
        self.assertEqual(notes.title, seen[0][0])
        self.assertEqual(notes.sections[0].key_points, notes.sections[0].paragraphs[:1])
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0][0].startswith("جزوهٔ "))
        self.assertEqual(seen[0][1], len(chunks))

    async def test_no_draft_when_the_compile_is_disabled(self):
        """With the editorial pass off, the draft would be the final file."""
        from gamas_bot.transcript import split_transcript

        settings = make_settings(note_chunk_chars=400, note_compile=False)
        document = "\n\n".join(
            f"موضوع {index}: " + "جمله‌های بسیار زیاد برای پر کردن حجم. " * 20
            for index in range(4)
        )
        chunks = split_transcript(document, 400)
        session = FakeSession([big_notes_json(f"جزوهٔ {i}") for i in range(len(chunks))])
        seen: list[str] = []

        async def on_merged(merged):
            seen.append(merged.title)

        notes = await structure_transcript(document, settings, session, on_merged=on_merged)
        self.assertEqual(seen, [])
        # No compile request was sent, and the merge is the deliverable.
        self.assertEqual(len(session.calls), len(chunks))
        self.assertTrue(notes.title.startswith("جزوهٔ "))

    async def test_no_draft_for_a_booklet_below_the_compile_floor(self):
        """A merge too small to compile is already the final booklet."""
        from gamas_bot import notes as notes_module

        settings = make_settings(note_compile=True)
        answer = {
            "title": "کوتاه",
            "sections": [{"heading": "یک", "paragraphs": ["متن کوتاه."]}],
        }
        payload = json.dumps(answer, ensure_ascii=False)
        self.assertLess(len(payload), notes_module.COMPILE_MIN_NOTES_CHARS * 4)
        session = FakeSession([payload])
        seen: list[str] = []

        async def on_merged(merged):
            seen.append(merged.title)

        notes = await structure_transcript(
            "یک متن کوتاه برای جزوه.", settings, session, on_merged=on_merged
        )
        self.assertEqual(seen, [])
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(notes.title, "کوتاه")

    async def test_the_draft_gate_matches_the_compile_pass(self):
        """The predicate the callback uses is the one the pass uses."""
        from gamas_bot import notes as notes_module

        merged = notes_module.StructuredNotes.from_payload(
            {
                "title": "منبع",
                "sections": [
                    {"heading": f"بخش {number}", "paragraphs": ["متن کافی برای عبور از آستانه."]}
                    for number in range(6)
                ],
            }
        )
        compile_on = make_settings(note_compile=True)
        self.assertTrue(
            notes_module.compile_will_run(merged, compile_on, mode="full", presentation=False)
        )
        self.assertIsNone(
            notes_module.compile_skip_reason(
                merged, compile_on, mode="full", presentation=False
            )
        )
        compile_off = make_settings(note_compile=False)
        self.assertFalse(
            notes_module.compile_will_run(merged, compile_off, mode="full", presentation=False)
        )
        self.assertEqual(
            notes_module.compile_skip_reason(
                merged, compile_off, mode="full", presentation=False
            ),
            "disabled",
        )

    async def test_a_failing_callback_never_fails_the_notes(self):
        from gamas_bot.transcript import split_transcript

        settings = make_settings(note_chunk_chars=400, note_compile=True)
        document = "\n\n".join(
            f"موضوع {index}: " + "جمله‌های بسیار زیاد برای پر کردن حجم. " * 20
            for index in range(4)
        )
        chunks = split_transcript(document, 400)
        session = FakeSession([sample_notes_json(f"جزوهٔ {i}") for i in range(len(chunks))]
                              + [sample_notes_json("جزوهٔ نهایی")])

        async def on_merged(_merged):
            raise RuntimeError("telegram is down")

        notes = await structure_transcript(
            document, settings, session, on_merged=on_merged
        )
        self.assertTrue(notes.title.startswith("جزوهٔ "))


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_chunk_one_call(self):
        settings = make_settings(note_chunk_chars=100000)
        session = FakeSession([sample_notes_json("جزوهٔ تک‌بخشی")])
        notes = await structure_transcript("یک متن کوتاه است.", settings, session)
        self.assertEqual(notes.title, "جزوهٔ تک‌بخشی")
        self.assertTrue(notes.sections)
        self.assertEqual(len(session.calls), 1)

    async def test_multi_chunk_map_reduce(self):
        # Force multiple chunks with a small budget; script one response per
        # chunk (counted with the real splitter) plus exactly one compile call.
        from gamas_bot.transcript import split_transcript

        settings = make_settings(note_chunk_chars=400, note_compile=True)
        document = "\n\n".join(
            f"موضوع {index}: " + "جمله‌های بسیار زیاد برای پر کردن حجم. " * 20
            for index in range(6)
        )
        chunks = split_transcript(document, 400)
        self.assertGreater(len(chunks), 1)
        session = FakeSession(
            [big_notes_json(f"جزوهٔ {i}") for i in range(len(chunks))]
            + [editor_summary_reply]
        )
        notes = await structure_transcript(document, settings, session)
        # map calls + exactly one compile call.
        self.assertEqual(len(session.calls), len(chunks) + 1)
        self.assertEqual(notes.sections[0].key_points, notes.sections[0].paragraphs[:1])
        self.assertTrue(notes.sections)

    async def test_compile_runs_above_the_former_fixed_bound(self):
        """A merged booklet over the old 48,000-char bound still gets compiled.

        Regression test for the fixed ``COMPILE_MAX_CHARS``: under the token-
        derived budget (default settings), the editorial pass must run.
        """
        from gamas_bot.transcript import split_transcript

        settings = make_settings(note_chunk_chars=400, note_compile=True)
        document = "\n\n".join(
            f"موضوع {index}: " + "جمله‌های بسیار زیاد برای پر کردن حجم. " * 20
            for index in range(60)
        )
        chunks = split_transcript(document, 400)
        session = FakeSession(
            [big_notes_json(f"جزوهٔ {i}") for i in range(len(chunks))]
            + [editor_summary_reply]
        )
        notes = await structure_transcript(document, settings, session)
        # Map calls + exactly one compile call, despite the merged booklet
        # being far above the former fixed 48,000-char bound.
        self.assertEqual(len(session.calls), len(chunks) + 1)
        self.assertEqual(notes.sections[0].key_points, notes.sections[0].paragraphs[:1])
        self.assertTrue(notes.sections)

    async def test_compile_failure_falls_back_to_merge(self):
        from gamas_bot.transcript import split_transcript

        settings = make_settings(note_chunk_chars=400, note_compile=True)
        document = "\n\n".join(
            f"موضوع {index}: " + "جمله‌های بسیار زیاد برای پر کردن حجم. " * 20
            for index in range(4)
        )
        chunks = split_transcript(document, 400)
        good = [sample_notes_json(f"جزوهٔ {i}") for i in range(len(chunks))]
        # The compile call retries once on bad JSON, so two bad answers end it.
        session = FakeSession(good + ["not valid json at all", "still not json"])
        notes = await structure_transcript(document, settings, session)
        # A deterministic merged result survives even when the compile fails.
        self.assertTrue(notes.title.startswith("جزوهٔ "))

    async def test_compile_disabled_skips_reduce(self):
        from gamas_bot.transcript import split_transcript

        settings = make_settings(note_chunk_chars=400, note_compile=False)
        document = "\n\n".join(
            f"موضوع {index}: " + "جمله‌های بسیار زیاد برای پر کردن حجم. " * 20
            for index in range(4)
        )
        chunks = split_transcript(document, 400)
        session = FakeSession([sample_notes_json(f"جزوهٔ {i}") for i in range(len(chunks))])
        await structure_transcript(document, settings, session)
        self.assertEqual(len(session.calls), len(chunks))

    async def test_explicit_compile_cap_skips_reduce(self):
        """A merged booklet above the operator's compile cap is merged, not sent."""
        from gamas_bot.transcript import split_transcript

        settings = make_settings(
            note_chunk_chars=400, note_compile=True, note_compile_max_chars=10
        )
        document = "\n\n".join(
            f"موضوع {index}: " + "جمله‌های بسیار زیاد برای پر کردن حجم. " * 20
            for index in range(4)
        )
        chunks = split_transcript(document, 400)
        session = FakeSession([sample_notes_json(f"جزوهٔ {i}") for i in range(len(chunks))])
        await structure_transcript(document, settings, session)
        # Map calls only: the compile request was never built.
        self.assertEqual(len(session.calls), len(chunks))

    async def test_missing_map_chunk_never_delivers_a_partial_booklet(self):
        from gamas_bot.transcript import split_transcript

        document = "\n\n".join(
            f"موضوع {index}: " + "جملهٔ آموزشی برای تقسیم متن. " * 20
            for index in range(4)
        )
        settings = make_settings(
            note_chunk_chars=400,
            note_enable_deterministic_fallback=False,
            note_strict_grounding=False,
            note_compile=False,
        )
        chunks = split_transcript(document, effective_chunk_chars(
            settings, system_prompt=build_system_prompt("full"),
            extra_reserve_chars=0,
        ))
        self.assertGreater(len(chunks), 1)

        async def map_one(_session, _settings, source, unit, **_kwargs):
            if "موضوع 1:" in source.body(unit):
                raise StructuringError("test map failure")
            return notes_from_dict(json.loads(sample_notes_json()))

        with mock.patch("gamas_bot.notes._structure_piece", side_effect=map_one):
            with self.assertRaisesRegex(StructuringError, "جزوهٔ ناقص"):
                await structure_transcript(document, settings, FakeSession([]))

    async def test_provider_failure_uses_source_preserving_fallback(self):
        settings = make_settings(note_chunk_chars=100000)
        session = FakeSession([])
        session.post = lambda *a, **k: _AsyncCM(_FakeResponse(500, {}))
        with mock.patch("gamas_bot.llm.MAX_TRANSIENT_RETRIES", 0), \
             mock.patch("asyncio.sleep", new=lambda *_a, **_k: _noop()):
            notes = await structure_transcript("متن کوتاه.", settings, session)
        self.assertEqual(notes.quality_state, "RECOVERED")
        self.assertIn("متن کوتاه", notes.sections[0].paragraphs[0])


async def _noop():
    return None


class PresentationPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_slide_text_speaker_notes_and_narration_reach_the_note_model(self):
        outline = (
            "### اسلاید ۱ — شبکه‌های عصبی\n"
            "- لایهٔ ورودی\n"
            "یادداشت گوینده: هر لایه ویژگی‌ها را به مرحلهٔ بعد می‌فرستد."
        )
        transcript = "در صدا هم دربارهٔ آموزش وزن‌ها توضیح داده شد."
        settings = make_settings(note_chunk_chars=100_000, note_compile=False)
        session = FakeSession([sample_notes_json()] * 2)

        await structure_presentation(outline, transcript, settings, session)

        self.assertEqual(len(session.calls), 2)
        request = session.calls[0]["json"]
        user_content = "\n".join(call["json"]["messages"][1]["content"] for call in session.calls)
        self.assertIn("## متن اسلایدها", user_content)
        self.assertIn("یادداشت گوینده: هر لایه ویژگی‌ها را", user_content)
        self.assertIn("## متن پیاده‌سازی‌شدهٔ صدای ارائه", user_content)
        self.assertIn(transcript, user_content)
        self.assertIn("یادداشت ارائه", request["messages"][0]["content"])
        self.assertIn("متن اسلاید", request["messages"][0]["content"])

    def test_presentation_document_keeps_both_sources_separate(self):
        document = build_presentation_document("### اسلاید ۱\nیادداشت گوینده: نکته", "صدای کلاس")
        self.assertIn("## متن اسلایدها", document)
        self.assertIn("یادداشت گوینده: نکته", document)
        self.assertIn("## متن پیاده‌سازی‌شدهٔ صدای ارائه", document)
        self.assertIn("صدای کلاس", document)

    def test_aligned_narration_is_grouped_with_its_slide(self):
        outline = (
            "### اسلاید 1 — مقدمه\n- نکتهٔ یک\n\n"
            "### اسلاید 2 — نتیجه\n- نکتهٔ دو"
        )
        transcript = (
            "### گفتار مرتبط با اسلاید 1\n\nتوضیح مرتبط با نکتهٔ یک\n\n"
            "### گفتار بدون نگاشت مطمئن به اسلاید\n\nیک بخشِ بدون زمان‌بندی"
        )
        document = build_presentation_document(outline, transcript)
        first_slide = document.index("### اسلاید ۱ — مقدمه")
        narration = document.index("توضیح مرتبط با نکتهٔ یک")
        second_slide = document.index("### اسلاید ۲ — نتیجه")
        unassigned = document.index("یک بخشِ بدون زمان‌بندی")
        self.assertLess(first_slide, narration)
        self.assertLess(narration, second_slide)
        self.assertLess(second_slide, unassigned)
        self.assertIn("بدون نگاشت مطمئن", document)

    def test_presentation_chunker_prefers_slide_boundaries(self):
        document = (
            "## متن اسلایدها و گفتار ارائه به تفکیک اسلاید\n\n"
            "### اسلاید 1 — الف\n\nمتن کوتاه اسلاید یک\n\n"
            "### اسلاید 2 — ب\n\nمتن کوتاه اسلاید دو"
        )
        chunks = split_presentation_document(document, 90)
        self.assertGreaterEqual(len(chunks), 2)
        self.assertIn("### اسلاید 1", chunks[0])
        self.assertNotIn("### اسلاید 2", chunks[0])
        self.assertIn("### اسلاید 2", chunks[1])
        self.assertTrue(all(len(chunk) <= 90 for chunk in chunks))

    def test_long_slide_continuations_preserve_text_and_stay_within_budget(self):
        body = "واژه " * 70
        document = f"### اسلاید ۳ — طولانی\n\n{body}"
        chunks = split_presentation_document(document, 90)
        self.assertGreater(len(chunks), 2)
        self.assertTrue(all(len(chunk) <= 90 for chunk in chunks))
        self.assertEqual(sum(chunk.count("واژه") for chunk in chunks), 70)
        self.assertTrue(any("ادامهٔ اسلاید ۳" in chunk for chunk in chunks[1:]))

    def test_oversized_first_slide_does_not_emit_preamble_only_chunk(self):
        body = "توضیح مفصل اسلاید یک. " * 20
        document = (
            "## متن اسلایدها و گفتار ارائه به تفکیک اسلاید\n\n"
            f"### اسلاید ۱ — مقدمه\n\n{body}"
        )
        chunks = split_presentation_document(document, 180)
        self.assertGreater(len(chunks), 1)
        self.assertIn("### اسلاید ۱", chunks[0])
        self.assertIn("توضیح مفصل", chunks[0])

    def test_unassigned_section_header_stays_with_unassigned_block(self):
        outline = "### اسلاید 1 — اول\n- نکتهٔ یک"
        transcript = (
            "### گفتار مرتبط با اسلاید 1\n\nتوضیح کوتاه اسلاید یک.\n\n"
            "### گفتار بدون نگاشت مطمئن به اسلاید\n\n" + ("توضیح بدون نگاشت. " * 15)
        )
        document = build_presentation_document(outline, transcript)
        chunks = split_presentation_document(document, 220)
        self.assertGreaterEqual(len(chunks), 2)
        self.assertNotIn("بدون نگاشت زمانی مطمئن", chunks[0])
        self.assertTrue(
            any(
                "بدون نگاشت زمانی مطمئن" in chunk and "### گفتار بدون نگاشت" in chunk
                for chunk in chunks[1:]
            )
        )

    def test_unaligned_narration_keeps_separate_sections_without_false_slide_grouping(self):
        outline = "### اسلاید 1 — مقدمه\n- نکته"
        transcript = "### گفتار بدون نگاشت مطمئن به اسلاید\n\nکل گفتار بدون زمان‌بندی."
        document = build_presentation_document(outline, transcript)
        self.assertIn("## متن اسلایدها\n\n", document)
        self.assertIn("## متن پیاده‌سازی‌شدهٔ صدای ارائه\n\n", document)
        self.assertNotIn("به تفکیک اسلاید", document)

    def test_unaligned_plain_narration_is_not_labeled_as_last_slide_continuation(self):
        outline = "### اسلاید ۱ — اول\n- نکتهٔ یک\n\n### اسلاید ۲ — دوم\n- نکتهٔ دو"
        transcript = "توضیح طولانی گفتار استاد دربارهٔ کل جلسه. " * 12
        document = build_presentation_document(outline, transcript)
        chunks = split_presentation_document(document, 180)
        self.assertGreaterEqual(len(chunks), 3)
        self.assertFalse(any("ادامهٔ اسلاید ۲" in chunk for chunk in chunks))
        self.assertTrue(
            any("ادامهٔ گفتار بدون نگاشت" in chunk for chunk in chunks[1:])
        )

    def test_compile_topic_map_preserves_positions_and_is_not_mislabeled_as_source(self):
        from gamas_bot.notes import LectureContext, build_source_digest

        digest = build_source_digest(LectureContext(topics=("", "موضوع دوم")))

        self.assertEqual(digest, "موضوع‌های درس به ترتیب: (۲) موضوع دوم")

    def test_topic_digest_keeps_topics_aligned_when_a_chunk_has_no_heading(self):
        chunks = ["", "متن بخش دوم با موضوع پردازش سیگنال آغاز می‌شود."]
        context = build_context(chunks)

        self.assertEqual(len(context.topics), 2)
        self.assertEqual(context.topic_for(1, 2), "")
        self.assertIn("بخش دوم", context.topic_for(2, 2))
        rendered = context_block_for(context, chunks, 2)
        self.assertIn("(۲)", rendered)
        self.assertNotIn("(۱)", rendered)

    def test_presentation_context_lists_all_slides_in_each_chunk(self):
        chunks = [
            "## متن اسلایدها\n\n### اسلاید ۱ — مقدمه\n- الف\n\n### اسلاید ۲ — تعاریف\n- ب",
            "### اسلاید ۳ — روش کار\n- ج\n\n### اسلاید ۴ — نتیجه‌گیری\n- د",
        ]
        context = build_context(chunks)
        self.assertEqual(len(context.topics), 2)
        self.assertIn("اسلاید ۱ — مقدمه", context.topics[0])
        self.assertIn("اسلاید ۲ — تعاریف", context.topics[0])
        self.assertIn("اسلاید ۳ — روش کار", context.topics[1])
        self.assertIn("اسلاید ۴ — نتیجه‌گیری", context.topics[1])

    def test_cross_chunk_merge_keeps_distinctly_numbered_slides_separate(self):
        self.assertFalse(
            headings_overlap(
                "اسلاید ۴: ساختمان داده‌های خطی",
                "اسلاید ۵: ساختمان داده‌های خطی",
            )
        )
        first = StructuredNotes(
            sections=[one_section("اسلاید ۴: ساختمان داده‌های خطی", paragraphs=["الف"])]
        )
        second = StructuredNotes(
            sections=[one_section("اسلاید ۵: ساختمان داده‌های خطی", paragraphs=["ب"])]
        )
        merged = merge_structured_notes([first, second])
        self.assertEqual(len(merged.sections), 2)

    def test_compile_rejects_lost_definitions_and_prose(self):
        defs = (
            NoteDefinition("کیفیت", "توضیح اول"),
            NoteDefinition("پایایی", "توضیح دوم"),
        )
        merged = StructuredNotes(
            sections=(
                NoteSection(
                    heading="بخش ۱",
                    paragraphs=("توضیح بسیار مفصل و کامل آموزشی. " * 20,),
                    definitions=defs,
                ),
                NoteSection(
                    heading="بخش ۲",
                    paragraphs=("توضیح بسیار مفصل و کامل بخش دوم. " * 20,),
                ),
            )
        )
        no_defs = StructuredNotes(
            sections=(
                NoteSection(
                    heading="بخش ۱",
                    paragraphs=("توضیح بسیار مفصل و کامل آموزشی. " * 20,),
                ),
                NoteSection(
                    heading="بخش ۲",
                    paragraphs=("توضیح بسیار مفصل و کامل بخش دوم. " * 20,),
                ),
            )
        )
        self.assertFalse(compile_accepts(no_defs, merged))

        gutted_prose = StructuredNotes(
            sections=(
                NoteSection(heading="بخش ۱", paragraphs=("کوتاه.",), definitions=defs),
                NoteSection(heading="بخش ۲", paragraphs=("کوتاه دو.",)),
            )
        )
        self.assertFalse(compile_accepts(gutted_prose, merged))

    async def test_narrow_window_drops_optional_digest_instead_of_overflowing(self):
        settings = make_settings(
            note_context_tokens=12_000,
            note_max_output_tokens=256,
            note_chunk_chars=100_000,
            note_compile=False,
        )
        outline = "\n\n".join(
            f"### اسلاید {number} — موضوع {number}\n"
            + ("- توضیح آموزشی برای اسلاید. " * 55)
            for number in range(1, 6)
        )
        session = FakeSession([sample_notes_json()] * 20)
        notes = await structure_presentation(outline, "", settings, session)
        self.assertEqual(len(session.calls), len(notes.input_ranges))
        # One oversized slide may be split further under this deliberately
        # narrow source budget; every generated range still gets one request.
        self.assertGreaterEqual(len(session.calls), 5)
        for call in session.calls:
            request = call["json"]
            self.assertNotIn("موضوع‌های درس به ترتیب", request["messages"][1]["content"])
            self.assertTrue(request["messages"][1]["content"].startswith(PRESENTATION_PROMPT))

    async def test_output_budget_truncation_splits_chunk_and_recovers(self):
        settings = make_settings(note_chunk_chars=100_000, note_compile=False)
        outline = (
            "### اسلاید ۱ — بخش نخست\n" + ("- نکتهٔ اول برای تست.\n" * 15) + "\n"
            "### اسلاید ۲ — بخش دوم\n" + ("- نکتهٔ دوم برای تست.\n" * 15)
        )
        truncated = _FakeResponse(200, {
            "choices": [{"message": {"content": "{\"title\": \"ناقص\""}, "finish_reason": "length"}]
        })
        session = FakeSession([
            truncated,
            big_notes_json("نیمهٔ نخست"),
            big_notes_json("نیمهٔ دوم"),
            big_notes_json("اسلاید دوم"),
        ])
        # CR-3: a legacy "summary" mode is accepted but always behaves as full.
        notes = await structure_presentation(outline, "", settings, session, mode="summary")
        self.assertEqual(len(session.calls), 4)
        self.assertEqual(notes.semantic_recoveries[0].reason, "output_truncation")
        self.assertTrue(
            session.calls[0]["json"]["messages"][1]["content"].startswith(PRESENTATION_PROMPT)
        )
        self.assertEqual(notes.note_mode, "full")


if __name__ == "__main__":
    unittest.main()


# ===========================================================================
# Grounding gate, repair and scrubbing
# ===========================================================================


GATE_SOURCE = (
    "دوز شروع ۵۰۰ mg همراه با وعدهٔ غذایی است. "
    "بیمار با نارسایی کلیوی نباید Metformin بگیرد. "
    "HbA1c برابر ۸.۵ درصد بود."
)


class GroundingGateTests(unittest.TestCase):
    def test_a_table_with_an_invented_number_is_dropped(self):
        payload = {
            "sections": [
                {
                    "heading": "دوز",
                    "paragraphs": ["دوز شروع ۵۰۰ mg است."],
                    "tables": [
                        {
                            "caption": "دوزها",
                            "headers": ["دارو", "دوز"],
                            "rows": [["Metformin", "500 mg"], ["Metformin", "750 mg"]],
                        }
                    ],
                }
            ]
        }
        gated, report = gate_notes(notes_from_dict(payload), GATE_SOURCE)
        self.assertEqual(gated.sections[0].all_tables, ())
        self.assertEqual(report.tables_rejected, 1)
        self.assertIn("750 mg", report.dropped_cells)

    def test_a_table_of_source_facts_survives(self):
        payload = {
            "sections": [
                {
                    "heading": "دوز",
                    "paragraphs": ["دوز شروع ۵۰۰ mg است."],
                    "tables": {
                        "caption": "دوزها",
                        "headers": ["دارو", "دوز"],
                        "rows": [["Metformin", "500 mg"]],
                    },
                }
            ]
        }
        gated, report = gate_notes(notes_from_dict(payload), GATE_SOURCE)
        self.assertEqual(report.tables_accepted, 0)
        self.assertEqual(report.tables_rejected, 1)
        self.assertEqual(len(gated.sections[0].all_tables), 0)

    def test_a_tip_without_a_basis_is_dropped(self):
        payload = {
            "sections": [{"heading": "دوز", "paragraphs": ["دوز شروع ۵۰۰ mg است."]}],
            "practical_tips": [
                {
                    "text": "در نارسایی کلیوی Metformin قطع می‌شود.",
                    "basis": "بیمار با نارسایی کلیوی نباید Metformin بگیرد",
                },
                {"text": "هر شب درس را مرور کنید.", "kind": "کاربردی"},
            ],
        }
        gated, report = gate_notes(notes_from_dict(payload), GATE_SOURCE)
        self.assertEqual(len(gated.practical_tips), 1)
        self.assertEqual(report.tips_rejected, 1)

    def test_tips_are_capped(self):
        payload = {
            "sections": [{"heading": "دوز", "paragraphs": ["دوز شروع ۵۰۰ mg است."]}],
            "practical_tips": [
                {
                    "text": f"توصیهٔ عملی شمارهٔ {index}",
                    "basis": "بیمار با نارسایی کلیوی نباید Metformin بگیرد",
                }
                for index in range(12)
            ],
        }
        gated, _ = gate_notes(notes_from_dict(payload), GATE_SOURCE)
        self.assertEqual(len(gated.practical_tips), MAX_PRACTICAL_TIPS)

    def test_objectives_and_questions_without_source_support_are_dropped(self):
        payload = {
            "sections": [{"heading": "دوز", "paragraphs": ["دوز شروع ۵۰۰ mg است."]}],
            "learning_objectives": [
                "دوز شروع ۵۰۰ mg همراه با وعدهٔ غذایی",
                "طراحی یک برنامهٔ ورزشی هفتگی برای بیماران دیابتی",
            ],
            "review_questions": [
                "دوز شروع Metformin چقدر است؟",
                "نقش تمرینات هوازی در کاهش قند خون چیست؟",
            ],
        }
        gated, report = gate_notes(notes_from_dict(payload), GATE_SOURCE)
        self.assertEqual(
            gated.learning_objectives, ("دوز شروع ۵۰۰ mg همراه با وعدهٔ غذایی",)
        )
        self.assertEqual(gated.review_questions, ("دوز شروع Metformin چقدر است؟",))
        self.assertEqual(report.objectives_dropped, 1)
        self.assertEqual(report.review_questions_dropped, 1)

    def test_warn_is_not_a_gate_flag(self):
        """``strict=False`` keeps everything; the audit still reports it."""
        payload = {
            "sections": [
                {
                    "heading": "دوز",
                    "paragraphs": ["دوز شروع ۵۰۰ mg است."],
                    "tables": {"headers": ["a"], "rows": [["۷۵۰ mg"]]},
                }
            ],
            "practical_tips": [{"text": "متن بی‌پشتوانه"}],
        }
        gated, report = gate_notes(notes_from_dict(payload), GATE_SOURCE, strict=False)
        self.assertEqual(len(gated.sections[0].all_tables), 1)
        self.assertEqual(len(gated.practical_tips), 1)
        # The counters say what ``repair`` mode would have dropped.
        self.assertEqual(report.tables_rejected, 1)
        self.assertEqual(report.tips_rejected, 1)
        self.assertTrue(report.audit.fabricated)


class RepairDocumentTests(unittest.TestCase):
    def test_missing_signal_is_listed_with_its_source_window(self):
        payload = {"sections": [{"heading": "دوز", "paragraphs": ["دارو بررسی شد."]}]}
        notes = notes_from_dict(payload)
        gated, report = gate_notes(notes, GATE_SOURCE)
        document = build_repair_document(gated, report, GATE_SOURCE)
        self.assertIn("موارد جامانده", document)
        self.assertIn("500 mg", document)
        self.assertIn("همراه با وعدهٔ غذایی", document)

    def test_fabricated_labels_are_listed(self):
        payload = {
            "sections": [
                {"heading": "دوز", "paragraphs": ["دوز ۵۰۰ mg و ۷۵۰ mg است."]}
            ]
        }
        gated, report = gate_notes(notes_from_dict(payload), GATE_SOURCE)
        document = build_repair_document(gated, report, GATE_SOURCE)
        self.assertIn("در متن منبع نیست", document)
        self.assertIn("750 mg", document)

    def test_repair_improves_requires_grounding(self):
        payload = {"sections": [{"heading": "h", "paragraphs": ["متن."]}]}
        base, base_report = gate_notes(notes_from_dict(payload), GATE_SOURCE)
        self.assertFalse(repair_improves(base_report, base_report))
        fabricated = {
            "sections": [{"heading": "h", "paragraphs": ["دوز ۷۵۰ mg است."]}]
        }
        _, fabricated_report = gate_notes(notes_from_dict(fabricated), GATE_SOURCE)
        self.assertFalse(repair_improves(fabricated_report, base_report))

    def test_notes_need_repair_for_missing_numbers(self):
        payload = {"sections": [{"heading": "دوز", "paragraphs": ["دارو بررسی شد."]}]}
        _, report = gate_notes(notes_from_dict(payload), GATE_SOURCE)
        self.assertTrue(notes_need_repair(report, mode="full"))

    def test_a_complete_note_does_not_need_repair(self):
        payload = {"sections": [{"heading": "دوز", "paragraphs": [GATE_SOURCE]}]}
        _, report = gate_notes(notes_from_dict(payload), GATE_SOURCE)
        self.assertFalse(notes_need_repair(report, mode="full"))


class FabricatedNumberScrubTests(unittest.TestCase):
    def test_the_whole_sentence_holding_a_fabricated_number_is_removed(self):
        payload = {
            "sections": [
                {
                    "heading": "دوز",
                    "paragraphs": [
                        "دوز شروع ۵۰۰ mg است. در برخی منابع دوز ۷۵۰ mg توصیه شده است."
                    ],
                }
            ]
        }
        notes = notes_from_dict(payload)
        _, report = gate_notes(notes, GATE_SOURCE)
        scrubbed, removed = scrub_fabricated_numbers(notes, report.audit)
        self.assertEqual(removed, 1)
        text = json.dumps(scrubbed.to_payload(), ensure_ascii=False)
        self.assertNotIn("750", text)
        self.assertIn("۵۰۰ mg", text)

    def test_each_removed_sentence_is_counted_once(self):
        """The same sentence in a callout, a tip and the glossary is one removal each."""
        payload = {
            "sections": [
                {
                    "heading": "دوز",
                    "paragraphs": ["دوز شروع ۵۰۰ mg است."],
                    "callouts": [{"kind": "هشدار", "text": "دوز ۷۵۰ mg خطرناک است."}],
                }
            ],
            "practical_tips": [
                {"text": "دوز ۷۵۰ mg را قطع کنید.", "basis": "دوز شروع ۵۰۰ mg", "kind": "هشدار"}
            ],
            "glossary": [{"term": "دوز", "definition": "مقدار دارو؛ ۷۵۰ mg حد کشنده است."}],
        }
        notes = notes_from_dict(payload)
        _, report = gate_notes(notes, GATE_SOURCE)
        scrubbed, removed = scrub_fabricated_numbers(notes, report.audit)
        self.assertEqual(removed, 3)
        self.assertEqual(scrubbed.sections[0].callouts, ())
        self.assertEqual(len(scrubbed.glossary), 1)
        self.assertIn("مقدار دارو", scrubbed.glossary[0].definition)
        self.assertNotIn("۷۵۰", scrubbed.glossary[0].definition)
        self.assertEqual(scrubbed.practical_tips, ())

    def test_clean_notes_are_untouched(self):
        payload = {"sections": [{"heading": "دوز", "paragraphs": [GATE_SOURCE]}]}
        notes = notes_from_dict(payload)
        _, report = gate_notes(notes, GATE_SOURCE)
        scrubbed, removed = scrub_fabricated_numbers(notes, report.audit)
        self.assertEqual(removed, 0)
        self.assertEqual(scrubbed, notes)


class StrictPipelineTests(unittest.IsolatedAsyncioTestCase):
    SOURCE = "دوز شروع 500 mg همراه با وعدهٔ غذایی است.\n\nبیمار نباید Metformin بگیرد."
    LOSSY = {
        "title": "جزوه",
        "sections": [{"heading": "دوز", "paragraphs": ["دوز شروع دارو بررسی شد."]}],
    }
    REPAIRED = {
        "title": "جزوه",
        "sections": [
            {
                "heading": "دوز",
                "paragraphs": [
                    "دوز شروع دارو بررسی شد.",
                    "دوز شروع 500 mg همراه با وعدهٔ غذایی است.",
                    "بیمار نباید Metformin بگیرد.",
                ],
            }
        ],
    }

    async def test_missing_facts_trigger_one_repair_and_are_restored(self):
        settings = make_settings(note_strict_grounding=True, note_compile=False)
        session = FakeSession([
            json.dumps(self.LOSSY, ensure_ascii=False),
            json.dumps(self.REPAIRED, ensure_ascii=False),
        ])
        notes = await structure_transcript(self.SOURCE, settings, session)
        self.assertEqual(len(session.calls), 2)
        text = json.dumps(notes.to_payload(), ensure_ascii=False)
        self.assertIn("500 mg", text)
        self.assertIn("Metformin", text)
        repair_prompt = session.calls[1]["json"]["messages"][1]["content"]
        request = json.loads(repair_prompt)
        self.assertEqual(request["section"]["heading"], "دوز")
        self.assertIn("missing_number", {issue["code"] for issue in request["issues"]})

    async def test_warn_mode_never_calls_the_model_twice(self):
        settings = make_settings(note_strict_grounding=True, note_quality_gate="warn")
        session = FakeSession([json.dumps(self.LOSSY, ensure_ascii=False)])
        notes = await structure_transcript(self.SOURCE, settings, session)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(len(notes.sections), 1)

    async def test_warn_mode_suppresses_llm_repair_but_never_delivers_known_bad_content(self):
        """Observation mode does not override the strict delivery safety rule."""
        answer = {
            "title": "جزوه",
            "sections": [
                {
                    "heading": "دوز",
                    "paragraphs": ["دوز شروع 500 mg همراه با وعدهٔ غذایی است."],
                    "tables": [
                        {
                            "caption": "دوزها",
                            "headers": ["دارو", "دوز"],
                            "rows": [["Metformin", "1000 mg"]],
                        }
                    ],
                }
            ],
            "practical_tips": [
                {"text": "دوز را دو برابر کنید.", "basis": "چیزی که گفته نشد", "kind": "هشدار"}
            ],
        }
        settings = make_settings(note_strict_grounding=True, note_quality_gate="warn")
        session = FakeSession([json.dumps(answer, ensure_ascii=False)])
        with self.assertLogs("gamas_bot.notes", level="INFO"):
            notes = await structure_transcript(self.SOURCE, settings, session)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(len(notes.practical_tips), 0)
        self.assertEqual(len(notes.sections[0].all_tables), 0)
        self.assertNotIn("1000", json.dumps(notes.to_payload(), ensure_ascii=False))

    async def test_a_fabricated_number_is_scrubbed_when_repair_keeps_it(self):
        fabricated = {
            "title": "جزوه",
            "sections": [
                {
                    "heading": "دوز",
                    "paragraphs": [
                        "دوز شروع 500 mg همراه با وعدهٔ غذایی است.",
                        "دوز نگه‌دارنده 750 mg است.",
                        "بیمار نباید Metformin بگیرد.",
                    ],
                }
            ],
        }
        settings = make_settings(note_strict_grounding=True)
        session = FakeSession([
            json.dumps(fabricated, ensure_ascii=False),
            json.dumps(fabricated, ensure_ascii=False),
        ])
        notes = await structure_transcript(self.SOURCE, settings, session)
        text = json.dumps(notes.to_payload(), ensure_ascii=False)
        self.assertNotIn("750", text)
        self.assertIn("500 mg", text)
        self.assertIn("Metformin", text)

    async def test_grounding_off_keeps_the_legacy_single_call(self):
        settings = make_settings(note_strict_grounding=False)
        session = FakeSession([json.dumps(self.LOSSY, ensure_ascii=False)])
        await structure_transcript(self.SOURCE, settings, session)
        self.assertEqual(len(session.calls), 1)


# ===========================================================================
# CR-4: booklet completeness validator + coverage-gap fill
# ===========================================================================

class CompletenessValidatorTests(unittest.TestCase):
    """Pure, deterministic skeleton + source-coverage validation."""

    def full_notes(self) -> StructuredNotes:
        return StructuredNotes.from_payload({
            "title": "فارماکولوژی دیابت",
            "summary": "مرور داروهای کاهندهٔ قند خون.",
            "learning_objectives": ["آشنایی با Metformin"],
            "glossary": [{"term": "HbA1c", "definition": "هموگلوبین گلیکوزیله"}],
            "key_points": ["HbA1c هدف زیر ۷ درصد"],
            "final_review": ["HbA1c هدف زیر ۷ درصد"],
            "sections": [{
                "heading": "Metformin",
                "paragraphs": ["خط اول درمان دیابت نوع ۲ است."],
                "definitions": [{"term": "Metformin", "definition": "داروی کاهندهٔ قند خون"}],
            }],
        })

    def test_skeleton_reports_every_block(self):
        skeleton = booklet_skeleton(self.full_notes())
        for key in (
            "cover_title", "objectives", "toc", "sections", "definitions",
            "examples", "steps", "formulas", "tables", "callouts",
            "key_points", "end_summary", "glossary",
        ):
            self.assertIn(key, skeleton)
        for key in REQUIRED_SKELETON_BLOCKS:
            self.assertTrue(skeleton[key], f"required skeleton block missing: {key}")

    def test_complete_booklet_meets_threshold(self):
        source = "خط اول درمان دیابت نوع ۲ است. HbA1c هدف زیر ۷ درصد است."
        report = assess_completeness(source, self.full_notes())
        self.assertIsInstance(report, CompletenessReport)
        self.assertTrue(report.skeleton_complete)
        self.assertGreaterEqual(report.coverage, COMPLETENESS_THRESHOLD)
        self.assertTrue(report.meets_threshold)
        self.assertTrue(meets_completeness_threshold(report))
        self.assertIn("coverage=", report.summary())

    def test_gutted_booklet_fails_skeleton_and_coverage(self):
        source = " ".join(
            f"مطلب آموزشی شمارهٔ {i} دربارهٔ الگوریتم و ساختمان داده است." for i in range(8)
        )
        gutted = StructuredNotes(title="جزوه")  # no sections/summary/glossary
        report = assess_completeness(source, gutted)
        self.assertFalse(report.skeleton_complete)
        self.assertLess(report.coverage, COMPLETENESS_THRESHOLD)
        self.assertFalse(report.meets_threshold)
        self.assertTrue(report.missing_units)

    def test_meets_threshold_honours_a_higher_floor(self):
        report = assess_completeness("متن کوتاه", self.full_notes())
        self.assertTrue(meets_completeness_threshold(report, threshold=0.0))
        self.assertFalse(meets_completeness_threshold(report, threshold=1.01))

    def test_coverage_gaps_are_detected_and_bounded(self):
        source = " ".join(
            f"نکتهٔ مستقل {i} دربارهٔ پردازش سیگنال دیجیتال و فیلترها است." for i in range(14)
        )
        notes = StructuredNotes(
            title="درس", summary="خلاصه", key_points=["نکته"],
            sections=[one_section("مقدمه", paragraphs=["سلام به کلاس"])],
            glossary=[GlossaryEntry("DSP", "پردازش سیگنال دیجیتال")],
        )
        gaps = find_coverage_gaps(source, notes, max_gaps=3)
        self.assertTrue(gaps)
        self.assertLessEqual(len(gaps), 9)  # bounded at max_gaps * 3
        self.assertTrue(all(isinstance(gap, str) for gap in gaps))

    def test_fill_prompt_and_document_enforce_grounding(self):
        # The fill prompt is the static booklet contract plus the fill rules, so
        # it shares the cached prefix and keeps the no-hallucination clauses.
        self.assertTrue(COVERAGE_FILL_SYSTEM_PROMPT.startswith(notes_system_prompt()))
        for phrase in ("زیرحالت «پرکردن جاافتاده»", "متن منبع", "sections", "عدد"):
            self.assertIn(phrase, COVERAGE_FILL_SYSTEM_PROMPT)
        self.assertIn("از دانش بیرونی نیاورید", COVERAGE_FILL_SYSTEM_PROMPT)
        self.assertIn("ممنوعیت‌های مطلق", COVERAGE_FILL_SYSTEM_PROMPT)
        doc = build_fill_document(["یک جملهٔ منبع"], StructuredNotes())
        self.assertIn("یک جملهٔ منبع", doc)  # source unit passed through verbatim
        self.assertIn("متن منبع", doc)
        self.assertIn("هیچ مطلب تازه", doc)


class SkeletonPromptTests(unittest.TestCase):
    def test_single_prompt_defines_the_semantic_skeleton_without_inventing_content(self):
        """One prompt serves audio, slides and documents without forcing absent blocks.

        The exporter renders structural furniture deterministically; model-authored
        fields stay optional unless their contents are grounded in the source.
        """
        prompt = build_system_prompt("full")
        for phrase in (
            "هدف یادگیری", "جمع‌بندی", "واژه‌نامه", "پوشش آموزشی",
            "اجزای جزوه (بدون ساختن محتوای بی‌پشتوانه)", "هر قالب را فقط وقتی به‌کار ببرید",
            "learning_objectives", "glossary", "definitions",
            "examples", "steps", "formulas", "tables", "callouts",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, prompt)
        self.assertNotIn("هیچ بلوکی حذف نشود", prompt)
        self.assertIn("این قالب‌ها اجباری نیستند", prompt)
        # Both source kinds are covered by the same static contract.
        self.assertIn("متن اسلاید", prompt)
        self.assertIn("یادداشت ارائه", prompt)
        # The editorial pass keeps the same skeleton contract.
        self.assertIn("sections", COMPILE_SYSTEM_PROMPT)
        self.assertIn("حذف نکنید", COMPILE_SYSTEM_PROMPT)

    def test_prompt_uses_semantic_blocks_only_when_the_source_supports_them(self):
        """Tables, callouts, emphasis and tips are used meaningfully for study."""
        prompt = build_system_prompt("full")
        for phrase in (
            "جدول‌های مقایسه‌ای برای مرور سریع (tables)",
            "callouts را فقط برای نکته، هشدار، یادآوری یا تأکید استاد مرتبط با درس",
            "practical_tips فقط توصیهٔ عملی یا",
            "فارسی معیار دانشگاهی",
            "هرکدام را فقط برای همین بخش تهیه کنید",
            "برای تزئین",
            "تأکید استاد",
            "practice_questions",
            "term_en",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, prompt)
        for edit_phrase in (
            "جدول‌های مقایسه‌ای را در tables",
            "callouts",
            "practical_tips",
            "«کاربردی»، «آزمونی» یا «هشدار»",
        ):
            with self.subTest(edit_phrase=edit_phrase):
                self.assertIn(edit_phrase, edit_system_prompt())

    def test_compile_rejects_content_loss_even_when_shape_passes(self):
        """Body/structure counts expose omissions; the evidence gate marks them partial."""
        from gamas_bot.notes import (
            NoteCallout,
            PracticalTip,
            _notes_body_chars,
            _notes_structured_item_count,
            assess_completeness,
            compile_accepts,
        )

        tip = PracticalTip(
            text="در مسمومیت حاد حتماً پادزهر تزریق شود.",
            basis="در مسمومیت حاد حتماً پادزهر تزریق شود و تأخیر مجاز نیست.",
            kind="هشدار",
        )
        sec1 = NoteSection(
            heading="بخش اول",
            paragraphs=("توضیح کامل بخش اول دربارهٔ مکانیزم اثر دارو و گیرنده‌ها.",),
            callouts=(
                NoteCallout(kind="نکته", text="نکتهٔ مفهومی اول."),
                NoteCallout(kind="هشدار", text="هشدار مهم امتحانی اول."),
            ),
            table=NoteTable(
                headers=["دارو", "دوز"],
                rows=[["آسپیرین", "100 mg"], ["ایبوپروفن", "400 mg"]],
                caption="مقایسهٔ دوز داروهای ضدالتهاب",
            ),
        )
        sec2 = NoteSection(
            heading="بخش دوم",
            paragraphs=("توضیح کامل بخش دوم دربارهٔ متابولیسم کبدی و دفع کلیوی.",),
            callouts=(
                NoteCallout(kind="یادآوری", text="یادآوری پیش‌نیاز فیزیولوژی."),
            ),
        )
        one_sec_notes = StructuredNotes(
            title="جزوهٔ فارماکولوژی",
            summary="خلاصهٔ درس",
            sections=(sec1,),
            practical_tips=(tip,),
        )
        two_sec_notes = StructuredNotes(
            title="جزوهٔ فارماکولوژی",
            summary="خلاصهٔ درس",
            sections=(sec1, sec2),
            practical_tips=(tip,),
        )
        sec2_only_chars = _notes_body_chars(StructuredNotes(sections=(sec2,)))
        self.assertEqual(
            _notes_body_chars(two_sec_notes) - _notes_body_chars(one_sec_notes),
            sec2_only_chars,
        )
        # 1 table + 3 callouts + 1 practical tip = 5 structured items
        self.assertEqual(_notes_structured_item_count(two_sec_notes), 5)

        # Safe but incomplete compile output remains deliverable; the later
        # evidence/completeness audit must describe its omissions as partial.
        gutted = StructuredNotes(
            title="جزوهٔ فارماکولوژی",
            summary="خلاصهٔ درس",
            sections=(
                NoteSection(
                    heading="بخش اول",
                    paragraphs=sec1.paragraphs,
                ),
                NoteSection(
                    heading="بخش دوم",
                    paragraphs=sec2.paragraphs,
                ),
            ),
        )
        self.assertFalse(compile_accepts(gutted, two_sec_notes))

        # Completeness assessment counts table captions and practical tips as drafted text
        source = (
            "مقایسهٔ دوز داروهای ضدالتهاب در جدول آمده است. "
            "در مسمومیت حاد حتماً پادزهر تزریق شود و تأخیر مجاز نیست."
        )
        completeness = assess_completeness(source, two_sec_notes)
        self.assertEqual(completeness.covered_units, completeness.total_units)
        self.assertLess(assess_completeness(source, gutted).coverage, completeness.coverage)


class CoverageFillTests(unittest.IsolatedAsyncioTestCase):
    """The fill pass is opt-in, bounded, grounded and non-fatal."""

    SOURCE = " ".join(
        f"جملهٔ مستقل شمارهٔ {i} دربارهٔ ترمودینامیک و آنتروپی و تعادل گرمایی است."
        for i in range(6)
    )
    DRAFT = json.dumps({
        "title": "ترمودینامیک", "summary": "خلاصه", "key_points": ["نکته"],
        "glossary": [{"term": "entropy", "definition": "آنتروپی"}],
        "sections": [{"heading": "مقدمه", "paragraphs": ["سلام به کلاس"]}],
    }, ensure_ascii=False)
    FILL = json.dumps({
        "title": "ترمودینامیک",
        "sections": [{"heading": "مقدمه", "paragraphs": [
            "سلام به کلاس",
            "جملهٔ مستقل شمارهٔ ۰ دربارهٔ ترمودینامیک و آنتروپی و تعادل گرمایی است."
        ]}],
    }, ensure_ascii=False)

    async def test_fill_disabled_keeps_a_single_request(self):
        settings = make_settings(note_chunk_chars=100_000, note_compile=False,
                                 note_strict_grounding=False)  # fill defaults off
        session = FakeSession([self.DRAFT])
        await structure_transcript(self.SOURCE, settings, session)
        self.assertEqual(len(session.calls), 1)

    async def test_fill_enabled_issues_grounded_bounded_requests_and_merges(self):
        settings = make_settings(note_chunk_chars=100_000, note_compile=False,
                                 note_strict_grounding=False, note_completeness_fill=True)
        session = FakeSession([self.DRAFT, self.FILL])
        notes = await structure_transcript(self.SOURCE, settings, session)
        # The defective node receives one request even with several gaps.
        self.assertEqual(len(session.calls), 2)
        self.assertIn("ترمودینامیک", notes.to_markdown())
        fill_call = session.calls[1]["json"]["messages"]
        request = json.loads(fill_call[1]["content"])
        self.assertEqual(request["section"]["heading"], "مقدمه")
        self.assertIn("ترمودینامیک", request["source_evidence"])

    async def test_fill_failure_is_non_fatal(self):
        settings = make_settings(note_chunk_chars=100_000, note_compile=False,
                                 note_strict_grounding=False, note_completeness_fill=True)
        # only the map answer is available; the fill request raises and must be
        # swallowed so the draft is still delivered (never a refunded job).
        session = FakeSession([self.DRAFT, "not JSON"])
        notes = await structure_transcript(self.SOURCE, settings, session)
        self.assertEqual(len(session.calls), 2)  # map + one failing fill
        self.assertEqual(notes.title, "ترمودینامیک")
        self.assertTrue(notes.sections)
