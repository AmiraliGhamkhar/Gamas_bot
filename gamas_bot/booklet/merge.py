"""The deterministic merge: many per-unit booklets into one.

The map step produces one small booklet per semantic unit. This module joins
them into the single booklet the reader receives. The merge is deterministic:
the same set of unit booklets always yields the same result, byte for byte.

It is *conservative* on purpose:

* duplicated material is de-duplicated by literal or normalised identity, not
  by fuzzy similarity, so a genuine repetition in the lecture survives;
* two literal values for the same measurement are recorded as a
  :class:`~gamas_bot.booklet.models.MergeConflict` instead of being silently
  resolved -- the booklet keeps both and the reader sees the ambiguity;
* a continuation heading (``ادامه``/``continued``) is treated as the same
  logical section as its predecessor, so a chunk boundary in the middle of a
  topic does not split it in two.

The merged booklet keeps the union of the units' ``input_ranges``: the exact
partition of the canonical source that the merge covered.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import replace

from .models import (
    MAX_SOURCE_LOCATORS_PER_SECTION,
    GlossaryEntry,
    MergeConflict,
    NoteCallout,
    NoteDefinition,
    NoteSection,
    NoteTable,
    PracticalTip,
    PracticeQuestion,
    QUALITY_DEGRADED,
    QUALITY_RECOVERED,
    QUALITY_REPAIRED,
    QUALITY_VERIFIED,
    StructuredNotes,
    StructuringError,
)

_SPLIT_SECTION_ID = re.compile(r"^([^:]+):(\d{1,12}):(\d{1,12}):(\d+)$")

_LITERAL_CONT_PREFIX = re.compile(r"^(?:ادامه[ٔ‌ی]*|دنباله[ٔ‌ی]*|continued|cont\.)(?=[\s:：،—-]|$)[\s:：،—-]*", re.I)

_LITERAL_CONT_SUFFIX = re.compile(r"\s*[(«](?:ادامه|دنباله|continued|cont\.)[)»]$", re.I)

_SYNTHESIS_NUMBER = re.compile(r"(?<![\w.])[+−-]?\d+(?:[.٫]\d+)?(?![\d.])")


def _dedupe_by_key(values, key) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if not value:
            continue
        identity = key(value)
        if identity in seen:
            continue
        seen.add(identity)
        result.append(value)
    return tuple(result)

def _literal_key(value: str) -> str:
    # Case, superscripts, punctuation and units are semantically significant.
    return unicodedata.normalize("NFC", value).strip()

def _dedupe_definitions(definitions: tuple[NoteDefinition, ...]) -> tuple[NoteDefinition, ...]:
    seen: set[tuple[str, str, str]] = set()
    result: list[NoteDefinition] = []
    for entry in definitions:
        key = (_literal_key(entry.term), _literal_key(entry.definition), _literal_key(entry.term_en))
        if key not in seen:
            seen.add(key)
            result.append(entry)
    return tuple(result)

def _dedupe_callouts(callouts: tuple[NoteCallout, ...]) -> tuple[NoteCallout, ...]:
    seen: set[tuple[str, str]] = set()
    result: list[NoteCallout] = []
    for callout in callouts:
        identity = (callout.kind, _literal_key(callout.text))
        if identity not in seen:
            seen.add(identity)
            result.append(callout)
    return tuple(result)

def _dedupe_table_rows(rows: list[list[str]]) -> list[list[str]]:
    seen: set[tuple[str, ...]] = set()
    result: list[list[str]] = []
    for row in rows:
        identity = tuple(_literal_key(cell) for cell in row)
        if identity not in seen:
            seen.add(identity)
            result.append(row)
    return result

def _merge_table_group(
    tables: Sequence[NoteTable],
) -> tuple[NoteTable | None, tuple[NoteTable, ...]]:
    """Merge tables that share a column signature, keep distinct ones apart.

    Two chunks that describe the same comparison produce two tables with the
    same headers; their rows belong together. Two genuinely different tables
    in one section are kept as separate tables instead of being flattened into
    bullets — a table is the shape the lecturer's comparison actually has.
    """
    combined: list[NoteTable] = []
    for table in tables:
        headers = tuple(map(_literal_key, table.headers))
        caption = _literal_key(table.caption)
        for index, current in enumerate(combined):
            if (headers == tuple(map(_literal_key, current.headers))
                    and caption == _literal_key(current.caption)):
                combined[index] = NoteTable(
                    list(current.headers),
                    _dedupe_table_rows([list(row) for row in (*current.rows, *table.rows)]),
                    current.caption,
                )
                break
        else:
            combined.append(table)
    return (combined[0], tuple(combined[1:])) if combined else (None, ())

def _combine_sections(first: NoteSection, second: NoteSection) -> NoteSection:
    table, tables = _merge_table_group(first.all_tables + second.all_tables)
    section_id = first.section_id
    m1 = _SPLIT_SECTION_ID.fullmatch(first.section_id)
    m2 = _SPLIT_SECTION_ID.fullmatch(second.section_id)
    if (
        m1 is not None
        and m2 is not None
        and m1[1] == m2[1]
        and m1[1] == first.topic_id
        and int(m1[3]) == int(m2[2])
    ):
        section_id = f"{first.topic_id}:{m1[2]}:{m2[3]}:{m1[4]}"
    return replace(
        first,
        section_id=section_id,
        paragraphs=_dedupe_by_key(first.paragraphs + second.paragraphs, _literal_key),
        bullets=_dedupe_by_key(first.bullets + second.bullets, _literal_key),
        definitions=_dedupe_definitions(first.definitions + second.definitions),
        examples=_dedupe_by_key(first.examples + second.examples, _literal_key),
        steps=first.steps if first.steps == second.steps else first.steps + second.steps,
        formulas=_dedupe_by_key(first.formulas + second.formulas, _literal_key),
        key_points=_dedupe_by_key(first.key_points + second.key_points, _literal_key),
        callouts=_dedupe_callouts(first.callouts + second.callouts),
        table=table,
        tables=tables,
        source_block_ids=tuple(dict.fromkeys(first.source_block_ids + second.source_block_ids)),
        source_locators=tuple(
            dict.fromkeys(first.source_locators + second.source_locators)
        ),
    )

_LITERAL_CONT_PREFIX = re.compile(r"^(?:ادامه[ٔ‌ی]*|دنباله[ٔ‌ی]*|continued|cont\.)(?=[\s:：،—-]|$)[\s:：،—-]*", re.I)

_LITERAL_CONT_SUFFIX = re.compile(r"\s*[(«](?:ادامه|دنباله|continued|cont\.)[)»]$", re.I)

def _literal_continuation_title(text: str) -> str:
    return _LITERAL_CONT_SUFFIX.sub("", _LITERAL_CONT_PREFIX.sub("", _literal_key(text)))

def _same_logical_section(first: NoteSection, second: NoteSection) -> bool:
    if first.topic_id != second.topic_id or first.parent_topic_id != second.parent_topic_id:
        return False
    if first.section_id != second.section_id:
        m1 = _SPLIT_SECTION_ID.fullmatch(first.section_id)
        m2 = _SPLIT_SECTION_ID.fullmatch(second.section_id)
        if not (
            first.topic_id
            and m1 is not None
            and m2 is not None
            and m1[1] == m2[1] == first.topic_id
            and int(m1[3]) <= int(m2[2])
        ):
            return False
    if first.steps and second.steps and first.steps != second.steps:
        return False  # do not turn separate procedures into one sequence
    if len(set(first.source_locators + second.source_locators)) > MAX_SOURCE_LOCATORS_PER_SECTION:
        return False  # keep distinct structures rather than clipping references
    if _literal_key(first.heading) == _literal_key(second.heading):
        return True
    # Only a literal continuation marker is structural. Similar headings do
    # not establish that two sections or subjects are interchangeable.
    a, b = map(_literal_continuation_title, (first.heading, second.heading))
    return bool(a and a == b) or (not second.topic_id and not b and bool(a))

def _merge_sections(sections: list[NoteSection], conflicts: list[MergeConflict]) -> tuple[NoteSection, ...]:
    """Combine adjacent equivalent sections, keeping source order and references."""
    merged: list[NoteSection] = []
    explicit = {section.section_id for section in sections if section.section_id}
    seen_ids: dict[str, NoteSection] = {}
    conflicting_ids: set[str] = set()
    parent_by_topic: dict[str, str | None] = {}
    for section in sections:
        if not section.has_content:
            continue
        topic = section.topic_id
        if topic and topic in parent_by_topic and parent_by_topic[topic] != section.parent_topic_id:
            conflicts.append(MergeConflict("topic_parent", (topic,)))
        elif topic:
            parent_by_topic[topic] = section.parent_topic_id
        identity = section.section_id
        if identity and identity in seen_ids:
            original = seen_ids[identity]
            same = (original == replace(section, source_locators=original.source_locators) and original.topic_id == topic
                    and original.parent_topic_id == section.parent_topic_id)
            if not same:
                # Do not let aliases obscure two different sections. Preserve
                # both, allocate a deterministic ID, report the collision.
                counter = 2
                while f"{identity}~{counter}" in explicit:
                    counter += 1
                alias = f"{identity}~{counter}"
                explicit.add(alias)
                conflicting_ids.update((identity, alias))
                conflicts.append(MergeConflict("section_id", (identity, alias)))
                section = replace(section, section_id=alias)
            elif merged and merged[-1].section_id == identity and _same_logical_section(merged[-1], section):
                merged[-1] = _combine_sections(merged[-1], section)
                continue
            else:
                # An explicitly repeated ID away from its original position is
                # still kept in source order with its own record.
                counter = 2
                while f"{identity}~{counter}" in explicit:
                    counter += 1
                alias = f"{identity}~{counter}"
                explicit.add(alias)
                section = replace(section, section_id=alias)
        elif identity:
            seen_ids[identity] = section
        if (merged and merged[-1].section_id not in conflicting_ids and section.section_id not in conflicting_ids
                and _same_logical_section(merged[-1], section)):
            merged[-1] = _combine_sections(merged[-1], section)
        else:
            merged.append(section)
    return tuple(merged)

_SYNTHESIS_NUMBER = re.compile(r"(?<![\w.])[+−-]?\d+(?:[.٫]\d+)?(?![\d.])")

def _section_reference(section: NoteSection, position: int) -> str:
    return section.section_id or f"@position:{position}"

def _potential_value_conflicts(sections: Sequence[NoteSection]) -> list[MergeConflict]:
    """Find literal value variants, not semantic contradictions or a winner."""
    seen: dict[tuple[str, str], tuple[str, str]] = {}
    conflicts: list[MergeConflict] = []
    for index, section in enumerate(sections, 1):
        ref = _section_reference(section, index)
        facts = (*section.paragraphs, *section.bullets, *section.key_points, *section.formulas)
        for fact in facts:
            text = _literal_key(fact.rstrip("."))
            numbers = tuple(_SYNTHESIS_NUMBER.finditer(text))
            if len(numbers) != 1:
                continue
            match = numbers[0]
            left, right = text[:match.start()], text[match.end():]
            if not (left.strip() and right.strip()):
                continue
            value = "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in match[0])
            value = value.replace("٫", ".").replace("−", "-").lstrip("+")
            if "." in value:
                value = value.rstrip("0").rstrip(".")
            first_value, first_ref = seen.setdefault((left, right), (value, ref))
            if first_value != value:
                conflicts.append(MergeConflict("potential_value_conflict", (first_ref, ref)))
    return conflicts

_MIN_CROSS_SECTION_DEDUPE_CHARS = 40
_NEGATION_MARKERS = re.compile(
    r"(?:نباید|نیست|ندارد|ممنوع|منع\s+مصرف|کاهش\s+می‌دهد|مهار\s+می‌کند|"
    r"\b(?:not|never|no|contraindicated|decreases|inhibits|avoid)\b)",
    re.I,
)


def _definition_conflicts(sections: Sequence[NoteSection]) -> list[MergeConflict]:
    """Detect contradictory definitions for the same term across different sections.

    Records a :class:`MergeConflict` with ``kind="definition_conflict"`` when two
    different sections define the exact same term with conflicting numeric values
    or opposite polarity/negation markers. Both definitions are preserved.
    """
    seen: dict[str, tuple[str, tuple[str, ...], bool, str]] = {}
    conflicts: list[MergeConflict] = []
    for index, section in enumerate(sections, 1):
        ref = _section_reference(section, index)
        for entry in section.definitions:
            term_key = _literal_key(entry.term).lower()
            defn_text = _literal_key(entry.definition)
            if not term_key or not defn_text:
                continue
            nums = tuple(
                "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in m[0])
                .replace("٫", ".")
                .replace("−", "-")
                .lstrip("+")
                for m in _SYNTHESIS_NUMBER.finditer(defn_text)
            )
            negated = bool(_NEGATION_MARKERS.search(defn_text))
            prev = seen.get(term_key)
            if prev is None:
                seen[term_key] = (defn_text, nums, negated, ref)
                continue
            prev_text, prev_nums, prev_negated, prev_ref = prev
            if prev_ref == ref or prev_text == defn_text:
                continue
            if (nums and prev_nums and nums != prev_nums) or (negated != prev_negated):
                conflicts.append(MergeConflict("definition_conflict", (prev_ref, ref)))
    return conflicts


def _repeated_content_conflicts(sections: Sequence[NoteSection]) -> list[MergeConflict]:
    """Detect exact verbatim paragraph/bullet repeats across distinct sections.

    Records a :class:`MergeConflict` with ``kind="repeated_content"`` for any
    verbatim repeat of length >= 40 chars across two different sections, without
    deleting content from either section.
    """
    if len(sections) <= 1:
        return []
    seen: dict[str, str] = {}
    conflicts: list[MergeConflict] = []
    for index, section in enumerate(sections, 1):
        ref = _section_reference(section, index)
        for item in (*section.paragraphs, *section.bullets):
            key = _literal_key(item)
            if len(key) < _MIN_CROSS_SECTION_DEDUPE_CHARS:
                continue
            first_ref = seen.setdefault(key, ref)
            if first_ref != ref:
                conflicts.append(MergeConflict("repeated_content", (first_ref, ref)))
    return conflicts


def _merge_summaries(notes: list[StructuredNotes]) -> str:
    # Whole summaries only: matching sentences can play different roles in
    # their respective explanations, and punctuation is not a safe split.
    return " ".join(_dedupe_by_key([item.summary for item in notes if item.summary], _literal_key))

def _dedupe_glossary(notes: list[StructuredNotes]) -> tuple[GlossaryEntry, ...]:
    by_key: dict[tuple[str, str, str], GlossaryEntry] = {}
    for note in notes:
        for entry in note.glossary:
            key = (_literal_key(entry.term), _literal_key(entry.definition), _literal_key(entry.term_en))
            by_key.setdefault(key, entry)
    return tuple(by_key.values())

def _dedupe_practice_questions(questions: Sequence[PracticeQuestion]) -> tuple[PracticeQuestion, ...]:
    by_key: dict[tuple[str, str, str], PracticeQuestion] = {}
    for item in questions:
        key = (_literal_key(item.question), _literal_key(item.answer), item.kind)
        by_key.setdefault(key, item)
    return tuple(by_key.values())

def _dedupe_tips(tips: Sequence[PracticalTip]) -> tuple[PracticalTip, ...]:
    by_key: dict[tuple[str, str, str], PracticalTip] = {}
    for tip in tips:
        key = (_literal_key(tip.text), _literal_key(tip.basis), tip.kind)
        by_key.setdefault(key, tip)
    return tuple(by_key.values())

def merge_structured_notes(notes: list[StructuredNotes]) -> StructuredNotes:
    """Combine validated pieces in source order without paraphrasing their contents."""
    if not notes:
        raise StructuringError("پاسخ سرویس تولید جزوه خالی بود.")
    conflicts = [conflict for item in notes for conflict in item.merge_conflicts
                 if conflict.kind not in ("potential_value_conflict", "definition_conflict", "repeated_content")]
    sections = _merge_sections([section for item in notes for section in item.sections], conflicts)
    conflicts.extend(_potential_value_conflicts(sections))
    conflicts.extend(_definition_conflicts(sections))
    conflicts.extend(_repeated_content_conflicts(sections))
    if len(notes) == 1:
        if not notes[0].has_content:
            raise StructuringError("ساختار جزوهٔ دریافتی خالی بود.")
        only = notes[0]
        diagnostics = tuple(dict.fromkeys(conflicts))
        glossary = _dedupe_glossary(notes)
        if glossary == only.glossary and diagnostics == only.merge_conflicts and len(sections) == len(only.sections) and all(
            new is old for new, old in zip(sections, only.sections, strict=True)
        ):
            return only
        return replace(only, sections=sections, merge_conflicts=diagnostics, glossary=glossary)
    quality = max((item.quality_state for item in notes), key=lambda state: {
        QUALITY_VERIFIED: 0, QUALITY_REPAIRED: 1, QUALITY_DEGRADED: 2, QUALITY_RECOVERED: 3,
    }.get(state, 0))
    merged = StructuredNotes(
        quality_state=quality,
        title=next((item.title for item in notes if item.title), ""),
        subtitle=next((item.subtitle for item in notes if item.subtitle), ""),
        summary=_merge_summaries(notes),
        sections=sections,
        merge_conflicts=tuple(dict.fromkeys(conflicts)),
        input_ranges=tuple(dict.fromkeys(span for item in notes for span in item.input_ranges)),
        semantic_recoveries=tuple(dict.fromkeys(event for item in notes for event in item.semantic_recoveries)),
        failed_sections=tuple(dict.fromkeys(failure for item in notes for failure in item.failed_sections)),
        key_points=_dedupe_by_key(
            [point for item in notes for point in item.key_points], _literal_key
        ),
        glossary=_dedupe_glossary(notes),
        # CR-3: every merged booklet is FULL, regardless of legacy stored values.
        note_mode="full",
        learning_objectives=_dedupe_by_key(
            [item for note in notes for item in note.learning_objectives], _literal_key
        ),
        review_questions=_dedupe_by_key(
            [item for note in notes for item in note.review_questions], _literal_key
        ),
        practice_questions=_dedupe_practice_questions(
            [item for note in notes for item in note.practice_questions]
        ),
        practical_tips=_dedupe_tips([tip for note in notes for tip in note.practical_tips]),
        common_mistakes=_dedupe_by_key(
            [item for note in notes for item in note.common_mistakes], _literal_key
        ),
        final_review=_dedupe_by_key(
            [item for note in notes for item in note.final_review], _literal_key
        ),
    )
    if not merged.has_content:
        raise StructuringError("ساختار جزوهٔ دریافتی خالی بود.")
    return merged
