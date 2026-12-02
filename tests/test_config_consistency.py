"""Configuration ↔ documentation consistency.

``.env.example`` is the operator-facing contract of this project: every
variable ``config.py`` reads is documented there, and the value shown next to
a variable is the value the code actually uses. Both kinds of drift have
caused real confusion (a Deepgram model without Persian support, a stale log
path, a database name that no longer matched ``config.py``), so they are
locked here instead of being caught by reading the code.

The third check keeps the v3 documentation honest: the deleted v2 provider
platform must not be advertised as configuration again.
"""

from __future__ import annotations

import html
import os
import re
import unittest
from pathlib import Path
from urllib.parse import unquote
from unittest import mock

from gamas_bot import config
from gamas_bot.config import PLAN_ENV_FIELDS, PROJECT_DIR, from_env

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_EXAMPLE = REPO_ROOT / ".env.example"
CONFIG_SOURCE = Path(config.__file__)

#: ``NAME=value`` and ``#NAME=value`` lines of the example file.
ENV_LINE = re.compile(r"^#?\s*([A-Z0-9_]+)=(.*)$", re.M)

#: Variables documented in ``.env.example`` that are read outside ``config.py``.
#: Keep this list minimal: each entry must be a real ``os.environ`` read in the
#: codebase (checked by hand in review). ``GAMAS_DB_REUSE`` is read by
#: ``gamas_bot.db_broker``; ``GAMAS_BUILD_POOL``/``GAMAS_BUILD_POOL_SIZE`` by
#: ``gamas_bot.cpu_pool``.
EXTRA_DOCUMENTED: frozenset[str] = frozenset(
    {"GAMAS_DB_REUSE", "GAMAS_BUILD_POOL", "GAMAS_BUILD_POOL_SIZE"}
)

