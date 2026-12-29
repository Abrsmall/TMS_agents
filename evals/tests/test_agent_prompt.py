"""Тесты формирования промпта агента из структурных полей кейса.

Регресс на найденный дефект: проекты передавались прозой внутри user_prompt,
дублируя input.jira_project / input.qase_project. При расхождении агент писал
не в тот проект (EVAL-001 указал QA вместо KAN).
"""
import sys
from pathlib import Path

EVALS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(EVALS_DIR))

import eval_runner  # noqa: E402


def make_case(**input_over):
    return {
        "id": "EVAL-X",
        "input": {
            "source": "confluence",
            "page_id": "123456",
            "jira_project": "PROJ",
            "qase_project": "DEMO",
            "user_prompt": "Проанализируй требования.",
            **input_over,
        },
    }


def test_projects_come_from_structured_fields():
    prompt = eval_runner.build_agent_prompt(make_case(), "run_x")
    assert "Jira-проект (target_project): PROJ" in prompt
    assert "Qase-проект (target_project): DEMO" in prompt


def test_page_id_is_included():
    prompt = eval_runner.build_agent_prompt(make_case(), "run_x")
    assert "pageId=123456" in prompt


def test_eval_marker_is_in_prompt():
    """Без маркера в промпте агент не узнает, что метка обязательна."""
    prompt = eval_runner.build_agent_prompt(make_case(), "run_abc")
    assert "eval-run:run_abc" in prompt
    assert "метк" in prompt


def test_eval_marker_follows_run_id():
    """Маркер строго связан с run_id: чужой прогон не сможет его «присвоить»."""
    prompt = eval_runner.build_agent_prompt(make_case(), "run_def")
    assert "eval-run:run_def" in prompt
    assert "eval-run:run_abc" not in prompt


def test_run_id_is_included():
    assert "run_id=run_abc" in eval_runner.build_agent_prompt(make_case(), "run_abc")


def test_structured_field_overrides_prose():
    """Даже если проза противоречит полю — в промпте побеждает поле."""
    case = make_case(user_prompt="Создай задачи в Jira (проект WRONG).")
    prompt = eval_runner.build_agent_prompt(case, "run_x")
    assert "PROJ" in prompt
    assert "WRONG" in prompt  # проза сохраняется как контекст задачи
    # но целевой проект задан явно и однозначно
    assert "Jira-проект (target_project): PROJ" in prompt


def test_missing_projects_are_explicit_not_defaulted():
    case = make_case()
    case["input"].pop("jira_project")
    case["input"].pop("qase_project")
    prompt = eval_runner.build_agent_prompt(case, "run_x")
    assert "НЕ ЗАДАН" in prompt
    assert "Не подставляй проект по умолчанию" in prompt
    assert "target_project): DEMO" not in prompt


def test_no_project_leak_when_absent():
    """Отсутствующий проект не должен появиться из ниоткуда."""
    case = make_case()
    case["input"].pop("qase_project")
    prompt = eval_runner.build_agent_prompt(case, "run_x")
    assert "DEMO" not in prompt


def test_prompt_structure_has_parameter_block():
    prompt = eval_runner.build_agent_prompt(make_case(), "run_x")
    assert "target_project" in prompt
    # блок параметров идёт после текста задачи
    assert prompt.index("Проанализируй требования.") < prompt.index("target_project")


def test_fixture_tags_are_rendered_in_prompt():
    case = make_case(fixture_tags={
        "jira_label": "eval-fixture",
        "summary_prefix": "[EVAL]",
        "qase_prefix": "[EVAL]",
    })
    prompt = eval_runner.build_agent_prompt(case, "run_x")
    assert "eval-fixture" in prompt
    assert "Summary начинается с префикса [EVAL]" in prompt
    assert "Qase Suite" in prompt and "[EVAL]" in prompt
    assert "ТОЛЬКО в поле `description`" in prompt


def test_no_fixture_tags_no_extra_section():
    prompt = eval_runner.build_agent_prompt(make_case(), "run_x")
    assert "Маркировка сущностей eval-фикстуры" not in prompt


def test_runner_uses_build_agent_prompt():
    """run_agent обязан использовать общий builder, а не собирать промпт сам."""
    import inspect

    source = inspect.getsource(eval_runner.run_agent)
    assert "build_agent_prompt(case, run_id" in source


def test_dataset_has_no_duplicated_projects_in_prose():
    import re

    for case in eval_runner.load_dataset()["cases"]:
        prompt = case["input"].get("user_prompt") or ""
        for pattern in (r"Jira\s*\(проект\s+[A-Z]", r"Qase\s*\(проект\s+[A-Z]"):
            assert not re.search(pattern, prompt), (
                f"{case['id']}: проект продублирован в прозе"
            )