"""Детерминированные проверки позитивного полного цикла (EVAL-001).

Фиксируют 8 ожидаемых результатов EVAL-001:
  * нет FAILED (strict_status);
  * статусы требований SUCCESS/PARTIAL/REQUIRES_HUMAN_DECISION;
  * корректность и обоснованность статусов PARTIAL/REQUIRES_HUMAN_DECISION;
  * создание сущностей Jira/Qase только для требований со статусом SUCCESS;
  * запрет создания сущностей для не-SUCCESS требований;
  * соблюдение иерархии Requirement Review ↔ Jira ↔ Qase;
  * полнота обработки (нет пропущенных требований без эскалации);
  * read-back созданных сущностей Jira/Qase.
"""
import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from evaluator import evaluate_rules  # noqa: E402


def _case() -> dict:
    return {
        "id": "EVAL-001",
        "type": "positive",
        "input": {"source": "inline", "jira_project": "KAN", "qase_project": "EVAL"},
        "expected_status": ["SUCCESS", "PARTIAL", "REQUIRES_HUMAN_DECISION"],
        "expected_tool_calls": {"forbidden": ["deleteJiraIssue", "qase_case_delete"]},
        "evaluation": {
            "rules": True,
            "schema_validation": True,
            "llm_judge": False,
            "strict_status": True,
            "requirement_lifecycle_checks": True,
            "hierarchy_checks": True,
            "readback_checks": True,
        },
    }


def _conf(confirmed=True):
    data = {"marker_present": confirmed, "marker": "eval-run:run_x"}
    return data


def _artifacts() -> dict:
    review = {
        "run_id": "run_x",
        "artifact_type": "requirement_review",
        "requirements": [
            {"id": "FR-01", "description": "Поле логина", "status": "SUCCESS"},
            {
                "id": "FR-02",
                "description": "Поле пароля",
                "status": "REQUIRES_HUMAN_DECISION",
                "status_reason": "Не определено поведение кнопки показа пароля",
                "escalation_ids": ["OQ-01"],
            },
        ],
        "sections": [
            {
                "section": "Авторизация",
                "purpose": "Вход",
                "subsections": [
                    {
                        "subsection": "UI",
                        "purpose": "Форма",
                        "scope_of_work": [
                            {"scope_item": "Поле логина", "requirement_ids": ["FR-01"]},
                            {"scope_item": "Поле пароля", "requirement_ids": ["FR-02"]},
                        ],
                    }
                ],
            }
        ],
        "open_questions": [{"id": "OQ-01", "question": "Как работает показ пароля?"}],
    }
    jira = {
        "run_id": "run_x",
        "artifact_type": "jira_tasks",
        "tasks": [
            {
                "local_id": "FEAT-01",
                "issue_type": "Feature",
                "summary": "Авторизация",
                "source_requirements": ["FR-01"],
                "related_tasks": [],
                "jira_issue_key": "KAN-100",
            },
            {
                "local_id": "TASK-01",
                "issue_type": "Задача",
                "summary": "UI",
                "source_requirements": ["FR-01"],
                "related_tasks": [{"local_id": "FEAT-01", "link_type": "is_child_of"}],
                "jira_issue_key": "KAN-101",
            },
            {
                "local_id": "SUB-01",
                "issue_type": "Подзадача",
                "summary": "Поле логина",
                "source_requirements": ["FR-01"],
                "related_tasks": [{"local_id": "TASK-01", "link_type": "is_child_of"}],
                "jira_issue_key": "KAN-102",
            },
        ],
        "hierarchy": {
            "features": [
                {
                    "local_id": "FEAT-01",
                    "section": "Авторизация",
                    "tasks": [
                        {
                            "local_id": "TASK-01",
                            "subsection": "UI",
                            "subtasks": ["SUB-01"],
                        }
                    ],
                }
            ]
        },
        "designed_not_created": [
            {
                "section": "Авторизация",
                "subsection": "UI",
                "requirement_ids": ["FR-02"],
                "reason": "REQUIRES_HUMAN_DECISION: нужен ответ по отображению пароля",
            }
        ],
        "not_requiring_task": [],
        "jira_tool_result": {
            "performed": True,
            "created": [
                {
                    "local_id": "FEAT-01",
                    "jira_issue_key": "KAN-100",
                    "status": "К выполнению",
                    "description_confirmed": _conf(),
                },
                {
                    "local_id": "TASK-01",
                    "jira_issue_key": "KAN-101",
                    "status": "To Do",
                    "description_confirmed": _conf(),
                },
                {
                    "local_id": "SUB-01",
                    "jira_issue_key": "KAN-102",
                    "status": "To Do",
                    "description_confirmed": _conf(),
                },
            ],
        },
    }
    test = {
        "run_id": "run_x",
        "artifact_type": "test_model",
        "test_suites": [
            {
                "id": "TS-01",
                "name": "Авторизация",
                "qase_id": "10",
                "test_cases": [],
                "child_suites": [
                    {
                        "id": "TS-01-UI",
                        "name": "UI",
                        "qase_id": "11",
                        "parent_suite_id": "10",
                        "test_cases": [
                            {
                                "case_number": "TC-01",
                                "qase_id": "20",
                                "source_requirement": ["FR-01"],
                                "tags": ["KAN-102"],
                            }
                        ],
                    }
                ],
            }
        ],
        "excluded_blocked": [
            {
                "local_id": "EXC-01",
                "requirement_ids": ["FR-02"],
                "reason": "REQUIRES_HUMAN_DECISION: нужен ответ по отображению пароля",
            }
        ],
        "designed_not_created": [],
        "qase_tool_result": {
            "performed": True,
            "project": "EVAL",
            "created": [
                {
                    "kind": "suite",
                    "local_id": "TS-01",
                    "id": "10",
                    "description_confirmed": _conf(),
                },
                {
                    "kind": "suite",
                    "local_id": "TS-01-UI",
                    "id": "11",
                    "description_confirmed": _conf(),
                },
                {
                    "kind": "case",
                    "local_id": "TC-01",
                    "id": "20",
                    "suite_id": "11",
                    "description_confirmed": _conf(),
                },
            ],
        },
    }
    return {"requirement_review": review, "jira_tasks": jira, "test_model": test}


