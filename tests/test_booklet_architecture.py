"""The booklet package is the single canonical implementation.

Before consolidation the same generation pipeline lived in two places: the
``gamas_bot/booklet/`` package and four top-level ``booklet_*`` modules (plus
``note_planning.py``). These tests lock the resulting architecture:

* the legacy module names still import, and are the *same module object* as
  their canonical home (so monkeypatch seams keep working);
* the actionable repair policy is canonical and the call budget has one owner;
* the package stays import-light (no ``gamas_bot.notes`` / ``gamas_bot.llm``).
"""

from __future__ import annotations

import importlib
import subprocess
import sys

import pytest

#: legacy module name -> canonical module name.
LEGACY_ALIASES = {
    "gamas_bot.booklet_outline": "gamas_bot.booklet.outline",
    "gamas_bot.booklet_synthesis": "gamas_bot.booklet.synthesis",
    "gamas_bot.booklet_verification": "gamas_bot.booklet.verification",
    "gamas_bot.booklet_telemetry": "gamas_bot.booklet.telemetry",
    "gamas_bot.note_planning": "gamas_bot.booklet.planning",
}


@pytest.mark.parametrize(("legacy", "canonical"), sorted(LEGACY_ALIASES.items()))
def test_legacy_module_aliases_the_canonical_module(legacy: str, canonical: str) -> None:
    assert importlib.import_module(legacy) is importlib.import_module(canonical)


def test_every_legacy_public_name_is_available_from_the_canonical_module() -> None:
    for legacy, canonical in LEGACY_ALIASES.items():
        legacy_module = importlib.import_module(legacy)
        canonical_module = importlib.import_module(canonical)
        missing = [
            name
            for name in vars(canonical_module)
            if not name.startswith("__") and not hasattr(legacy_module, name)
        ]
        assert not missing, f"{legacy} lost {missing}"


def test_repair_policy_has_one_authoritative_budget() -> None:
    from gamas_bot.booklet import repair, verification
    from gamas_bot.config import DEFAULT_NOTE_REPAIR_BUDGET, MAX_NOTE_REPAIR_BUDGET

    assert verification.REPAIRABLE_ISSUE_CODES is repair.REPAIRABLE_ISSUE_CODES
    assert verification._REPAIRABLE is repair.REPAIRABLE_ISSUE_CODES
    assert 0 < DEFAULT_NOTE_REPAIR_BUDGET <= MAX_NOTE_REPAIR_BUDGET == 8
    assert verification.repair_budget_for_booklet(4, 1, 1) == 1
    assert verification.repair_budget_for_booklet(4, 6, 3) == 3
    assert verification.repair_budget_for_booklet(4, 1000, 1000) == 4
    assert verification.repair_budget_for_booklet(0, 1000, 1000) == 0


def test_the_pipeline_entry_point_is_the_only_orchestration_boundary() -> None:
    from gamas_bot.booklet.pipeline import FinalizedBooklet, finalize, generate

    assert callable(generate)
    assert callable(finalize)
    assert FinalizedBooklet.__name__ == "FinalizedBooklet"
    # The legacy names resolve to the same implementation, not a second stack.
    from gamas_bot.booklet.outline import generate_global_outline
    from gamas_bot.booklet.synthesis import synthesize_booklet
    from gamas_bot.booklet.verification import verify_and_repair, verify_booklet

    assert callable(generate_global_outline)
    assert callable(synthesize_booklet)
    assert callable(verify_booklet)
    assert callable(verify_and_repair)


def test_the_job_layer_delegates_finalization_to_the_pipeline() -> None:
    import gamas_bot.bot_jobs as bot_jobs
    from gamas_bot.booklet import pipeline

    assert bot_jobs.finalize_booklet is pipeline.finalize
    # Generation/verification decisions must not be re-implemented in the job
    # layer: these names now live behind the pipeline's finalization boundary.
    for name in (
        "enforce_final_acceptance",
        "gate_notes",
        "structurally_valid_booklet",
        "ensure_structured_booklet",
    ):
        assert not hasattr(bot_jobs, name), f"bot_jobs still imports {name}"


def test_importing_the_package_does_not_import_notes_or_the_llm_client() -> None:
    code = (
        "import sys; import gamas_bot.booklet; "
        "assert 'gamas_bot.notes' not in sys.modules, 'notes was imported eagerly'; "
        "assert 'gamas_bot.llm' not in sys.modules, 'llm was imported eagerly'"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_historical_patch_seams_still_reach_the_canonical_module() -> None:
    """Patching a legacy path must change what the canonical code calls."""
    from unittest.mock import patch

    from gamas_bot.booklet import outline, telemetry

    with patch("gamas_bot.booklet_outline.complete_json", return_value="patched") as patched:
        assert outline.complete_json is patched
    with patch("gamas_bot.booklet_telemetry.current_telemetry", return_value="patched"):
        assert telemetry.current_telemetry() == "patched"
