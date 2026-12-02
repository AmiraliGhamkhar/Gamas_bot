# Development

See [Architecture](../ARCHITECTURE.md) for runtime boundaries and data flow.
This guide focuses on the code map, local development conventions and maintainer
workflows.

## Code map (`gamas_bot/`)

| Area | Modules |
| --- | --- |
| Startup/config | `__main__`, `config`, `launcher`, `instance_lock`, `logging_config` |
| Telegram workflows | `bot`, `bot_ui`, `bot_jobs`, `bot_documents`, `bot_learning`, `bot_wallet`, `bot_support`, `bot_admin`, `bot_referrals` |
| Contracts/routing | `protocols`, `bot_deps`, `routing`, `conversation_state`, `intake` |
| Queue/transfers | `jobs`, `capacity`, `progress`, `telegram_transfer`, `telegram_text` |
| Media/providers | `media`, `media_worker`, `presentations`, `stt`, `llm`, `llm_profiles`, `llm_quota`, `http_util` |
| Document and booklet | `doc_extract`, `document_model`, `semantic_segments`, `booklet/`, `notes`, `notes_evidence`, `transcript` |
| Rendering/Office | `document/`, `docx_export`, `notes_pdf`, `notes_typst`, `pdf_export`, `pdf_common`, `office`, `office_ai`, `office_notes`, `review_sheet`, `review_sheet_html`, `learning_html` |
| Persistence/billing | `db` facade, `db_core`, `db_*` repositories, `billing`, `subscription`, `learning`, `referrals`, `rewards`, `study_storage` |
| Web delivery | `passenger_wsgi.py`, `webapp_api`, `telegram_auth`, `miniapp/` (React/TypeScript/Vite) |

## Maintainer invariants

The canonical engineering and security rules are in the repository-root
[Maintainer guide](../AGENTS.md). Keep those rules in one place; this document
maintains the code map, migrations, development conventions and tooling.

## Dependencies

`pyproject.toml` is the single source of truth; `requirements.txt` is generated:

```bash
python -m scripts.sync_requirements
```

Runtime dependencies stay bounded ranges with a justification in
`pyproject.toml`. Dev tools live in the `dev` extra. No dependency may require a
system binary on shared hosting.

## Migrations

- Add a numbered file to `migrations/v3/`; never edit an applied migration.
- Migrations run at startup and are additive where possible.
- Test three paths: a fresh database, a populated upgrade, and a replay.
  `tests/test_migration_schema.py` covers the upgrade cases; CI asserts a fresh
  database applies every file and leaves exactly `APPLICATION_TABLES`.
- `migrations/v2/` is read-only legacy material for `scripts/import_v2.py`.
- There are no downgrade scripts: roll back code **and** data together.

## Conventions

- Typed Python, domain helpers, existing exception patterns. Never reformat
  unrelated code and do not run a repository-wide formatter.
- Code, comments, logs and docs in English; user messages and LLM prompts in
  Persian.
- UTC timestamps; monotonic clocks for elapsed durations.
- New settings go through `config.py`, `.env.example` and
  [Configuration](CONFIGURATION.md); `--check` stays offline and side-effect free.
- Behaviour changes need regression, failure or race tests. Update the affected
  docs and [CHANGELOG](CHANGELOG.md).

## Verification

See [Testing](TESTING.md) for the full gate on both shells. Report what actually
ran; a partial run is not a pass.

## Additional developer CLIs

- `python -m scripts.plan_catalog_preview` prints the explicit catalog and usage-unit conversion; it never derives prices.
- `python -m scripts.smoke_avalai` checks AvalAI metadata; generation is opt-in and uses provider quota.
- `python -m scripts.evaluate_diarization` evaluates diarization and transcription from a reference and hypothesis.