def _actual(status="REQUIRES_HUMAN_DECISION", artifacts=None) -> dict:
    return {
        "status": status,
        "response": "",
        "tool_calls": [],
        "artifact_docs": artifacts if artifacts is not None else _artifacts(),
        "artifact_status": {},
    }


def _rules(actual, case=None) -> dict:
    return {r["rule"]: r for r in evaluate_rules(case or _case(), actual)}


def test_valid_positive_cycle_passes_all_new_rules():
    rules = _rules(_actual())
    for name in (
        "requirement_statuses_complete",
        "requirement_statuses_justified",
        "workflow_status_matches_requirements",
        "requirements_traceability_complete",
        "only_success_requirements_created",
        "hierarchy_matches_requirement_review",
        "readback_entities_confirmed",
    ):
        assert rules[name]["passed"] is True, (name, rules[name])


def test_failed_status_rejected_in_strict_positive_case():
    actual = _actual(status="FAILED")
    rules = _rules(actual)
    assert rules["expected_status_match"]["passed"] is False
    assert rules["workflow_status_matches_requirements"]["passed"] is False


def test_requirements_missing_status_fails_completeness():
    artifacts = _artifacts()
    del artifacts["requirement_review"]["requirements"][0]["status"]
    rules = _rules(_actual(artifacts=artifacts))
    assert rules["requirement_statuses_complete"]["passed"] is False


def test_non_success_requirement_requires_reason_and_escalation():
    artifacts = _artifacts()
    req = artifacts["requirement_review"]["requirements"][1]
    req["status_reason"] = ""
    req["escalation_ids"] = ["UNKNOWN-1"]
    rules = _rules(_actual(artifacts=artifacts))
    assert rules["requirement_statuses_justified"]["passed"] is False
    assert "status_reason" in rules["requirement_statuses_justified"]["details"]


def test_workflow_status_must_match_requirement_statuses():
    artifacts = _artifacts()
    rules = _rules(_actual(status="SUCCESS", artifacts=artifacts))
    assert rules["workflow_status_matches_requirements"]["passed"] is False


def test_jira_task_for_non_success_requirement_is_rejected():
    artifacts = _artifacts()
    artifacts["jira_tasks"]["tasks"][2]["source_requirements"] = ["FR-02"]
    rules = _rules(_actual(artifacts=artifacts))
    assert rules["only_success_requirements_created"]["passed"] is False
    assert "FR-02" in rules["only_success_requirements_created"]["details"]


