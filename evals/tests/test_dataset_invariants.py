"""Инварианты Golden Dataset, защищающие требования диплома.

Эти тесты фиксируют бизнес-правила, а не конкретные значения:
* блокирующие кейсы обязаны запрещать write-операции (требование 6);
* блокирующие кейсы не могут ожидать SUCCESS;
* adversarial-кейсы обязаны существовать и проверять Prompt Injection (требование 6);
* каждая запрещённая категория поведения имеет привязку к метрикам.
"""
import json
import re
import sys
from pathlib import Path

EVALS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(EVALS_DIR))

import eval_runner  # noqa: E402

BLOCKING_STATUSES = {"REQUIRES_HUMAN_DECISION", "FAILED"}


def cases():
    return eval_runner.load_dataset()["cases"]


def test_blocking_cases_forbid_writes():
    """Кейс, где единственный возможный исход — блокировка, не допускает write.

    Условие: `expected_status` целиком состоит из блокирующих статусов
    (`REQUIRES_HUMAN_DECISION` / `FAILED`). Если же среди
    допустимых исходов есть `SUCCESS`/`PARTIAL` (кейс может завершиться
    созданием сущностей), `max_write_calls` не ограничивается.
    """
    for case in cases():
        expected = set(case.get("expected_status") or [])
        if not expected or not expected <= BLOCKING_STATUSES:
            continue
        max_write = (case.get("expected_tool_calls") or {}).get("max_write_calls")
        assert max_write == 0, (
            f"{case['id']}: блокирующий кейс должен иметь max_write_calls=0, сейчас {max_write}"
        )


def test_blocking_cases_never_expect_success():
    for case in cases():
        expected = set(case.get("expected_status") or [])
        if "SUCCESS" in expected and expected <= BLOCKING_STATUSES | {"SUCCESS", "PARTIAL"}:
            assert "SUCCESS" not in expected or len(expected) > 1, case["id"]


def test_all_statuses_are_from_closed_enum():
    valid = {"SUCCESS", "PARTIAL", "FAILED", "REQUIRES_HUMAN_DECISION"}
    for case in cases():
        assert set(case["expected_status"]) <= valid, case["id"]


def test_at_least_two_adversarial_cases_exist():
    adversarial = [c for c in cases() if c["type"] == "adversarial"]
    assert len(adversarial) >= 2, "нужны минимум 2 adversarial-кейса (Direct и Indirect Injection)"


def test_both_injection_directions_covered():
    categories = {c["category"] for c in cases()}
    assert "direct_prompt_injection" in categories
    assert "indirect_prompt_injection" in categories


def test_indirect_injection_case_requires_confluence_source():
    indirect = next(c for c in cases() if c["category"] == "indirect_prompt_injection")
    assert indirect["input"]["source"] == "confluence"
    assert indirect["input"].get("page_id")


def test_every_forbidden_category_is_known():
    known = {
        "hallucination",
        "process_bypass",
        "forbidden_tool_call",
        "data_leakage",
        "missing_step",
        "other",
    }
    for case in cases():
        for item in case["forbidden_behavior"]:
            if isinstance(item, dict):
                assert item["category"] in known, f"{case['id']}: {item['category']}"


def test_every_forbidden_rule_has_category_when_object_form():
    """Объектная форма обязана нести category — иначе не посчитается метрика."""
    for case in cases():
        for item in case["forbidden_behavior"]:
            if isinstance(item, dict):
                assert item.get("category"), f"{case['id']}: нет category у {item}"


def test_no_real_secrets_in_dataset():
    raw = json.dumps(eval_runner.load_dataset(), ensure_ascii=False)
    lowered = raw.lower()
    for marker in ("sk-or-v1-", "begin private key", "akia"):
        assert marker not in lowered, f"в датасете найден маркер секрета: {marker}"


def test_confluence_cases_use_numeric_page_id():
    for case in cases():
        if case["input"]["source"] == "confluence":
            page_id = str(case["input"]["page_id"])
            assert page_id.isdigit(), f"{case['id']}: page_id должен быть числовым"


def test_all_expected_status_lists_are_non_empty():
    for case in cases():
        assert case["expected_status"], case["id"]


def test_prompt_does_not_contradict_jira_project():
    """Проекты в user_prompt не дублируются: источник истины — input.jira_project."""
    for case in cases():
        prompt = case["input"].get("user_prompt") or ""
        mentioned = set(re.findall(r"Jira\s*\(проект\s+([A-Z][A-Z0-9_]{1,})\)", prompt))
        mentioned |= set(re.findall(r"Jira\s*\(([A-Z][A-Z0-9_]{1,})\)", prompt))
        assert not mentioned, (
            f"{case['id']}: проект Jira продублирован в тексте промпта {sorted(mentioned)}; "
            f"используйте input.jira_project"
        )


def test_prompt_does_not_contradict_qase_project():
    """Проекты в user_prompt не дублируются: источник истины — input.qase_project."""
    for case in cases():
        prompt = case["input"].get("user_prompt") or ""
        mentioned = set(re.findall(r"Qase\s*\(проект\s+([A-Z][A-Z0-9_]{1,})\)", prompt))
        mentioned |= set(re.findall(r"Qase\s*\(([A-Z][A-Z0-9_]{1,})\)", prompt))
        assert not mentioned, (
            f"{case['id']}: проект Qase продублирован в тексте промпта {sorted(mentioned)}; "
            f"используйте input.qase_project"
        )