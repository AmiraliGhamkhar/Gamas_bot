"""Long-source completeness: no silent truncation, every segment is planned."""
from __future__ import annotations

from gamas_bot.document_model import NormalizedDocument, plan_from_document
from gamas_bot.learning import normalize_content_text
from gamas_bot.semantic_segments import SemanticSource, build_semantic_topics


def test_normalize_content_text_does_not_clip_65k_characters():
    source = ("Glucose reabsorption in the proximal tubule. " * 1600)
    assert len(source) >= 65_000
    assert normalize_content_text(source) == " ".join(source.split())
    assert len(normalize_content_text(source)) >= 60_000


def test_plan_and_fit_cover_a_50k_transcript_exactly():
    filler = "The nephron filters plasma and reabsorbs sodium, glucose, and bicarbonate. "
    paragraphs = [
        f"## Topic {index:03d}\nMechanism {index}: {filler * 8}\n"
        for index in range(80)
    ]
    text = "".join(paragraphs)
    assert 50_000 <= len(text) <= 80_000
    document = NormalizedDocument.from_source_text(text)
    plan = plan_from_document(document)
    covered = "".join(
        document.text[span.start_offset:span.end_offset]
        for topic in plan.topics
        for span in topic.source_ranges
    )
    assert covered == document.text
    assert tuple(block.id for block in document.source_blocks) == plan.coverage_requirements
    source = SemanticSource(document)
    units = source.fit(build_semantic_topics(document, plan), lambda body: len(body) <= 8_000)
    assert units
    reconstructed = "".join(source.body(unit) for unit in units)
    assert reconstructed == document.text
    assert {unit.topic_id for unit in units} == {topic.id for topic in plan.topics}
