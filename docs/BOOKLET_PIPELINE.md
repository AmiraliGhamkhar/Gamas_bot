# The Gamas booklet pipeline

**This document is the authoritative description of the booklet generation
pipeline.** Every other document (architecture, configuration, providers,
features, design) describes a part of it and points here. When two documents
disagree about the pipeline, this one wins.

> The governing principle:
>
> **A long source document must be processed completely even when it cannot
> fit into a single model request.**
>
> The canonical source is the source of truth. The Global Outline is the
> *planning* source of truth. Generated booklet sections are valid only after
> coverage **and** quality verification.

---

## 1. The workflow

```
Input
  ↓
Intake / Extraction            (bot_jobs.py: submit → probe → extract → STT)
  ↓
Canonical Source               (the full transcript / document text — never truncated)
  ↓
Normalization                  (document_model.normalize_source_text)
  ↓
Global Outline                 (booklet.outline — the authoritative planning artifact)
  ↓
Canonical ContentPlan coverage (booklet.coverage — plan source ranges)
  ↓
Semantic Units                 (semantic_segments.build_semantic_topics — exact source ranges)
  ↓
Provider-aware Chunking        (notes.effective_chunk_chars — request budget, not a source cut)
  ↓
Section Generation             (notes.SectionWriter — map step)
  ↓
Deterministic Merge            (notes.merge_structured_notes — reduce step)
  ↓
Coverage Verification          (booklet.coverage.build_coverage)
  ↓
Targeted Repair                (booklet.verification.verify_and_repair — bounded loop)
  ↓
Final Verification             (booklet.coverage.assert_full_coverage — explicit failure)
  ↓
DOCX / PDF / HTML              (docx_export, notes_pdf, review_sheet_html)
```

### 1.1 What is *not* allowed

```
source → truncate → LLM          ✗ forbidden
```

```
source → full canonical document
      → global planning
      → canonical ContentPlan source ranges
      → provider-safe chunks
      → process every chunk
      → merge
      → verify coverage
      → repair missing ranges
      → final verification        ✓ the only shape
```

The canonical source has **no character limit**. Every other limit in the
system is a *downstream* constraint that the pipeline works around by
chunking, never by discarding source text.

---

## 2. The stages

### 2.1 Intake / Extraction

`gamas_bot/bot_jobs.py` acquires the source (audio, video, voice, PDF, DOCX,
PPTX, TXT), extracts the text and hands it to the pipeline. The job layer
**contains no booklet-generation logic**; it calls:

```python
result = await booklet_pipeline.generate(
    source=document,
    settings=settings,
    session=session,
)
```

`gamas_bot/bot_deps.py` exposes the collaborator seam
(`BotDependencies.booklet_generate`), so existing test seams that patch
`gamas_bot.bot.structure_transcript` or `gamas_bot.bot_jobs.structure_presentation`
keep working unchanged.

### 2.2 Canonical Source

The canonical source is the **complete** normalized text of the input. It is
never truncated. The only source-side gate is usability: a transcript with no
usable content is rejected before generation (`notes.is_usable_transcript`), it
is not shortened.

### 2.3 Normalization

`gamas_bot/document_model.py` splits the source into `SourceBlock`s and
records block ids, so every later stage can point at an exact interval of the
canonical text.

### 2.4 Global Outline — the source of the canonical plan

`gamas_bot/booklet/outline.py` generates a Global Outline directly from exact
normalized source units before section generation when `NOTE_GLOBAL_OUTLINE`
is enabled (the shipped default) and a note-provider route is configured. No
preliminary `ContentPlan` is built or passed as an outline seed. Standalone
legacy structuring can retain deterministic planning when the setting is off. The provider outline is a transient, strict response:
it may reference only known source units, must cover every unit exactly once
and in order, and cannot replace source evidence. Without an eligible route,
or when generation/validation fails, the deterministic fallback is built from
the normalized source using the same `ContentPlan` schema.

The outline generator immediately materializes and validates one
`ContentPlan`. The plan itself preserves the outline's section ordering,
chapter identity/title and hierarchy, source block/range references, expected
content, required concepts and numeric details, coverage requirements, and
section dependencies. Source-grounded signals enrich the plan without dropping
outline-declared requirements. There is no separately persisted outline plan,
coverage-map object, or serialized outline metadata.

