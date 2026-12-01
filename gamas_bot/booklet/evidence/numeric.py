"""Numeric and factual preservation verification.

:func:`audit_notes` compares the source's hard facts with the ones the notes
assert and reports *omissions* and *fabrications* separately: the first is a
completeness defect, the second a faithfulness defect, and they need different
repairs.
"""
from __future__ import annotations

from dataclasses import dataclass

from .signals import (
    Signal,
    _build_signal_lookup,
    _comparison_phrase,
    _covers_lookup,
    _notes_text,
    _numbers,
    _terms,
    extract_signals,
)
from .source_evidence import SourceEvidenceIndex, build_source_index
from .terminology import _equivalent_additions, _term_is_in_notes, _term_is_in_source

@dataclass(frozen=True, slots=True)
class SignalAudit:
    """Omissions and fabrications of a generated document, separated."""

    source_numbers: tuple[Signal, ...] = ()
    source_terms: tuple[Signal, ...] = ()
    covered_numbers: int = 0
    covered_terms: int = 0
    missing: tuple[Signal, ...] = ()
    fabricated: tuple[Signal, ...] = ()
    equivalent_additions: tuple[str, ...] = ()
    note_signal_total: int = 0

    @property
    def number_total(self) -> int:
        return len(self.source_numbers)

    @property
    def term_total(self) -> int:
        return len(self.source_terms)

    @property
    def total(self) -> int:
        return self.number_total + self.term_total

    @property
    def number_coverage(self) -> float:
        if not self.number_total:
            return 1.0
        return self.covered_numbers / self.number_total

    @property
    def term_coverage(self) -> float:
        if not self.term_total:
            return 1.0
        return self.covered_terms / self.term_total

    @property
    def coverage(self) -> float:
        if not self.total:
            return 1.0
        return (self.covered_numbers + self.covered_terms) / self.total

    @property
    def precision(self) -> float:
        if not self.note_signal_total:
            return 1.0
        return (self.note_signal_total - len(self.fabricated)) / self.note_signal_total

    @property
    def grounded(self) -> bool:
        return not self.fabricated

    def summary(self) -> str:
        """A log-safe one-line description (counts only, never text)."""
        return (
            f"signals={self.total} numbers={self.number_total} terms={self.term_total} "
            f"coverage={self.coverage:.2f} number_coverage={self.number_coverage:.2f} "
            f"term_coverage={self.term_coverage:.2f} missing={len(self.missing)} "
            f"fabricated={len(self.fabricated)} "
            f"equivalents={len(self.equivalent_additions)}"
        )

def audit_notes(
    source: str,
    notes: object,
    *,
    source_index: SourceEvidenceIndex | None = None,
) -> SignalAudit:
    """Compare the source's hard facts with the ones the notes assert.

    ``notes`` may be a :class:`gamas_bot.notes.StructuredNotes` or any object
    with the same ``to_payload`` (the tests use plain dicts). Omissions and
    fabrications are reported separately: the first is a completeness defect,
    the second a faithfulness defect, and they need different repairs.
    """
    idx = source_index if source_index is not None else build_source_index(source)
    note_text = _notes_text(notes)
    normalized_notes = _comparison_phrase(note_text)
    normalized_source = _comparison_phrase(source)
    note_signals = extract_signals(note_text)

    source_numbers = idx.numbers
    source_terms = idx.terms
    note_numbers = _numbers(note_signals)
    note_terms = _terms(note_signals)
    note_number_lookup = _build_signal_lookup(note_numbers)
    note_term_lookup = _build_signal_lookup(note_terms)
    allowed = _equivalent_additions(notes, source, source_index=idx)

    missing_numbers = tuple(
        signal
        for signal in source_numbers
        if not _covers_lookup(signal, note_number_lookup)
    )
    missing_terms = tuple(
        signal
        for signal in source_terms
        if not _term_is_in_notes(signal, note_term_lookup, normalized_notes)
    )
    fabricated_numbers = tuple(
        signal
        for signal in note_numbers
        if not _covers_lookup(signal, idx.number_lookup)
    )
    fabricated_terms = tuple(
        signal
        for signal in note_terms
        if signal.value not in allowed
        and not _term_is_in_source(signal, normalized_source, idx)
    )
    return SignalAudit(
        source_numbers=source_numbers,
        source_terms=source_terms,
        covered_numbers=len(source_numbers) - len(missing_numbers),
        covered_terms=len(source_terms) - len(missing_terms),
        missing=tuple(sorted(missing_numbers + missing_terms, key=lambda s: s.label)),
        fabricated=tuple(sorted(fabricated_numbers + fabricated_terms, key=lambda s: s.label)),
        equivalent_additions=tuple(sorted(allowed)),
        note_signal_total=len(note_numbers) + len(note_terms),
    )
