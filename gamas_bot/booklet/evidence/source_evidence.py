"""Source-evidence index: a fast lookup over the canonical source.

This module answers *"what does the source actually contain?"* by indexing
the source's hard facts (numbers with units, Latin terms) once and exposing
lookups the verification layers reuse. It is the shared, deterministic basis
for terminology, numeric, coverage and semantic verification.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from ...textnorm import normalize_for_compare
from .signals import (
    Signal,
    _build_signal_lookup,
    _comparison_phrase,
    _fold,
    _NORMALIZED_STANDARD_EQUIVALENTS,
    _numbers,
    _phrase_contains,
    _terms,
    content_words,
    extract_signals,
    mask_structural,
    split_sentences,
)

@dataclass(frozen=True, slots=True)
class SourceEvidenceIndex:
    """Pre-computed source representations so evidence checks avoid redundant passes."""

    source: str
    masked_folded: str
    masked_folded_lower: str
    masked_raw: str
    compare_source: str
    compare_masked: str
    signals: frozenset[Signal]
    numbers: tuple[Signal, ...]
    terms: tuple[Signal, ...]
    number_lookup: dict[tuple[str, str], tuple[Signal, ...]]
    term_lookup: dict[tuple[str, str], tuple[Signal, ...]]
    masked_words: frozenset[str]
    raw_sentences: tuple[tuple[str, frozenset[str]], ...]
    masked_sentences: tuple[tuple[str, frozenset[str]], ...]
    standard_equivalent_tokens: frozenset[str]

@lru_cache(maxsize=16)
def build_source_index(source: str) -> SourceEvidenceIndex:
    """Build and cache the pre-computed evidence index for *source*."""
    folded = _fold(source)
    masked_folded = mask_structural(folded)
    masked_raw = mask_structural(source)
    compare_source = normalize_for_compare(source)
    compare_masked = normalize_for_compare(masked_raw)
    signals = extract_signals(source)
    numbers = _numbers(signals)
    terms = _terms(signals)
    masked_words = content_words(masked_raw)
    raw_sentences = tuple(
        (sentence, content_words(sentence))
        for sentence in split_sentences(source)
    )
    masked_sentences = tuple(
        (sentence, content_words(sentence))
        for sentence in split_sentences(masked_raw)
    )
    normalized_source = _comparison_phrase(source)
    standard_equivalent_tokens = (
        frozenset(
            token
            for token, norm_spellings in _NORMALIZED_STANDARD_EQUIVALENTS
            if any(_phrase_contains(normalized_source, item) for item in norm_spellings)
        )
        if normalized_source
        else frozenset()
    )
    return SourceEvidenceIndex(
        source=source,
        masked_folded=masked_folded,
        masked_folded_lower=masked_folded.casefold(),
        masked_raw=masked_raw,
        compare_source=compare_source,
        compare_masked=compare_masked,
        signals=signals,
        numbers=numbers,
        terms=terms,
        number_lookup=_build_signal_lookup(numbers),
        term_lookup=_build_signal_lookup(terms),
        masked_words=masked_words,
        raw_sentences=raw_sentences,
        masked_sentences=masked_sentences,
        standard_equivalent_tokens=standard_equivalent_tokens,
    )
