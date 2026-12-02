# Prompt 2 — Final Report: Eliminate Unintended Content Loss

> **Archived material — not current documentation.** This file records an earlier
> checkout or deployment procedure. Commands, settings, module names and
> behavior may be obsolete. Use the [current documentation index](../README.md)
> and [current deployment guide](../DEPLOYMENT.md) for live instructions.


## 1. Where content could previously be lost

The pipeline was **architecturally source-preserving** at every stage
(normalization, chunking, segmentation, merging, verification, repair) — these
were inspected and found to either retain content verbatim or fail explicitly
rather than drop it. The concrete content-loss vector was narrower and more
subtle:

**The writer never received explicit per-topic content expectations.**
`_section_prompt_metadata` projected only a *structural skeleton* —
`topic.id`, `topic.title`, `topic.parent_id`, and
`dimensions_if_evidenced` (`required_dimensions`). It did **not** surface the
topic's `critical_terms` (terminology/key concepts), `important_numbers`
(important details/measurements), or `description` (expected content) — even
though Prompt 1's `outline_to_plan` populates these authoritatively from the
Global Outline, and the deterministic plan populates them from `_signals`.

Consequence: the generation model was given the raw source body plus a
structural label, and was **left to notice every critical term and number on its
own**. If the model failed to surface a critical Latin term (e.g. `HbA1c`,
`Metformin`, `eGFR`) or an important number (e.g. `۶.۵ درصد`, `۲۰۰۰ میلی‌گرم`),
that content silently disappeared from the section. Verification would flag it
as `missing_term`/`missing_number` *after* generation, but the model had never
been told what those were — so the loss was preventable but unprevented, and
repair had to recover it reactively (or fall back to source text).

Stages inspected and confirmed **already content-preserving** (no fix needed):

| Stage | Mechanism | Verdict |
| --- | --- | --- |
| Normalization (`document_model.from_source_text`) | Partitions at paragraph/heading boundaries; `normalize_source_text` only strips BOM/CRLF; no truncation | Preserves |
| Chunking (`SemanticSource.fit`/`bisect`) | Keeps fitting topics intact; partitions only oversized ones at block/sentence boundaries; children cover the full range | Preserves |
| Planning (`_signals`) | Extracts numbers/terms/dimensions/facts per block group; no content dropped | Preserves |
| Generation request (`build_chunk_message`) | Includes the full unit `body` verbatim; never slices source text | Preserves |
| Merge (`merge_structured_notes`) | Dedupes only by literal/normalized identity; keeps `MergeConflict` for value variants; `_combine_sections` unions content | Preserves |
| Gate (`gate_notes`) | Drops only unsupported tables/tips/objectives (strict mode); reports `objectives_dropped`/`dropped_cells` counters | Intentional faithfulness gate |
| Repair (`verify_and_repair`) | `_preserves_node` requires unaffected content retained; `_improves_node` requires a target actually fixed; `_localize_unsafe` only removes *critical* findings and falls back to source when a section empties | Additive / non-destructive |
| Synthesis (`_candidate`) | `compile_accepts` is strictly additive — candidate must contain every original body; only more key_points/callouts/tables allowed; else baseline kept (`QUALITY_RECOVERED`) | Additive |
| Fallback (`deterministic_fallback_notes`) | Splits at `MAX_TEXT_CHARS` boundaries without dropping text (`part = source[cursor:end]` covers full range) | Preserves |
| `_bounded_text` (models) | **Retains** long fields (logs a notice, no truncation) | Preserves |

## 2. What was fixed

`_section_prompt_metadata` now surfaces **explicit per-topic content
expectations** to the writer:

* `must_preserve.terms` — the topic's `critical_terms` (terminology, key
  concepts, abbreviations) the section must not drop.
* `must_preserve.numbers` — the topic's `important_numbers` (important details,
  measurements, doses, dates).
* `expected_content` — the topic's `description` (what the section should cover).

These are **scoped to the unit's own source body**: for a packed or split leaf,
expectations are aggregated across only the topics whose source ranges are in
that unit (`packed_topics`), then filtered to the signals that actually appear in
the unit's source body (`source_body`). A split leaf is therefore never asked to
preserve a term or number from a block it does not own — and the metadata never
leaks another topic's source text into a unit that does not own it.

`important_facts` (source-grounded sentences) are deliberately **not** included:
they are full source sentences already carried verbatim in the source body, and
repeating them would inflate the request budget without adding information.

The two `render`/`generate_section` call sites now pass `source_body` so the
filtering is exact per request. The `fit_plan` budget-estimation call
intentionally leaves `source_body` empty (conservative upper bound for budget
reservation).

## 3. Which limits were removed

**None.** No source-level hard truncation existed to remove. The investigation
confirmed the pipeline already refuses to drop source content: every character
is assigned to a processing unit, oversized units are *split* (not truncated),
and a failed compile falls back to the deterministic merge. The fix is additive
(surfacing expectations), not a limit removal.

