"""Content-loss prevention across the booklet pipeline.

Prompt 2 contract: processing every source character does NOT guarantee the
final booklet contains all important educational content. These tests pin that
important content is not silently discarded at any stage — normalization,
chunking, planning, semantic segmentation, generation, merging, verification or
repair — and that the writer receives explicit per-topic content expectations
so the model is not left to notice every critical term or number on its own.

Fixtures: the repository ships short educational source fixtures under
``tests/fixtures/notes/``. There is **no** real ~65,000-character transcript
fixture committed; the long-source cases here synthesize one deterministically
(reusing the existing large-transcript test pattern) so the contract is verifiable
offline without a committed large file.
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import pytest

from gamas_bot.booklet.coverage import build_coverage, notes_ranges
from gamas_bot.document_model import NormalizedDocument, plan_from_document
from gamas_bot.notes import _section_prompt_metadata, structure_document
from gamas_bot.semantic_segments import SemanticSource, build_semantic_topics
from tests.support import make_settings

MEDICAL_FIXTURE = "tests/fixtures/notes/01_medical_endocrinology.txt"


def _read_fixture() -> str:
    with open(MEDICAL_FIXTURE, encoding="utf-8") as handle:
        return handle.read()


def _payload(heading: str, body: str) -> dict:
    return {"title": "جزوهٔ آزمایشی", "sections": [{"heading": heading, "paragraphs": [body]}]}


def _topic_block(user: str) -> dict:
    line = next(line for line in user.splitlines() if line.startswith("موضوع و طرح (فقط ساختار):"))
    return json.loads(line.split(": ", 1)[1])


# ---------------------------------------------------------------------------
# 1. Explicit content expectations reach the writer
# ---------------------------------------------------------------------------


class TestExplicitContentExpectations:
    """Every topic carries the terminology and numbers the section must preserve."""

    def test_the_writer_receives_must_preserve_terms_and_numbers(self):
        document = NormalizedDocument.from_source_text(_read_fixture())
        plan = plan_from_document(document)
        source = SemanticSource(document)
        units = build_semantic_topics(document, plan)
        first = units[0]
        topic = plan.topic(first.topic_id)
        metadata = _section_prompt_metadata(
            topic, plan, 1, strict=False, source_body=source.body(first),
        )
        block = _topic_block("موضوع و طرح (فقط ساختار): " + metadata.split(": ", 1)[1])
        must = block["topic"]["must_preserve"]
        # The medical source has critical Latin terms and important numbers.
        assert "HbA1c" in must["terms"]
        assert "Metformin" in must["terms"]
        assert any("۶.۵" in number for number in must["numbers"])
        assert "expected_content" in block["topic"]

    def test_an_empty_source_has_no_fake_expectations(self):
        document = NormalizedDocument.from_source_text("# عنوان\nمتن فارسی ساده بدون عدد یا اصطلاح لاتین.")
        plan = plan_from_document(document)
        source = SemanticSource(document)
        unit = build_semantic_topics(document, plan)[0]
        topic = plan.topic(unit.topic_id)
        metadata = _section_prompt_metadata(
            topic, plan, 1, strict=False, source_body=source.body(unit),
        )
        block = _topic_block("موضوع و طرح (فقط ساختار): " + metadata.split(": ", 1)[1])
        # An empty must_preserve means the source had none, not that one was lost.
        assert block["topic"]["must_preserve"] == {}

    def test_split_leaf_expectations_are_scoped_to_its_own_source_body(self):
        # A topic whose blocks contain two distinct markers: a split leaf must
        # only be asked to preserve the marker in its own source range.
        document = NormalizedDocument.from_source_text(
            "# Topic\nALPHA_MARKER detail. " * 40 + "\n\n" + "BETA_MARKER detail. " * 40
        )
        plan = plan_from_document(document)
        source = SemanticSource(document)
        unit = build_semantic_topics(document, plan)[0]
        # Simulate the overflow split the writer performs.
        children = source.bisect(unit)
        assert len(children) == 2
        for child in children:
            body = source.body(child)
            packed = SectionWriter_topics_for_range(child, plan)
            topic = packed[0] if packed else plan.topics[0]
            metadata = _section_prompt_metadata(
                topic, plan, 1, strict=False, packed_topics=packed, source_body=body,
            )
            block = _topic_block("موضوع و طرح (فقط ساختار): " + metadata.split(": ", 1)[1])
            terms = block["topic"]["must_preserve"].get("terms", [])
            # Each leaf's expectations only name the marker it actually owns.
            assert ("ALPHA_MARKER" in terms) == ("ALPHA_MARKER" in body)
            assert ("BETA_MARKER" in terms) == ("BETA_MARKER" in body)


def SectionWriter_topics_for_range(unit, plan):
    """Reuse the plan's own topic-for-range logic without a live SectionWriter."""
    from gamas_bot.notes import SectionWriter

    return SectionWriter.topics_for_range(unit, plan)


