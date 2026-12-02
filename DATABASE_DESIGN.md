# Database Design

SQLite (WAL, one writer, append-only money) is the only datastore. Numbered
files in `migrations/v3/` create and evolve the schema. `APPLICATION_TABLES` in
`gamas_bot/db_core.py` is the exact inventory of application tables; CI checks
that a fresh database has exactly this set after applying every migration. The
separate `schema_migrations` table is migration bookkeeping and is not in that
inventory.

## 1. Application table inventory

The table groups below cover `APPLICATION_TABLES` (historical compatibility
tables are marked):

- **Identity and credit:** `users`, `user_balances`, `balance_dirty`,
  `balance_backfill_state`, `ledger`, `holds`, `retired_holds`,
  `debit_allocations`, `hold_allocations`, `billing_migrations`, `free_uses`
  (quiz gift only).
- **Orders and referrals:** `plans`, `payments`, `referrals`,
  `referral_rewards`.
- **Submissions and library:** `submissions`, `transcriptions`, `documents`,
  `library_items`, `library_file_blobs`, `submission_artifacts`,
  `submission_binary_artifacts`, `study_packs`, `study_assets`.
- **Learning and public Explore:** `quiz_sessions`, `quiz_questions`,
  `quiz_answers`, `explore_questions`, `explore_impressions`,
  `user_topic_preferences`, `reward_points_ledger`, `reward_redemptions`.
- **Support and operations:** `support_tickets`, `support_messages`,
  `support_ticket_seq`, `pending_gate_actions`, `learning_charges`, `audit`,
  `broadcast_runs`, `runtime_metric_totals`, `speaker_names`,
  `diarization_reference_turns`.
- **Historical, inert compatibility tables:** `flashcard_decks` and `flashcards`.
  The user-facing flashcard feature is retired; existing rows are preserved and
  counted under the library's other/legacy content rather than offered as a
  current workflow.

## 2. Study Packs (migration 037)

- **`study_packs`** — one row per accepted submission or document, `pack_id`
  primary key (never a title), `user_id`, `title`, `source_type`, and the
  `processing`/`ready`/`partial`/`failed` terminal state (`processing` while a
  job is active; direct repository-created rows default to `ready`). It also
  records `submission_id` or `document_id`, `source_item_id`, the source
  filename, error metadata, timestamps and soft deletion. Partial unique indexes
  on `(user_id, submission_id)` and `(user_id, document_id)` make job retries
  idempotent.
- **`study_assets`** — `pack_id`, `user_id`, `kind` (including `transcript`,
  `pdf`, `docx`, `review_html` and `quiz_html`), `storage_path`, `mime_type`,
  `byte_size`, and `source_kind`/`source_ref` identifying the existing byte/text
  owner. Reference-backed assets do not duplicate artifact, transcript,
  document-text or library-blob bytes; `original_source` is descriptive metadata
  rather than a second upload copy.
- **`reward_points_ledger`** — `entry_id`, `user_id`, `delta`, `reason`, `ref_id`,
  `created_at`.

## 3. Review and Explore (migrations 038, 042, 044, and later)

### `explore_questions` (public curated bank)
- `question_id INTEGER PRIMARY KEY AUTOINCREMENT`
- `topic TEXT NOT NULL`
- `difficulty TEXT NOT NULL DEFAULT 'easy'`
- `question_text TEXT NOT NULL`
- `options_json TEXT NOT NULL` (JSON array of four strings)
- `correct_index INTEGER NOT NULL` (`0..3`)
- `explanation TEXT NOT NULL DEFAULT ''`
- `status TEXT NOT NULL DEFAULT 'approved'` (`pending`, `approved`, `rejected`)
- `created_by INTEGER` (admin `telegram_id`; `NULL` for seeded questions)
- `seed_key TEXT` (`NULL` for user-published questions; unique when present, so
  re-seeding is idempotent — migration 042)
