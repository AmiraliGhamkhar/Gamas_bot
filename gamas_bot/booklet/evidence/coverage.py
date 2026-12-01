"""Coverage verification: did the note keep the source's content?

:func:`sentence_coverage` is a cheap sentence-level completeness proxy. It
answers *"how much of the source's content made it into the notes?"* without
a model call.
"""
from __future__ import annotations

from dataclasses import dataclass

from .signals import _notes_text, content_words
from .source_evidence import SourceEvidenceIndex, build_source_index

@dataclass(frozen=True, slots=True)
class CoverageReport:
    """A sentence-level completeness proxy (see :func:`sentence_coverage`)."""

    sentences: int
    matched: int
    ratio: float

NUMBER_COVERAGE_FLOORS = {"full": 0.95}

TERM_COVERAGE_FLOORS = {"full": 0.95}

def coverage_thresholds(mode: str) -> tuple[float, float]:
    """The ``(number, term)`` recall floors; always the FULL floors."""
    key = mode if mode in NUMBER_COVERAGE_FLOORS else "full"
    return NUMBER_COVERAGE_FLOORS[key], TERM_COVERAGE_FLOORS[key]

def sentence_coverage(
    source: str,
    notes: object,
    *,
    minimum_ratio: float = 0.6,
    source_index: SourceEvidenceIndex | None = None,
) -> CoverageReport:
    """The share of source sentences with most of their words in the notes.

    This is a *proxy*: it cannot see paraphrase beyond shared vocabulary, so it
    is used to trigger a repair and to log, never to reject a booklet on its
    own.
    """
    idx = source_index if source_index is not None else build_source_index(source)
    sentence_pairs = idx.masked_sentences
    if not sentence_pairs:
        return CoverageReport(0, 0, 1.0)
    note_words = content_words(_notes_text(notes))
    matched = 0
    for _sentence, words in sentence_pairs:
        if not words:
            matched += 1  # nothing to lose
            continue
        shared = len(words & note_words)
        if shared / len(words) >= minimum_ratio:
            matched += 1
    return CoverageReport(len(sentence_pairs), matched, matched / len(sentence_pairs))
