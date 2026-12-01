"""Compatibility facade for the booklet evidence checks.

The implementation moved into :mod:`gamas_bot.booklet.evidence`, split by
verification responsibility:

* :mod:`gamas_bot.booklet.evidence.signals` -- hard-fact extraction,
* :mod:`gamas_bot.booklet.evidence.source_evidence` -- the source index,
* :mod:`gamas_bot.booklet.evidence.terminology` -- terminology verification,
* :mod:`gamas_bot.booklet.evidence.numeric` -- numeric/factual preservation,
* :mod:`gamas_bot.booklet.evidence.coverage` -- coverage verification,
* :mod:`gamas_bot.booklet.evidence.semantic` -- semantic verification,
* :mod:`gamas_bot.booklet.evidence.quality` -- tables, tips and the verdict.

This module keeps **every** previous name importable, so
``from gamas_bot.notes_evidence import audit_notes`` (and the private
helpers the verification modules use) still works exactly as before. New code
should import from :mod:`gamas_bot.booklet.evidence` directly.

Original module docstring (kept for the historical rationale):

    Deterministic evidence checks for generated notes.

    The note prompt asks the model to *restructure* a lecture without adding or
    removing content. This module is what makes that contract checkable
    without a model, a network call or a new dependency:

    * :func:`extract_signals` turns a text into the finite set of hard facts a
      note may not invent or lose -- numbers with their unit, full dates, Latin
      terms, URLs;
    * :func:`audit_notes` compares the generated notes against the source and
      reports *omissions* and *fabrications* separately (recall and precision);
    * :func:`validate_table` checks every proposed table cell against the source;
    * :func:`validate_tip` requires a verbatim source basis for every practical
      tip;
    * :func:`sentence_coverage` is a cheap sentence-level completeness proxy;
    * :func:`prose_claim_evidence` verifies individual prose claims against
      source sentences and reports the unsupported ones with their best source
      span.

    Why sets and not counts
    -----------------------
    :func:`gamas_bot.transcript.fingerprint` counts content units, which catches
    loss but not *substitution*: ``12.5`` -> ``12.3`` keeps every count identical.
    A note may only be checked by comparing the actual values.

    Why the unit table exists
    -------------------------
    The source is spoken Persian and the notes are written Persian:
    ``500 mg`` becomes ``500 mg`` -- the same fact, the same value. Without a
    unit alias table every legitimate rewrite would look like a fabrication. The
    table is deliberately small and auditable; extend it from real lectures,
    never guess. Units are compared with a prefix rule as well (``ml`` and
    ``ml/min`` describe the same measurement when the note keeps the rest in
    words).

    Standard-equivalent policy
    --------------------------
    An English term that the source does not contain is allowed in exactly these
    bounded places, because those are the places a note *names* an equivalent:

    * a definition's ``term_en`` field;
    * a glossary term;
    * an equivalence parenthetical;
    * a table cell that is an equivalence parenthetical.
"""

from __future__ import annotations

from .booklet.evidence import (
    MAX_TIP_CHARS,
    MIN_CLAIM_SUPPORT,
    MIN_CLAIM_WORDS,
    MIN_TIP_BASIS_WORDS,
    STANDARD_EQUIVALENTS,
    UNIT_ALIASES,
    ClaimEvidence,
    CoverageReport,
    NoteQualityReport,
    Signal,
    SignalAudit,
    SignalOccurrence,
    SourceEvidenceIndex,
    TableVerdict,
    advice_sentences,
    audit_notes,
    build_source_index,
    classify_claim_risk,
    content_words,
    coverage_thresholds,
    evidence_windows,
    extract_number_occurrences,
    extract_number_word_values,
    extract_signals,
    extract_term_occurrences,
    mask_structural,
    prose_claim_evidence,
    sentence_coverage,
    split_sentences,
    units_compatible,
    validate_table,
    validate_tip,
)
from .booklet.evidence.coverage import NUMBER_COVERAGE_FLOORS, TERM_COVERAGE_FLOORS
from .booklet.evidence.quality import _cell_grounded as _cell_grounded
from .booklet.evidence.semantic import (
    _claim_sentences as _claim_sentences,
    _is_meta_sentence as _is_meta_sentence,
    _source_sentence_spans as _source_sentence_spans,
)
from .booklet.evidence.signals import (
    _blanked as _blanked,
    _build_signal_lookup as _build_signal_lookup,
    _canonical_date as _canonical_date,
    _canonical_unit as _canonical_unit,
    _canonical_value as _canonical_value,
    _collect_table as _collect_table,
    _collect_tokens as _collect_tokens,
    _comparison_phrase as _comparison_phrase,
    _covers_lookup as _covers_lookup,
    _fold as _fold,
    _is_equivalence_paren as _is_equivalence_paren,
    _iter_urls as _iter_urls,
    _notes_text as _notes_text,
    _numbers as _numbers,
    _offset_preserving_structural_mask as _offset_preserving_structural_mask,
    _parse_number_words as _parse_number_words,
    _payload_of as _payload_of,
    _payload_strings as _payload_strings,
    _phrase_contains as _phrase_contains,
    _stem_content_word as _stem_content_word,
    _table_cells as _table_cells,
    _terms as _terms,
    _unit_pattern as _unit_pattern,
)
from .booklet.evidence.terminology import (
    _equivalent_additions as _equivalent_additions,
    _term_aliases as _term_aliases,
    _term_is_in_notes as _term_is_in_notes,
    _term_is_in_source as _term_is_in_source,
    _term_matches_text as _term_matches_text,
)

__all__ = [
    "MAX_TIP_CHARS",
    "MIN_CLAIM_SUPPORT",
    "MIN_CLAIM_WORDS",
    "MIN_TIP_BASIS_WORDS",
    "NUMBER_COVERAGE_FLOORS",
    "STANDARD_EQUIVALENTS",
    "TERM_COVERAGE_FLOORS",
    "UNIT_ALIASES",
    "ClaimEvidence",
    "CoverageReport",
    "NoteQualityReport",
    "Signal",
    "SignalAudit",
    "SignalOccurrence",
    "SourceEvidenceIndex",
    "TableVerdict",
    "advice_sentences",
    "audit_notes",
    "build_source_index",
    "classify_claim_risk",
    "content_words",
    "coverage_thresholds",
    "evidence_windows",
    "extract_number_occurrences",
    "extract_number_word_values",
    "extract_signals",
    "extract_term_occurrences",
    "mask_structural",
    "prose_claim_evidence",
    "sentence_coverage",
    "split_sentences",
    "units_compatible",
    "validate_table",
    "validate_tip",
]
