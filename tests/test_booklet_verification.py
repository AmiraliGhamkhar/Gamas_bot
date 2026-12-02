"""Offline contract tests for the verifier and its single bounded repair pass."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from unittest.mock import patch

import pytest

from gamas_bot import notes as n
from gamas_bot.booklet_verification import (
    VerificationIssue, VerificationReport, verify_and_repair, verify_booklet, with_report,
)
from gamas_bot.document_model import NormalizedDocument, plan_from_document
from gamas_bot.llm import LLMOutputBudgetError
from tests.support import make_settings


FIRST = "طول نمونه در آزمایش برابر 75 mm است."
SECOND = "جهت تابش از سطح بیرونی نمونه تغییر می‌کند."
DATE = "تاریخ ثبت نتیجه 2024-05-17 است."


def artifact(*facts: str):
    document = NormalizedDocument.from_source_text("\n\n".join(f"# عنوان درس {chr(97 + i)}\n{fact}"
                                                                 for i, fact in enumerate(facts)))
    plan = plan_from_document(document)
    assert len(plan.topics) == len(facts)
    sections = tuple(n.NoteSection(topic.title, paragraphs=(fact,), topic_id=topic.id,
                                   parent_topic_id=topic.parent_id, section_id=f"node-{i + 1}",
                                   source_block_ids=topic.unit_ids)
                     for i, (fact, topic) in enumerate(zip(facts, plan.topics, strict=True)))
    notes = n.StructuredNotes(title="آزمایش ویژگی نمونه", sections=sections, final_review=(facts[-1],))
    return document, plan, notes


@pytest.mark.parametrize("code", ["missing_number", "missing_date", "missing_topic"])
def test_high_coverage_findings_are_not_marked_verified_in_direct_mode(code):
    _, _, notes = artifact(FIRST)
    issue = VerificationIssue(code, "high", None, None, "missing evidence", [])
    report = VerificationReport(False, [issue], 0.5, 1.0, 1.0)
    for state in (n.QUALITY_VERIFIED, n.QUALITY_REPAIRED):
        result = with_report(replace(notes, quality_state=state), report, strict=False)
        assert result.quality_state == n.QUALITY_DEGRADED
        assert result.verification_report is not None and not result.verification_report.passed


def test_fully_valid_has_all_scores_and_does_not_require_a_provider():
    document, plan, notes = artifact(FIRST, SECOND)
    with patch.object(n, "complete_json", side_effect=AssertionError("no extra call for deterministic checks")):
        report = verify_booklet(notes, document, plan)
        delivered = asyncio.run(verify_and_repair(notes, document, plan, n.SectionWriter(
            make_settings(note_compile=False, note_strict_grounding=True), object(),
        )))
    assert report.passed
    assert report.issues == []
    assert (report.coverage_score, report.structural_score, report.evidence_score) == (1, 1, 1)
    assert delivered.verification_report.passed == report.passed
    assert delivered.verification_report.issues == report.issues
    assert delivered.verification_report.repair_budget == 1
    assert delivered.verification_report.repair_calls == 0
    assert delivered.verification_report.verification_calls == 0
    assert "verification_report" not in delivered.to_payload()


def test_topic_presence_does_not_hide_unreferenced_source_block():
    document = NormalizedDocument.from_source_text(
        "# Optics\nThe lens bends light.\n\nAnother observation describes the mirror."
    )
    plan = plan_from_document(document)
    assert len(plan.topics) == 1 and len(plan.topics[0].unit_ids) == 2
    first, second = plan.topics[0].unit_ids
    section = n.NoteSection("Optics", paragraphs=("The lens bends light.",), topic_id=plan.topics[0].id,
                            section_id="node-1", source_block_ids=(first,))
    notes = n.StructuredNotes(title="Optics", sections=(section,), final_review=("The lens bends light.",))
    report = verify_booklet(notes, document, plan, strict=False)
    missing = [issue for issue in report.issues if issue.code == "missing_source_block"]
    assert len(missing) == 1 and missing[0].source_references == [second]
    assert missing[0].topic_id == plan.topics[0].id
    assert with_report(notes, report, strict=False).quality_state == n.QUALITY_DEGRADED


def test_unreferenced_source_block_can_be_repaired_from_its_own_evidence():
    document = NormalizedDocument.from_source_text(
        "# Optics\nThe lens bends light.\n\nOptics describes how the mirror reflects visible light."
    )
    plan = plan_from_document(document)
    first, second = plan.topics[0].unit_ids
    section = n.NoteSection("Optics", paragraphs=("The lens bends light.",), topic_id=plan.topics[0].id,
                            section_id="node-1", source_block_ids=(first,))
    notes = n.StructuredNotes(title="Optics", sections=(section,), final_review=("The lens bends light.",))
    requests = []

    async def provider(_session, _settings, *, task, user, **_kwargs):
        assert task == "BOOKLET_REPAIR"
        request = json.loads(user)
        requests.append(request)
        return {"sections": [{"heading": "Optics", "paragraphs": ["Optics describes how the mirror reflects visible light."]}]}

    writer = n.SectionWriter(make_settings(note_strict_grounding=False, note_completeness_fill=True,
                                           note_repair_budget=1), object())
    with patch.object(n, "complete_json", side_effect=provider):
        result = asyncio.run(verify_and_repair(notes, document, plan, writer))
    assert len(requests) == 1
    assert requests[0]["source_references"] == [second]
    assert "Optics describes how the mirror reflects visible light." in requests[0]["source_evidence"]
    assert any(second in section.source_block_ids for section in result.sections)
    assert result.verification_report is not None
    assert result.verification_report.repair_calls == 1
    assert "missing_source_block" not in {issue.code for issue in result.verification_report.issues}


def test_missing_topic_blank_content_duplicate_and_broken_ref_report_exact_node():
    document, plan, notes = artifact(FIRST, SECOND, DATE)
    first, _, third = notes.sections
    duplicate = replace(first, section_id="duplicate-node")
    draft = replace(notes, sections=(first, duplicate, replace(third, heading="", paragraphs=("",),
                                                               source_block_ids=("missing-block",))))
    report = verify_booklet(draft, document, plan)
    assert not report.passed
    by_code = {(item.code, item.section_id): item for item in report.issues}
    assert ("duplicate_section", "duplicate-node") in by_code
    assert ("empty_heading", "node-3") in by_code
    assert ("empty_section", "node-3") in by_code
    assert ("empty_field", "node-3") in by_code
    assert ("broken_reference", "node-3") in by_code
    missing = {item.topic_id for item in report.issues if item.code == "missing_topic"}
    assert missing == {plan.topics[1].id, plan.topics[2].id}
    assert by_code[("broken_reference", "node-3")].source_references == list(plan.topics[2].unit_ids)
    assert report.coverage_score < 1 and report.structural_score < 1


@pytest.mark.parametrize(("statement", "issue_code"), [
    ("طول نمونه در آزمایش برابر 99 mm است.", "number_mismatch"),
    ("طول نمونه در آزمایش برابر 75 cm است.", "unit_mismatch"),
    ("طول نمونه در آزمایش برابر 75 است.", "unit_mismatch"),
    ("تاریخ ثبت نتیجه 2024-07-17 است.", "date_mismatch"),
    ("پرندگان مهاجر مسیر طولانی زمستان را بر فراز اقیانوس طی کردند.", "unsupported_claim"),
])
def test_source_evidence_mismatches_are_local(statement, issue_code):
    document, plan, notes = artifact(FIRST if issue_code != "date_mismatch" else DATE, SECOND)
    first, second = notes.sections
    draft = replace(notes, sections=(replace(first, paragraphs=(statement,)), second))
    report = verify_booklet(draft, document, plan)
    assert not report.passed and report.evidence_score < 1
    issue = next(item for item in report.issues if item.code == issue_code)
    assert issue.section_id == first.section_id
    assert issue.topic_id == first.topic_id
    assert issue.severity == "critical"
    assert issue.source_references == list(first.source_block_ids)


def test_numbers_present_elsewhere_do_not_back_a_swapped_value():
    source = "ارتفاع نمونهٔ اول 35 mm است. ارتفاع نمونهٔ دوم 55 mm است."
    document, plan, notes = artifact(source)
    draft = replace(notes, sections=(replace(notes.sections[0], paragraphs=("ارتفاع نمونهٔ اول 55 mm است.",)),))
    report = verify_booklet(draft, document, plan)
    assert any(issue.code == "number_mismatch" for issue in report.issues)


def test_missing_dimensions_and_inconsistent_terminology_are_separate():
    definition = "پراش عبارت است از تغییر مسیر موج در لبهٔ مانع."
    document, plan, notes = artifact(definition)
    first = replace(notes.sections[0], paragraphs=("مسیر موج در لبهٔ مانع بررسی شد.",))
    report = verify_booklet(replace(notes, sections=(first,)), document, plan)
    assert any(i.code == "missing_dimension" and "definitions" in i.description for i in report.issues)
    first = replace(first, definitions=(n.NoteDefinition("پراش", definition, "diffraction"),
                                        n.NoteDefinition("پراش", definition, "dispersion")))
    report = verify_booklet(replace(notes, sections=(first,)), document, plan)
    assert any(i.code == "terminology_inconsistency" for i in report.issues)


@pytest.mark.parametrize("success", [True, False])
def test_single_section_repair_success_or_lossless_local_failure(success):
    preserve = "خط‌کش آزمایش روی میز قرار دارد."
    document, plan, notes = artifact(FIRST + " " + preserve, SECOND)
    first, second = notes.sections
    wrong = "طول نمونه در آزمایش برابر 99 mm است."
    draft = replace(notes, sections=(replace(first, paragraphs=(wrong, preserve)), second))
    calls = []

    async def complete(_session, _settings, *, task, user, **kwargs):
        calls.append(task)
        assert task == "BOOKLET_REPAIR"  # mismatch is deterministic
        assert kwargs["strict_json"] and kwargs["adaptive_capacity"]
        request = json.loads(user)
        assert request["target"]["section_id"] == "node-1"
        assert request["section"]["paragraphs"] == [wrong, preserve]
        assert FIRST in request["source_evidence"]
        assert SECOND not in user and "node-2" not in user
        assert request["source_references"] == list(first.source_block_ids)
        assert any(item["code"] == "number_mismatch" and item["expected_correction"] for item in request["issues"])
        assert request["preserve"]
        if not success:
            raise LLMOutputBudgetError("synthetic truncated result")
        return {"sections": [{"heading": first.heading, "paragraphs": [FIRST, preserve]}]}

    with patch.object(n, "complete_json", complete):
        result = asyncio.run(verify_and_repair(draft, document, plan, n.SectionWriter(
            make_settings(note_compile=False, note_strict_grounding=True), object(),
        )))
    assert calls == ["BOOKLET_REPAIR"]
    assert result.sections[1] == second
    assert result.sections[1].source_block_ids == second.source_block_ids
    assert result.sections[0].section_id == first.section_id
    assert result.verification_report is not None and result.verification_report.passed is success
    if success:
        assert result.sections[0].paragraphs == (FIRST, preserve)
        assert result.quality_state == n.QUALITY_REPAIRED
    else:
        assert result.sections[0].paragraphs == (preserve,)
        assert any(issue.code == "removed_unverified_content" for issue in result.verification_report.issues)
        assert result.quality_state == n.QUALITY_DEGRADED


def test_cap_is_total_not_per_issue_or_per_pass_and_retains_other_nodes():
    facts = tuple(f"ارتفاع نمونهٔ آزمایشی در این گزارش برابر {50 + i} mm است." for i in range(6))
    document, plan, notes = artifact(*facts)
    draft = replace(notes, sections=tuple(replace(item, paragraphs=("ارتفاع نمونه در گزارش بیان شد.",))
                                          for item in notes.sections))
    calls = []

    async def complete(_session, _settings, *, task, user, **kwargs):
        assert task == "BOOKLET_REPAIR"
        data = json.loads(user)
        calls.append(data["target"]["section_id"])
        return {"sections": [data["section"], data["section"]]}  # malformed two-node edit

    settings = make_settings(note_compile=False, note_strict_grounding=True, note_repair_budget=3)
    with patch.object(n, "complete_json", complete):
        retained = asyncio.run(verify_and_repair(draft, document, plan, n.SectionWriter(settings, object())))
    assert calls == ["node-1", "node-2", "node-3"]
    assert len(calls) == settings.note_repair_budget
    assert not retained.verification_report.passed
    assert retained.sections == draft.sections


def test_size_scaled_budget_is_bounded_and_visits_each_node_at_most_once():
    facts = tuple(f"ارتفاع نمونهٔ آزمایشی برابر {50 + i} mm است." for i in range(6))
    document, plan, notes = artifact(*facts)
    draft = replace(notes, sections=tuple(replace(item, paragraphs=("ارتفاع نمونه بررسی شد.",))
                                          for item in notes.sections))
    calls = []

    async def provider(_session, _settings, *, task, user, **_kwargs):
        assert task == "BOOKLET_REPAIR"
        data = json.loads(user)
        calls.append(data["target"]["section_id"])
        return {"sections": [data["section"], data["section"]]}  # safely rejected

    writer = n.SectionWriter(make_settings(note_strict_grounding=True, note_repair_budget=8), object())
    with patch.object(n, "complete_json", side_effect=provider):
        retained = asyncio.run(verify_and_repair(draft, document, plan, writer))
    assert calls == [f"node-{i}" for i in range(1, 4)]
    assert retained.verification_report.repair_calls == 3
    assert retained.verification_report.repair_budget == 3
    assert retained.verification_report.repair_budget_exhausted
    assert len(retained.verification_report.repair_attempts) == 3
    assert retained.verification_report is not None and not retained.verification_report.passed


def test_semantic_verification_timeout_remains_unverified_and_not_passed():
    source = "دارو فقط همراه غذا مصرف شود تا از عارضه گوارشی جلوگیری شود."
    document, plan, notes = artifact(source, SECOND)
    assertion = "برای جلوگیری از عارضه گوارشی دارو باید فقط با غذا مصرف شود."
    draft = replace(notes, sections=(replace(notes.sections[0], paragraphs=(assertion,)), notes.sections[1]))
    calls = []

    async def timeout(_session, _settings, *, task, **_kwargs):
        calls.append(task)
        raise TimeoutError("synthetic verifier timeout")

    settings = make_settings(note_compile=False, note_strict_grounding=True)
    with patch.object(n, "complete_json", timeout):
        result = asyncio.run(verify_and_repair(draft, document, plan, n.SectionWriter(settings, object())))

    assert calls == ["BOOKLET_VERIFY"]
    assert result.verification_report is not None
    assert not result.verification_report.passed
    assert "semantic_unverified" in {issue.code for issue in result.verification_report.issues}
    assert result.verification_report.verification_calls == 1
    assert result.verification_report.repair_calls == 0


def test_semantic_verification_checks_only_ambiguous_assertion_and_reuses_verdict():
    source = "دارو فقط همراه غذا مصرف شود تا از عارضه گوارشی جلوگیری شود."
    document, plan, notes = artifact(source, SECOND)
    assertion = "برای جلوگیری از عارضه گوارشی دارو باید فقط با غذا مصرف شود."
    draft = replace(notes, sections=(replace(notes.sections[0], paragraphs=(assertion,)), notes.sections[1]))
    calls = []

    async def complete(_session, _settings, *, task, user, **kwargs):
        calls.append(task)
        assert task == "BOOKLET_VERIFY"
        claims = json.loads(user)["claims"]
        assert len(claims) == 1 and claims[0]["assertion"] == assertion and claims[0]["evidence"] == source
        return {"verdicts": [{"id": claims[0]["id"], "verdict": "supported"}]}

    settings = make_settings(note_compile=False, note_strict_grounding=True)
    with patch.object(n, "complete_json", complete):
        result = asyncio.run(verify_and_repair(draft, document, plan, n.SectionWriter(settings, object())))
    assert calls == ["BOOKLET_VERIFY"]
    assert result.verification_report.passed
    assert result.verification_report.verification_calls == 1
    assert result.verification_report.repair_calls == 0


def test_missing_topic_can_be_restored_without_sending_unrelated_sections():
    document, plan, notes = artifact(FIRST, SECOND, DATE)
    first, _, third = notes.sections
    draft = replace(notes, sections=(first, third))
    calls = []

    async def complete(_session, _settings, *, task, user, **kwargs):
        assert task == "BOOKLET_REPAIR"
        data = json.loads(user)
        assert data["target"]["topic_id"] == plan.topics[1].id and data["section"] is None
        assert FIRST not in user and DATE not in user and SECOND in data["source_evidence"]
        calls.append(data["target"]["topic_id"])
        return {"sections": [{"heading": plan.topics[1].title, "paragraphs": [SECOND]}]}

    with patch.object(n, "complete_json", complete):
        result = asyncio.run(verify_and_repair(draft, document, plan, n.SectionWriter(
            make_settings(note_compile=False, note_strict_grounding=True), object(),
        )))
    assert calls == [plan.topics[1].id]
    assert result.verification_report.passed
    assert result.sections[0] == first and result.sections[2] == third
    assert result.sections[1].source_block_ids == plan.topics[1].unit_ids


def test_over_budget_node_is_never_truncated_or_resent():
    document, plan, notes = artifact(FIRST, SECOND)
    draft = replace(notes, sections=(replace(notes.sections[0], paragraphs=("طول نمونه در گزارش مشخص شد.",)),
                                     notes.sections[1]))
    with patch.object(n, "complete_json", side_effect=AssertionError("complete node request cannot fit")):
        retained = asyncio.run(verify_and_repair(draft, document, plan, n.SectionWriter(
            make_settings(note_compile=False, note_strict_grounding=True, note_compile_max_chars=30), object(),
        )))
    assert retained.sections == draft.sections
    assert any(issue.code == "missing_number" for issue in retained.verification_report.issues)


def test_signed_measurement_error_is_deterministic():
    source = "اختلاف ثبت‌شده در این آزمایش −7 mm است."
    document, plan, notes = artifact(source)
    draft = replace(notes, sections=(replace(notes.sections[0], paragraphs=(source.replace("−7", "+7"),)),))
    report = verify_booklet(draft, document, plan)
    assert any(issue.code == "number_mismatch" for issue in report.issues)
    assert not any(issue.code == "semantic_unverified" for issue in report.issues)


def test_same_numeric_context_with_an_equivalent_unit_spelling_needs_no_llm():
    document, plan, notes = artifact(FIRST)
    draft = replace(notes, sections=(replace(notes.sections[0], paragraphs=(FIRST.replace("mm", "میلی‌متر"),)),))
    report = verify_booklet(draft, document, plan)
    assert report.passed


def test_direct_mode_withholds_unsupported_measurement_in_summary_only():
    document, plan, notes = artifact(FIRST, SECOND)
    draft = replace(notes, summary="طول نمونه در آزمایش برابر 999 mm است.")
    settings = make_settings(note_compile=False, note_strict_grounding=False)
    with patch.object(n, "complete_json", side_effect=AssertionError("deterministic local cleanup")):
        result = asyncio.run(verify_and_repair(draft, document, plan, n.SectionWriter(settings, object())))
    assert result.sections == notes.sections
    assert "999" not in result.to_json()
    assert not result.verification_report.passed


def test_exact_markdown_table_needs_no_semantic_request_but_swapped_rows_do():
    table_source = "| نمونه | جرم |\n| --- | --- |\n| خاک خشک | 125 g |\n| خاک مرطوب | 180 g |"
    doc, plan, draft = artifact(table_source)
    section = replace(draft.sections[0], paragraphs=(), table=n.NoteTable(
        ["نمونه", "جرم"], [["خاک خشک", "125 g"], ["خاک مرطوب", "180 g"]],
    ))
    exact = replace(draft, sections=(section,))
    with patch.object(n, "complete_json", side_effect=AssertionError("verbatim table must not be sent to a model")):
        verified = asyncio.run(verify_and_repair(exact, doc, plan, n.SectionWriter(
            make_settings(note_compile=False, note_strict_grounding=True), object(),
        )))
    assert verified.verification_report.passed
    swapped_table = n.NoteTable(["نمونه", "جرم"], [["خاک خشک", "180 g"], ["خاک مرطوب", "125 g"]])
    swapped = verify_booklet(replace(draft, sections=(replace(section, table=swapped_table),)), doc, plan)
    assert not swapped.passed
    assert any(issue.code in {"semantic_unverified", "number_mismatch"} for issue in swapped.issues)


def test_closest_sentence_index_is_identical_to_the_linear_scan():
    """The indexed scan must pick the same excerpt as the original max() scan.

    `_section_evidence` used to re-tokenize every source sentence for every
    claim (quadratic work on a long booklet). The index folds each sentence once;
    ties still resolve to the first candidate, so findings and excerpts do not
    change.
    """
    from gamas_bot.booklet_verification import _closest, _SentenceIndex
    from gamas_bot.notes_evidence import content_words

    sentences = ("طول نمونه 75 mm است.", "جهت تابش تغییر می‌کند.", "طول نمونه در آزمایش ثبت شد.")
    for assertion in ("طول نمونه 75 mm است.", "جهت تابش به سطح بیرونی وابسته است.", "", "هیچ"):
        expected = max(sentences, key=lambda text: len(content_words(assertion) & content_words(text)), default="")
        expected = expected if content_words(assertion) & content_words(expected) else ""
        assert _SentenceIndex(sentences).closest(assertion) == expected == _closest(assertion, sentences)
    assert _closest("طول", ()) == ""



def test_sections_sharing_one_scope_share_one_analysis_and_keep_their_findings():
    """Neighbours of one source span reuse its analysis without losing findings.

    A cited section can resolve to a scope shared with its neighbours. The memo
    is per `_inspect` call and must never merge two sections' findings; this
    fixture keeps the per-section report (exact code and section) unchanged.
    """
    from gamas_bot import booklet_verification as verification

    document = NormalizedDocument.from_source_text("در آزمایش جرم خاک برابر 125 g و دما 25 C ثبت شد.")
    plan = plan_from_document(document)
    topic = plan.topics[0]
    ref = topic.unit_ids[0]
    sections = tuple(
        n.NoteSection("آزمایش", paragraphs=(claim,), topic_id=topic.id,
                      source_block_ids=(ref,), section_id=f"n{index}")
        for index, claim in enumerate(("جرم خاک 125 g بود.", "جرم خاک 999 g بود."))
    )
    draft = n.StructuredNotes(title="آزمایش خاک", sections=sections)
    calls: list[str] = []
    original = verification._scope_facts

    def counting(text):
        calls.append(text)
        return original(text)

    with patch.object(verification, "_scope_facts", counting):
        report = verify_booklet(draft, document, plan, strict=True)
    codes = sorted((issue.code, issue.section_id) for issue in report.issues)
    assert ("number_mismatch", "n1") in codes
    assert not [item for item in codes if item[0] == "number_mismatch" and item[1] == "n0"]
    # Both sections cite the same span, so the analysis ran once for both.
    assert len(calls) == 1
