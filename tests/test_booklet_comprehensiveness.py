"""Regression tests against excessive summarisation in booklet generation.

The failure these tests pin down is not "the model returned invalid JSON": it is
a *valid* booklet that silently behaves like a summary. The pipeline can process
every source character, pass every range check and still deliver a section that
drops a mechanism, an example or an exception, because a prompt told it to be
"concise" or to "keep the summary to one or two sentences" and nothing asked for
the educational content that must survive.

There are three layers of protection, and each is tested separately:

1. **The static contract** (:mod:`gamas_bot._prompt_block`): the booklet agent
   prompt, the section-writer rules, the coverage-fill rules, the editorial
   prompt and the Global Outline prompt must *forbid* dropping educational
   content for brevity, and must not ask for compression of content. A brevity
   clause may only scope itself to the ``summary`` field.
2. **The section request** (:func:`gamas_bot.notes._section_prompt_metadata`):
   the writer must receive the plan's declared dimensions as a content
   obligation, not only the terms and numbers.
3. **The pipeline** (:func:`gamas_bot.notes.structure_document`): a long source
   is divided into controlled units (a bounded, deterministic partition) and a
   short source is not split at all, so "comprehensive" never means "always
   verbose" or "one giant request".

Everything here is offline and deterministic: no provider is contacted.
"""
from __future__ import annotations

import asyncio
import json
import re
from unittest.mock import patch

from gamas_bot import notes as n
from gamas_bot._prompt_block import (
    COVERAGE_FILL_RULES,
    SECTION_WRITER_RULES,
    _EDIT_SYSTEM_PROMPT,
    COMPILE_SYSTEM_PROMPT,
    section_writer_system_prompt,
)
from gamas_bot.booklet_outline import _OUTLINE_SYSTEM
from gamas_bot.booklet_verification import _REPAIR_PROMPT, _correction
from gamas_bot.document_model import NormalizedDocument, plan_from_document
from gamas_bot.semantic_segments import SemanticSource, build_semantic_topics
from tests.support import make_settings

#: The exact instructions that made a section read as a summary. They are
#: pinned as *absent* because each one asked the model to trade educational
#: content for length: a compact "scientific explanation", a "short section"
#: for a missing unit, "short" definitions/formulas/review questions, and the
#: hard "keep the summary to one or two sentences" cap that leaked from the
#: ``summary`` field into the whole section. A line that *forbids* compression
#: (the completeness contract) may of course name the concept; these phrases
#: are the instructions themselves.
_BANNED_COMPRESSION_PHRASES = (
    "توضیح علمیِ مختصر",
    "به صورت یک بخش کوتاه",
    "تعریف کوتاه",
    "توضیح کوتاه",
    "مروری کوتاه",
    "در یک یا دو جمله نگه دارید",
    "فشرده‌سازی: در بیان",
    "خلاصهٔ جامع و کتابی",
    "خلاصهٔ کوتاه",
    "جزوه را کوتاه",
)

#: Phrases that must be present: the completeness contract, named by clause.
_REQUIRED_CONTRACT_PHRASES = (
    "قرارداد کامل‌بودن",
    "تنها حذفِ مجاز، حذف تکرارِ عیناً یکسان",
    "هیچ نسبتِ فشرده‌سازیِ ثابتی وجود ندارد",
    "نه خلاصه‌ساز",
)


def _assert_no_compression_instruction(text: str, *, source: str) -> None:
    """A shipped prompt must not contain a body-level brevity instruction."""
    for phrase in _BANNED_COMPRESSION_PHRASES:
        assert phrase not in text, f"{source}: compression instruction {phrase!r} is back"


# ---------------------------------------------------------------------------
# 1. The static contract forbids summarising the section body
# ---------------------------------------------------------------------------


