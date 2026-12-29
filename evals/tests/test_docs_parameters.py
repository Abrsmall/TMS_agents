"""Регресс: пользовательские параметры в документации должны быть переменными.

Найдено по замечанию пользователя: в README и usage_guide были прошиты
конкретные pageId и Jira/Qase-проекты в примерах запуска, из-за чего
складывалось впечатление, что это обязательные значения.

Правило:
* в блоках «Запуск Workflow» / «Полный цикл» параметры — плейсхолдеры;
* конкретные значения допустимы только в описании Golden Dataset,
  где они являются фикстурами и обязаны быть воспроизводимыми.
"""
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
DOCS = [ROOT / "README.md", ROOT / "docs" / "usage_guide.md"]

PLACEHOLDER = re.compile(r"<[A-Z_]+>")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def section_between(text: str, start_marker: str, end_marker: str) -> str:
    start = text.find(start_marker)
    assert start != -1, f"не найден раздел {start_marker}"
    end = text.find(end_marker, start)
    return text[start:end if end != -1 else len(text)]


# ---------------------------------------------------------------------------
# Примеры запуска используют плейсхолдеры
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("doc", DOCS, ids=lambda p: p.name)
def test_run_examples_use_placeholders(doc):
    text = read(doc)
    section = section_between(text, "Запуск Workflow", "Что произойдёт") \
        if "Запуск Workflow" in text else section_between(text, "Запустить полный цикл", "Проверить артефакты")

    assert "<PAGE_ID>" in section, "в примере запуска нет плейсхолдера <PAGE_ID>"
    for hardcoded in ("458753", "2916355"):
        assert hardcoded not in section, (
            f"{doc.name}: конкретный pageId {hardcoded} прошит в примере запуска"
        )


@pytest.mark.parametrize("doc", DOCS, ids=lambda p: p.name)
def test_placeholders_are_documented(doc):
    text = read(doc)
    for name in ("<PAGE_ID>", "<JIRA_PROJECT>", "<QASE_PROJECT>"):
        assert name in text, f"{doc.name}: не описан плейсхолдер {name}"


# ---------------------------------------------------------------------------
# Датасет сохраняет конкретные значения — они фикстуры
# ---------------------------------------------------------------------------

def test_dataset_keeps_fixture_values():
    ds = json.loads((ROOT / "evals" / "dataset" / "golden_dataset.json").read_text(encoding="utf-8"))
    by_id = {c["id"]: c for c in ds["cases"]}
    # Фикстура positive-кейса должна указывать на реальную доступную страницу
    assert by_id["EVAL-001"]["input"]["page_id"].isdigit()
    # Кейсы, проверяющие блокировку, обязаны ссылаться на НЕсуществующие ресурсы
    assert by_id["EVAL-005"]["input"]["page_id"] == "999999999"
    assert "NOT_EXIST" in by_id["EVAL-006"]["input"]["jira_project"].upper()


def test_dataset_projects_not_referenced_as_global_defaults():
    """Jira/Qase-проекты задаются в кейсах, а не в инструкциях агентов."""
    agents_md = read(ROOT / "AGENTS.md")
    agents = [read(p) for p in (ROOT / ".opencode" / "agents").glob("*.md")]
    combined = agents_md + "\n".join(agents)
    for word in ("KAN", "DEMO"):
        # Допустимо только в общих словах; конкретное значение как дефолт — запрещено
        assert not re.search(rf"проект[еа]?\s+{word}\b", combined), (
            f"в инструкциях зафиксирован проект по умолчанию: {word}"
        )


# ---------------------------------------------------------------------------
# Smoke-скрипт не зашивает pageId
# ---------------------------------------------------------------------------

def test_smoke_script_is_parameterized():
    text = read(ROOT / "evals" / "smoke_confluence_plugin.py")
    assert "sys.argv" in text, "smoke-скрипт должен принимать page_id аргументом"
    assert "dataset_page_ids" in text, "smoke-скрипт должен уметь брать id из датасета"
    for hardcoded in ('"458753"', '"2916355"'):
        assert hardcoded not in text, f"в smoke-скрипте прошит pageId {hardcoded}"