Only after outline generation or validation fails (or no planner route is
configured) is a deterministic source-derived `ContentPlan` built and validated
as the single fallback. Generation does not make another LLM planning request
or silently re-plan later. Resume
checkpoints retain the exact validated plan; a resumed plan is checked against
the current normalized source before any generation call.

`ContentPlan.validate(document)` runs before section generation. Semantic unit
construction, provider chunking, section writing, synthesis, coverage,
verification, and reporting all receive or project from that same plan. The
pipeline trace records both the canonical plan payload and a stable
`canonical_plan_id` so the exact artifact that drove a run is available for
reporting. Coverage checks consume the plan's own source ranges
and require their union to equal `[0, N]`.

### 2.5 Semantic Units

`gamas_bot/semantic_segments.py` turns the plan into `SemanticUnit`s. Each unit
owns an **exact, contiguous** source range. The units are the partition the
pipeline actually generates from, and their union is `[0, N]`.

### 2.6 Provider-aware Chunking

A unit that is too large for one request is split deterministically at
paragraph and sentence boundaries (`notes.MAX_CONTEXT_SPLITS`). Splitting
never removes text: the parts together still cover the parent range exactly.

`gamas_bot.llm.ChunkBudget` is the authoritative request budget. It selects the
tightest configured provider route and derives remaining input tokens after
subtracting system prompt, provider request framing, response schema, reserved
task output, and the configured safety margin. Its character ceiling is derived
from those remaining tokens and may be lowered by the optional `NOTE_CHUNK_CHARS`
operator ceiling. `NOTE_PACK_TARGET_CHARS` affects only consecutive-unit packing
and is always clamped to the same safe ceiling.

The fitter checks the complete rendered user message—including topic metadata,
headers, and chunk framing—against the remaining input tokens. The generation
boundary repeats this check immediately before dispatch. If a request does not
fit, the source range is split; canonical source text is never truncated. Budget
logs include provider/capability source and token accounting, but no prompt or
source content.

### 2.7 Section Generation

`gamas_bot/notes.py` (`SectionWriter`) writes one section per unit. Each
section carries:

* its `topic_id` (the planned section it belongs to),
* its exact `input_ranges` (the source intervals it was generated from),
* its generation status (`quality_state`: `VERIFIED`, `REPAIRED`, `DEGRADED`,
  `RECOVERED`),
* its verification status (the `VerificationReport`).

Each writer request carries explicit, per-topic **content expectations** under
`must_preserve`: the critical terminology (`critical_terms`), the important
numbers (`important_numbers`) and the pedagogical dimensions the plan derived
from the source (`required_dimensions`) that the section must not drop, plus
`expected_content` (the topic description). These are scoped to the unit's own
source body, so a packed or split leaf is only asked to preserve the signals that
actually appear in the source range it owns — never a sibling topic's terms.
Source-grounded facts (`important_facts`) are deliberately omitted from the
metadata because they are full source sentences already carried in the source
body; repeating them would inflate the request budget without adding information.
The model is therefore told exactly what educational content has to survive,
instead of being left to notice every critical term, number or dimension on its
own.

The request is a *completeness* contract, not a summary contract. The static
agent prompt states it once, for every kind of request: only verbatim repetition
and content-free filler may be removed, no fixed source-to-output ratio exists,
and a section that is too large is divided into continuous sub-sections rather
than shortened. The only length wording that remains is scoped to the `summary`
field, which is a distinct condensed artifact; `paragraphs`, `bullets`,
`definitions`, `examples`, `steps`, `formulas` and tables are written in full.
Whether a request carries one part or many is decided by the existing
provider-aware packing (`note_chunk_chars`, `note_pack_target_chars`) and by the
typed overflow split; no prompt adds or removes a generation unit.

A section is **not** successful merely because the model returned valid JSON.
It must also satisfy the coverage and quality checks.

### 2.8 Deterministic Merge

`notes.merge_structured_notes` merges the per-unit booklets deterministically:
titles, summaries, sections, key points and glossary are unioned with conflict
recording (`merge_conflicts`), and the merged `input_ranges` are the union of
the parts' ranges.