class TestStaticContractForbidsSummarising:
    def test_the_agent_prompt_states_the_completeness_contract(self):
        prompt = n.notes_system_prompt()
        assert "قرارداد کامل‌بودن" in prompt
        # The distinction the whole task depends on, named explicitly.
        assert "«گردآورندهٔ جزوهٔ درس»" in prompt and "نه خلاصه‌ساز" in prompt
        # Only verbatim repetition may be removed; no fixed ratio may exist.
        assert "تنها حذفِ مجاز، حذف تکرارِ عیناً یکسان" in prompt
        assert "هیچ نسبتِ فشرده‌سازیِ ثابتی وجود ندارد" in prompt
        # Each protected kind of educational content is named.
        for item in ("مفهوم", "تعریف", "سازوکار", "مثال", "مقایسه", "استثنا", "عدد", "واحد",
                     "فرمول", "اصطلاح"):
            assert item in prompt, item

    def test_a_long_section_is_told_to_be_split_not_shortened(self):
        prompt = n.notes_system_prompt()
        assert "زیربخشِ پیوسته" in prompt
        # Splitting is the instructed response to volume, not omission.
        assert "محتوای کامل" in prompt or "همهٔ محتوا را بنویسید" in prompt

    def test_the_compression_clause_is_scoped_to_the_summary_field(self):
        """Clause ۶-۳-۱ may cap ``summary``; it must not cap the section."""
        prompt = n.notes_system_prompt()
        clause = prompt.split("۶-۳-۱)", 1)[1].split("۶-۴)", 1)[0]
        assert "summary" in clause
        assert "هرگز به بدنهٔ بخش" in clause
        for field in ("paragraphs", "bullets", "definitions", "examples", "steps", "formulas"):
            assert field in clause, field

    def test_no_body_level_compression_instruction_survives(self):
        for text, source in (
            (n.notes_system_prompt(), "agent prompt"),
            (section_writer_system_prompt(), "section writer"),
            (COVERAGE_FILL_RULES, "coverage fill"),
            (_EDIT_SYSTEM_PROMPT, "editorial"),
            (COMPILE_SYSTEM_PROMPT, "compile"),
            (_OUTLINE_SYSTEM, "outline"),
            (_REPAIR_PROMPT, "repair"),
        ):
            _assert_no_compression_instruction(text, source=source)

    def test_every_generation_prompt_carries_the_completeness_contract(self):
        """The fill rules are *appended* to the agent prompt; both must agree."""
        for text, source in (
            (n.notes_system_prompt(), "agent prompt"),
            (section_writer_system_prompt(), "section writer"),
            (n.COVERAGE_FILL_SYSTEM_PROMPT, "coverage fill"),
        ):
            assert "قرارداد کامل‌بودن" in text, source
        for phrase in _REQUIRED_CONTRACT_PHRASES:
            assert phrase in n.notes_system_prompt(), phrase

    def test_the_section_writer_makes_evidenced_dimensions_mandatory(self):
        rules = SECTION_WRITER_RULES
        assert "باید در بخش نوشته شود" in rules
        assert "کوتاه‌کردنِ خروجی هرگز دلیلِ حذف نیست" in rules

    def test_coverage_fill_asks_for_the_whole_unit(self):
        assert "بخش کامل" in COVERAGE_FILL_RULES
        # The only remaining mention of "short" is the prohibition itself.
        assert COVERAGE_FILL_RULES.count("کوتاه") == 1
        assert "کوتاه یا حذف نکنید" in COVERAGE_FILL_RULES
        assert "تکرارِ عیناً یکسان" in COVERAGE_FILL_RULES

    def test_the_editorial_pass_is_not_a_summariser(self):
        assert "این ویرایش، «خلاصه‌سازی» نیست" in _EDIT_SYSTEM_PROMPT
        assert "DO NOT CONDENSE" in COMPILE_SYSTEM_PROMPT

    def test_the_outline_is_a_completeness_contract(self):
        assert "قرارداد کامل‌بودنِ هر بخش" in _OUTLINE_SYSTEM
        assert "طرح را کوتاه نکنید" in _OUTLINE_SYSTEM
        # ``description`` must list expected content, not a vague placeholder.
        assert '"description":"فهرست صریح مفهوم‌ها و ابعادِ منبع‌محورِ همین بخش"' in _OUTLINE_SYSTEM
        assert "required_dimensions فقط ابعادی را نام ببرد که در همان بازهٔ منبع شاهد دارند" in _OUTLINE_SYSTEM

    def test_repair_adds_missing_content_in_full(self):
        assert "خلاصه‌سازی نیست" in _REPAIR_PROMPT
        assert "not a one-line summary" in _correction("missing_topic", "topic")
        assert _correction("number_mismatch", "x") == (
            "Correct from the cited evidence, or remove the unsupported assertion if no correction "
            "is supported. x"
        )