# ---------------------------------------------------------------------------
# 2. No unintended truncation: short, medium, long sources
# ---------------------------------------------------------------------------


def _generation_provider(calls: list[str] | None = None):
    """A provider that answers every generation request with one section."""

    async def provider(_session, _settings, *, task, user, **_kwargs):
        if task != "BOOKLET_GENERATION":
            return {"order": []} if task == "BOOKLET_COMPILE" else {}
        if calls is not None:
            calls.append(user)
        block = _topic_block(user)
        heading = block["topic"]["title"]
        return _payload(heading, f"محتوای {heading}.")

    return provider


class TestNoUnintendedTruncation:
    @pytest.mark.parametrize("paragraphs", [1, 6, 20])
    def test_short_and_medium_sources_cover_every_source_character(self, paragraphs):
        text = "\n\n".join(f"# بخش {i}\n\nمتن منبع دربارهٔ موضوع {i} با جزئیات." for i in range(1, paragraphs + 1))
        document = NormalizedDocument.from_source_text(text)
        settings = make_settings(avalai_api_key="k", note_compile=False)
        with patch("gamas_bot.notes.complete_json", _generation_provider()):
            result = asyncio.run(structure_document(document, settings, object()))
        summary = build_coverage(notes_ranges(result), len(text))
        assert summary.complete is True
        assert summary.missing_length == 0
        assert result.sections

    def test_a_long_synthetic_transcript_covers_every_source_character(self):
        # No real ~65k fixture is committed; synthesize one deterministically.
        body = "جملهٔ آزمایشی دربارهٔ موضوع و جزئیات آن توضیح می‌دهد و ادامه دارد. "
        text = "\n\n".join(f"# بخش {i}\n\n" + body * 80 for i in range(1, 17))
        assert len(text) > 65_000
        document = NormalizedDocument.from_source_text(text)
        settings = make_settings(avalai_api_key="k", note_compile=False)
        with patch("gamas_bot.notes.complete_json", _generation_provider()):
            result = asyncio.run(structure_document(document, settings, object()))
        summary = build_coverage(notes_ranges(result), len(text))
        assert summary.complete is True
        assert summary.missing_length == 0
        assert summary.covered_length == len(text)

    def test_the_provider_never_receives_truncated_source_body(self):
        # Each generation request must carry the FULL body of its unit; the
        # writer never solves a large input by slicing source text silently.
        text = "\n\n".join(f"# بخش {i}\n\nمتن منبع دربارهٔ موضوع {i}." for i in range(1, 9))
        document = NormalizedDocument.from_source_text(text)
        plan = plan_from_document(document)
        source = SemanticSource(document)
        units = build_semantic_topics(document, plan)
        sent = []
        settings = make_settings(avalai_api_key="k", note_compile=False, note_pack_target_chars=0)

        async def provider(_session, _settings, *, task, user, **_kwargs):
            if task != "BOOKLET_GENERATION":
                return {"order": []}
            sent.append(user)
            return _payload(_topic_block(user)["topic"]["title"], "body.")

        with patch("gamas_bot.notes.complete_json", provider):
            asyncio.run(structure_document(document, settings, object()))
        # Every unit's exact source body appears verbatim in some request; the
        # writer never solves a large input by slicing source text silently.
        for unit in units:
            assert any(source.body(unit) in user for user in sent), (
                "a unit's source body was not sent whole to the provider")


