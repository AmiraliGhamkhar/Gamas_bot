# Prompt 1 — Final Report: Global Outline as the Authoritative Source of Truth

> **Archived material — not current documentation.** This file records an earlier
> checkout or deployment procedure. Commands, settings, module names and
> behavior may be obsolete. Use the [current documentation index](../README.md)
> and [current deployment guide](../DEPLOYMENT.md) for live instructions.


## 1. Root cause

The booklet pipeline generated a Global Outline but **the outline never drove
generation structure**. The flow in `_structure_booklet` was:

1. `plan = plan_from_document(document)` — a **deterministic** plan.
2. `generate_global_outline(document, plan, …)` — which itself derived its input
   units from `build_semantic_topics(document, plan)` (the *deterministic* plan).
3. `plan = replace(plan, planner="llm", metadata=(*plan.metadata, ("global_outline", …)))`
   — the **topics were left unchanged**; only `planner` and a metadata blob were
   attached.
4. `fit_plan(plan)` → `build_semantic_topics(document, plan)` — units came from
   the **deterministic** plan's topics.

So the outline was built **from** the deterministic plan (circular), stored, and
then ignored as a structural source. Downstream the outline was only consumed as
**informational writer-prompt context** (`SectionWriter._outline_topics` → the
"طرح کلی مرتبط" line) and as a **coverage audit** (`booklet.outline` /
`plan_from_metadata`). The actual section boundaries, topics, source ranges,
dependencies and chapter grouping all came from the deterministic plan. This is
the DOC-vs-CODE mismatch: `docs/BOOKLET_PIPELINE.md` called the outline the
"planning source of truth" while the code did not make it so.

## 2. Files inspected

| File | Why |
| --- | --- |
| `gamas_bot/notes.py` | Orchestration: `_structure_booklet`, `SectionCheckpoint`, `SectionWriter.bind`/`write_unit`, `_section_prompt_metadata`, `_section_provenance`, `finish_and_synthesize`, `structure_document` |
| `gamas_bot/note_planning.py` | `build_deterministic_plan`, `_assemble`, `_signals`, `_boundaries`, `maybe_refine_plan` |
| `gamas_bot/document_model.py` | `ContentPlan`/`PlanTopic`, `PLAN_SCHEMA_VERSION`, `_PLAN_DIMENSIONS`, `issues()`/`validate()` invariants |
| `gamas_bot/semantic_segments.py` | `SemanticUnit`, `build_semantic_topics`, `pack_semantic_units`, `SemanticSource.fit`/`bisect` |
| `gamas_bot/booklet_outline.py` | `_OUTLINE_SCHEMA`, `validate_outline`, `generate_global_outline`, `OutlineResult` |
| `gamas_bot/booklet/__init__.py` | Lazy PEP 562 exports; `import gamas_bot.booklet` must stay free of `gamas_bot.notes` |
| `gamas_bot/booklet/models.py` | `StructuredNotes.to_payload()` closed renderer contract |
| `gamas_bot/booklet_synthesis.py` | `_entries` chapter root grouping, `_order_ok`, `synthesize_booklet` |
| `gamas_bot/booklet_verification.py` | `_Source(plan.topics)`, `verify_and_repair`, `missing_*` enforcement |
| `gamas_bot/booklet/outline.py` | `OutlinePlan`/`CoverageMap` compat surface (audit only) |
| `gamas_bot/booklet/merge.py` | Split section-id rebinding |
| `docs/BOOKLET_PIPELINE.md` | Docs claimed outline authority the code did not provide |
| Tests | `test_booklet_outline.py`, `test_booklet_coverage_invariant.py`, `test_booklet_compat_api.py`, `test_section_writer.py`, `test_content_plan.py`, `test_document_model.py`, `test_semantic_segments.py` |

## 3. Files changed

| File | Change |
| --- | --- |
| `gamas_bot/note_planning.py` | **Added `outline_to_plan()`** — converts a validated outline + source units into an authoritative, canonical `ContentPlan` (reusing `_signals`, `_SLIDE_LABEL`, `normalize_for_compare`). Imports `Any`/`Sequence`, `_PLAN_DIMENSIONS`, `SemanticUnit`. |
| `gamas_bot/notes.py` | In `_structure_booklet`, after `generate_global_outline`, the plan is now **rebuilt from the outline** via `outline_to_plan` (then `global_outline` metadata is attached and the plan re-validated) **before** `fit_plan`/`bind`. |
| `tests/test_outline_authoritative.py` | **New** — 10 tests pinning the authoritative-outline contract (unit + end-to-end). |
| `docs/BOOKLET_PIPELINE.md` | §2.4 now documents that the outline derives the generation `ContentPlan`; test table lists the new suite. |

## 4. Previous architecture

```
plan = plan_from_document(document)          # deterministic topics
if note_llm_planner and no global_outline:
    outline = generate_global_outline(document, plan, …)   # built FROM deterministic units (circular)
    plan = replace(plan, planner="llm",
                   metadata=(*plan.metadata, ("global_outline", json)))  # TOPICS UNCHANGED
units = fit_plan(plan)                        # build_semantic_topics(document, plan) → DETERMINISTIC topics
```

Outline was: (a) writer-prompt context only, (b) a coverage audit, (c) checkpoint
metadata. Generation structure (sections, topics, source ranges, dependencies,
chapters) came from the **deterministic** plan.

## 5. Updated architecture

