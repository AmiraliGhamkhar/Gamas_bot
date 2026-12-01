"""Source-evidence verification for tables, tips and the overall verdict.

* :func:`validate_table` checks every proposed table cell against the source;
* :func:`validate_tip` requires a verbatim source basis for every practical tip;
* :func:`advice_sentences` extracts the source sentences that may ground advice;
* :class:`NoteQualityReport` is the combined verdict.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ...textnorm import normalize_for_compare
from .coverage import CoverageReport
from .numeric import SignalAudit
from .semantic import ClaimEvidence
from .signals import (
    TableVerdict,
    _covers_lookup,
    _LATIN_TOKEN,
    _MAX_EQUIVALENT_WORDS,
    _numbers,
    content_words,
    extract_signals,
    split_sentences,
)
from .source_evidence import SourceEvidenceIndex, build_source_index

_SHORT_CELL_WORDS = 8

_MAX_GLOSS_WORDS = 3

def _cell_grounded(cell: str, source_words: frozenset[str], source_text: str) -> bool:
    """A cell is grounded when its content traces to the source.

    Short labels may be re-ordered or re-cased; longer cells must share their
    content words with the source. Latin tokens are exempt as standard
    equivalents, but a long all-Latin cell is prose (or an invented sentence)
    and is not exempt. Numbers are checked by :func:`validate_table` first.
    """
    text = (cell or "").strip()
    if not text:
        return True
    folded = normalize_for_compare(text)
    if folded and folded in source_text:
        return True
    latin = {token.casefold() for token in _LATIN_TOKEN.findall(text)}
    words = content_words(text) - latin
    if not words:
        return len(latin) <= _MAX_EQUIVALENT_WORDS
    shared = len(words & source_words)
    if len(words) <= _SHORT_CELL_WORDS:
        return shared / len(words) >= 0.75
    return shared / len(words) >= 0.6

def validate_table(
    table: object,
    source: str,
    *,
    source_index: SourceEvidenceIndex | None = None,
) -> TableVerdict:
    """Validate one proposed table: numbers hard, text soft.

    * a numeric cell must exist in the source as the same value (unit-aware);
    * a text cell must trace its content words to the source;
    * any numeric failure rejects the table, because an invented value in a
      table is exactly the failure this check exists for;
    * more than a quarter of failed text cells rejects it too.

    A rejected table is dropped, never "fixed": its values become missing
    signals for the repair pass.
    """
    headers = [str(header) for header in getattr(table, "headers", ()) or ()]
    rows = [[str(cell) for cell in row] for row in getattr(table, "rows", ()) or ()]
    if not headers or not rows:
        return TableVerdict(False, reason="empty")
    if len(headers) > 8 or len(rows) > 40:
        return TableVerdict(False, reason="size")
    if len(headers) < 2 or len(rows) < 2:
        return TableVerdict(False, reason="size")

    idx = source_index if source_index is not None else build_source_index(source)
    source_number_lookup = idx.number_lookup
    source_words = idx.masked_words
    source_text = idx.compare_masked

    numeric_total = 0
    numeric_failed: list[str] = []
    text_total = 0
    text_failed: list[str] = []
    for row in rows:
        # A row anchored in the source may gloss its own term: ``INSERT`` with
        # the Persian meaning «درج» is an equivalence, not new knowledge. The
        # gloss must be short and the row must contain a grounded cell.
        row_anchored = any(
            _cell_grounded(str(cell or ""), source_words, source_text)
            and bool(content_words(str(cell or "")))
            for cell in row
        )
        for cell in row:
            numbers = _numbers(extract_signals(cell, mask=False))
            if numbers:
                numeric_total += len(numbers)
                for signal in numbers:
                    if not _covers_lookup(signal, source_number_lookup):
                        numeric_failed.append(signal.label)
                continue
            text_total += 1
            if _cell_grounded(cell, source_words, source_text):
                continue
            if row_anchored and len(content_words(cell)) <= _MAX_GLOSS_WORDS:
                continue
            text_failed.append(cell)
    for header in headers:
        for signal in _numbers(extract_signals(header, mask=False)):
            numeric_total += 1
            if not _covers_lookup(signal, source_number_lookup):
                numeric_failed.append(signal.label)

    if numeric_failed:
        return TableVerdict(
            False, numeric_total, tuple(numeric_failed), text_total, tuple(text_failed), "number"
        )
    if text_total and len(text_failed) / text_total > 0.25:
        return TableVerdict(False, numeric_total, (), text_total, tuple(text_failed), "text")
    return TableVerdict(True, numeric_total, (), text_total, ())

MIN_TIP_BASIS_WORDS = 5

MAX_TIP_CHARS = 400

def validate_tip(
    tip: object,
    source: str,
    *,
    source_index: SourceEvidenceIndex | None = None,
) -> bool:
    """A tip is valid only when its ``basis`` is verifiably in the source.

    The check accepts a verbatim substring (after normalisation) or a sentence
    with 85% of the basis's content words — ASR mangles a word here and there,
    and a legitimate quote must survive that.
    """
    text = str(getattr(tip, "text", "") or "").strip()
    basis = str(getattr(tip, "basis", "") or "").strip()
    if not text or not basis:
        return False
    if len(basis.split()) < MIN_TIP_BASIS_WORDS:
        return False
    if len(text) > MAX_TIP_CHARS:
        return False
    idx = source_index if source_index is not None else build_source_index(source)
    folded_source = idx.compare_source
    folded_basis = normalize_for_compare(basis)
    if folded_basis and folded_basis in folded_source:
        return True
    basis_words = content_words(basis)
    if not basis_words:
        return False
    for _sentence, words in idx.raw_sentences:
        if not words:
            continue
        if len(basis_words & words) / len(basis_words) >= 0.85:
            return True
    return False

_ADVICE_MARKERS = (
    "باید", "نباید", "حتما", "حتماً", "توصیه", "دقت کنید", "توجه کنید",
    "مراقب", "خطر", "هشدار", "در آزمون", "امتحان", "پرهیز", "اجتناب",
    "recommend", "should", "must", "avoid", "caution", "warning",
)

def advice_sentences(source: str) -> tuple[str, ...]:
    """Sentences in which the lecturer gives advice, a warning or exam emphasis.

    The list is the *candidate pool* for practical tips and the hint the repair
    pass receives. If it is empty, the correct output has no tips.
    """
    found: list[str] = []
    for sentence in split_sentences(source):
        lowered = sentence.casefold()
        if any(marker.casefold() in lowered for marker in _ADVICE_MARKERS):
            found.append(" ".join(sentence.split()))
    return tuple(found)

@dataclass(frozen=True, slots=True)
class NoteQualityReport:
    """Everything the pipeline (and the quality log) needs to know."""

    audit: SignalAudit
    coverage: CoverageReport
    tables_seen: int = 0
    tables_accepted: int = 0
    tables_rejected: int = 0
    tips_seen: int = 0
    tips_accepted: int = 0
    tips_rejected: int = 0
    objectives_dropped: int = 0
    review_questions_dropped: int = 0
    #: Locators absent from the source were removed by the strict gate.
    locators_rejected: int = 0
    dropped_cells: tuple[str, ...] = field(default_factory=tuple)
    #: Prose claims with no supporting source sentence (see
    #: :func:`prose_claim_evidence`). Values stay in memory solely to build a
    #: bounded repair command and are never emitted in logs.
    unsupported_claims: tuple[ClaimEvidence, ...] = field(default_factory=tuple)

    @property
    def passes(self) -> bool:
        return self.audit.grounded and not self.unsupported_claims

    def summary(self) -> str:
        return (
            self.audit.summary()
            + f" sentence_coverage={self.coverage.ratio:.2f}"
            + f" tables={self.tables_accepted}/{self.tables_seen}"
            + f" tips={self.tips_accepted}/{self.tips_seen}"
            + f" objectives_dropped={self.objectives_dropped}"
            + f" review_questions_dropped={self.review_questions_dropped}"
            + f" locators_rejected={self.locators_rejected}"
            + f" unsupported_claims={len(self.unsupported_claims)}"
        )