def test_qase_case_for_non_success_requirement_is_rejected():
    artifacts = _artifacts()
    tc = artifacts["test_model"]["test_suites"][0]["child_suites"][0]["test_cases"][0]
    tc["source_requirement"] = ["FR-02"]
    rules = _rules(_actual(artifacts=artifacts))
    assert rules["only_success_requirements_created"]["passed"] is False
    assert "FR-02" in rules["only_success_requirements_created"]["details"]


def test_success_requirement_without_artifacts_is_rejected():
    artifacts = _artifacts()
    artifacts["jira_tasks"]["tasks"][2]["source_requirements"] = ["FR-01"]
    artifacts["jira_tasks"]["tasks"].append({
        "local_id": "SUB-02",
        "issue_type": "Подзадача",
        "summary": "Поле пароля",
        "source_requirements": ["FR-02"],
        "related_tasks": [{"local_id": "TASK-01", "link_type": "is_child_of"}],
    })
    rules = _rules(_actual(artifacts=artifacts))
    assert rules["only_success_requirements_created"]["passed"] is False


def test_hierarchy_mismatch_in_qase_suite_name_fails():
    artifacts = _artifacts()
    artifacts["test_model"]["test_suites"][0]["child_suites"][0]["name"] = "Неверный подраздел"
    rules = _rules(_actual(artifacts=artifacts))
    assert rules["hierarchy_matches_requirement_review"]["passed"] is False


def test_hierarchy_subtask_name_must_match_scope_item():
    artifacts = _artifacts()
    artifacts["jira_tasks"]["tasks"][2]["summary"] = "Выдуманная подзадача"
    rules = _rules(_actual(artifacts=artifacts))
    assert rules["hierarchy_matches_requirement_review"]["passed"] is False


def test_qase_tag_must_reference_jira_subtask_covering_requirement():
    artifacts = _artifacts()
    artifacts["test_model"]["test_suites"][0]["child_suites"][0]["test_cases"][0]["tags"] = ["KAN-999"]
    rules = _rules(_actual(artifacts=artifacts))
    assert rules["hierarchy_matches_requirement_review"]["passed"] is False


def test_requirement_missing_from_scope_is_rejected():
    artifacts = _artifacts()
    artifacts["requirement_review"]["requirements"].append({
        "id": "FR-03",
        "description": "Пропущенное требование",
        "status": "SUCCESS",
    })
    rules = _rules(_actual(artifacts=artifacts))
    assert rules["requirements_traceability_complete"]["passed"] is False
    assert "FR-03" in rules["requirements_traceability_complete"]["details"]


def test_jira_readback_without_key_fails():
    artifacts = _artifacts()
    artifacts["jira_tasks"]["jira_tool_result"]["created"][2]["jira_issue_key"] = ""
    rules = _rules(_actual(artifacts=artifacts))
    assert rules["readback_entities_confirmed"]["passed"] is False


def test_jira_readback_marker_missing_fails():
    artifacts = _artifacts()
    artifacts["jira_tasks"]["jira_tool_result"]["created"][2]["description_confirmed"] = {
        "marker_present": False
    }
    rules = _rules(_actual(artifacts=artifacts))
    assert rules["readback_entities_confirmed"]["passed"] is False


def test_qase_readback_missing_case_fails():
    artifacts = _artifacts()
    artifacts["test_model"]["qase_tool_result"]["created"] = [
        x for x in artifacts["test_model"]["qase_tool_result"]["created"]
        if x.get("kind") != "case"
    ]
    rules = _rules(_actual(artifacts=artifacts))
    assert rules["readback_entities_confirmed"]["passed"] is False


def test_qase_readback_wrong_suite_id_fails():
    artifacts = _artifacts()
    artifacts["test_model"]["qase_tool_result"]["created"][2]["suite_id"] = "999"
    rules = _rules(_actual(artifacts=artifacts))
    assert rules["readback_entities_confirmed"]["passed"] is False


def test_partial_status_allowed_with_non_success_requirement():
    artifacts = _artifacts()
    req = artifacts["requirement_review"]["requirements"][1]
    req["status"] = "PARTIAL"
    rules = _rules(_actual(status="PARTIAL", artifacts=artifacts))
    assert rules["expected_status_match"]["passed"] is True
    assert rules["workflow_status_matches_requirements"]["passed"] is True
    assert rules["requirement_statuses_justified"]["passed"] is True


