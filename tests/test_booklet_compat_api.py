"""The compatibility contract of the booklet package.

The refactor moved code out of :mod:`gamas_bot.notes` and
:mod:`gamas_bot.notes_evidence` into :mod:`gamas_bot.booklet`. Every name the
old modules exported must still be importable from the old module, and it must
be the *same object* -- not a copy. A caller that patched
``gamas_bot.notes.StructuredNotes`` must still affect the pipeline.

This suite locks that contract so a future split cannot break it silently.
"""

from __future__ import annotations

import importlib

import pytest

#: Every name ``gamas_bot.notes`` exported before the refactor and that other
#: modules or tests import from it.
NOTES_PUBLIC = (
    # the booklet data model
    "StructuredNotes",
    "NoteSection",
    "NoteTable",
    "NoteDefinition",
    "PracticalTip",
    "NoteCallout",
    "GlossaryEntry",
    "PracticeQuestion",
    "MergeConflict",
    "RepairIssue",
    "FailedSection",
    "SectionCheckpoint",
    "SectionWriter",
    "SectionGenerationError",
    # errors
    "StructuringError",
    "NoteQualityError",
    # quality states
    "QUALITY_VERIFIED",
    "QUALITY_REPAIRED",
    "QUALITY_DEGRADED",
    "QUALITY_RECOVERED",
    # the pipeline stages
    "structure_document",
    "structure_transcript",
    "structure_presentation",
    "generate_section",
    "merge_structured_notes",
    "gate_notes",
    "notes_need_repair",
    "safety_failure",
    "acceptance_failure",
    "booklet_output_violations",
    "structurally_valid_booklet",
    "enforce_final_acceptance",
    "ensure_structured_booklet",
    "deterministic_fallback_notes",
    "is_usable_transcript",
    "instructional_source_text",
    "find_coverage_gaps",
    "assess_completeness",
    "meets_completeness_threshold",
    "build_fill_document",
    "fill_coverage_gaps",
    "build_repair_issues",
    "build_repair_document",
    "scrub_unsupported_content",
    "scrub_fabricated_numbers",
    "repair_improves",
    "effective_chunk_chars",
    "effective_compile_max_chars",
    "booklet_needs_compile",
    "compile_will_run",
    "compile_skip_reason",
    "synthesize_booklet",
    "build_presentation_document",
    "split_presentation_document",
    "build_context",
    "context_block_for",
    "notes_response_schema",
    "booklet_skeleton",
    "CompletenessReport",
    "LectureContext",
    # limits and prompts
    "MAX_TEXT_CHARS",
    "MAX_TITLE_CHARS",
    "TABLE_CELL_MAX_CHARS",
    "MAX_PRACTICAL_TIPS",
    "MAX_NOTE_CHUNKS",
    "MAX_CONTEXT_SPLITS",
    "COMPILE_HARD_MAX_CHARS",
    "COMPILE_MIN_NOTES_CHARS",
    "EDIT_MESSAGE_RESERVE_CHARS",
    "FINAL_SENTENCE_COVERAGE_FLOOR",
    "FORBIDDEN_BOOKLET_METADATA_FIELDS",
)

#: Every name ``gamas_bot.notes_evidence`` exported before the refactor.
EVIDENCE_PUBLIC = (
    "Signal",
    "SignalOccurrence",
    "SignalAudit",
    "TableVerdict",
    "CoverageReport",
    "SourceEvidenceIndex",
    "NoteQualityReport",
    "ClaimEvidence",
    "UNIT_ALIASES",
    "STANDARD_EQUIVALENTS",
    "MIN_CLAIM_SUPPORT",
    "MIN_CLAIM_WORDS",
    "MIN_TIP_BASIS_WORDS",
    "MAX_TIP_CHARS",
    "NUMBER_COVERAGE_FLOORS",
    "TERM_COVERAGE_FLOORS",
    "units_compatible",
    "extract_signals",
    "extract_number_occurrences",
    "extract_number_word_values",
    "extract_term_occurrences",
    "mask_structural",
    "build_source_index",
    "audit_notes",
    "evidence_windows",
    "coverage_thresholds",
    "sentence_coverage",
    "classify_claim_risk",
    "prose_claim_evidence",
    "content_words",
    "split_sentences",
    "validate_table",
    "validate_tip",
    "advice_sentences",
)