#: ``(variable, Settings attribute, kind)`` for the values an operator reads as
#: "defaults" in the example file. ``kind`` drives the comparison.
DOCUMENTED_DEFAULTS: tuple[tuple[str, str, str], ...] = (
    ("DB_PATH", "db_path", "path"),
    ("TEMP_DIR", "temp_dir", "path"),
    ("LOG_FILE", "log_file", "path"),
    ("LOG_LEVEL", "log_level", "str"),
    ("LOG_FORMAT", "log_format", "str"),
    ("LOG_MAX_BYTES", "log_max_bytes", "int"),
    ("LOG_BACKUP_COUNT", "log_backup_count", "int"),
    ("MAX_FILE_SIZE", "max_file_size", "int"),
    ("DOC_MAX_BYTES", "doc_max_bytes", "int"),
    ("MAX_MEDIA_DURATION_SECONDS", "max_media_duration_seconds", "float"),
    ("MAX_ACTIVE_JOBS", "max_active_jobs", "int"),
    ("MAX_ACTIVE_JOBS_PER_USER", "max_active_jobs_per_user", "int"),
    ("MAX_QUEUED_JOBS", "max_queued_jobs", "int"),
    ("MAX_CONCURRENT_DOWNLOADS", "max_concurrent_downloads", "int"),
    ("MEDIA_WORKER_CONCURRENCY", "media_worker_concurrency", "int"),
    ("MAX_CONCURRENT_UPLOADS", "max_concurrent_uploads", "int"),
    ("DEDUP_WINDOW_SECONDS", "dedup_window_seconds", "float"),
    ("MEDIA_TIMEOUT", "media_timeout", "float"),
    ("CONVERT_TIMEOUT", "convert_timeout", "float"),
    ("STT_JOB_TIMEOUT", "stt_job_timeout", "float"),
    ("STT_PROVIDER_TIMEOUT_SECONDS", "stt_provider_timeout", "float"),
    ("STT_SLOT_WAIT_TIMEOUT_SECONDS", "stt_slot_wait_timeout", "float"),
    ("STT_POLL_INTERVAL", "stt_poll_interval", "float"),
    ("STT_TRANSFER_TIMEOUT_SECONDS", "stt_transfer_timeout", "float"),
    ("MAX_STT_RESPONSE_BYTES", "max_stt_response_bytes", "int"),
    ("TEMP_MIN_FREE_BYTES", "temp_min_free_bytes", "int"),
    ("DOWNLOAD_STALL_SECONDS", "download_stall_seconds", "float"),
    ("TELEGRAM_DOWNLOAD_CONNECTIONS", "telegram_download_connections", "int"),
    ("AUDIO_FORMAT_POLICY", "audio_format_policy", "str"),
    ("STT_STATUS_LONG_POLL", "stt_status_long_poll", "float"),
    ("STT_PROVIDERS", "stt_providers", "csv"),
    ("STT_FALLBACK_ENABLED", "stt_fallback_enabled", "bool"),
    ("STT_LANGUAGE", "stt_language", "str"),
    ("SPEECHMATICS_MODEL", "speechmatics_model", "str"),
    ("SPEECHMATICS_MAX_IN_FLIGHT", "speechmatics_max_in_flight", "int"),
    ("DEEPGRAM_BASE_URL", "deepgram_base_url", "str"),
    ("DEEPGRAM_MODEL", "deepgram_model", "str"),
    ("DEEPGRAM_MAX_IN_FLIGHT", "deepgram_max_in_flight", "int"),
    ("STT_OPENAI_MODEL", "stt_openai_model", "str"),
    ("STT_OPENAI_MAX_UPLOAD_BYTES", "stt_openai_max_upload", "int"),
    ("STT_OPENAI_MAX_IN_FLIGHT", "stt_openai_max_in_flight", "int"),
    ("NOTE_PROVIDERS", "note_providers", "csv"),
    ("OPENROUTER_API_KEY", "openrouter_api_key", "str"),
    ("OPENROUTER_BASE_URL", "openrouter_base_url", "str"),
    ("OPENROUTER_MODEL", "openrouter_model", "str"),
    ("GEMINI_MODEL", "gemini_model", "str"),
    ("AVALAI_BASE_URL", "avalai_base_url", "str"),
    ("AVALAI_MODEL", "avalai_model", "str"),
    ("NOTE_GEMINI_THINKING_LEVEL", "gemini_thinking_level", "str"),
    ("NOTE_CONTEXT_TOKENS", "note_context_tokens", "int"),
    ("NOTE_MODE", "note_mode", "str"),
    ("NOTE_MAX_OUTPUT_TOKENS", "note_max_output_tokens", "int"),
    ("NOTE_REQUEST_TIMEOUT_SECONDS", "note_request_timeout", "float"),
    ("NOTE_CHUNK_CHARS", "note_chunk_chars", "int"),
    ("NOTE_PACK_TARGET_CHARS", "note_pack_target_chars", "int"),
    ("NOTE_CONCURRENCY", "note_concurrency", "int"),
    ("LLM_PRIMARY_MAX_IN_FLIGHT", "llm_primary_max_in_flight", "int"),
    ("LLM_FALLBACK_MAX_IN_FLIGHT", "llm_fallback_max_in_flight", "int"),
    ("LLM_SLOT_WAIT_TIMEOUT_SECONDS", "llm_slot_wait_timeout", "float"),
    ("NOTE_OPENROUTER_THROUGHPUT", "note_openrouter_throughput", "bool"),
    ("NOTE_STRUCTURED_OUTPUT", "note_structured_output", "bool"),
    ("NOTE_PROGRESSIVE_BOOKLET", "note_progressive_booklet", "bool"),
    ("NOTE_COMPLETENESS_FILL", "note_completeness_fill", "bool"),
    ("NOTE_REPAIR_BUDGET", "note_repair_budget", "int"),
    ("NOTE_ENABLE_DETERMINISTIC_FALLBACK", "note_enable_deterministic_fallback", "bool"),
    ("NOTE_COMPILE", "note_compile", "bool"),
    ("NOTE_STRICT_GROUNDING", "note_strict_grounding", "bool"),
    ("NOTE_QUALITY_GATE", "note_quality_gate", "str"),
    ("NOTE_PDF_ENGINE", "note_pdf_engine", "str"),
    ("NOTE_COMPILE_PROVIDER", "note_compile_provider", "str"),
    ("NOTE_COMPILE_MAX_CHARS", "note_compile_max_chars", "int"),
    ("NOTE_REASONING_EFFORT", "note_reasoning_effort", "str"),
    ("RAW_TEXT_PROFILE", "raw_text_profile", "str"),
    ("RAW_FALLBACK_FILE_CHARS", "raw_fallback_file_chars", "int"),
    ("RAW_FALLBACK_MAX_FILES", "raw_fallback_max_files", "int"),
    ("LIBRARY_MAX_ITEMS", "library_max_items", "int"),
    ("QUIZ_COST_SECONDS_PER_QUESTION", "quiz_cost_seconds_per_question", "int"),
    ("QUIZ_MAX_ACTIVE_HOURS", "quiz_max_active_hours", "int"),
    ("QUIZ_MAX_SESSIONS_PER_HOUR", "quiz_max_sessions_per_hour", "int"),
    ("LEARNING_CHUNK_CONCURRENCY", "learning_chunk_concurrency", "int"),
    ("LEARNING_GLOBAL_CONCURRENCY", "learning_global_concurrency", "int"),
    ("LEARNING_MAX_OUTPUT_TOKENS", "learning_max_output_tokens", "int"),
    ("OFFICE_ENABLED", "office_enabled", "bool"),
    ("OFFICE_MAX_INPUT_BYTES", "office_max_input_bytes", "int"),
    ("OFFICE_MAX_CHARS", "office_max_chars", "int"),
    ("OFFICE_MAX_SLIDES", "office_max_slides", "int"),
    ("OFFICE_SESSION_TTL_MINUTES", "office_session_ttl_minutes", "int"),
    ("OFFICE_JOB_CONCURRENCY", "office_job_concurrency", "int"),
    ("OFFICE_MIN_INTERVAL_SECONDS", "office_min_interval_seconds", "float"),
    ("PRESENTATION_MAX_CLIPS", "presentation_max_clips", "int"),
    ("PRESENTATION_MAX_TOTAL_DURATION", "presentation_max_total_duration", "float"),
    ("PRESENTATION_MAX_UNPACKED_BYTES", "presentation_max_unpacked_bytes", "int"),
    ("PRESENTATION_MAX_TEMP_BYTES", "presentation_max_temp_bytes", "int"),
    ("PRESENTATION_MIN_CLIP_SECONDS", "presentation_min_clip_seconds", "float"),
    ("PRESENTATION_SILENCE_SECONDS", "presentation_silence_seconds", "float"),
    ("PRESENTATION_WAV_LIMIT_BYTES", "presentation_wav_limit_bytes", "int"),
    ("PRESENTATION_INCLUDE_UNREFERENCED_MEDIA", "presentation_include_unreferenced_media", "bool"),
    ("RECEIPT_DIR", "receipt_dir", "path"),
    ("RECEIPT_RETENTION_DAYS", "receipt_retention_days", "int"),
    ("MAX_PAYMENT_RECEIPT_BYTES", "max_payment_receipt_bytes", "int"),
    ("TRANSCRIPT_RETENTION_DAYS", "transcript_retention_days", "int"),
    ("DOCUMENT_RETENTION_DAYS", "document_retention_days", "int"),
    ("LEARNING_RETENTION_DAYS", "learning_retention_days", "int"),
    ("AUDIT_RETENTION_DAYS", "audit_retention_days", "int"),
    ("HOLDS_RETENTION_DAYS", "holds_retention_days", "int"),

    ("SUBSCRIPTION_CHANNEL", "subscription_channel", "str"),
    ("SUBSCRIPTION_REQUIRED", "subscription_required", "bool"),
    ("SUBSCRIPTION_CACHE_SECONDS", "subscription_cache_seconds", "float"),
    ("SUBSCRIPTION_TIMEOUT_SECONDS", "subscription_timeout_seconds", "float"),
    ("TELEGRAM_API_BASE_URL", "telegram_api_base_url", "str"),
)