# ---------------------------------------------------------------------------
# 2. The writer receives the plan's dimensions as an obligation
# ---------------------------------------------------------------------------


SOURCE = (
    "# فشار خون بالا\n\n"
    "فشار خون بالا (Hypertension) بیماری مزمنی است که در آن فشار سیستولیک 140 mmHg یا بیشتر است.\n"
    "سازوکار آن افزایش مقاومت عروق محیطی است. برای نمونه، در بیمار دیابتی خطر سکته بیشتر است.\n\n"
    "# درمان\n\n"
    "دوز آغازین متفورمین (Metformin) 500 mg است و باید با غذا مصرف شود.\n"
    "استثنا: در نارسایی کلیه با eGFR کمتر از 30 تجویز نمی‌شود.\n"
)


def _metadata(source_text: str = SOURCE, *, body: str | None = None, unit_index: int = 0) -> dict:
    document = NormalizedDocument.from_source_text(source_text)
    plan = plan_from_document(document)
    source = SemanticSource(document)
    unit = build_semantic_topics(document, plan)[unit_index]
    topic = plan.topic(unit.topic_id)
    position = plan.topics.index(topic) + 1
    text = n._section_prompt_metadata(
        topic, plan, position, strict=False, source_body=source.body(unit) if body is None else body,
    )
    return json.loads(text.split(": ", 1)[1])


class TestWriterReceivesContentObligations:
    def test_declared_dimensions_travel_as_must_preserve(self):
        block = _metadata()
        must = block["topic"]["must_preserve"]
        assert must.get("dimensions"), "the plan's dimensions must be an explicit obligation"
        # The dimensions the source actually evidences are the ones declared.
        assert set(must["dimensions"]) == set(block["topic"]["dimensions_if_evidenced"])
        # Terms and numbers stay in the same contract (second topic).
        second = _metadata(unit_index=1)["topic"]["must_preserve"]
        assert "Metformin" in second["terms"]
        assert any("500" in number or "۵۰۰" in number for number in second["numbers"])

    def test_a_source_without_dimensions_declares_none(self):
        block = _metadata("# عنوان\nمتن فارسی ساده بدون عدد یا اصطلاح لاتین.")
        assert "dimensions" not in block["topic"]["must_preserve"]

    def test_dimensions_are_scoped_to_the_leaf_body(self):
        """A split leaf is not asked for a dimension it does not own."""
        block = _metadata(body="متن فارسی ساده بدون عدد یا اصطلاح لاتین.")
        must = block["topic"]["must_preserve"]
        # Nothing from a sibling range leaks into this leaf's obligations.
        assert "Metformin" not in must.get("terms", ())
        assert not must.get("numbers")


# ---------------------------------------------------------------------------
# 3. Long sections are divided into controlled units
# ---------------------------------------------------------------------------


def _long_lesson(paragraphs: int) -> str:
    body = []
    for index in range(paragraphs):
        body.append(
            f"## زیرموضوع {index}\n"
            f"این بند دربارهٔ مفهوم شمارهٔ {index} است و سازوکار آن را توضیح می‌دهد. "
            f"مقدار اندازه‌گیری‌شده {index * 3} mg بود و استثنای آن در بیمار کلیوی مهم است.\n"
        )
    return "\n".join(body)


def _generation_provider(calls: list[str]):
    async def provider(_session, _settings, *, task, user, **_kwargs):
        if task != "BOOKLET_GENERATION":
            return {}
        calls.append(user)
        # A provider that returns the last source heading it can see, so every
        # unit is independently identifiable in the request.
        heading = next((line for line in user.splitlines() if line.startswith("## ")), "بخش")
        return {
            "title": "درس بلند",
            "sections": [{"heading": heading.lstrip("# ").strip() or "بخش",
                          "paragraphs": ["محتوای همین واحد آموزشی."]}],
            "final_review": ["مرور پایانی."],
        }
    return provider


