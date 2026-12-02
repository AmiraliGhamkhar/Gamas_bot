"""Offline outline contracts, source partition and overflow recovery."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from gamas_bot.booklet_outline import generate_global_outline, validate_outline
from gamas_bot.booklet.planning import build_content_plan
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
        result = asyncio.run(generate_global_outline(document, make_settings(), object()))
    assert len(seen) == 1
    assert "".join(unit["source"] for unit in seen[0]["source_units"]) == text
    assert result.planner == "llm"
    assert result.validate(document) is result
    assert "".join(document.text[item.start_offset:item.end_offset]
                   for topic in result.topics for item in topic.source_ranges) == text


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

    lineage_events = []
    with patch("gamas_bot.booklet_outline.complete_json", side_effect=provider):
        result = asyncio.run(generate_global_outline(
            document, make_settings(), object(), lineage_events=lineage_events,
        ))
    assert len(seen) == 4 and "local_outlines" in seen[-1]
    assert any(event["event"] == "outline_split" and event["status"] == "retried"
               for event in lineage_events)
    failed = next(event for event in lineage_events
                  if event["event"] == "outline_response" and event["status"] == "failed")
    assert failed["source_block_ids"]
    assert result.planner == "llm"
    assert result.validate(document) is result
    assert "".join(document.text[item.start_offset:item.end_offset]
                   for topic in result.topics for item in topic.source_ranges) == text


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

    forced_budget = SimpleNamespace(
        input_tokens=60_000,
        fits_user_message=lambda user: len(user) <= 60_000,
        diagnostics=lambda: {},
    )
    with patch("gamas_bot.booklet_outline.complete_json", side_effect=provider), \
         patch("gamas_bot.booklet_outline.build_chunk_budget", return_value=forced_budget):
        result = asyncio.run(generate_global_outline(document, make_settings(), object()))
    assert len(sent) > 1
    assert "".join(sent) == document.text
    assert result.planner == "llm"
    assert result.validate(document) is result
    assert "".join(document.text[item.start_offset:item.end_offset]
                   for topic in result.topics for item in topic.source_ranges) == text


def test_outline_invalid_domain_payload_fails_over_to_next_provider(tmp_path):
    document = NormalizedDocument.from_source_text("A source about optics.")
    valid = response([f"u0-{len(document.text)}"])
    session = FakeSession([json.dumps({"title": "Bad", "chapters": []}), json.dumps(valid)])
    settings = make_settings(avalai_api_key="synthetic-a", openrouter_api_key="synthetic-b",
                             note_providers=("avalai", "openrouter"), db_path=tmp_path / "quota.sqlite")
    result = asyncio.run(generate_global_outline(document, settings, session))
    assert result.planner == "llm"
    assert result.title == valid["title"]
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
        assert "موضوع و طرح" in user and "The lens bends light." in user
        return {"title": "Optics", "sections": [{"heading": "Optics", "paragraphs": ["The lens bends light."]}]}

    async def save(checkpoint):
        saved.append(checkpoint.to_payload())

    async def run():
        settings = make_settings(avalai_api_key="synthetic-planner-key", note_compile=False, note_completeness_fill=False)
        with patch("gamas_bot.booklet_outline.complete_json", side_effect=planner), \
             patch("gamas_bot.notes.complete_json", side_effect=writer):
            await structure_document(document, settings, object(), on_section_checkpoint=save)
        assert events == ["plan", "generation"] and saved
        restored = SectionCheckpoint.from_payload(saved[-1])
        assert restored.plan.planner == "llm"
        assert restored.plan.topic("t0").chapter_id == "c1"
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
            asyncio.run(generate_global_outline(document, make_settings(), object()))


@pytest.mark.parametrize("failure", ["timeout", "invalid"])
def test_canonical_plan_falls_back_for_timeout_or_invalid_outline(failure):
    document = NormalizedDocument.from_source_text("# First\nA complete source paragraph.\n\n# Second\nAnother source paragraph.")
    settings = make_settings(avalai_api_key="synthetic-planner-key")
    calls = []

    async def provider(*_args, **_kwargs):
        calls.append(failure)
        if failure == "timeout":
            raise TimeoutError("synthetic outline timeout")
        return {"title": "invalid", "chapters": []}

    with patch("gamas_bot.booklet_outline.complete_json", side_effect=provider):
        result = asyncio.run(build_content_plan(document, settings, object()))

    fallback = plan_from_document(document)
    assert len(calls) == 1
    assert result.planner == "deterministic"
    assert result.validate(document) is result
    assert result.to_payload().keys() == fallback.to_payload().keys()
    assert all(topic.chapter_id and topic.chapter_title for topic in result.topics)
    assert tuple(ref for topic in result.topics for ref in topic.source_block_ids) == result.coverage_requirements


def test_no_provider_route_builds_canonical_plan_without_network_call():
    document = NormalizedDocument.from_source_text("A deterministic source without configured LLM credentials.")
    with patch("gamas_bot.booklet_outline.complete_json", side_effect=AssertionError("must not call provider")):
        result = asyncio.run(build_content_plan(document, make_settings(), object()))
    assert result.planner == "deterministic"
    assert result.validate(document) is result


def test_llm_and_deterministic_outline_emit_the_same_content_plan_schema():
    document = NormalizedDocument.from_source_text("# First\nSource one.\n\n# Second\nSource two.")
    settings = make_settings(avalai_api_key="synthetic-planner-key")

    async def provider(_session, _settings, *, user, **_kwargs):
        data = json.loads(user)
        ids = [unit["id"] for unit in data["source_units"]]
        return response(ids)

    with patch("gamas_bot.booklet.planning.build_deterministic_plan",
               side_effect=AssertionError("successful outline must not build a competing plan")):
        with patch("gamas_bot.booklet_outline.complete_json", side_effect=provider):
            llm_plan = asyncio.run(build_content_plan(document, settings, object()))
    fallback_plan = asyncio.run(build_content_plan(document, make_settings(), object()))

    llm_payload, fallback_payload = llm_plan.to_payload(), fallback_plan.to_payload()
    assert llm_plan.planner == "llm" and fallback_plan.planner == "deterministic"
    assert llm_plan.validate(document) is llm_plan
    assert fallback_plan.validate(document) is fallback_plan
    assert llm_payload.keys() == fallback_payload.keys()
    assert [topic.keys() for topic in llm_payload["topics"]] == [
        topic.keys() for topic in fallback_payload["topics"]
    ]
    assert tuple(ref for topic in llm_plan.topics for ref in topic.source_block_ids) == llm_plan.coverage_requirements
    assert tuple(ref for topic in fallback_plan.topics for ref in topic.source_block_ids) == fallback_plan.coverage_requirements