#: v2 provider-platform settings that no longer exist in the code. Documentation
#: must not tell an operator to set them.
REMOVED_V2_SETTINGS = (
    "STT_PRIMARY",
    "STT_DEFAULT_ROUTE",
    "STT_MAX_PROVIDER_FAILOVERS",
    "STT_MAX_ATTEMPTS",
    "STT_FREE_ONLY",
    "STT_TRIAL_ALLOWLIST",
    "STT_ALLOW_TRIAL_PROVIDERS",
    "STT_ALLOW_PAID_FALLBACK",
    "STT_QUOTA_SAFETY_MARGIN",
    "STT_QUALITY_GATE_ENABLED",
    "STT_REQUEST_DIARIZATION",
    "STT_REQUEST_WORD_TIMESTAMPS",
    "SPEECHMATICS_OPERATING_POINT",
    "SPEECHMATICS_ADDITIONAL_VOCAB",
    "SPEECHMATICS_MODEL_FIELD",
)

STT_DOC_PAGES = (
    "docs/PROVIDERS.md",
    "docs/CONFIGURATION.md",
    "docs/TROUBLESHOOTING.md",
    "docs/DEPLOYMENT.md",
    ".env.example",
)


def example_values() -> dict[str, str]:
    values: dict[str, str] = {}
    for name, value in ENV_LINE.findall(ENV_EXAMPLE.read_text(encoding="utf-8")):
        values[name] = value.strip()
    return values


