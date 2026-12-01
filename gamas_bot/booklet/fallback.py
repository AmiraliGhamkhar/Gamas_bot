"""The deterministic fallback: a source-preserving booklet without a model.

When a provider fails (or the configured fallback is enabled), the pipeline
must still be able to deliver the source's content. This module builds that
booklet locally and deterministically:

* the source is split at its own headings and paragraphs,
* every piece becomes a section with the source text as its body,
* nothing is invented: a fallback section is a *copy* of the source, not a
  summary of it.

A fallback booklet is **not** equivalent to a generated one. Its quality state
is ``RECOVERED`` and the failed sections stay recorded in ``failed_sections``,
so the pipeline never presents a fallback as a fully synthesised scientific
section.
"""

from __future__ import annotations

import logging
import re

from ..progress import to_persian_digits
from ..textnorm import normalize_for_compare
from .evidence import (
    content_words,
    extract_signals,
    mask_structural,
    split_sentences,
)
from .models import (
    MAX_TEXT_CHARS,
    QUALITY_RECOVERED,
    NoteSection,
    StructuredNotes,
    StructuringError,
    instructional_source_text,
)

logger = logging.getLogger(__name__)

_FALLBACK_LOCATOR = re.compile(r"\[([^\]\n]{1,120})\]")

_FALLBACK_HEADING = re.compile(r"^\s*#{1,6}\s+([^\n]{1,200})", re.MULTILINE)


def is_usable_transcript(source: str) -> bool:
    """Whether source has any readable substance for a source-only booklet.

    Keep this deliberately permissive: short, valid spoken passages must not be
    rejected by a completeness heuristic. Strip only pure locator/structural
    scaffolding, then require at least one word or hard source signal.
    """
    raw = (source or "").strip()
    if not raw:
        return False
    material = _FALLBACK_LOCATOR.sub(" ", raw)
    material = mask_structural(material)
    material = re.sub(
        r"(?:متن پیاده.?سازی.?شده.? صدای ارائه|گفتار بدون نگاشت مطمئن به اسلاید)",
        " ", material, flags=re.IGNORECASE,
    )
    folded = normalize_for_compare(material)
    return bool(content_words(folded) or extract_signals(material))

def _fallback_title(source: str) -> str:
    """Derive a short source-only title; never invent a subject label."""
    for match in _FALLBACK_HEADING.finditer(source):
        candidate = match.group(1).strip()
        if not candidate or re.search(r"متن پیاده.?سازی|گفتار بدون نگاشت", candidate):
            continue
        candidate = re.sub(r"^(?:ادامهٔ\s+)?اسلاید\s+[0-9۰-۹٠-٩]+\s*[—–-]?\s*", "", candidate)
        candidate = candidate.strip(" —–-:#")
        if candidate:
            return f"جزوهٔ {candidate[:80]}"
    first = next((item.strip() for item in split_sentences(source) if item.strip()), "")
    if not first:
        first = next((line.strip() for line in source.splitlines() if line.strip()), "")
    first = re.sub(r"^\s*#{1,6}\s*", "", first)
    first = re.sub(r"\[[^\]\n]{1,120}\]", "", first).strip()
    words = first.split()[:9]
    subject = " ".join(words).strip(" .،؛:؟!?—–-")
    return f"جزوهٔ {subject}" if subject else "جزوهٔ متن آموزشی"