# ---------------------------------------------------------------------------
# 3. Merge behaviour preserves content
# ---------------------------------------------------------------------------


class TestMergePreservesContent:
    def test_two_units_with_distinct_content_keep_both(self):
        from gamas_bot.booklet.merge import merge_structured_notes
        from gamas_bot.booklet.models import NoteSection, StructuredNotes

        a = StructuredNotes(
            title="L", sections=(NoteSection("First", paragraphs=["AAA fact."]),),
            input_ranges=(NormalizedDocument.from_source_text("AAA fact.").source_blocks[0] and
                           __import__("gamas_bot.document_model", fromlist=["SourceRange"]).SourceRange(0, 9, ("x",)),),
        )
        b = StructuredNotes(
            title="L", sections=(NoteSection("Second", paragraphs=["BBB fact."]),),
        )
        merged = merge_structured_notes([a, b])
        bodies = [p for s in merged.sections for p in s.paragraphs]
        assert "AAA fact." in bodies and "BBB fact." in bodies
        assert len(merged.sections) == 2

    def test_repeated_literal_content_is_deduped_not_dropped(self):
        from gamas_bot.booklet.merge import merge_structured_notes
        from gamas_bot.booklet.models import NoteSection, StructuredNotes

        a = StructuredNotes(title="L", sections=(NoteSection("S", paragraphs=["shared fact."]),))
        b = StructuredNotes(title="L", sections=(NoteSection("S", paragraphs=["shared fact.", "unique fact."]),))
        merged = merge_structured_notes([a, b])
        bodies = [p for s in merged.sections for p in s.paragraphs]
        assert "shared fact." in bodies
        assert "unique fact." in bodies


# ---------------------------------------------------------------------------
# 4. Preservation of important concepts end-to-end
# ---------------------------------------------------------------------------


class TestImportantConceptsSurvive:
    def test_critical_terms_and_numbers_are_declared_to_the_writer(self):
        document = NormalizedDocument.from_source_text(_read_fixture())
        plan = plan_from_document(document)
        source = SemanticSource(document)
        units = build_semantic_topics(document, plan)
        all_terms: set[str] = set()
        all_numbers: set[str] = set()
        for index, unit in enumerate(units, 1):
            topic = plan.topic(unit.topic_id)
            metadata = _section_prompt_metadata(
                topic, plan, index, strict=False, source_body=source.body(unit),
            )
            block = _topic_block("موضوع و طرح (فقط ساختار): " + metadata.split(": ", 1)[1])
            all_terms.update(block["topic"]["must_preserve"].get("terms", []))
            all_numbers.update(block["topic"]["must_preserve"].get("numbers", []))
        # Key educational terminology survives into the declared expectations.
        for term in ("HbA1c", "Metformin", "eGFR", "SGLT2"):
            assert term in all_terms, f"{term} not declared as a must-preserve term"
        # Key numeric facts survive into the declared expectations.
        assert any("۶.۵" in n for n in all_numbers)
        assert any("۲۰۰۰" in n for n in all_numbers)

    def test_no_repair_path_overwrites_valid_content(self):
        # A booklet whose section is valid should not be rewritten by repair.
        # The repair gate (_preserves_node / compile_accepts) is additive-only.
        from gamas_bot.booklet_synthesis import _candidate  # noqa: F401  (import guard)
        from gamas_bot.notes import compile_accepts
        from gamas_bot.booklet.models import NoteSection, StructuredNotes

        original = StructuredNotes(
            title="L", sections=(NoteSection("S", paragraphs=["valid fact."], key_points=("kp",)),),
        )
        # A candidate that DROPS a paragraph must be rejected.
        dropped = StructuredNotes(
            title="L", sections=(NoteSection("S", paragraphs=(), key_points=("kp",)),),
        )
        assert compile_accepts(dropped, original) is False
        # A candidate that only ADDS content is accepted.
        added = StructuredNotes(
            title="L", sections=(NoteSection("S", paragraphs=["valid fact."],
                              key_points=("kp", "extra")),),
        )
        assert compile_accepts(added, original) is True
