"""The need: every development worker works test-first, whatever the WorkItem
declares, and no line of logic exists without a test that requires it."""

from __future__ import annotations

import pytest

from orchestrator.mvp_manager import _build_dev_b_instructions, _build_dev_instructions
from orchestrator.project_state import WorkItem, WorkItemStatus


def _work_item(scope: str | None = None) -> WorkItem:
    return WorkItem(
        work_item_id="WI-1", mvp_id="MVP-1", title="Reject an empty name", required_capabilities=(),
        dependencies=(), acceptance_criteria=("an empty name is refused",), status=WorkItemStatus.READY,
        instruction_scope=scope,
    )


def _dev_a(scope: str | None = None) -> str:
    return _build_dev_instructions(_work_item(scope), resume_context=None)


def _dev_fix(scope: str | None = None) -> str:
    return _build_dev_instructions(_work_item(scope), resume_context="QA findings: x", triage="Diagnosis method")


def _dev_b(scope: str | None = None) -> str:
    return _build_dev_b_instructions(_work_item(scope), dev_a_worker_id="alice")


_CYCLE = (
    "write one test that states one part of the need",
    "see it fail for the expected reason (not compiling is failing)",
    "write just enough code to pass it",
    "see it and the other tests pass",
    "refactor without changing behavior",
    "Repeat, one test at a time",
)


@pytest.mark.parametrize("prompt", [_dev_a, _dev_fix, _dev_b], ids=["dev_a", "dev_fix", "dev_b"])
def test_a_need_is_framed_in_a_failing_test_before_any_code(prompt) -> None:
    text = prompt()
    assert [step for step in _CYCLE if step not in text] == []
    assert sorted(_CYCLE, key=text.index) == list(_CYCLE)


@pytest.mark.parametrize("prompt", [_dev_a, _dev_fix], ids=["dev_a", "dev_fix"])
def test_nothing_tells_a_developer_to_code_first(prompt) -> None:
    assert "Implement the criteria, run relevant tests" not in prompt()


@pytest.mark.parametrize("prompt", [_dev_a, _dev_fix, _dev_b], ids=["dev_a", "dev_fix", "dev_b"])
def test_no_line_of_logic_without_a_test_that_requires_it(prompt) -> None:
    assert "No line of logic without a test that requires it" in prompt()


@pytest.mark.parametrize("prompt", [_dev_a, _dev_fix, _dev_b], ids=["dev_a", "dev_fix", "dev_b"])
def test_one_worker_does_it_alone_without_stopping(prompt) -> None:
    text = prompt()
    assert "This is mandatory solo work: chain the cycles yourself, without stopping" in text
    assert "never hand over a step to another worker or to QA" in text


@pytest.mark.parametrize("prompt", [_dev_a, _dev_fix, _dev_b], ids=["dev_a", "dev_fix", "dev_b"])
def test_the_rule_is_about_logic_not_about_the_user_interface(prompt) -> None:
    text = prompt()
    assert "Work test-first on functional logic (functions, methods, rules)" in text
    assert "User interface, text, documentation and configuration are outside this rule" in text


def test_the_reviewer_checks_that_each_behavior_is_required_by_a_test() -> None:
    assert "would fail without the code it covers" in _dev_b()


@pytest.mark.parametrize("scope", [None, "backend", "frontend"])
@pytest.mark.parametrize("prompt", [_dev_a, _dev_fix, _dev_b], ids=["dev_a", "dev_fix", "dev_b"])
def test_native_prompts_require_independent_tests_and_cleanup(prompt, scope: str | None) -> None:
    text = prompt(scope)
    assert "pass alone, in the suite, and in a different order" in text
    assert "Set up each test's own state and share no mutable state across tests" in text
    assert "Register cleanup immediately" in text
    assert "database, file, stream, timer or process" in text
    assert "changing global state" in text
    assert "even if setup or the test fails" in text
    assert "Bound every wait and avoid arbitrary sleeps" in text
    assert "Reuse the project's test helpers" in text


def test_reviewer_checks_and_fixes_test_hygiene_with_protected_test_approval() -> None:
    text = _dev_b()
    assert "Check the tests in the diff against these rules and fix confirmed defects" in text
    assert "Change a protected test only with the required approval" in text


def test_dev_b_has_two_steps_code_review_then_product_review() -> None:
    text = _dev_b()
    assert "Two steps in the same execution:" in text
    split = text.index("2. Product review:")
    assert text.index("1. Code review:") < split
    assert "committed diff and associated code/tests" in text[:split]
    assert "real entry points" in text[split:]
    assert "Verify each acceptance criterion, the errors and the regressions on what changed and what depends on it" in text[split:]
    assert "Fix proven defects in TDD." in text[split:]


def test_dev_b_reports_result_per_criterion() -> None:
    text = _dev_b()
    assert "result per criterion" in text
    assert "verified, fixed, or not verified with the reason" in text
    assert "An unverified criterion is never presented as compliant" in text


def test_dev_b_signals_unfixable_defect_by_failure_event() -> None:
    text = _dev_b()
    assert "A defect you cannot fix is signaled by the existing failure event" in text
    assert 'ralph emit "work.failed" "<short reason>"' in text