class TestNotesCompat:
    @pytest.mark.parametrize("name", NOTES_PUBLIC)
    def test_the_name_is_still_importable_from_notes(self, name: str) -> None:
        module = importlib.import_module("gamas_bot.notes")
        assert hasattr(module, name), f"gamas_bot.notes lost {name}"

    def test_the_model_is_the_same_object_as_in_the_booklet_package(self) -> None:
        from gamas_bot import notes
        from gamas_bot.booklet import models

        assert notes.StructuredNotes is models.StructuredNotes
        assert notes.NoteSection is models.NoteSection
        assert notes.NoteQualityError is models.NoteQualityError

    def test_the_stages_are_the_same_objects_as_in_the_booklet_package(self) -> None:
        from gamas_bot import notes
        from gamas_bot.booklet import fallback, gate, merge

        assert notes.merge_structured_notes is merge.merge_structured_notes
        assert notes.gate_notes is gate.gate_notes
        assert notes.enforce_final_acceptance is gate.enforce_final_acceptance
        assert notes.deterministic_fallback_notes is fallback.deterministic_fallback_notes
        assert notes.is_usable_transcript is fallback.is_usable_transcript

    def test_the_prompt_surface_is_untouched(self) -> None:
        from gamas_bot import notes

        for name in ("COMPILE_SYSTEM_PROMPT", "COVERAGE_FILL_SYSTEM_PROMPT",
                     "PRESENTATION_PROMPT", "MODE_RULES", "REQUIRED_SKELETON_BLOCKS",
                     "CONTEXT_DIGEST_MAX_CHARS", "CONTEXT_HEAD_CHARS",
                     "NEIGHBOUR_CONTEXT_CHARS", "section_writer_system_prompt",
                     "synthesis_system_prompt"):
            assert hasattr(notes, name), f"gamas_bot.notes lost {name}"


class TestEvidenceCompat:
    @pytest.mark.parametrize("name", EVIDENCE_PUBLIC)
    def test_the_name_is_still_importable_from_notes_evidence(self, name: str) -> None:
        module = importlib.import_module("gamas_bot.notes_evidence")
        assert hasattr(module, name), f"gamas_bot.notes_evidence lost {name}"

    def test_the_evidence_names_are_the_same_objects(self) -> None:
        from gamas_bot import notes_evidence
        from gamas_bot.booklet import evidence

        assert notes_evidence.audit_notes is evidence.audit_notes
        assert notes_evidence.build_source_index is evidence.build_source_index
        assert notes_evidence.NoteQualityReport is evidence.NoteQualityReport
        assert notes_evidence.extract_signals is evidence.extract_signals


class TestBookletPackageSurface:
    def test_the_documented_entry_points_resolve(self) -> None:
        import gamas_bot.booklet as booklet

        for name in (
            "generate",
            "diagnose",
            "iterative_repair",
            "require_full_coverage",
            "build_coverage",
            "assert_full_coverage",
            "find_gaps",
            "SourceCoverageError",
            "classify_limit",
            "build_outline_plan",
            "build_coverage_map",
        ):
            assert hasattr(booklet, name), f"gamas_bot.booklet lost {name}"

    def test_importing_the_package_does_not_import_the_notes_module(self) -> None:
        """The package must stay import-light: no import cycle through notes."""
        import subprocess
        import sys

        code = (
            "import sys; import gamas_bot.booklet; "
            "assert 'gamas_bot.notes' not in sys.modules, 'notes was imported eagerly'"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
