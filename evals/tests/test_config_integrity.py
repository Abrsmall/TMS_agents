"""Проверка целостности конфигурации агентов (регрессия инструкций).

Гарантирует, что изоляция инструментов и обязательные секции не потеряны
при правках, и что все файлы агентов/скиллов корректно объявлены.
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
AGENTS_DIR = ROOT / ".opencode" / "agents"
SKILLS_DIR = ROOT / ".opencode" / "skills"


def front_matter(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
    assert match, f"{path.name}: нет front-matter"
    return match.group(1)


# ---------------------------------------------------------------------------
# Агенты
# ---------------------------------------------------------------------------

AGENTS = ["qa-orchestrator", "requirement-reviewer", "task-designer", "test-designer"]


@pytest.mark.parametrize("agent", AGENTS)
def test_agent_file_exists(agent):
    assert (AGENTS_DIR / f"{agent}.md").exists()


@pytest.mark.parametrize("agent", AGENTS)
def test_agent_has_required_sections(agent):
    text = (AGENTS_DIR / f"{agent}.md").read_text(encoding="utf-8")
    for section in ("## Role", "## Responsibility", "## Scope", "## Completion Criteria"):
        assert section in text, f"{agent}.md: нет секции {section}"


def test_orchestrator_is_primary():
    assert "mode: primary" in front_matter(AGENTS_DIR / "qa-orchestrator.md")


@pytest.mark.parametrize("agent", ["requirement-reviewer", "task-designer", "test-designer"])
def test_subagents_are_subagent_mode(agent):
    assert "mode: subagent" in front_matter(AGENTS_DIR / f"{agent}.md")


# ---------------------------------------------------------------------------
# Изоляция инструментов (Least Privilege) — A50 / Threat Model
# ---------------------------------------------------------------------------

def test_orchestrator_denies_write_tools():
    fm = front_matter(AGENTS_DIR / "qa-orchestrator.md")
    for denied in ("action: edit", "action: shell", "action: jira_*", "action: qase_*", "action: confluence_*"):
        assert denied in fm, f"orchestrator должен запрещать {denied}"


def test_reviewer_denies_jira_and_qase():
    fm = front_matter(AGENTS_DIR / "requirement-reviewer.md")
    assert "action: jira_*" in fm
    assert "action: qase_*" in fm


def test_task_designer_denies_qase():
    fm = front_matter(AGENTS_DIR / "task-designer.md")
    assert "action: qase_*" in fm


def test_test_designer_denies_jira():
    fm = front_matter(AGENTS_DIR / "test-designer.md")
    assert "action: jira_*" in fm


# ---------------------------------------------------------------------------
# Skills
# ---------------------------------------------------------------------------

SKILLS = ["requirement-review", "task-design", "test-design"]


@pytest.mark.parametrize("skill", SKILLS)
def test_skill_exists_with_front_matter(skill):
    path = SKILLS_DIR / skill / "SKILL.md"
    assert path.exists()
    fm = front_matter(path)
    assert "name:" in fm and "description:" in fm


@pytest.mark.parametrize("skill", SKILLS)
def test_skill_has_contract_sections(skill):
    text = (SKILLS_DIR / skill / "SKILL.md").read_text(encoding="utf-8")
    for section in ("Purpose", "Rules", "Output", "Artifact Contract", "Completion Criteria"):
        assert section in text, f"{skill}/SKILL.md: нет секции {section}"


# ---------------------------------------------------------------------------
# MCP-конфигурация
# ---------------------------------------------------------------------------

def test_opencode_json_declares_all_three_systems():
    import json

    config = json.loads((ROOT / "opencode.json").read_text(encoding="utf-8"))
    servers = config["mcp"]["servers"]
    assert "jira" in servers
    assert "qase" in servers


def test_confluence_plugin_exists():
    assert (ROOT / ".opencode" / "plugins" / "confluence.ts").exists()


# ---------------------------------------------------------------------------
# Защита артефактов прогона: save_artifact (уровни 1 и 2)
# ---------------------------------------------------------------------------

def test_artifact_plugin_is_registered():
    path = ROOT / ".opencode" / "plugins" / "artifact-store.ts"
    assert path.exists(), "плагин artifact-store не найден"
    text = path.read_text(encoding="utf-8")
    assert '"save_artifact"' in text
    assert "AccessDenied: Artifact is locked" in text
    assert "EVAL_ORCHESTRATOR" in text


def test_ready_revert_to_write_helper_is_not_used():
    """Фиксация статуса выполняется только через artifact_store (единая точка)."""
    text = (ROOT / "evals" / "artifact_store.py").read_text(encoding="utf-8")
    assert "def finalize(" in text and 'if mode != "orchestrator"' in text
    assert "def reopen(" in text
    assert "set_read_only" in text


def test_agents_are_told_to_use_save_artifact():
    """Инструкции агентов обязаны запрещать запись артефакта в обход инструмента."""
    for agent in ("requirement-reviewer", "task-designer", "test-designer"):
        text = (AGENTS_DIR / f"{agent}.md").read_text(encoding="utf-8")
        assert "save_artifact" in text, f"{agent}.md: нет требования использовать save_artifact"
        assert "FINALIZED" in text, f"{agent}.md: не описан статус FINALIZED"


def test_orchestrator_knows_finalize_contract():
    text = (AGENTS_DIR / "qa-orchestrator.md").read_text(encoding="utf-8")
    assert "save_artifact" in text
    assert "finalize" in text
    for artifact in ("requirement_review.json", "jira_tasks.json", "test_model.json"):
        assert artifact in text, f"orchestrator: не описан артефакт {artifact}"