def configured_names() -> set[str]:
    """Every environment variable name ``config.py`` reads."""
    source = CONFIG_SOURCE.read_text(encoding="utf-8")
    names = set(re.findall(r'_env(?:_int|_float|_bool)?\(\s*"([A-Z0-9_]+)"', source))
    names.update(name for name, _attribute, _default in PLAN_ENV_FIELDS)
    return names


def default_settings():
    """``Settings`` built from an empty environment: the code defaults."""
    with mock.patch.dict(os.environ, {}, clear=True):
        return from_env(env_file="/nonexistent")


class EnvExampleCoverageTests(unittest.TestCase):
    def test_every_variable_config_reads_is_documented(self):
        documented = set(example_values())
        missing = sorted(name for name in configured_names() if name not in documented)
        self.assertEqual(missing, [], f"undocumented configuration variables: {missing}")

    def test_every_documented_variable_is_read_by_the_code(self):
        read = configured_names() | EXTRA_DOCUMENTED
        unknown = sorted(name for name in example_values() if name not in read)
        self.assertEqual(unknown, [], f".env.example documents unused variables: {unknown}")

    def test_repair_budget_is_zero_disableable_and_hard_capped(self):
        from gamas_bot.config import MAX_NOTE_REPAIR_BUDGET

        for raw, expected in (("0", 0), ("3", 3), ("100", MAX_NOTE_REPAIR_BUDGET)):
            with self.subTest(raw=raw), mock.patch.dict(
                os.environ, {"NOTE_REPAIR_BUDGET": raw}, clear=True
            ):
                settings = from_env(env_file="/nonexistent")
                self.assertEqual(settings.note_repair_budget, expected)

    def test_obsolete_repair_attempt_and_round_settings_are_ignored(self):
        with mock.patch.dict(
            os.environ,
            {"NOTE_MAX_REPAIR_ATTEMPTS": "1", "NOTE_MAX_REPAIR_ROUNDS": "99"},
            clear=True,
        ):
            settings = from_env(env_file="/nonexistent")
        self.assertEqual(settings.note_repair_budget, 4)
        self.assertFalse(hasattr(settings, "note_max_repair_attempts"))
        self.assertFalse(hasattr(settings, "note_max_repair_rounds"))


