# Testing

Run from the repository root in a Python 3.11–3.13 virtualenv. The authoritative
matrix and fresh-v3 migration assertion are in
[the CI workflow](../.github/workflows/tests.yml). A local pass on one Python
version does not establish that the other matrix jobs passed.

## Offline gates

Install runtime requirements and the test tools first:

```bash
python -m pip install -r requirements.txt
python -m pip install 'ruff>=0.6' 'pytest>=8' 'mypy>=1.11' 'pypdf>=4.0,<7.0' 'PyMuPDF>=1.24,<2.0'
python -m pip check
python -m scripts.sync_requirements --check
ruff check .
python -m mypy
python -m compileall -q gamas_bot scripts tests passenger_wsgi.py
python -m pytest -q
python -m unittest discover -s tests -q
python -m gamas_bot.media_worker check
```

The Mini App has its own gate (Node.js/npm compatible with the locked Vite 5 toolchain, run from `miniapp/`):

```bash
cd miniapp && npm ci && npm test && npm run build
```

`npm test` runs Vitest + jsdom with mocked `fetch` responses for the four tabs;
it is a UI/API-client contract test, not a live WSGI integration test. The
Python `tests/test_webapp_api.py` suite exercises the server routes separately.
`npm run build` is `tsc -b && vite build` and produces the bundle served at
`/app`. CI currently covers the Python suite only, so the Mini App gate must be
run separately.

Also run the workflow's **Migration integrity (fresh v3 database)** Python
block: create a temporary `Database`, connect, compare applied SQL filenames
with `MIGRATIONS_DIR`, compare the exact application table set with
`APPLICATION_TABLES`, and close it. Never point this check at production data.

PowerShell equivalents use `.\.venv\Scripts\python.exe` and
`.\.venv\Scripts\ruff.exe` instead of the activated environment commands.
Run the migration-integrity Python block from the workflow separately: the Bash
here-document syntax in that block is not PowerShell syntax.
`unittest discover` covers the unittest-compatible tests; pytest additionally
collects function-based regressions. Run both, and report skipped tests and
unavailable checks explicitly. The workflow's `pip-audit` is a separate
network-dependent advisory; never label it PASS without running it.

## Focused regressions

```bash
python -m pytest tests/test_provider_allowlist.py tests/test_llm_task_routing.py tests/test_provider_contracts_and_quality.py tests/test_note_provider_compatibility.py tests/test_note_acceptance_and_prompt_safety.py -q
python -m pytest tests/test_notes.py tests/test_note_evidence.py tests/test_bot.py -q
python -m pytest tests/test_learning.py tests/test_document_ingestion.py tests/test_document_model.py -q
python -m pytest tests/test_llm_quota.py tests/test_concurrency_and_failover.py -q
```

`tests/test_note_acceptance_and_prompt_safety.py` covers unmasked educational
source routing, configured-secret and credential-pattern stripping at the LLM
prompt boundary, provider-failure logging, the bounded repair loop, the final
acceptance gate (fact, prose claim and `warn` mode), local salvage, incomplete
delivery and the new job stages; `tests/test_note_evidence.py` pins original
number/term spans and evidence windows; `tests/test_booklet_recovery.py` covers
source-only fallback and high-risk clause cleanup. `tests/test_normalized_source.py`
pins the live source contract: exact ranges, JSON round trips, incomplete
cache detection, PowerPoint tails, typed model-budget recovery and the
no-paid-request fallback for pathological chunk counts. `tests/test_content_plan.py`
covers deterministic topic boundaries, source signals and repeats, strict plan
round trips and invalid provenance, bounded prompt projection, and fake-provider
coverage of the default-off local planner. `tests/test_semantic_segments.py`
pins topic-first mapping, page/slide boundaries, exact offset partitions,
context-only overlap, isolated overflow retries, route-specific budgets, and
Gemini native counting via a fake session. `tests/test_section_writer.py` covers
parallel topic isolation, schema and provenance, route fallbacks, unsupported
measurements, and checkpoint round trips that retry only failed ranges.
`tests/test_booklet_pipeline.py` runs real TXT/PDF/PPTX/DOCX extraction through the
Office booklet pipeline and offline PDF, Word and review HTML rendering. It
also checks synthesis/repair order and per-attempt telemetry on retry, malformed
JSON and provider fallback. The media job tests cover the single ledger debit
across retries, the safe partial result after repair failure, and terminal render
failure with raw data retained. `tests/test_review_sheet.py` covers
the standalone review-sheet planner (strict plan
parsing, grounding, minute allocation, quality states), the deterministic
renderer, the HTML validator (hard errors and warnings), the `review_html`
artifact contract and the migration 033 fresh, populated and replay paths.
The suite also runs the user-supplied checker `scripts/lint_review_sheet.py` (spec section 11) on a
rendered sheet and requires `RESULT: PASS`. That file is excluded from Ruff so it stays byte-identical
to the spec.
`tests/test_bot.py` exercises
render-boundary structure checks, result-notification failure and the HTML
sheet's delivery, failure isolation and owner scope (`ReviewSheetDeliveryTests`), while
`tests/test_workflow_regressions.py` covers failed/restarted jobs with and
without a persisted transcript. `tests/test_document_model.py` covers the
canonical pipeline representations: complete-source `NormalizedDocument`
adapters (extraction, plain text, transcript), `ContentPlan` topic ordering,
coverage and integrity checks, `StructuredSection` ordering and
`StructuredNotes` compatibility, provenance traces from source unit to note
section, JSON round trips and long-source non-truncation.

