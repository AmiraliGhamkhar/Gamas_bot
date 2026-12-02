# Configuration

`.env.example` is the authoritative inventory of supported environment
variables and their code defaults. Copy it to `.env`, set only the values your
deployment needs, and keep credentials private. Process environment variables
override `.env`; settings are loaded at startup, so restart after edits.

Run `python -m gamas_bot --check` for offline configuration diagnostics. It
does not verify live provider credentials. The default database is
`data/gamas_v3.db`; set `DB_PATH` only when deliberately selecting another
location, and include that path in backups.

## Configuration by topic

- **Provider credentials, model overrides, route order, quotas and fallback
  behavior:** [Providers](PROVIDERS.md). The dedicated variables and their
  defaults are in `.env.example`; retired generic variables do not activate a
  route.
- **Plan prices, durations and billing behavior:** [Billing](BILLING.md#the-unit-and-standard-catalog).
  `PLAN_*` overrides are described by the plan catalog in code and reflected in
  `.env.example`.
- **Host sizing, retention, backups, runtime toggles and monitoring:**
  [Operations](OPERATIONS.md).
- **Install, process supervision and Mini App deployment:**
  [Deployment](DEPLOYMENT.md).
- **Document request/output budgets and booklet pipeline settings:**
  [Booklet pipeline](BOOKLET_PIPELINE.md#4-the-limit-taxonomy) and
  [Providers](PROVIDERS.md).

## Mini App URL and Telegram settings

Configure the Mini App launch URL in BotFather's **Menu Button** settings; the
bot does not create an inline Mini App button.

- `WEBAPP_URL` is retained as a legacy deployment-origin setting. Setting it
  does not add a button to bot messages.
- `BOT_USERNAME` is the bot username without `@` (default `Gamas_bot`). The
  Mini App uses it to build invite, share, support and credit-purchase deep links.
- Passenger serves the Mini App under `/app/`; same-origin API requests use
  relative `/api/v1/*` paths.

See [Deployment](DEPLOYMENT.md#telegram-botfather-configuration-mini-app) for
BotFather and build instructions.

## Learning validation

Generated quizzes require nonempty source text and valid `medium` or `hard`
difficulty by default. Persian and English aliases are normalized; malformed
question/option data and unrecognized difficulty values are rejected. Legacy
reader options do not weaken the production generation contract.