class DocumentedDefaultsTests(unittest.TestCase):
    def test_examples_preserve_conservative_llm_budgets_and_provider_caps(self):
        # A parsable override is not necessarily the shipped default. Pin both
        # so a duplicate example cannot quietly recommend larger budgets.
        documented = example_values()
        defaults = default_settings()
        attrs = {
            "NOTE_CONTEXT_TOKENS": "note_context_tokens", "NOTE_CHUNK_CHARS": "note_chunk_chars",
            "NOTE_MAX_OUTPUT_TOKENS": "note_max_output_tokens",
            "LLM_PRIMARY_MAX_IN_FLIGHT": "llm_primary_max_in_flight",
            "LLM_FALLBACK_MAX_IN_FLIGHT": "llm_fallback_max_in_flight",
            "AVALAI_RPM_LIMIT": "avalai_rpm_limit", "AVALAI_TPM_LIMIT": "avalai_tpm_limit",
            "AVALAI_MAX_IN_FLIGHT": "avalai_max_in_flight", "GEMINI_MAX_IN_FLIGHT": "gemini_max_in_flight",
            "GEMINI_RPM_LIMIT": "gemini_rpm_limit", "GEMINI_TPM_LIMIT": "gemini_tpm_limit",
            "GEMINI_RPD_LIMIT": "gemini_rpd_limit", "OPENROUTER_RPM_LIMIT": "openrouter_rpm_limit",
            "OPENROUTER_RPD_LIMIT": "openrouter_rpd_limit", "OPENROUTER_MAX_IN_FLIGHT": "openrouter_max_in_flight",
        }
        for name, attribute in attrs.items():
            with self.subTest(setting=name):
                self.assertEqual(int(documented[name]), getattr(defaults, attribute))
        self.assertEqual(documented["NOTE_COMPILE"].lower(), "false")

    def test_documented_defaults_are_what_the_code_produces(self):
        """Setting a variable to the documented value must give that value.

        ``.env.example`` shows a default next to each variable; this asserts the
        code parses the documented value into exactly the documented setting,
        which is how an operator reads the file. ``LOG_FILE`` is the one
        variable whose *unset* default is intentionally "no file", so its
        documented path is verified through the configured form.
        """
        documented = example_values()
        mismatches: list[str] = []
        for name, attribute, kind in DOCUMENTED_DEFAULTS:
            raw = documented.get(name)
            if raw is None:
                mismatches.append(f"{name}: missing from .env.example")
                continue
            with mock.patch.dict(os.environ, {name: raw}, clear=True):
                settings = from_env(env_file="/nonexistent")
            actual = getattr(settings, attribute)
            if kind == "csv":
                ok = list(actual) == [part.strip() for part in raw.split(",") if part.strip()]
            elif kind == "path":
                ok = actual == PROJECT_DIR / Path(raw)
            elif kind == "int":
                ok = int(actual) == int(raw)
            elif kind == "float":
                ok = float(actual) == float(raw)
            elif kind == "bool":
                ok = bool(actual) == (raw.strip().lower() in {"1", "true", "yes", "on"})
            else:
                ok = str(actual) == raw
            if not ok:
                mismatches.append(f"{name}: .env.example={raw!r} code={actual!r}")
        self.assertEqual(mismatches, [], "; ".join(mismatches))

    #: Variables whose `.env.example` line must show the *shipped* default, not
    #: merely some valid value. An operator who copies the file (or reads it as
    #: documentation) must get the behaviour the code actually has, so a stale
    #: number here is a documentation bug with a performance cost.
    SHIPPED_DEFAULT_EXAMPLES = (
        ("STT_PROVIDERS", "stt_providers", "csv"),
        ("NOTE_CONTEXT_TOKENS", "note_context_tokens", "int"),
        ("NOTE_MAX_OUTPUT_TOKENS", "note_max_output_tokens", "int"),
        ("NOTE_PACK_TARGET_CHARS", "note_pack_target_chars", "int"),
        ("NOTE_REQUEST_TIMEOUT_SECONDS", "note_request_timeout", "float"),
        ("NOTE_CONCURRENCY", "note_concurrency", "int"),
        ("NOTE_TTFB_TIMEOUT_SECONDS", "note_ttfb_timeout", "float"),
        ("NOTE_STRUCTURED_OUTPUT", "note_structured_output", "bool"),
        ("NOTE_PROGRESSIVE_BOOKLET", "note_progressive_booklet", "bool"),
        ("NOTE_OPENROUTER_THROUGHPUT", "note_openrouter_throughput", "bool"),
    )

    def test_example_shows_the_shipped_default(self):
        documented = example_values()
        shipped = default_settings()
        mismatches: list[str] = []
        for name, attribute, kind in self.SHIPPED_DEFAULT_EXAMPLES:
            raw = documented.get(name)
            if raw is None:
                mismatches.append(f"{name}: missing from .env.example")
                continue
            actual = getattr(shipped, attribute)
            if kind == "csv":
                shown = tuple(part.strip() for part in raw.split(",") if part.strip())
            elif kind == "int":
                shown = int(raw)
            elif kind == "float":
                shown = float(raw)
            else:
                shown = raw.strip().lower() in {"1", "true", "yes", "on"}
            if shown != actual:
                mismatches.append(f"{name}: .env.example={raw!r} code={actual!r}")
        self.assertEqual(mismatches, [], "; ".join(mismatches))

    def test_stt_defaults_are_the_persian_ready_ones(self):
        settings = default_settings()
        # Persian-first deployment: the defaults must be able to transcribe fa.
        self.assertEqual(settings.stt_language, "fa")
        self.assertIn(settings.deepgram_model, config.DEEPGRAM_PERSIAN_MODELS)
        self.assertEqual(settings.speechmatics_model, "enhanced")
        self.assertEqual(
            settings.stt_providers, tuple(config.DEFAULT_STT_PROVIDERS.split(","))
        )


