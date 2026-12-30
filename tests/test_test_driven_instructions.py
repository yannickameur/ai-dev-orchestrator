"""The need: every development worker works test-first, whatever the WorkItem
declares, and no line of logic exists without a test that requires it."""

from __future__ import annotations

import pytest

from orchestrator.mvp_manager import _build_dev_b_instructions, _build_dev_instructions
from orchestrator.project_state import WorkItem, WorkItemStatus


def _work_item() -> WorkItem:
    return WorkItem(
        work_item_id="WI-1", mvp_id="MVP-1", title="Reject an empty name", required_capabilities=(),
        dependencies=(), acceptance_criteria=("an empty name is refused",), status=WorkItemStatus.READY,
    )


def _dev_a() -> str:
    return _build_dev_instructions(_work_item(), resume_context=None)


def _dev_fix() -> str:
    return _build_dev_instructions(_work_item(), resume_context="QA findings: x", triage="Diagnosis method")


def _dev_b() -> str:
    return _build_dev_b_instructions(_work_item(), dev_a_worker_id="alice")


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