### 2.9 Coverage Verification

`gamas_bot/booklet/coverage.py` is the single source of truth for the
coverage invariant. It is pure (no provider, no I/O) and therefore testable at
any scale.

### 2.10 Targeted Repair

`gamas_bot/booklet/verification.py` verifies the merged booklet and repairs
only the identified section/topic targets allowed by the bounded call budget.
See [§5](#5-repair-budget-and-call-accounting).

### 2.11 Final Verification

The **Final Coverage Verification** stage re-checks the invariant on the
delivered artifact and fails *explicitly* when the source is not fully
covered. It runs in `gamas_bot/booklet/pipeline.py`:

```python
_assert_full_coverage(processed, len(source_text), label="canonical source")
```

A measured gap raises `gamas_bot.booklet.coverage.SourceCoverageError`. A
booklet with an unresolved gap is **not** delivered as complete.

### 2.12 Rendering and Delivery

Before rendering, the job layer calls the pipeline's finalization entry point
(`gamas_bot.booklet.pipeline.finalize`). This is the **only** render-boundary
implementation: it normalizes the generated structure, runs the evidence gate
and final acceptance when strict grounding is enabled, and returns a
`FinalizedBooklet` whose `notes` are render-ready (or `None` with
`failure="structure"`). `bot_jobs.py` maps that outcome to `note_failure`,
`booklet_render_incomplete`, `delivery_failed`, `note_quality` and the
user-facing structure notice; it no longer embeds gate/acceptance logic.

`gamas_bot/docx_export.py` (Word), `gamas_bot/notes_pdf.py` (PDF, Typst with
a ReportLab fallback) and `gamas_bot/review_sheet_html.py` (the offline
interactive review sheet) consume the verified `StructuredNotes`. The design
system is documented in [BOOKLET_DESIGN.md](BOOKLET_DESIGN.md).

---

## 3. The source-coverage invariant

For a canonical source of length `N`, the processed ranges must be a
contiguous partition:

```
R1 = [0, a]
R2 = [a, b]
R3 = [b, c]
...
Rn = [x, N]
```

The union of all ranges must equal `[0, N]`. Therefore:

* **no gaps** — no source interval may be skipped;
* **no accidental truncation** — the tail may not be dropped;
* **no unprocessed tail** — `covered_length == N`;
* **no duplicated range** unless explicitly intentional (duplicates are counted
  and reported, but do not break coverage).

`gamas_bot/booklet/coverage.py` implements it:

```python
summary = build_coverage(ranges, len(source))
assert summary.source_length == len(source)
assert summary.processed_length == len(source)
assert summary.covered_length == len(source)
assert summary.missing_length == 0
assert summary.complete is True
assert summary.gaps == []
```

`build_coverage()` raises `ValueError` for out-of-bounds or inverted ranges
(ingestion bugs, not recoverable gaps), and `assert_complete()` raises
`SourceCoverageError` for a measured hole.

### 3.1 Where the invariant is enforced

| Layer | Enforcement |
| --- | --- |
| `notes.with_provenance` | rejects a non-partition before verification or rendering: gaps, overlaps, reordering and forged block ids all raise `StructuringError`. |
| `notes.finish_and_synthesize` | attaches the exact `input_ranges` partition to the merged booklet. |
| `booklet.verification.verify_and_repair` | verifies the merged booklet against the plan and the source. |
| `booklet.pipeline.generate` | the **Final Coverage Verification** stage: raises `SourceCoverageError` on a gap. |
| `booklet.repair.require_full_coverage` | the same check, callable on its own. |

A booklet with *no* provenance at all is a different condition from a *gap*:
coverage cannot be measured. The pipeline records that in
`PipelineTrace.coverage_unverifiable` instead of raising, because the
range-tracked generator always attaches provenance and `with_provenance`
already refuses to hand over a non-partition.

### 3.2 Range coverage is not booklet completeness

The invariant above proves only that every source character was *assigned to a
request*. It says nothing about whether the resulting text kept the topics,
concepts and details the source taught, and a model can receive a whole range
and still drop a definition or a measured value.

`gamas_bot/booklet/completeness.py` therefore measures three **independent**
dimensions and never blends them into one number:

| Dimension | Question | What decides it |
| --- | --- | --- |
| **Range** | Did every relevant range get a processing assignment *and* a provenance path into the booklet? | `build_coverage` over `input_ranges` (processing) plus the per-block citation recorded on sections (provenance). A processed block no content-bearing section cites, or a citation outside the processed ranges, is a defect. |
| **Semantic** | Are the plan's topics, concepts, dimensions and prerequisites represented? | Per planned topic: a content-bearing node exists, the planned concepts appear, the required pedagogical dimensions exist, and prerequisites precede the topic. |
| **Detail** | Are the important supporting details preserved? | Per planned topic: `important_numbers` (values, dates, units), `critical_terms` (terminology), `important_facts` (extracted definitions, formulas, other statements) and the plan's global terminology. |

Rules that make the dimensions trustworthy:

* **Independent verdicts.** `BookletCompleteness.passed` is
  `range.complete and semantic.complete and detail.complete`. There is no
  weighted score, so perfect range coverage cannot outvote a missing topic.
* **Traceable defects.** Every omission names its dimension, its `topic_id`,
  its `section_id`/`section_index` when a node owns it, and the exact
  `source_blocks`/`source_ranges` it was planned from. Codes are
  `missing_range`, `unreferenced_block`, `invalid_reference`,
  `missing_provenance`, `missing_topic`, `missing_concept`,
  `missing_dimension`, `topic_order`, `missing_number`, `missing_term` and
  `missing_detail`.
* **Deterministic and source-grounded.** Presence is decided by the existing
  evidence layer (signal extraction, unit compatibility, registered
  terminology aliases) and by the plan's own detectors. No provider call and no
  LLM self-assessment is involved.
* **Reported, not gating (yet).** `verification.diagnose` fills
  `VerificationAnswer.completeness` and `pipeline.PipelineTrace.completeness`
  beside the existing range answer. The delivery decision is unchanged: the
  dimensions add traceability without relaxing or duplicating a gate.

### 3.2.1 End-to-end lineage

`PipelineTrace.lineage_events` joins the existing provenance rather than
creating another content model. Events identify canonical/normalized source
units, outline and plan topics, semantic units, exact generation-chunk
boundaries, model requests/responses, generated-section IDs, merge, verification
and final readiness.
They carry stable IDs, source ranges, block references, statuses and short
reason codes only. `PipelineTrace.final_coverage_report` reports range
coverage, planned and represented topics, omitted topic IDs, final
source-to-section lineage, safe verification issue codes/references, repair
attempt outcomes, and the independent completeness report. Each final section
row links its stable section ID to its outline-entry IDs, canonical plan-topic
IDs and source ranges/block references (including outline entries coalesced over
a shared source block). A source-related topic list remains separate from the
explicit topic the section claims to satisfy.

The section checkpoint stores the content-free event list in its versioned
payload so a resumed generation retains its history. Its existing plan and
validated completed-section cache remain resume data and should stay in the
caller-owned trusted checkpoint store; the lineage-event metadata adds no source
text, prompts, raw model responses or API credentials. Structured telemetry
remains the operational counter source. Split/retried, failed,
deterministic-fallback and repaired units are represented as statuses, while
topics with no final section are explicitly marked omitted.

---

### 3.3 Verification responsibilities and acceptance

The pipeline keeps four related questions explicit rather than treating one
score as a proxy for the others:

* **Source coverage**: `booklet.coverage` validates the recorded source ranges
  and `require_full_coverage` raises on missing source intervals.
* **Semantic completeness**: `booklet.completeness` reports planned topics,
  concepts, required dimensions, prerequisites, and important detail omissions.
* **Structural validity**: `booklet.gate.structurally_valid_booklet` checks
  renderable shape; `booklet.verification` also reports local structural
  defects such as duplicate content, invalid table shape, and broken references.
* **Content correctness**: `booklet.verification` checks source-backed values,
  terms, claims, tables, and semantic contradictions. Ambiguous semantic
  findings remain distinct from deterministic signal checks.

The structured `VerificationAnswer` exposes these axes under
`verification_dimensions`: processing/provenance coverage, semantic and detail
completeness, structural validity, and content correctness. The older
`VerificationReport.coverage_score` is only a verifier-local diagnostic ratio;
it is not a substitute for the source-range or semantic-completeness reports.
The sentence-overlap helpers in `notes.py` remain compatibility diagnostics
for older callers and are not part of the live repair decision.

`verify_booklet` is the single read-only canonical verifier;
`verify_and_repair` is the single owner of targeted repair. It groups findings
by affected section/topic, requests only those nodes, preserves source ordering,
rejects candidates that introduce errors or fail to improve the target, and
runs verification again on any changed result before returning it. The notes
repair-document builders remain compatibility/recovery utilities for the
legacy notes quality gate, not a parallel booklet verification loop.

---

## 4. The limit taxonomy

Every character/token limit is classified. The catalogue lives in
`gamas_bot/booklet/limits.py` and is readable at runtime:

```python
from gamas_bot.booklet.limits import classify_limit, all_limits

classify_limit("note_chunk_chars")        # "REQUEST"
classify_limit("office_max_chars")        # "DELIVERY"
```

| Class | Meaning | May it truncate the canonical source? |
| --- | --- | --- |
| **SOURCE LIMIT** | a limit on the canonical source itself | **never** — the source is processed in full |
| **MODEL REQUEST LIMIT** | what one model *request* may carry | no — chunk instead |
| **MODEL OUTPUT LIMIT** | what one model *response* may produce | no — request more tokens or split the work |
| **INTERNAL PACKING LIMIT** | internal merge/split bookkeeping | no — the deterministic merge is delivered instead |
| **DELIVERY LIMIT** | artifacts handed to the user or storage | no — the source is already processed; delivery is a separate concern |
| **UI LIMIT** | a presentation surface (e.g. a Telegram message page) | no — the full artifact stays downloadable |

### 4.1 The catalogue

| Limit | Class | Where |
| --- | --- | --- |
| `canonical_source` | SOURCE | `notes.is_usable_transcript` — **no character cap** |
| `note_context_tokens` | REQUEST | `config.DEFAULT_NOTE_CONTEXT_TOKENS` |
| `note_chunk_chars` | REQUEST | `config.DEFAULT_NOTE_CHUNK_CHARS` |
| `effective_chunk_chars` | REQUEST | compatibility view of the derived `ChunkBudget` ceiling |
| `note_pack_target_chars` | REQUEST | `config.DEFAULT_NOTE_PACK_TARGET_CHARS` |
| `note_repair_budget` | REQUEST | `config.DEFAULT_NOTE_REPAIR_BUDGET` |
| `note_max_output_tokens` | OUTPUT | `config.DEFAULT_NOTE_MAX_OUTPUT_TOKENS` |
| `note_compile_max_output_tokens` | OUTPUT | `config` |
| `note_repair_max_output_tokens` | OUTPUT | `config` |
| `MAX_TEXT_CHARS` | OUTPUT | `notes.MAX_TEXT_CHARS` — per-field cap in model output |
| `COMPILE_HARD_MAX_CHARS` | PACKING | `notes.COMPILE_HARD_MAX_CHARS` |
| `COMPILE_MIN_NOTES_CHARS` | PACKING | `notes.COMPILE_MIN_NOTES_CHARS` |
| `EDIT_MESSAGE_RESERVE_CHARS` | PACKING | `notes.EDIT_MESSAGE_RESERVE_CHARS` |
| `MAX_CONTEXT_SPLITS` | PACKING | `notes.MAX_CONTEXT_SPLITS` |
| `MAX_NOTE_CHUNKS` | PACKING | `notes.MAX_NOTE_CHUNKS` |
| `raw_fallback_file_chars` | DELIVERY | `config` |
| `raw_fallback_max_files` | DELIVERY | `config` |
| `office_max_chars` | DELIVERY | `config` |
| `MAX_FILE_SIZE_BYTES` | DELIVERY | `config.DEFAULT_MAX_FILE_SIZE_BYTES` |
| `telegram_message_chars` | UI | `telegram_text.render_pages` |

The full list with owners and purposes is `gamas_bot.booklet.limits.all_limits()`.

---

## 5. Repair budget and call accounting

The canonical flow is one deterministic verification, at most one bounded
repair batch, then verification of any changed artifact. It never starts a
second repair round. Each selected section/topic is attempted at most once, so
accepted sections are not repeatedly rewritten. Failed or rejected repairs
leave the original section untouched; the remaining defects stay visible in
the final report.

`NOTE_REPAIR_BUDGET` is the only repair-budget setting (default `4`, range
`0..8`; `0` disables provider repair calls). The effective budget is the
smaller of that ceiling and `ceil(max(section_count, planned_topic_count) / 2)`.
This gives small booklets a modest allowance while scaling up only to the fixed
hard maximum of eight calls. A repair request that fails or returns an invalid
candidate still consumes one call. Multiple findings in the same node share
one call. When the allowance is exhausted, later targets are left unchanged.

`VerificationReport.verification_calls` and `.repair_calls` account for
`BOOKLET_VERIFY` and `BOOKLET_REPAIR` provider requests separately. The report
also carries the original effective budget and attempted targets, so invoking
the compatibility entry point again cannot reset the per-booklet allowance or
retry an already-attempted node. Deterministic verification passes do not count
as provider calls. Semantic verification has its own small fixed ceiling; it
is not part of the repair budget.

`NOTE_COMPLETENESS_FILL=true` (the default) permits source-coverage repair in
direct mode; it does not increase the call budget. Strict mode also allows
repairs when `NOTE_QUALITY_GATE=repair`. `warn` disables provider verification
and repair calls, not deterministic checks. `booklet.repair.iterative_repair`
remains a compatibility entry point to the same canonical flow; source-range
coverage assertions are separate from the provider-call budget.

The final verifier always rechecks changed content before returning it. If a
repair fails, safe generated content is preserved and residual omissions are
reported rather than triggering repeated rewrites or an unbounded loop.

---

## 6. The section contract

Every generated section is associated with:

| Field | Meaning |
| --- | --- |
| `section_id` / `topic_id` | the planned section it belongs to |
| `source_start` / `source_end` | the canonical source interval it covers |
| `source_block_ids` | the source blocks the interval resolves to (forged ids are rejected) |
| `input_ranges` | the exact partition the pipeline recorded |
| generation status | `quality_state` |
| verification status | the `VerificationReport` |

A section is **not** successful merely because the model returned valid JSON.
It must also satisfy the coverage and quality checks.

---

## 7. The verification contract

`gamas_bot/booklet/verification.py` (`diagnose`) answers the seven questions:

1. **Did every source range receive processing?** → `source_processed`
2. **Did every planned section receive generation?** → `all_planned_sections_generated`
3. **Did generated sections cover their assigned source ranges?** → `sections_cover_assigned_ranges`
4. **Are there uncovered source ranges?** → `uncovered_ranges`
5. **Which sections failed?** → `failed_sections`
6. **Which sections were repaired?** → `repaired_sections`
7. **Did the final artifact pass verification?** → `passed`

The evidence stack behind it is split by responsibility in
`gamas_bot/booklet/evidence/`:

| Responsibility | Module | Entry point |
| --- | --- | --- |
| Source evidence | `source_evidence` | `build_source_index` |
| Terminology | `terminology` | `verify_terminology` |
| Numeric / factual preservation | `numeric` | `verify_numeric_facts` |
| Coverage | `coverage` | `verify_coverage` |
| Semantic | `semantic` | `verify_semantics` |

`verify_all()` runs them together and returns one `EvidenceVerdict`.

`gamas_bot/notes_evidence.py` remains a compatibility facade: every previous
name (including the private helpers) is still importable.

`VerificationAnswer.completeness` additionally carries the three dimensions of
§3.2 (`BookletCompleteness`), and `PipelineTrace.completeness` records them for
every run. `diagnose(..., measure_completeness=False)` skips that extra pass.

---

## 8. Fallback behaviour

The deterministic fallback is preserved, but it is **not** presented as
equivalent to a fully synthesised scientific section:

| Quality state | Meaning |
| --- | --- |
| `VERIFIED` | generated and passed verification. |
| `REPAIRED` | generated, then repaired; the repair is recorded. |
| `DEGRADED` | generated, but some evidence is missing. |
| `RECOVERED` | the deterministic fallback supplied the missing content. |

There is no `SUCCESS`/`PARTIAL`/`FAILED` status enum. The delivery verdict is
the booklet's `quality_state` (table above) together with
`VerificationAnswer.passed` (§7). A `VERIFIED` or `REPAIRED` booklet that
passed verification is treated as delivered; `DEGRADED` and `RECOVERED` are
safe partial deliveries.

Section-level failures during generation are recorded in `failed_sections`
(each with `topic_id`, `source_range`, `error_type` and `recovered`). The
whole-source deterministic fallback booklet
(`gamas_bot.booklet.fallback.deterministic_fallback_notes`) gets
`quality_state = RECOVERED`: it preserves source text, is not counted as a
successful model-generated section, and does not itself populate
`failed_sections`.

When `note_enable_deterministic_fallback` is false, a provider failure raises
instead of substituting a fallback — an incomplete booklet is never presented
as complete.

---

## 9. Failure behaviour and recovery policy

Fallbacks are stage-local and have one rule: only a known provider/transport
failure or a validated response failure may select that stage's documented
recovery. `LLMError`, timeouts, and connection failures are recoverable;
programming errors, cancellation, and unknown exceptions propagate. They are
never converted into source-only output. Response-shape/domain validation is
handled at the boundary that owns that schema.

| Stage / failure | Recovery and acceptance status |
| --- | --- |
| Global Outline unavailable, timed out, or invalid | Build and validate one deterministic source-derived `ContentPlan` before generation. The plan's `planner` and lineage event identify the fallback; no later stage re-plans. |
| Section provider failure or invalid response | If deterministic fallback is enabled, copy the exact owned source range, record `failed_sections`, and mark `RECOVERED`. Otherwise raise `SectionGenerationError`; its checkpoint and `partial_notes` retain completed valid sections, but the partial artifact is never accepted as complete. |
| Deterministic merge failure | Propagate the failure with the section checkpoint available for diagnosis/resume. Do not replace a missing merge with an empty booklet. |
| Editorial/compile provider failure, invalid edit, or overflow | Retain the deterministic merged baseline. A rejected/failed attempted edit is marked `RECOVERED`; no repeated whole-booklet request is started. |
| Verification provider failure | Keep the deterministic findings; an unverified semantic claim remains unverified and cannot turn the report into a pass. |
| Repair failure or exhausted budget | Reject the proposed edit, retain unrelated/valid sections, record the attempt and budget state, and return the residual findings. Each target is attempted at most once. |
| Source range missing or malformed | Final coverage validation raises; no fallback may claim full range coverage without an exact partition. |
| Office map fails after partial completion | Preserve completed generated sections alongside verbatim source fallback, mark `RECOVERED`, attach failed ranges, and clear partial range claims. |
| DOCX/PDF output fails | Typst may fall back to ReportLab for PDF. If the active renderer and its safe alternative fail, propagate the output error; never report an artifact as generated. |

`VERIFIED`/`REPAIRED` plus a passing report are accepted output. `DEGRADED`
and `RECOVERED`, a failed report, or an exception are visibly non-success
outcomes. Callers must not infer success from the presence of a renderable
`StructuredNotes` object alone; check `quality_state`, `verification_report`,
and the Office adapter's fallback flag.

---

## 10. The package layout

```
gamas_bot/booklet/
  __init__.py          the public surface (lazily resolved, no import cycle)
  completeness.py      range / semantic / detail coverage (pure, §3.2)
  coverage.py          the source-coverage invariant (pure)
  limits.py            the limit taxonomy
  models.py            the booklet data model (canonical)
  merge.py             the deterministic merge (canonical)
  gate.py              the evidence gate and final acceptance (canonical)
  fallback.py          source-preserving deterministic recovery artifact
  failure_policy.py    shared recoverable provider/transport error classes
  outline.py           Global Outline generation + strict validation into ContentPlan
  pipeline.py          generate() -- generation orchestration entry point;
                       finalize() -- the single render-boundary finalization
                       entry point (normalization + final acceptance)
  planning.py          deterministic source-derived ContentPlan fallback
  repair.py            compatibility wrapper + source-range assertion
  synthesis.py         bounded edit-only editorial synthesis
  telemetry.py         failure-safe job-local counters
  verification.py      deterministic verification + bounded node repair +
                       the seven-question diagnose() contract
  evidence/            the evidence stack, split by responsibility
    signals.py         hard-fact extraction + normalisation primitives
    source_evidence.py the source index
    terminology.py     omitted vs fabricated terms
    numeric.py         numeric/factual preservation
    coverage.py        sentence-level coverage proxy
    semantic.py        prose-claim evidence
    quality.py         tables, tips and the combined verdict
```

There is exactly **one** booklet-generation architecture. The package above is
the canonical implementation. The pieces that historically lived in top-level
modules with a ``booklet_`` prefix (and in ``note_planning.py``) were moved
into it, so generation, planning, synthesis, verification, telemetry and the
data model are all one package with one import graph. The prompts and the
section writer still live in ``gamas_bot/notes.py``, and
``document_model.py`` / ``semantic_segments.py`` / ``llm.py`` / ``config.py``
remain their own modules; the package wires them together rather than
duplicating them.

Compatibility facades keep every historical import working, and each one
aliases the *same module object* (not a copy), so monkeypatched collaborator
seams keep working too:

* `gamas_bot/booklet_outline.py` -> `booklet.outline`
* `gamas_bot/booklet_synthesis.py` -> `booklet.synthesis`
* `gamas_bot/booklet_verification.py` -> `booklet.verification`
* `gamas_bot/booklet_telemetry.py` -> `booklet.telemetry`
* `gamas_bot/note_planning.py` -> `booklet.planning`
* `gamas_bot/notes.py` re-exports the model, the merge, the gate, the fallback
  and the section writer (`from gamas_bot.notes import StructuredNotes` still
  works);
* `gamas_bot/notes_evidence.py` re-exports the evidence stack.

The telemetry logger names (`gamas_bot.booklet_telemetry`,
`gamas_bot.booklet_synthesis`, `gamas_bot.booklet_outline`,
`gamas_bot.booklet_verification`, `gamas_bot.note_planning`) are preserved
explicitly, so existing log filters, dashboards and `assertLogs`/`caplog`
selectors keep their current names.

These contracts are locked by `tests/test_booklet_compat_api.py`, which also
asserts that the re-exported names are the *same objects*, not copies, and that
`import gamas_bot.booklet` does not pull in `gamas_bot.notes` or the LLM client.

---

## 11. Tests

```bash
python -m pytest tests/test_booklet_coverage_invariant.py \
                tests/test_booklet_pipeline_rendering.py \
                tests/test_booklet_compat_api.py -q
```

| Area | Test |
| --- | --- |
| The pure invariant | `TestCoverageInvariant` |
| Canonical plan range coverage | `test_canonical_plan_ranges_are_the_coverage_map` |
| The Global Outline is the authoritative generation plan | `tests/test_outline_authoritative.py` |
| Content-loss prevention across the pipeline | `tests/test_content_loss_prevention.py` |
| No summarisation: prompt contract, writer obligations, controlled units | `tests/test_booklet_comprehensiveness.py` |
| source → outline → units → sections covers the source | `TestEndToEndCoverage` |
| 10k / 30k / 65k / 100k / 200k+ transcripts | `TestLargeTranscript` |
| Empty and failed sections | `TestEmptyAndFailedSections` |
| The repair loop | `TestRepair` |
| Final verification fails explicitly | `TestFinalVerification` |
| The limit taxonomy | `TestLimitTaxonomy` |
| Three independent completeness dimensions (§3.2) | `tests/test_booklet_completeness.py` |
| DOCX / PDF / HTML rendering | `tests/test_booklet_pipeline_rendering.py` |
| The compatibility contract | `tests/test_booklet_compat_api.py` |

---

## 12. Related documents

* [ARCHITECTURE.md](../ARCHITECTURE.md) — the whole service.
* [BOOKLET_DESIGN.md](BOOKLET_DESIGN.md) — the visual system.
* [CONFIGURATION.md](CONFIGURATION.md) — every setting, including the limit classes.
* [PROVIDERS.md](PROVIDERS.md) — the model routes and their budgets.
* [FEATURES.md](FEATURES.md) — what the user sees.
* `archive/` — historical audits and superseded reports. **Not** the current source of truth.