## 4. Which limits were intentionally retained

| Limit | Purpose | Retained |
| --- | --- | --- |
| `note_chunk_chars` / provider context budget (`booklet_input_budget`) | Legitimate model context-window protection | Yes |
| `SemanticSource.fit` / `bisect` splitting | Controlled chunking instead of discarding source | Yes |
| `MAX_CONTEXT_SPLITS = 4` | Bounds recursive overflow recovery; exhaustion raises → source fallback, never a drop | Yes |
| `MAX_NOTE_CHUNKS = 200` | Bounds batch gather size; does not cap unit count | Yes |
| `_MAX_EVIDENCE_CHARS` / `_MAX_REPAIR_ISSUES_PER_NODE` (repair) | Bounds repair request size | Yes |
| `MAX_TEXT_CHARS` (fallback `_fallback_piece_boundaries`) | Splits fallback sections without dropping text | Yes |
| `_bounded_text` (models) | No longer truncates (retains + logs); kept for callers | Yes (already non-truncating) |
| `gate_notes` strict drops (tables/tips/objectives) | Faithfulness gate — removes *unsupported* content, reports counters | Yes (intentional) |

## 5. Files changed

| File | Change |
| --- | --- |
| `gamas_bot/notes.py` | `_section_prompt_metadata` now surfaces `must_preserve` (terms/numbers) and `expected_content`, scoped to the unit's source body via a new `source_body` parameter; aggregation across `packed_topics`; the `render` and `generate_section` call sites pass the unit's body. |
| `tests/test_content_loss_prevention.py` | **New** — 12 tests: explicit expectations reach the writer; empty source has no fake expectations; split-leaf expectations scoped to own body; short/medium/long sources cover every character; provider never receives truncated source body; merge preserves distinct and repeated content; critical terms/numbers declared; repair is additive-only (`compile_accepts` rejects drops, accepts additions). |
| `docs/BOOKLET_PIPELINE.md` | §2.7 documents the per-topic content expectations; test table lists the new suite. |

## 6. Tests executed

| Suite | Result |
| --- | --- |
| `tests/test_content_loss_prevention.py` (new) | **12 passed** |
| `tests/test_section_writer.py` | 13 passed |
| `tests/test_outline_authoritative.py` | 10 passed |
| `tests/test_booklet_outline.py` | 7 passed |
| `tests/test_booklet_coverage_invariant.py` | 56 passed |
| `tests/test_booklet_compat_api.py` | passed |
| `tests/test_content_plan.py`, `test_semantic_segments.py`, `test_booklet_pipeline.py`, `test_booklet_synthesis.py`, `test_booklet_verification.py`, `test_booklet_packing_and_resilience.py`, `test_booklet_recovery.py`, `test_booklet_contract.py` | passed |
| **Combined relevant regression suite** | **331 passed, 11 subtests passed** (1 pre-existing failure) |

## 7. Test results

All new and relevant regression tests pass. The single failure
(`test_booklet_contract.py::BookletRenderingContractTests::test_docx_and_pdf_render_educational_sections_without_speaker_appendix`)
is a **pre-existing baseline failure** confirmed by stashing all changes and
running it against `main`: it fails identically there. It is a Persian-font PDF
text-extraction artifact (the test searches for `مرور نهایی` in PDF-extracted
text that arrives with scrambled RTL word order), unrelated to content loss or
this change. No planning, generation, merge, verification, coverage, or contract
test regressed.

## 8. Remaining limitations

* **Expectations are derived from source signals, not the outline's own
  declarations.** `must_preserve` uses `critical_terms`/`important_numbers`,
  which (for the deterministic plan) come from `_signals` and (for the
  outline-derived plan) are merged from the outline's `key_terms`/
  `important_numbers` plus source signals. A signal the extractor misses will
  not be declared. The extractor is the existing, shared `_signals`/evidence
  stack — reusing it (requirement: reuse existing abstractions) means its
  recall bounds this feature's recall.
* **`important_facts` are not surfaced** (deliberate — they duplicate the source
  body and would inflate the budget). If a future outline schema adds structured
  facts distinct from source sentences, they could be added to `must_preserve`.
* **No real ~65,000-character transcript fixture is committed** to the
  repository (stated explicitly per the validation requirement). The long-source
  test synthesizes a >65k transcript deterministically, reusing the existing
  large-transcript test pattern, so the no-truncation / complete-coverage
  contract is verifiable offline.
* **The fix is prompt-level, not a guarantee.** Surfacing `must_preserve` tells
  the model what to preserve; it does not force the model to include it. The
  existing verification/repair path remains the hard backstop that flags and
  recovers missing terms/numbers — now with the model better informed upfront,
  reducing the reactive repair burden.
