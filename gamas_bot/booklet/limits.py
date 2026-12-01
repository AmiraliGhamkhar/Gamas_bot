"""Character / token limit taxonomy for the booklet pipeline.

Requirement #9 of the refactor mandates that every limit be classified so the
pipeline never conflates a *source* limit with a *model request* or *model
output* limit. The canonical rule is:

    The canonical source must NOT be truncated merely to satisfy a downstream
    model/provider limit. If a provider cannot accept the full source, the
    source is chunked deterministically, every chunk is processed, and all
    outputs are merged.

This module is the single catalogue of the relevant limits and their class.
The classes are:

* ``SOURCE``        -- a limit on the canonical source itself.
* ``REQUEST``       -- a limit on what one model *request* may carry (input).
* ``OUTPUT``        -- a limit on what one model *response* may produce.
* ``PACKING``       -- an internal limit used to pack/merge work units.
* ``DELIVERY``      -- a limit on artifacts handed to the user/storage.
* ``UI``            -- a limit imposed by a presentation surface.

A ``SOURCE`` limit of ``None`` means the canonical source is intentionally
*not* truncated: the system relies on provider-safe chunking instead.
"""

from __future__ import annotations

from dataclasses import dataclass

#: The six limit classes required by the refactor brief.
LIMIT_CLASSES = ("SOURCE", "REQUEST", "OUTPUT", "PACKING", "DELIVERY", "UI")


@dataclass(frozen=True, slots=True)
class Limit:
    """One classified limit and where it is defined/consumed."""

    name: str
    klass: str
    setting: str | None
    defined_in: str
    purpose: str


# Catalogued limits. ``setting`` is the ``Settings`` field when one exists;
# ``defined_in`` points at the module/constant that owns the value.
_LIMITS: tuple[Limit, ...] = (
    # --- SOURCE -----------------------------------------------------------
    # There is deliberately no character cap on the canonical source. The only
    # source-side gate is usability (empty / unusable transcripts are rejected
    # before generation, never silently truncated).
    Limit(
        "canonical_source",
        "SOURCE",
        None,
        "notes.is_usable_transcript",
        "The full transcript/slide text. Never truncated to fit a model; "
        "chunked deterministically instead.",
    ),
    # --- REQUEST (what one model call may receive) -------------------------
    Limit(
        "note_context_tokens",
        "REQUEST",
        "note_context_tokens",
        "config.DEFAULT_NOTE_CONTEXT_TOKENS",
        "Assumed context window of the tightest configured model; bounds the "
        "input budget of one booklet-generation request.",
    ),
    Limit(
        "note_chunk_chars",
        "REQUEST",
        "note_chunk_chars",
        "config.DEFAULT_NOTE_CHUNK_CHARS",
        "Per-chunk character ceiling of one note request (an upper bound the "
        "token budget may still shrink via effective_chunk_chars).",
    ),
    Limit(
        "effective_chunk_chars",
        "REQUEST",
        "note_chunk_chars",
        "notes.effective_chunk_chars",
        "Derived request-input char budget after subtracting system prompt, "
        "schema and reserved context; the real per-request cap.",
    ),
    Limit(
        "note_pack_target_chars",
        "REQUEST",
        "note_pack_target_chars",
        "config.DEFAULT_NOTE_PACK_TARGET_CHARS",
        "Target chars for packing consecutive small topics/pages/slides into "
        "one request so typical sources finish in few parallel calls.",
    ),
    # --- OUTPUT (what one model response may produce) ----------------------
    Limit(
        "note_max_output_tokens",
        "OUTPUT",
        "note_max_output_tokens",
        "config.DEFAULT_NOTE_MAX_OUTPUT_TOKENS",
        "max_tokens sent on every note request; matches the model completion cap.",
    ),
    Limit(
        "note_compile_max_output_tokens",
        "OUTPUT",
        "note_compile_max_output_tokens",
        "config",
        "Output-token cap for the optional editorial compile pass.",
    ),
    Limit(
        "note_repair_max_output_tokens",
        "OUTPUT",
        "note_repair_max_output_tokens",
        "config",
        "Output-token cap for the targeted repair pass.",
    ),
    Limit(
        "MAX_TEXT_CHARS",
        "OUTPUT",
        None,
        "notes.MAX_TEXT_CHARS",
        "Per-field cap on a single section text field in model output; the "
        "renderer collapses wider cells, so it is an output-contract bound.",
    ),
    # --- PACKING (internal merge / split bookkeeping) ----------------------
    Limit(
        "COMPILE_HARD_MAX_CHARS",
        "PACKING",
        None,
        "notes.COMPILE_HARD_MAX_CHARS",
        "Absolute ceiling on the editorial compile request; a larger merged "
        "booklet is delivered as the deterministic merge instead.",
    ),
    Limit(
        "COMPILE_MIN_NOTES_CHARS",
        "PACKING",
        None,
        "notes.COMPILE_MIN_NOTES_CHARS",
        "Below this size a merge is not worth an editorial compile call.",
    ),
    Limit(
        "EDIT_MESSAGE_RESERVE_CHARS",
        "PACKING",
        None,
        "notes.EDIT_MESSAGE_RESERVE_CHARS",
        "Static scaffolding reserved inside the compile message envelope.",
    ),
    Limit(
        "MAX_CONTEXT_SPLITS",
        "PACKING",
        None,
        "notes.MAX_CONTEXT_SPLITS",
        "How many times one oversized request may be halved before giving up "
        "(each cut at a paragraph/sentence boundary).",
    ),
    Limit(
        "MAX_NOTE_CHUNKS",
        "PACKING",
        None,
        "notes.MAX_NOTE_CHUNKS",
        "Cap on concurrently scheduled section tasks; not a source-size cap.",
    ),
    Limit(
        "MAX_REPAIR_ROUNDS",
        "PACKING",
        "note_max_repair_rounds",
        "booklet.repair.MAX_REPAIR_ROUNDS",
        "Hard safety limit on the number of verify/repair iterations.",
    ),
    # --- DELIVERY (artifacts to user / storage) ----------------------------
    Limit(
        "raw_fallback_file_chars",
        "DELIVERY",
        "raw_fallback_file_chars",
        "config",
        "Max chars per raw fallback file delivered when no structured booklet.",
    ),
    Limit(
        "raw_fallback_max_files",
        "DELIVERY",
        "raw_fallback_max_files",
        "config",
        "Max number of raw fallback files delivered.",
    ),
    Limit(
        "office_max_chars",
        "DELIVERY",
        "office_max_chars",
        "config",
        "Per-document character ceiling for the Office/FREE build delivery.",
    ),
    Limit(
        "MAX_FILE_SIZE_BYTES",
        "DELIVERY",
        None,
        "config.DEFAULT_MAX_FILE_SIZE_BYTES",
        "Upload/intake size ceiling for media and documents.",
    ),
    # --- UI (presentation surface) -----------------------------------------
    Limit(
        "telegram_message_chars",
        "UI",
        None,
        "telegram_text.render_pages",
        "Telegram message/page size limit for progressive delivery preview.",
    ),
)


def classify_limit(name: str) -> str | None:
    """Return the :data:`LIMIT_CLASSES` class for ``name`` (or ``None``)."""
    for limit in _LIMITS:
        if limit.name == name:
            return limit.klass
    return None


def limit_class(name: str) -> str | None:
    """Alias of :func:`classify_limit` (kept for readability at call sites)."""
    return classify_limit(name)


def all_limits() -> tuple[Limit, ...]:
    """Return the full catalogued limit taxonomy."""
    return _LIMITS