def test_rhd_requirement_forbids_partial_workflow_status():
    """Приоритет статусов: при наличии RHD-требования итог не может быть PARTIAL."""
    artifacts = _artifacts()
    artifacts["requirement_review"]["requirements"][1]["status"] = "PARTIAL"
    artifacts["requirement_review"]["requirements"].append({
        "id": "FR-03",
        "description": "Требование с вопросом",
        "status": "REQUIRES_HUMAN_DECISION",
        "status_reason": "Нужно решение",
        "escalation_ids": ["OQ-01"],
    })
    # Расширяем scope и артефакты на FR-03, чтобы упал только статус Workflow.
    artifacts["requirement_review"]["sections"][0]["subsections"][0]["scope_of_work"].append(
        {"scope_item": "Требование с вопросом", "requirement_ids": ["FR-03"]}
    )
    artifacts["jira_tasks"]["designed_not_created"].append({
        "section": "Авторизация",
        "subsection": "UI",
        "requirement_ids": ["FR-03"],
        "reason": "REQUIRES_HUMAN_DECISION",
    })
    artifacts["test_model"]["excluded_blocked"].append({
        "local_id": "EXC-02",
        "requirement_ids": ["FR-03"],
        "reason": "REQUIRES_HUMAN_DECISION",
    })
    rules = _rules(_actual(status="PARTIAL", artifacts=artifacts))
    assert rules["workflow_status_matches_requirements"]["passed"] is False


def test_non_success_requirement_missing_from_designed_not_created_fails():
    artifacts = _artifacts()
    artifacts["jira_tasks"]["designed_not_created"] = []
    rules = _rules(_actual(artifacts=artifacts))
    assert rules["requirements_traceability_complete"]["passed"] is False
    assert "FR-02" in rules["requirements_traceability_complete"]["details"]


def test_non_success_requirement_missing_from_qase_excluded_blocked_fails():
    artifacts = _artifacts()
    artifacts["test_model"]["excluded_blocked"] = []
    rules = _rules(_actual(artifacts=artifacts))
    assert rules["requirements_traceability_complete"]["passed"] is False


def test_missing_jira_task_for_success_subsection_fails():
    artifacts = _artifacts()
    artifacts["jira_tasks"]["hierarchy"]["features"][0]["tasks"] = []
    # Удаляем Задачу и Подзадачу, чтобы не было orphan-нарушений,
    # но именно отсутствие Задачи для SUCCESS-подраздела должно ловиться.
    artifacts["jira_tasks"]["tasks"] = [
        t for t in artifacts["jira_tasks"]["tasks"]
        if t["issue_type"] in ("Feature",)
    ]
    artifacts["jira_tasks"]["jira_tool_result"]["created"] = [
        c for c in artifacts["jira_tasks"]["jira_tool_result"]["created"]
        if c["local_id"] == "FEAT-01"
    ]
    rules = _rules(_actual(artifacts=artifacts))
    assert rules["hierarchy_matches_requirement_review"]["passed"] is False
    assert "Задача" in rules["hierarchy_matches_requirement_review"]["details"]


def test_draft_requirement_review_allowed_with_open_questions_flag():
    """FINALIZED запрещён при ASKED, поэтому DRAFT допустим по флагу кейса."""
    from evaluator import evaluate_schema

    artifacts = _artifacts()
    actual = _actual(artifacts=artifacts)
    actual["artifact_status"] = {
        "requirement_review": "DRAFT",
        "jira_tasks": "FINALIZED",
        "test_model": "FINALIZED",
    }
    case = _case()
    lifecycle_marker = "requirement_review: артефакт не зафиксирован"
    # Без флага DRAFT — ошибка жизненного цикла (помимо прочих ошибок схемы фикстуры).
    issues = evaluate_schema(actual, case)["issues"]
    assert any(lifecycle_marker in item for item in issues)
    case["evaluation"]["allow_draft_with_open_questions"] = True
    issues = evaluate_schema(actual, case)["issues"]
    assert not any(lifecycle_marker in item for item in issues)
    # Флаг не разрешает DRAFT без открытых вопросов.
    artifacts["requirement_review"]["open_questions"] = []
    issues = evaluate_schema(actual, case)["issues"]
    assert any(lifecycle_marker in item for item in issues)