- `created_at TEXT NOT NULL`
- Index: `idx_explore_questions_status_topic(status, topic, question_id)`

### Academic source metadata (migration 044, purely additive and nullable)

Every curated question carries the real source its fact comes from, so the feed
can show «منبع علمی» instead of unsourced trivia. All ten columns are nullable:
rows seeded before 044 and questions a user shared from Review keep working, and
the feed labels them *awaiting verification* rather than pretending otherwise.

- `source_type TEXT` — `textbook`, `fact_sheet`, `topic_page`, `reference`,
  `encyclopedia`
- `source_title TEXT`, `source_author TEXT`, `source_institution TEXT`
- `source_url TEXT` — must be `https` with no embedded credentials; the client
  additionally re-validates it before opening
- `source_year TEXT`, `source_page_or_section TEXT`
- `evidence_level TEXT` — `textbook` (Tier 1: textbooks/peer-reviewed/open
  courseware), `institutional` (Tier 2: WHO, CDC, CIA, NASA, UNESCO,
  Encyclopaedia Iranica, NCBI), `educational` (Tier 3: reputable educational
  references such as MDN and Britannica)
- `verified_at TEXT` — when the seeder last confirmed the citation
- `updated_at TEXT`

The seeder backfills **only NULL/empty** columns of `seed_key` rows
(`COALESCE(NULLIF(col, ''), ?)`), so a curator's correction is never overwritten
and no question is ever deleted, re-created or re-numbered. The catalog itself
lives in code (`gamas_bot/explore_sources.py`), not in the UI: adding a question
needs one bank entry plus one catalog entry, no React change and no migration.

### `explore_impressions` (engagement signal)
- `impression_id`, `user_id`, `question_id`, `shown_at`, `dwell_ms`,
  `signal` (`3` answered, `2` dwell > 8 s, `1` skip < 3 s, `0` neutral),
  `is_correct` (`NULL` unless answered)
- Foreign keys cascade from `users` and `explore_questions`

### `user_topic_preferences` (explicit preferences)
- `(user_id, topic)` primary key, `weight REAL NOT NULL DEFAULT 1.0`,
  `updated_at`; `user_id` cascades from `users`

### `reward_points_ledger` unique guard
`CREATE UNIQUE INDEX idx_reward_points_unique_ref ON reward_points_ledger(user_id, ref_id) WHERE ref_id IS NOT NULL`
guarantees at-most-once credit per `(user_id, "explore_q:" || question_id)`.

### `free_uses` (migration 043)
The free-first-try gift is quiz-only: `user_id`, `free_quiz_used` (`0`/`1`
CHECK), `quiz_claim` (in-flight claim token), `updated_at`. The retired
flashcard columns (`free_deck_used`, `deck_claim`) were dropped by migration 043.

## 4. Backfill, rollback and backups

- Existing `library_items` and `quiz_sessions` stay intact and readable; Study
  Packs were added alongside them, so no historical row had to be rewritten.
  Creating `study_packs` rows for historical `booklet`/`document` items remains
  an optional, non-destructive backfill.
- The new tables (`037` onward) are additive except for migration 043, which
  rebuilds `free_uses` to drop a removed feature's columns. There are no
  downgrade scripts: roll back code and data together.
- Take a consistent SQLite online backup before applying migrations in
  production (`sqlite3 data/gamas_v3.db ".backup gamas_v3.bak.<date>"`), and
  include it with the rest of `data/` in routine backups.

## 5. Transaction boundaries and compatibility

- Every reward grant, redemption and credit write runs inside
  `BEGIN IMMEDIATE`; reporting uses the query-only connection and never mutates.
- Foreign keys are on, ids are exact int64, and user-owned rows cascade.
- Migrations are additive where possible and never rewritten after they have been
  applied. Nothing here drops user data; migration 043 rebuilds `free_uses` only
  to drop columns of a removed feature, preserving every quiz row.
