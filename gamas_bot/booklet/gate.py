"""The quality gate and the final acceptance check.

Two decisions live here, and they are deliberately separate:

:func:`gate_notes`
    the *evidence* gate. It compares the generated booklet against the
    canonical source and reports, separately, what is missing (a completeness
    defect) and what is fabricated (a faithfulness defect). They need
    different repairs, so they are never merged into one score.

:func:`enforce_final_acceptance`
    the *structural* gate. It runs after the bounded repair and scrub passes
    and refuses to deliver a booklet that still carries transcript metadata, a
    broken structure or an unsupported fact.

Both raise :class:`~gamas_bot.booklet.models.NoteQualityError` rather than
delivering an unsupported number or term as a finished booklet.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import replace

from ..config import resolve_note_mode
from ..textnorm import normalize_for_compare
from .evidence import (
    audit_notes,
    content_words,
    NoteQualityReport,
    build_source_index,
    coverage_thresholds,
    prose_claim_evidence,
    sentence_coverage,
    validate_table,
    validate_tip,
)
from .models import (
    FORBIDDEN_BOOKLET_METADATA_FIELDS,
    NoteQualityError,
    NoteSection,
    NoteTable,
    PracticalTip,
    StructuredNotes,
    _GENERIC_BOOKLET_TITLES,
    instructional_source_text,
    section_plain_text,
)

logger = logging.getLogger(__name__)

_BOOKLET_TIMELINE_MARKER = re.compile(
    r"(?:\[|\(|در\s+(?:دقیقه|ثانیه|زمان))\s*[0-9۰-۹٠-٩]{1,3}\s*[:٫]\s*[0-9۰-۹٠-٩]{2}"
)

_BOOKLET_SPEAKER_MARKER = re.compile(
    r"(?:یادداشت\s+گوینده\s*[:：]|(?:گوینده|speaker)\s*[:：]|"
    r"گوینده(?:ٔ|\s+)\s*[0-9۰-۹٠-٩]+|speaker\s*\d+|"
    r"(?:استاد|سخنران|گوینده)\s+(?:گفت|ذکر کرد|بیان کرد|اشاره کرد))",
    re.IGNORECASE,
)

_BOOKLET_SOURCE_METADATA_MARKER = re.compile(
    r"(?:نیم[\s‌-]*سال\s*[:：]|اسلاید\s*[0-9۰-۹٠-٩]+)",
    re.IGNORECASE,
)

FINAL_SENTENCE_COVERAGE_FLOOR = 0.85

MAX_PRACTICAL_TIPS = 8


def _supported_by_source(text: str, source_words: frozenset[str], *, minimum: float) -> bool:
    """Whether a model-written sentence is backed by the source's vocabulary.

    Used for the two fields that invite outside knowledge —
    ``learning_objectives`` and ``review_questions``. A field whose content
    words are largely absent from the lecture is not "derived from the text";
    it is the model's own study advice, and the strict policy drops it.
    """
    words = content_words(text)
    if not words:
        return False
    return len(words & source_words) / len(words) >= minimum

def gate_notes(
    notes: StructuredNotes,
    source: str,
    *,
    strict: bool = True,
    mode: str = "full",
) -> tuple[StructuredNotes, NoteQualityReport]:
    """Drop what the source cannot support, then audit what remains.

    * a table with an untraceable numeric cell — or with more than a quarter of
      its text cells untraceable — is removed (it is never "fixed");
    * a practical tip without a verbatim basis is removed;
    * objectives and review questions without source vocabulary are removed;
    * the surviving document is audited for omissions and fabrications.

    Dropping is deliberately preferred to rewriting: a table or tip that fails
    the check carries the exact failure the check exists for, and the prose
    still states the fact (the audit reports it as missing if it does not).

    With ``strict=False`` the validators still run and the counters still say
    what *would* be dropped, but nothing is removed and no objective or review
    question is filtered. That is the ``warn`` mode: an audit of the real
    deployment without any effect on what the user receives.
    """
    resolved_mode = resolve_note_mode(mode)
    source = instructional_source_text(source)
    source_index = build_source_index(source)
    source_words = source_index.masked_words
    tables_seen = tables_accepted = tips_seen = tips_accepted = 0
    locators_rejected = 0
    dropped_cells: list[str] = []
    sections: list[NoteSection] = []
    for section in notes.sections:
        accepted_tables: list[NoteTable] = []
        for table in section.all_tables:
            tables_seen += 1
            verdict = validate_table(table, source, source_index=source_index)
            if not verdict.accepted:
                dropped_cells.extend(verdict.failed_cells)
                logger.info(
                    "note table%s reason=%s cells=%d",
                    " dropped" if strict else " would be dropped",
                    verdict.reason,
                    len(verdict.failed_cells),
                )
                if strict:
                    continue
            else:
                tables_accepted += 1
            accepted_tables.append(table)
        locators = tuple(
            locator for locator in section.source_locators
            if normalize_for_compare(locator) in source_index.compare_source
        )
        locators_rejected += len(section.source_locators) - len(locators)
        cleaned_section = replace(
            section,
            table=accepted_tables[0] if accepted_tables else None,
            tables=tuple(accepted_tables[1:]),
            source_locators=locators if strict else section.source_locators,
        )
        if cleaned_section.has_content or not strict:
            sections.append(cleaned_section)

    tips: list[PracticalTip] = []
    for tip in notes.practical_tips:
        tips_seen += 1
        if not validate_tip(tip, source, source_index=source_index):
            logger.info(
                "note tip%s: basis not found in the source",
                " dropped" if strict else " would be dropped",
            )
            if strict:
                continue
        else:
            tips_accepted += 1
        tips.append(tip)

    objectives = notes.learning_objectives
    review_questions = notes.review_questions
    if strict:
        objectives = tuple(
            item
            for item in objectives
            if _supported_by_source(item, source_words, minimum=0.7)
        )
        review_questions = tuple(
            item
            for item in review_questions
            if _supported_by_source(item, source_words, minimum=0.6)
        )

    gated = replace(
        notes,
        sections=tuple(sections),
        # The model emits its tips in importance order; the cap keeps the first
        # ones. Sorting by ``len(basis)`` (the old behaviour) promoted tips with
        # the longest justification, not the most useful advice.
        practical_tips=tuple(tips[:MAX_PRACTICAL_TIPS] if strict else tips),
        learning_objectives=objectives,
        review_questions=review_questions,
    )
    audit = audit_notes(source, gated, source_index=source_index)
    report = NoteQualityReport(
        audit=audit,
        coverage=sentence_coverage(source, gated, source_index=source_index),
        tables_seen=tables_seen,
        tables_accepted=tables_accepted,
        tables_rejected=tables_seen - tables_accepted,
        tips_seen=tips_seen,
        tips_accepted=tips_accepted,
        tips_rejected=tips_seen - tips_accepted,
        objectives_dropped=len(notes.learning_objectives) - len(objectives),
        review_questions_dropped=len(notes.review_questions) - len(review_questions),
        locators_rejected=locators_rejected,
        dropped_cells=tuple(dict.fromkeys(dropped_cells)),
        # The signal audit only sees numbers, dates, Latin terms and URLs; this
        # is what an invented Persian-only sentence has to pass as well.
        unsupported_claims=prose_claim_evidence(
            source, gated, source_index=source_index
        ),
    )
    logger.info("note quality %s mode=%s", report.summary(), resolved_mode)
    return gated, report

def notes_need_repair(report: NoteQualityReport, *, mode: str = "full") -> bool:
    """Whether a bounded repair request is justified.

    A fabrication always is (faithfulness is a hard gate). Missing numbers are
    a defect below the mode's recall floor, not a matter of taste. Prose
    coverage is a soft signal: it only asks for repair when it is clearly low,
    so a legitimately paraphrased booklet is not sent again.
    """
    number_floor, term_floor = coverage_thresholds(resolve_note_mode(mode))
    audit = report.audit
    return bool(
        audit.fabricated
        or report.unsupported_claims
        or audit.number_coverage < number_floor
        or audit.term_coverage < term_floor
        or report.coverage.ratio < FINAL_SENTENCE_COVERAGE_FLOOR
    )

def safety_failure(report: NoteQualityReport) -> str | None:
    """Return an unsupported-claim failure that cannot wait for coverage fill."""
    if report.audit.fabricated:
        return "unsupported_facts"
    if report.unsupported_claims:
        return "unsupported_claims"
    return None

def acceptance_failure(report: NoteQualityReport) -> str | None:
    """Return the critical grounding/completeness defect, if any.

    The final gate is intentionally stricter than a repair hint: a delivery
    cannot claim to be a complete booklet while it has lost a source number,
    technical term, or a material share of instructional units.  Callers use a
    bounded repair first and then the source-preserving fallback rather than
    silently delivering a partial synthesis.
    """
    if safety := safety_failure(report):
        return safety
    number_floor, term_floor = coverage_thresholds("full")
    if report.audit.number_coverage < number_floor:
        return "missing_numbers"
    if report.audit.term_coverage < term_floor:
        return "missing_terms"
    if report.coverage.ratio < FINAL_SENTENCE_COVERAGE_FLOOR:
        return "low_instructional_coverage"
    return None

def booklet_output_violations(notes: StructuredNotes) -> tuple[str, ...]:
    """Detect transcript/timeline leakage in educational content, not STT data."""
    if any(name in FORBIDDEN_BOOKLET_METADATA_FIELDS for name in notes.__dataclass_fields__):
        return ("forbidden_booklet_field",)
    violations: list[str] = []
    text = json.dumps(notes.to_payload(), ensure_ascii=False)
    if _BOOKLET_TIMELINE_MARKER.search(text):
        violations.append("timeline_marker")
    if _BOOKLET_SPEAKER_MARKER.search(text):
        violations.append("speaker_reference")
    # Attachments in the provenance field (e.g. «اسلاید ۱») are legitimate
    # and validated against source blocks separately. Only reject them when
    # a writer leaks them into instructional content or global metadata.
    if _BOOKLET_SOURCE_METADATA_MARKER.search(text):
        content = notes.to_payload()
        for section in content["sections"]:
            section.pop("source_locators", None)
        if _BOOKLET_SOURCE_METADATA_MARKER.search(json.dumps(content, ensure_ascii=False)):
            violations.append("source_metadata_reference")
    return tuple(dict.fromkeys(violations))

def structurally_valid_booklet(notes: StructuredNotes) -> bool:
    """Mandatory schema/content check shared by renderers and final acceptance."""
    if not notes.title.strip() or normalize_for_compare(notes.title) in _GENERIC_BOOKLET_TITLES:
        return False
    if not notes.sections or not notes.has_content or not notes.final_review:
        return False
    if booklet_output_violations(notes):
        return False
    for section in notes.sections:
        if not section.heading.strip():
            return False
        if not section_plain_text(replace(section, heading="")).strip():
            return False
    return True

def enforce_final_acceptance(
    notes: StructuredNotes,
    report: NoteQualityReport,
    *,
    mode: str = "full",
    stage: str = "final",
    allow_incomplete: bool = False,
    check_grounding: bool = True,
) -> StructuredNotes:
    """Return *notes*, or raise :class:`NoteQualityError`.

    This is the final strict gate for an accepted synthesis baseline. Optional
    editorial edits must subsequently preserve the artifact and pass the same checks.
    ``allow_incomplete`` permits safe partial delivery; completeness still has
    a separate report. ``stage`` is diagnostic only.
    """
    reason = ((safety_failure(report) if allow_incomplete else acceptance_failure(report))
              if check_grounding else None)
    if reason is None and not structurally_valid_booklet(notes):
        violations = booklet_output_violations(notes)
        reason = violations[0] if violations else "invalid_booklet_structure"
    if reason is None:
        return notes
    logger.warning(
        "note acceptance rejected stage=%s reason=%s fabricated=%d missing=%d mode=%s",
        stage,
        reason,
        len(report.audit.fabricated),
        len(report.audit.missing),
        resolve_note_mode(mode),
    )
    raise NoteQualityError(
        "جزوهٔ ساخته‌شده با متن منبع راستی‌آزمایی نشد؛ تحویل داده نمی‌شود و "
        "متن خام درس در دسترس است.",
        reason=reason,
        fabricated=len(report.audit.fabricated),
    )