class TestControlledGenerationUnits:
    def test_a_long_source_is_split_into_bounded_contiguous_units(self):
        text = _long_lesson(60)
        assert len(text) > 7000
        document = NormalizedDocument.from_source_text(text)
        calls: list[str] = []
        settings = make_settings(note_compile=False, note_chunk_chars=3000, note_max_output_tokens=2048)
        with patch.object(n, "complete_json", side_effect=_generation_provider(calls)):
            notes = asyncio.run(n.structure_document(document, settings, object()))
        assert len(calls) > 1, "a long section must not be one unbounded request"
        # Every request announces its position: the units are controlled.
        assert all(re.search(r"بخش [۰-۹]+ از [۰-۹]+", call) for call in calls)
        # The units partition the source exactly once, in order.
        assert "".join(text[r.start_offset:r.end_offset] for r in notes.input_ranges) == text
        # No request carries the whole transcript.
        assert all(len(call) < len(text) + 2000 for call in calls)

    def test_a_short_source_is_one_request_per_topic_not_padded(self):
        """Comprehensiveness is not verbosity: a short lesson is not inflated."""
        single = "# تنها موضوع\nاین درس یک موضوع کوتاه دارد و مقدار آن 12 mg است.\n"
        for text, expected in ((single, 1), (SOURCE, 2)):
            calls: list[str] = []
            with patch.object(n, "complete_json", side_effect=_generation_provider(calls)):
                asyncio.run(n.structure_document(
                    NormalizedDocument.from_source_text(text),
                    make_settings(note_compile=False, note_chunk_chars=3000), object()))
            assert len(calls) == expected, text
            # One request for one topic is the single-part form, with no
            # "part i of n" scaffolding and no second copy of the source body.
            if expected == 1:
                assert "بخش " not in calls[0].split("\n")[0]
                body = calls[0].split("\n\n", 1)[1]
                assert body.count("12 mg") == 1, "the source body is sent once, not duplicated"

    def test_one_oversized_topic_is_split_into_bounded_contiguous_units(self):
        """A single long section is divided; it is never truncated or dropped."""
        paragraphs = "\n".join(
            f"سازوکار شمارهٔ {index}: افزایش مقاومت عروق محیطی فشار را {index + 10} mmHg بالا می‌برد."
            for index in range(40)
        )
        text = "# سازوکار فشار خون\n" + paragraphs + "\n"
        document = NormalizedDocument.from_source_text(text)
        plan = plan_from_document(document)
        assert len(plan.topics) == 1, "the split must be of one topic, not of many"
        calls: list[str] = []
        settings = make_settings(note_compile=False, note_chunk_chars=1500, note_max_output_tokens=1024)
        with patch.object(n, "complete_json", side_effect=_generation_provider(calls)):
            notes = asyncio.run(n.structure_document(document, settings, object()))
        assert len(calls) > 1
        # The split is a controlled, contiguous partition: every character of
        # the one topic is written exactly once, in order, and no child request
        # carries the whole topic.
        assert "".join(text[r.start_offset:r.end_offset] for r in notes.input_ranges) == text
        assert all(len(call) < len(text) + 1000 for call in calls)
        # Every leaf still states the continuation heading rule from the plan.
        assert all("موضوع همین بخش" in call or "موضوعات همین بخش" in call for call in calls)

    def test_the_writer_request_does_not_repeat_the_transcript(self):
        """Grounding is carried by the unit body + structural metadata only."""
        text = _long_lesson(60)
        document = NormalizedDocument.from_source_text(text)
        calls: list[str] = []
        settings = make_settings(note_compile=False, note_chunk_chars=3000, note_max_output_tokens=2048)
        with patch.object(n, "complete_json", side_effect=_generation_provider(calls)):
            asyncio.run(n.structure_document(document, settings, object()))
        for call in calls:
            body = call.split("متن پیاده‌سازی‌شدهٔ خام", 1)[1]
            # Each request contains a bounded slice, never the complete lesson.
            assert len(body) < len(text), "a request repeated the whole transcript"