```
plan = plan_from_document(document)          # deterministic (seeds outline only)
if note_llm_planner and no global_outline:
    outline = generate_global_outline(document, plan, …)   # validated, source-partitioning
    plan = outline_to_plan(outline.outline, outline.units, document, plan)   # AUTHORITATIVE
    plan = replace(plan, metadata=(*plan.metadata, ("global_outline", json))).validate(document)
units = fit_plan(plan)                        # build_semantic_topics → OUTLINE topics
```

`outline_to_plan` produces a canonical (`schema_version == 2`) `ContentPlan`
where:

* **Chapters → `parent_id` chain roots** — the first topic of each chapter has
  `parent_id=None`; siblings parent back to it, so synthesis' parent-chain root
  grouping reproduces outline chapters (no paid empty chapter topic).
* **Topics** — one `PlanTopic` per outline topic, with the outline's `id`,
  `title`, `description` (expected content), `depends_on` (from `dependencies`).
* **Source ranges** — each outline topic's `source_unit_ids` expand to their
  exact blocks; `source_ranges` is one block-aligned `SourceRange` per block,
  contiguous and cursor-aligned, so every block appears **once, in order**.
  `coverage_requirements` = all block ids.
* **Terminology / key concepts / important details** — outline `key_terms` →
  `critical_terms` and `important_numbers` are merged with source-grounded
  evidence (neither is lost).
* **`important_facts` / `required_dimensions`** — reused from `_signals`
  (source-grounded). A dimension is required only when its mapped field is
  non-empty, so a `formulas`/`definitions` dimension is required only when the
  source actually contains that fact. This keeps every canonical invariant
  satisfiable.
* **Provenance** — `locators`, `duplicate_of`/`repeated_title_of` (digest-based)
  are computed exactly as the deterministic assembler does.

Because verification and synthesis read `plan.topics`, replacing the plan with
the outline-derived one propagates authoritative structure automatically.
`build_semantic_topics` now yields one unit per outline topic, so semantic units
map 1:1 to outline sections. Source coverage and the `with_provenance` partition
`[0, N]` are unchanged. The `global_outline` metadata is retained (checkpoint
fingerprint stability + restore path + writer context), and the writer's
"طرح کلی مرتبط" injection is preserved.

## 6. Tests executed and results

New suite `tests/test_outline_authoritative.py` (10 tests, all pass):

* `TestOutlineToPlan` — topics derived from the outline (not the deterministic
  plan); chapters become parent-chain roots; dependencies come from the outline;
  source ranges partition every block once in order; outline terminology/details
  preserved; semantic units map 1:1 to outline topics; unknown-unit and
  incomplete outlines are rejected.
* End-to-end — the generation plan stored on the checkpoint equals the
  outline-derived plan (`o1/o2/o3`, `planner="llm"`, `global_outline` in
  metadata); every outline topic drove a section-writing request carrying its
  title; the booklet still covers the complete source exactly once.
* A malformed outline fails before any generation call.

Relevant regression suite (all pass): `test_booklet_outline`,
`test_booklet_coverage_invariant`, `test_booklet_compat_api`,
`test_section_writer`, `test_content_plan`, `test_document_model`,
`test_semantic_segments`, `test_booklet_pipeline`, `test_booklet_synthesis`,
`test_booklet_verification`, `test_booklet_packing_and_resilience`,
`test_booklet_recovery`, `test_booklet_design`, `test_booklet_pedagogical_audit`,
`test_note_evidence` → **418 passed, 122 subtests passed**.

The checkpoint-restore contract (`test_outline_precedes_generation_and_is_restored_from_checkpoint`:
`events == ["plan","generation"]`, restore skips plan+generation, `global_outline`
in metadata, writer message contains "طرح کلی مرتبط") still passes.

Pre-existing, environment-only failures **unrelated to this change** (verified to
fail identically on the baseline `main` checkout with my changes stashed):
Persian-font PDF / Typst rendering tests in `test_booklet_rendering.py`,
`test_booklet_contract.py`, `test_scientific_booklet_overhaul.py` (RTL text
extraction / Typst binary absent in the sandbox). No planning, outline,
verification, synthesis, coverage or contract test regressed.

## 7. Remaining risks

* **`important_facts` is source-grounded, not outline-authoritative.** The
  outline schema has no `important_facts` field, so formulas/definitions are
  derived from the source via `_signals` (same as the deterministic plan). This
  is deliberate: it keeps `_PLAN_DIMENSIONS` invariants satisfiable. If a future
  outline schema adds `important_facts`, `outline_to_plan` should merge it like
  `key_terms`/`important_numbers`.
* **Outline quality bounds generation.** A weak outline (e.g. merging unrelated
  source units into one topic) now produces a weak plan. The outline's
  `validate_outline` guarantees complete, ordered, source-grounded coverage but
  not pedagogical coherence; the LLM outline prompt is the quality gate.
* **Chapter titles are not surfaced as plan chapter names.** Chapters are
  encoded as `parent_id` roots (matching the existing synthesis grouping
  mechanism) rather than as named chapter topics, because a chapter topic would
  have to consume source blocks and break the exact-once coverage invariant.
  The editorial pass still derives chapter headings from section content.
* **`required_dimensions` is filtered to satisfiable dimensions.** An
  outline-declared dimension whose mapped field is empty is dropped (not
  enforced) rather than risk an unsatisfiable invariant; source-detected
  dimensions are always kept.
* **PPTX preamble handling** in `build_semantic_topics` operates on whatever
  plan it receives; the outline-derived plan preserves the same block coverage,
  so the existing preamble reattachment logic is unaffected, but this path is
  only exercised when `NOTE_LLM_PLANNER=true` with presentation sources.