Provider HTTP is mocked. The default test settings have **no LLM credential**;
generation fixtures opt into scoped fake approved keys only when their I/O is
scripted. Do not use live keys, paid quota or real patient data. Test behavior:
actual routed endpoints, task/preference policy, credential isolation,
source-preserving overflow recovery, strict/permissive parsing, bounded retries,
cancellation and slot release. Do not replace those assertions with source-string searches,
skips or placeholder settings checks.

Quota tests use temporary SQLite/WAL databases, covering request/token limits,
atomic reservations, reconciliation and circuit recovery. Provider/stage
concurrency regressions exercise real local capacity pools and temporary data;
they do not establish production throughput. `python -m scripts.concurrency_bench`
is an optional **synthetic** pipeline benchmark, not a recommended deployment
profile or a live-provider test.

### Section Writer checkpoints

`structure_document`, `structure_transcript`, and `structure_presentation`
accept an optional `on_section_checkpoint` async callback. A trusted caller can
persist `checkpoint.to_payload()` and resume with
`section_checkpoint=SectionCheckpoint.from_payload(payload)`. Resume requires
the same document, plan, writer policy, and fitted layout. When fallback is
disabled, `SectionGenerationError` carries the failed ranges and checkpoint;
when local fallback succeeds, `StructuredNotes.failed_sections` records the
recovery and stays out of booklet JSON. Checkpoints contain source-derived
text and must be stored privately. Telegram's existing final-artifact store
is not used for partial work, and no database migration is needed.

### Merge and synthesis

`tests/test_booklet_synthesis.py` exercises structural merge, identifier and
value conflicts, source references, round-tripping, and strict edit validation.
The large-booklet and LLM performance suites use scripted replies to cover
whole-section routing, chapter and final outlines, and bounded concurrency.
Context and output exhaustion are tested separately; neither a truncated reply
nor a smaller replacement draft is an accepted edit.

### Booklet verification and node repair

`tests/test_booklet_verification.py` uses offline plans and fake replies. It
covers explicit checks (schema, scope, coverage and measurement/date mismatches),
evidence copied to the one affected node, preservation of siblings, malformed or
truncated replies, total repair caps, and semantic calls only for ambiguous
claims. Bot delivery tests assert that a safe incomplete booklet is still
rendered and reported as partial.

## Live verification is separate

`python -m scripts.probe_note_providers --show-config` is offline. Metadata
probes make network requests but do not verify generation. `--generate` is an
explicit operator-only action over a short **synthetic, non-sensitive** file;
it consumes quota and must not run in routine CI. Verify schema/domain validity,
finish reason, dashboard usage and latency without recording secrets or source
text. Model availability, account limits, Telegram deployment behavior and
production performance remain unverified until those separate checks run.

### Booklet release comparison

Run `python -m scripts.booklet_regression_bench --compile --repeats 250` and
repeat with `--fault --jobs 3` to exercise bounded retries, fallback and
incomplete repair. This benchmark fakes model replies but uses real routing,
quota, verification and PDF/Word rendering. Estimated tokens, timing, peak RSS
and exact source-key scores describe only the synthetic workload. The
[Phase 8 technical report](archive/AUDIT_PHASE_8_ROLLOUT.md) is a **historical
snapshot** of one earlier checkout; re-measure before quoting its numbers.
