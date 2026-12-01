"""Terminology verification: are the note's terms faithful to the source?

A term may be *omitted* (a completeness defect) or *invented* (a faithfulness
defect). This module decides both, including the bounded "standard
equivalent" allowance (a definition's ``term_en`` field, a glossary entry, ...)
that lets a Persian note name an English equivalent the source never used.
"""
from __future__ import annotations

from .signals import (
    Signal,
    _collect_table,
    _collect_tokens,
    _comparison_phrase,
    _covers_lookup,
    _EQUIVALENCE_PAREN,
    _is_equivalence_paren,
    _NORMALIZED_STANDARD_EQUIVALENTS,
    _payload_of,
    _payload_strings,
    _phrase_contains,
)
from .source_evidence import SourceEvidenceIndex, build_source_index

def _term_aliases(term: str) -> tuple[str, ...]:
    """Known Persian/English forms for a Latin term; no open-ended inference."""
    normalized = _comparison_phrase(term)
    aliases: list[str] = []
    for token, spellings in _NORMALIZED_STANDARD_EQUIVALENTS:
        if normalized == _comparison_phrase(token):
            aliases.extend(spellings)
    return tuple(dict.fromkeys(alias for alias in aliases if alias))

def _term_matches_text(term: str, text: str) -> bool:
    """Exact or explicitly registered alias match in a normalized corpus."""
    normalized_term = _comparison_phrase(term)
    if _phrase_contains(text, normalized_term):
        return True
    return any(_phrase_contains(text, alias) for alias in _term_aliases(term))

def _term_is_in_source(signal: Signal, source: str, source_index: SourceEvidenceIndex) -> bool:
    if _covers_lookup(signal, source_index.term_lookup):
        return True
    return signal.kind == "term" and _term_matches_text(signal.value, _comparison_phrase(source))

def _term_is_in_notes(
    signal: Signal,
    notes_lookup: dict[tuple[str, str], tuple[Signal, ...]],
    notes_text: str,
) -> bool:
    if _covers_lookup(signal, notes_lookup):
        return True
    return signal.kind == "term" and _term_matches_text(signal.value, notes_text)

def _equivalent_additions(
    notes: object,
    source: str = "",
    *,
    source_index: SourceEvidenceIndex | None = None,
) -> frozenset[str]:
    """Latin tokens in equivalence positions (see the module docstring).

    ``term_en`` fields, glossary terms, short parenthetical expansions, table
    cells and code examples are the places a note is allowed to name a
    standard English equivalent or write spoken code in real syntax — the
    lecturer says "print in parentheses", the note writes ``print(...)``.

    Paragraph prose is *not* an equivalence position: an English sentence
    inside a section is exactly what this check must catch.
    """
    allowed: set[str] = set()
    payload = _payload_of(notes)
    if not isinstance(payload, dict):
        for text in _payload_strings(payload):
            for match in _EQUIVALENCE_PAREN.finditer(text):
                if _is_equivalence_paren(match.group(1)):
                    _collect_tokens(match.group(1), allowed)
        return frozenset(allowed)

    for section in payload.get("sections") or ():
        if not isinstance(section, dict):
            continue
        for definition in section.get("definitions") or ():
            if isinstance(definition, dict):
                _collect_tokens(definition.get("term_en"), allowed)
                _collect_tokens(definition.get("term"), allowed)
        for table in section.get("tables") or ():
            _collect_table(table, allowed)
        _collect_table(section.get("table"), allowed)
        for field_name in ("examples", "formulas"):
            for item in section.get(field_name) or ():
                _collect_tokens(item, allowed)
    for entry in payload.get("glossary") or ():
        if isinstance(entry, dict):
            _collect_tokens(entry.get("term"), allowed)
    for text in _payload_strings(payload):
        for match in _EQUIVALENCE_PAREN.finditer(text):
            if _is_equivalence_paren(match.group(1)):
                _collect_tokens(match.group(1), allowed)
    if source_index is not None:
        allowed.update(source_index.standard_equivalent_tokens)
    elif source:
        allowed.update(build_source_index(source).standard_equivalent_tokens)
    return frozenset(allowed)