class ProviderDefaultsDocumentationTests(unittest.TestCase):
    """Keep the documented model inventory aligned with code defaults."""

    def test_stt_defaults_live_in_the_environment_inventory(self):
        env_text = ENV_EXAMPLE.read_text(encoding="utf-8")
        provider_text = (REPO_ROOT / "docs/PROVIDERS.md").read_text(encoding="utf-8")
        settings = default_settings()
        self.assertIn(config.DEFAULT_STT_PROVIDERS, env_text)
        for model in (
            settings.speechmatics_model,
            settings.deepgram_model,
            settings.stt_openai_model,
        ):
            self.assertIn(f"{model}", env_text)
        self.assertIn("Speechmatics is the", provider_text)
        self.assertIn("non-blocking overflow", provider_text)
        self.assertIn(".env.example", provider_text)

    def test_note_defaults_live_in_the_environment_inventory(self):
        env_text = ENV_EXAMPLE.read_text(encoding="utf-8")
        provider_text = (REPO_ROOT / "docs/PROVIDERS.md").read_text(encoding="utf-8")
        self.assertIn(config.DEFAULT_NOTE_PROVIDERS, env_text)
        for model in config.DEFAULT_NOTE_MODELS.values():
            self.assertIn(model, env_text)
        self.assertIn("Task policy takes priority", provider_text)
        self.assertIn("always a last fallback", provider_text)

    def test_default_model_values_have_one_documentation_source(self):
        """Only .env.example repeats exact model defaults; guides link to it."""
        env_text = ENV_EXAMPLE.read_text(encoding="utf-8")
        expected = (
            config.DEFAULT_AVALAI_MODEL,
            config.DEFAULT_OPENROUTER_MODEL,
            config.DEFAULT_GEMINI_MODEL,
        )
        for model in expected:
            with self.subTest(model=model):
                self.assertIn(model, env_text)
        for relative in ("README.md", "docs/CONFIGURATION.md", "docs/PROVIDERS.md"):
            text = (REPO_ROOT / relative).read_text(encoding="utf-8")
            with self.subTest(page=relative):
                self.assertIn(".env.example", text)