def _fallback_piece_boundaries(text: str, *, maximum: int = MAX_TEXT_CHARS) -> list[str]:
    """Split only at source whitespace/sentence boundaries without dropping text."""
    source = text.strip()
    if not source:
        return []
    pieces: list[str] = []
    cursor = 0
    while cursor < len(source):
        end = min(len(source), cursor + maximum)
        if end < len(source):
            boundary = max(
                source.rfind("\n\n", cursor + maximum // 2, end),
                source.rfind("\n", cursor + maximum // 2, end),
                source.rfind(". ", cursor + maximum // 2, end),
                source.rfind("؟", cursor + maximum // 2, end),
                source.rfind("!", cursor + maximum // 2, end),
                source.rfind(" ", cursor + maximum // 2, end),
            )
            if boundary > cursor:
                end = boundary + (1 if source[boundary:boundary + 2] == ". " else 0)
        part = source[cursor:end].strip()
        if part:
            pieces.append(part)
        cursor = end
        while cursor < len(source) and source[cursor].isspace():
            cursor += 1
    return pieces

def deterministic_fallback_notes(
    source: str,
    *,
    title: str = "",
    section_offset: int = 0,
) -> StructuredNotes:
    """Build a renderer-safe, source-preserving booklet with no LLM inference.

    This is deliberately *not* a summary: every non-empty source paragraph is
    retained in source order. Existing source headings are reused; otherwise a
    neutral Persian ``بخش N`` heading is created. Exact bracket locators remain
    both in the content and section metadata, so the fallback never invents a
    citation while still being usable in the DOCX/PDF renderers.
    """
    raw = instructional_source_text(source)
    if not is_usable_transcript(raw):
        raise StructuringError("متن پیاده‌سازی‌شده برای ساخت جزوه محتوای قابل‌استفاده‌ای نداشت.")
    paragraphs: list[str] = []
    for block in re.split(r"\n\s*\n+", raw):
        paragraphs.extend(_fallback_piece_boundaries(block))
    if not paragraphs:
        raise StructuringError("متن ورودی قابل‌استفاده نبود.")
    sections: list[NoteSection] = []
    pending: list[str] = []
    pending_chars = 0
    current_heading = ""
    deferred_heading = ""

    def flush() -> None:
        nonlocal pending, pending_chars, current_heading, deferred_heading
        if not pending and deferred_heading:
            pending.append(deferred_heading)
            deferred_heading = ""
        if not pending:
            current_heading = ""
            deferred_heading = ""
            return
        number = section_offset + len(sections) + 1
        heading = current_heading or f"بخش {to_persian_digits(number)}"
        locators = tuple(
            dict.fromkeys(
                " ".join(match.group(1).split())
                for paragraph in pending
                for match in _FALLBACK_LOCATOR.finditer(paragraph)
            )
        )
        sections.append(
            NoteSection(heading=heading, paragraphs=tuple(pending), source_locators=locators)
        )
        pending = []
        pending_chars = 0
        current_heading = ""
        deferred_heading = ""

    for paragraph in paragraphs:
        match = _FALLBACK_HEADING.match(paragraph)
        paragraph_heading = match.group(1).strip() if match else ""
        # Use a real Markdown heading as the section title without duplicating
        # raw ``##`` markup inside body paragraphs when body content follows.
        if paragraph_heading and (pending or deferred_heading):
            flush()
        if paragraph_heading:
            current_heading = paragraph_heading
            remainder = paragraph[match.end():].strip() if match else ""
            if not remainder:
                deferred_heading = paragraph_heading
                continue
            paragraph = remainder
        deferred_heading = ""
        if pending and pending_chars + len(paragraph) + 2 > MAX_TEXT_CHARS:
            flush()
        pending.append(paragraph)
        pending_chars += len(paragraph) + 2
    flush()
    if not sections:
        raise StructuringError("متن ورودی قابل‌استفاده نبود.")
    # The fallback is intentionally source-preserving rather than pretending to
    # be a synthesized study guide. Its closing review is a verbatim source
    # passage so the canonical rendering contract remains complete without an
    # invented recap.
    review_source = next(
        (paragraph for section in reversed(sections) for paragraph in reversed(section.paragraphs) if paragraph),
        "",
    )
    return StructuredNotes(
        title=title.strip() or _fallback_title(raw),
        sections=tuple(sections),
        final_review=(review_source,) if review_source else (),
        quality_state=QUALITY_RECOVERED,
    )
