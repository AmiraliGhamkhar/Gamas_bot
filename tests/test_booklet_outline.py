"""Offline outline contracts, source partition and overflow recovery."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import pytest

from gamas_bot.booklet_outline import generate_global_outline, validate_outline
from gamas_bot.document_model import NormalizedDocument, plan_from_document
from gamas_bot.llm import LLMContextOverflowError
from gamas_bot.notes import SectionCheckpoint, structure_document
from tests.support import make_settings
from tests.test_notes import FakeSession


def response(ids):
    return {"title": "Lesson", "chapters": [{"id": "c1", "title": "Chapter", "topics": [
        {"id": f"t{i}", "title": "Topic", "description": "Source-backed detail",
         "source_unit_ids": [ref], "required_dimensions": [], "key_terms": [],
         "important_numbers": [], "dependencies": []}
        for i, ref in enumerate(ids)
    ]}]}


def test_outline_receives_complete_source_once_and_validates_coverage():
    text = "# First\nThe first source.\n\n# Second\nThe second source."
    document = NormalizedDocument.from_source_text(text)
    seen = []

    async def provider(_session, _settings, *, task, user, **_kwargs):
        assert task == "BOOKLET_PLAN"
        data = json.loads(user)
        seen.append(data)
        return response([unit["id"] for unit in data["source_units"]])

    with patch("gamas_bot.booklet_outline.complete_json", side_effect=provider):
        result = asyncio.run(generate_global_outline(document, plan_from_document(document), make_settings(), object()))
    assert len(seen) == 1
    assert "".join(unit["source"] for unit in seen[0]["source_units"]) == text
    assert "".join(document.text[u.source_range.start_offset:u.source_range.end_offset] for u in result.units) == text


def test_outline_overflow_splits_only_affected_range_then_merges():
    text = "A synthetic source paragraph. " * 120
    document = NormalizedDocument.from_source_text(text)
    seen = []

    async def provider(_session, _settings, *, user, **_kwargs):
        data = json.loads(user)
        seen.append(data)
        if "source_units" in data:
            if len(seen) == 1:
                raise LLMContextOverflowError("synthetic overflow")
            return response([unit["id"] for unit in data["source_units"]])
        return response([ref for outline in data["local_outlines"] for chapter in outline["chapters"]
                         for topic in chapter["topics"] for ref in topic["source_unit_ids"]])

    with patch("gamas_bot.booklet_outline.complete_json", side_effect=provider):
        result = asyncio.run(generate_global_outline(document, plan_from_document(document), make_settings(), object()))
    assert len(seen) == 4 and "local_outlines" in seen[-1]
    assert "".join(document.text[u.source_range.start_offset:u.source_range.end_offset] for u in result.units) == text


@pytest.mark.parametrize("ids", [("u0-10",), ("u0-10", "u0-10"), ("u10-20", "u0-10")])
def test_outline_rejects_missing_duplicate_or_reordered_references(ids):
    with pytest.raises(ValueError, match="cover"):
        validate_outline(response(ids), ("u0-10", "u10-20"))


def test_large_source_over_old_limit_is_partitioned_without_losing_text():
    text = "Synthetic academic explanation with terms and examples. " * 5_000
    assert len(text) > 250_000
    document = NormalizedDocument.from_source_text(text)
    sent = []

    async def provider(_session, _settings, *, user, **_kwargs):
        data = json.loads(user)
        if "source_units" in data:
            sent.extend(unit["source"] for unit in data["source_units"])
            return response([unit["id"] for unit in data["source_units"]])
        return response([ref for outline in data["local_outlines"] for chapter in outline["chapters"]
                         for topic in chapter["topics"] for ref in topic["source_unit_ids"]])

    with patch("gamas_bot.booklet_outline.complete_json", side_effect=provider), \
         patch("gamas_bot.booklet_outline.booklet_input_budget", return_value=60_000):
        result = asyncio.run(generate_global_outline(document, plan_from_document(document), make_settings(), object()))
    assert len(sent) > 1
    assert "".join(sent) == document.text
    assert "".join(document.text[u.source_range.start_offset:u.source_range.end_offset] for u in result.units) == text


def test_outline_invalid_domain_payload_fails_over_to_next_provider(tmp_path):
    document = NormalizedDocument.from_source_text("A source about optics.")
    valid = response([f"u0-{len(document.text)}"])
    session = FakeSession([json.dumps({"title": "Bad", "chapters": []}), json.dumps(valid)])
    settings = make_settings(avalai_api_key="synthetic-a", openrouter_api_key="synthetic-b",
                             note_providers=("avalai", "openrouter"), db_path=tmp_path / "quota.sqlite")
    result = asyncio.run(generate_global_outline(document, plan_from_document(document), settings, session))
    assert result.outline == valid
    assert len(session.calls) == 2
    assert "avalai" in session.calls[0]["url"] and "openrouter" in session.calls[1]["url"]


def test_outline_precedes_generation_and_is_restored_from_checkpoint():
    document = NormalizedDocument.from_source_text("# Optics\nThe lens bends light.")
    events = []
    saved = []

    async def planner(_session, _settings, *, user, task, **_kwargs):
        assert task == "BOOKLET_PLAN"
        events.append("plan")
        data = json.loads(user)
        result = response([unit["id"] for unit in data["source_units"]])
        result["chapters"][0]["topics"][0]["description"] = "The lens bends light."
        return result

    async def writer(_session, _settings, *, user, task, **_kwargs):
        assert task == "BOOKLET_GENERATION"
        events.append("generation")
        assert "طرح کلی مرتبط" in user and "The lens bends light." in user
        return {"title": "Optics", "sections": [{"heading": "Optics", "paragraphs": ["The lens bends light."]}]}

    async def save(checkpoint):
        saved.append(checkpoint.to_payload())

    async def run():
        settings = make_settings(note_llm_planner=True, note_compile=False, note_completeness_fill=False)
        with patch("gamas_bot.booklet_outline.complete_json", side_effect=planner), \
             patch("gamas_bot.notes.complete_json", side_effect=writer):
            await structure_document(document, settings, object(), on_section_checkpoint=save)
        assert events == ["plan", "generation"] and saved
        restored = SectionCheckpoint.from_payload(saved[-1])
        assert "global_outline" in dict(restored.plan.metadata)
        with patch("gamas_bot.booklet_outline.complete_json", side_effect=AssertionError("plan already saved")), \
             patch("gamas_bot.notes.complete_json", side_effect=AssertionError("section already saved")):
            result = await structure_document(document, settings, object(), section_checkpoint=restored)
        assert result.sections

    asyncio.run(run())


def test_malformed_outline_fails_without_generation():
    document = NormalizedDocument.from_source_text("An educational source.")
    async def provider(*_args, **_kwargs):
        return {"title": "invalid", "chapters": []}
    with patch("gamas_bot.booklet_outline.complete_json", side_effect=provider):
        with pytest.raises(ValueError):
            asyncio.run(generate_global_outline(document, plan_from_document(document), make_settings(), object()))