class SttDocumentationTests(unittest.TestCase):
    def test_stt_pages_do_not_advertise_removed_settings(self):
        for page in STT_DOC_PAGES:
            text = (REPO_ROOT / page).read_text(encoding="utf-8")
            for removed in REMOVED_V2_SETTINGS:
                self.assertNotIn(
                    removed, text, f"{page} still documents the removed setting {removed}"
                )

    def test_providers_page_points_to_the_stt_environment_inventory(self):
        text = (REPO_ROOT / "docs/PROVIDERS.md").read_text(encoding="utf-8")
        env = ENV_EXAMPLE.read_text(encoding="utf-8")
        self.assertIn("Speech-to-text is a separate pipeline", text)
        self.assertIn("OpenAI-compatible", text)
        self.assertIn(".env.example", text)
        for name in (
            "STT_PROVIDERS",
            "STT_LANGUAGE",
            "SPEECHMATICS_API_KEY",
            "SPEECHMATICS_MODEL",
            "DEEPGRAM_API_KEY",
            "DEEPGRAM_MODEL",
            "DEEPGRAM_BASE_URL",
            "STT_OPENAI_BASE_URL",
            "STT_OPENAI_API_KEY",
            "STT_OPENAI_MODEL",
            "STT_OPENAI_MAX_UPLOAD_BYTES",
        ):
            self.assertIn(name, env, f".env.example does not list {name}")


class DocumentationNavigationTests(unittest.TestCase):
    """Keep the operator guides navigable after consolidation or removal."""

    def test_local_markdown_links_resolve(self):
        """Check every repository Markdown link path and heading fragment."""
        excluded = {".git", ".venv", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules"}
        pages = [
            page for page in REPO_ROOT.rglob("*.md")
            if not (excluded & set(page.parts))
        ]
        heading_re = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$", re.M)
        link_re = re.compile(r"(?<!!)\[[^\]]+\]\(([^)]+)\)")

        def page_anchors(page: Path) -> set[str]:
            text = page.read_text(encoding="utf-8")
            anchors: set[str] = set()
            counts: dict[str, int] = {}
            for heading in heading_re.findall(text):
                heading = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading)
                heading = re.sub(r"<[^>]+>", "", heading)
                heading = html.unescape(heading.replace("`", "")).lower()
                base = re.sub(r"[^\w\- ]", "", heading, flags=re.UNICODE)
                base = re.sub(r"\s+", "-", base).strip("-")
                ordinal = counts.get(base, 0)
                counts[base] = ordinal + 1
                anchors.add(base if ordinal == 0 else f"{base}-{ordinal}")
            anchors.update(
                value.lower()
                for value in re.findall(r"<(?:a|[^>]+)\s+(?:id|name)=[\"']([^\"']+)", text, re.I)
            )
            return anchors

        known_anchors = {page.resolve(): page_anchors(page) for page in pages}
        for page in pages:
            text = page.read_text(encoding="utf-8")
            for raw_target in link_re.findall(text):
                target = raw_target.strip().split()[0].strip("<>")
                if target.startswith(("http://", "https://", "mailto:", "tel:", "data:")):
                    continue
                path, separator, fragment = target.partition("#")
                path = unquote(path.split("?", 1)[0])
                destination = (page.parent / path).resolve() if path else page.resolve()
                with self.subTest(page=str(page.relative_to(REPO_ROOT)), target=target):
                    self.assertTrue(destination.exists(), "broken local link")
                    if separator and fragment and destination.suffix.lower() == ".md":
                        self.assertIn(
                            unquote(fragment).lower(),
                            known_anchors.get(destination, set()),
                            "broken Markdown heading fragment",
                        )

    def test_setup_guides_are_linked_from_both_indexes(self):
        for index in (REPO_ROOT / "README.md", REPO_ROOT / "docs" / "README.md"):
            text = index.read_text(encoding="utf-8")
            for guide in (
                "DEPLOYMENT.md",
            ):
                with self.subTest(index=index.name, guide=guide):
                    self.assertIn(guide, text)