# ---------------------------------------------------------------------------
# 4. Before/after: what a summarising writer and a comprehensive writer produce
# ---------------------------------------------------------------------------

#: The educational facts a comprehensive section must carry for each topic of
#: :data:`SOURCE`, and the "summary" answer the old prompt invited.
_SUMMARY_ANSWERS = (
    "فشار خون بالا موضوع مهمی است که در این درس بررسی می‌شود.",
    "درمان دارویی برای این بیماری وجود دارد.",
)


def _audit(body: str, source: str):
    from gamas_bot.notes_evidence import audit_notes

    return audit_notes(source, {"sections": [{"heading": "بخش", "paragraphs": [body]}]})


def test_a_summary_shaped_section_loses_signals_a_comprehensive_one_keeps():
    """The failure mode, measured deterministically with the evidence layer."""
    document = NormalizedDocument.from_source_text(SOURCE)
    from gamas_bot.booklet.completeness import assess_booklet_completeness
    from gamas_bot.booklet.models import NoteSection, StructuredNotes

    plan = plan_from_document(document)

    def booklet(*bodies: str) -> StructuredNotes:
        return StructuredNotes(title="درس", sections=tuple(
            NoteSection(heading=f"بخش {index}", paragraphs=(body,),
                        topic_id=topic.id, source_block_ids=topic.unit_ids)
            for index, (topic, body) in enumerate(zip(plan.topics, bodies, strict=True), 1)
        ), input_ranges=tuple(topic.source_ranges[0] for topic in plan.topics))

    # The same topics, answered in summary style: every term, value, unit,
    # exception and mechanism the source states is gone.
    summary = booklet(*_SUMMARY_ANSWERS)
    summary_audit = _audit(" ".join(_SUMMARY_ANSWERS), SOURCE)
    summary_completeness = assess_booklet_completeness(summary, document, plan)
    # The same topics, answered comprehensively: each educational detail the
    # source carries is stated, with no repetition added.
    # Every definition, mechanism, example, exception and value the source
    # states is written out once — no repetition, no condensation.
    comprehensive_bodies = (
        "فشار خون بالا (Hypertension) بیماری مزمنی است که در آن فشار سیستولیک 140 mmHg یا "
        "بیشتر است. سازوکار آن افزایش مقاومت عروق محیطی است؛ برای نمونه، در بیمار دیابتی "
        "خطر سکته بیشتر است.",
        "دوز آغازین متفورمین (Metformin) 500 mg است و باید با غذا مصرف شود؛ استثنا آن است "
        "که در نارسایی کلیه با eGFR کمتر از 30 تجویز نمی‌شود.",
    )
    comprehensive = booklet(*comprehensive_bodies)
    comprehensive_audit = _audit(" ".join(comprehensive_bodies), SOURCE)
    comprehensive_completeness = assess_booklet_completeness(comprehensive, document, plan)

    # Terms and measurements: the summary states none, the comprehensive one
    # states every planned one.
    assert summary_audit.term_coverage < comprehensive_audit.term_coverage
    assert summary_audit.number_coverage < comprehensive_audit.number_coverage
    assert comprehensive_audit.number_total == 3 and comprehensive_audit.covered_numbers == 3
    assert comprehensive_audit.term_coverage == 1.0
    assert not comprehensive_audit.missing
    # The same comparison holds at the dimension level used by the pipeline.
    assert not summary_completeness.detail.complete
    assert comprehensive_completeness.detail.complete
    # Semantic and detail dimensions: the summary is incomplete on both; the
    # comprehensive answer is complete on both (its range half needs a real
    # pipeline run and is covered by the unit tests above).
    assert not summary_completeness.semantic.complete
    assert comprehensive_completeness.semantic.complete
    assert not summary_completeness.passed and not comprehensive_completeness.detail.defects
    # Nothing was added to the comprehensive body: it is only audited, not gated
    # by a length or ratio.
    assert not comprehensive_audit.fabricated
    assert not summary_audit.fabricated