class RemovedMiniAppTests(unittest.TestCase):
    """The Mini App is gone: no settings, no importable modules, no doc pages."""

    def test_settings_no_longer_expose_mini_app_configuration(self):
        settings = default_settings()
        for attribute in ("mini_app_url", "mini_app_auth_max_age"):
            with self.subTest(attribute=attribute):
                self.assertFalse(hasattr(settings, attribute))
        documented = example_values()
        for name in (
            "MINI_APP_URL",
            "MINI_APP_AUTH_MAX_AGE_SECONDS",
            "MINI_APP_STATIC_DIR",
        ):
            with self.subTest(variable=name):
                self.assertNotIn(name, documented)

    def test_removed_modules_are_not_importable(self):
        import importlib.util

        for module in (
            "gamas_bot.mini_app",
            "gamas_bot.mini_app_store",
            "scripts.mini_app_wsgi",
            "scripts.mini_app_bench",
        ):
            with self.subTest(module=module):
                self.assertIsNone(importlib.util.find_spec(module))

    def test_removed_guides_are_not_linked(self):
        for page in (REPO_ROOT / "README.md", REPO_ROOT / "docs" / "README.md"):
            text = page.read_text(encoding="utf-8")
            for guide in ("MINIAPP_CPANEL.md", "MINIAPP_CLOUDFLARE.md", "MINIAPP_AUDIT.md"):
                with self.subTest(page=page.name, guide=guide):
                    self.assertNotIn(guide, text)
                    self.assertFalse((REPO_ROOT / "docs" / guide).exists())


class RemovedLeaderboardTests(unittest.TestCase):
    """The leaderboard and unused Studio revision table are gone."""

    def test_leaderboard_ui_and_db_symbols_are_absent(self):
        from gamas_bot import bot, bot_learning, bot_ui, db_core, db_learning, texts

        for name in (
            "BTN_LEADERBOARD",
            "BTN_LEADERBOARD_LEGACY",
            "BTN_ADMIN_TOP_USERS",
            "INVALID_GIFT",
            "LEADERBOARD_EMPTY_RAW_ONLY",
            "leaderboard_empty",
        ):
            with self.subTest(module="texts", name=name):
                self.assertFalse(hasattr(texts, name))
        for name in ("LEADERBOARD_EMPTY", "LEADERBOARD_FALLBACK_NAME"):
            with self.subTest(module="bot_ui", name=name):
                self.assertFalse(hasattr(bot_ui, name))
                self.assertFalse(hasattr(bot, name))
        for name in (
            "_show_leaderboard",
            "_admin_board",
            "_admin_gift_pick",
            "_admin_gift_confirm",
            "_gift_plan",
            "_admin_gift_execute",
        ):
            with self.subTest(module="bot_learning", name=name):
                self.assertFalse(hasattr(bot_learning.LearningWorkflowMixin, name))
        for name in ("leaderboard_top", "leaderboard_rank", "leaderboard_admin_top"):
            with self.subTest(module="db_learning", name=name):
                self.assertFalse(hasattr(db_learning.LearningRepositoryMixin, name))
        self.assertNotIn("booklet_revisions", db_core.APPLICATION_TABLES)
        self.assertNotIn("quiz_point_events", db_core.APPLICATION_TABLES)


class VersionConsistencyTests(unittest.TestCase):
    def test_package_version_matches_pyproject(self):
        import tomllib

        import gamas_bot

        data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(gamas_bot.__version__, data["project"]["version"])


if __name__ == "__main__":
    unittest.main()
