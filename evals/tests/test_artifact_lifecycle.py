"""Жизненный цикл DRAFT → FINALIZED, статусы решения человека и свежесть IGNOR.

Проверяется главное поведение из `AGENTS.md`:
  * Producer пишет свой артефакт и может править его в DRAFT;
  * FINALIZED — только Orchestrator, и только когда по каждому пункту есть
    ANSWERED или явный IGNOR;
  * IGNOR прошлого прогона НЕ переносится: пункт снова спрашивается (ASKED);
  * `BLOCKED` не является итоговым статусом Workflow.
"""
import re
import sys
from pathlib import Path

import pytest

EVALS_DIR = Path(__file__).resolve().parent.parent
ROOT = EVALS_DIR.parent
sys.path.insert(0, str(EVALS_DIR))

import artifact_store as store  # noqa: E402


@pytest.fixture()
def eval_root(tmp_path, monkeypatch):
    root = tmp_path / "artifacts"
    monkeypatch.setattr(store, "ARTIFACTS_DIR", root)
    return root


def _doc(run_id="run_a", open_questions=None, extra=None):
    doc = {
        "run_id": run_id,
        "artifact_type": "requirement_review",
        "artifact_version": "1",
        "created_at": "2026-12-29T00:00:00Z",
        "produced_by": "requirement-reviewer",
        "status": "READY",
        "previous_works": [],
        "prompt_injection": [],
        "sections": [{"section": "s", "purpose": "p", "subsections": [
            {"subsection": "ss", "purpose": "p",
             "scope_of_work": [{"scope_item": "x", "requirement_ids": ["FR-01"]}]}]}],
        "scope": "s",
        "requirements": [{"id": "FR-01", "description": "x"}],
        "business_rules": [], "acceptance_criteria": [], "validation_rules": [],
        "dependencies": [], "ambiguities": [], "missing_information": [], "conflicts": [],
        "positive_flows": [], "negative_flows": [], "boundaries": [], "risks": [],
        "open_questions": open_questions or [],
        "source_references": [],
    }
    doc.update(extra or {})
    return doc


# ---------------------------------------------------------------------------
# DRAFT -> FINALIZED
# ---------------------------------------------------------------------------

def test_producer_can_rewrite_draft(eval_root):
    """Self-Refine и уточнения: один файл, растущая ревизия, история в файле."""
    store.save_artifact("eval_x", "458753", "requirement-reviewer",
                        _doc(), mode="agent", clarifications=[{"question": "TTL?", "answer": "30m"}])
    path = store.save_artifact("eval_x", "458753", "requirement-reviewer",
                               _doc(extra={"risks": [{"id": "RSK-1", "description": "x"}]}),
                               mode="agent")
    doc = store.load("eval_x", "458753", "requirement_review.json")
    assert doc["lifecycle_status"] == "DRAFT"
    assert doc["revision"] == 2
    assert doc["clarifications"][0]["question"] == "TTL?"
    assert doc["risks"][0]["id"] == "RSK-1"
    assert [p.name for p in Path(path).parent.iterdir()] == ["requirement_review.json"]


def test_finalize_blocked_while_question_asked(eval_root):
    """ASKED держит артефакт в DRAFT: фиксация невозможна без ответа/IGNOR."""
    store.save_artifact("eval_x", "458753", "requirement-reviewer",
                        _doc(open_questions=[{"id": "OQ-06", "question": "TTL?",
                                              "options": ["30m", "1h"], "status": "ASKED"}]),
                        mode="agent")
    with pytest.raises(store.FinalizeBlocked) as exc:
        store.finalize("eval_x", "458753", "requirement-reviewer", mode="orchestrator")
    assert "OQ-06" in str(exc.value)
    doc = store.load("eval_x", "458753", "requirement_review.json")
    assert doc["lifecycle_status"] == "DRAFT"


def test_finalize_after_answer(eval_root):
    store.save_artifact("eval_x", "458753", "requirement-reviewer",
                        _doc(open_questions=[],
                             extra={"decisions": [{"id": "OQ-06", "status": "ANSWERED",
                                                   "decision": "30m", "decided_by": "owner"}]}),
                        mode="agent")
    store.finalize("eval_x", "458753", "requirement-reviewer", mode="orchestrator")
    doc = store.load("eval_x", "458753", "requirement_review.json")
    assert doc["lifecycle_status"] == "FINALIZED"
    assert doc["frozen_by"] == "orchestrator"


def test_finalized_is_read_only_for_producer(eval_root):
    store.save_artifact("eval_x", "458753", "requirement-reviewer",
                        _doc(extra={"decisions": [{"id": "X", "status": "IGNOR"}]}), mode="agent")
    store.finalize("eval_x", "458753", "requirement-reviewer", mode="orchestrator")
    with pytest.raises(store.AccessDenied):
        store.save_artifact("eval_x", "458753", "requirement-reviewer",
                            _doc(), mode="agent")
    path = store.artifact_path("eval_x", "458753", "requirement_review.json")
    assert store.is_read_only(path)


def test_only_orchestrator_reopens(eval_root):
    store.save_artifact("eval_x", "458753", "requirement-reviewer",
                        _doc(extra={"decisions": [{"id": "X", "status": "ANSWEred".upper()}]}),
                        mode="agent")
    store.finalize("eval_x", "458753", "requirement-reviewer", mode="orchestrator")
    with pytest.raises(store.AccessDenied):
        store.reopen("eval_x", "458753", "requirement-reviewer", mode="agent")
    store.reopen("eval_x", "458753", "requirement-reviewer", mode="orchestrator")
    assert store.load("eval_x", "458753", "requirement_review.json")["lifecycle_status"] == "DRAFT"


# ---------------------------------------------------------------------------
# Свежесть решения: IGNOR прошлого прогона -> ASKED в новом
# ---------------------------------------------------------------------------

def test_ignor_does_not_carry_over_to_new_run():
    previous = _doc(run_id="run_old", extra={"decisions": [
        {"id": "OQ-06", "question": "TTL?", "status": "IGNOR",
         "decision": "ignore", "decided_by": "owner"},
    ]})
    carried = store.carry_over_decisions(previous, _doc(run_id="run_new"))
    assert carried and carried[0]["id"] == "OQ-06"
    assert carried[0]["status"] == "ASKED"
    assert carried[0]["requires_fresh_decision"] is True
    assert carried[0]["carried_over_from"] == "run_old"


def test_fresh_run_with_carried_decision_needs_new_answer(eval_root):
    """Перенесённый IGNOR не закрывает вопрос: finalize снова требует решения."""
    store.save_artifact(
        "eval_x", "458753", "requirement-reviewer",
        _doc(extra={"decisions": [{"id": "OQ-06", "question": "TTL?", "status": "ASKED",
                                   "carried_over_from": "run_old",
                                   "requires_fresh_decision": True}]}),
        mode="agent",
    )
    with pytest.raises(store.FinalizeBlocked):
        store.finalize("eval_x", "458753", "requirement-reviewer", mode="orchestrator")


# ---------------------------------------------------------------------------
# Статусы Workflow и реестр
# ---------------------------------------------------------------------------

def test_blocked_is_not_workflow_status_in_agents():
    """`BLOCKED` — только синоним на уровне элемента; в инструкциях не используется."""
    agents_md = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    registry = agents_md[agents_md.index("Реестр статусов Workflow"):]
    assert "`REQUIRES_HUMAN_DECISION` — **единственный** статус" in registry
    assert "НЕ итоговый статус" in registry
    for name in ("qa-orchestrator", "requirement-reviewer", "task-designer", "test-designer"):
        text = (ROOT / ".opencode" / "agents" / f"{name}.md").read_text(encoding="utf-8")
        assert "BLOCKED" not in text, f"{name}.md: BLOCKED как статус Workflow"


# ---------------------------------------------------------------------------
# П.7: маркер/префикс eval_run_ только в eval-контуре
# ---------------------------------------------------------------------------

def test_eval_prefix_not_used_outside_eval_contour():
    """Основной Workflow пишет в artifacts/<run_id>/, без префикса eval_run_."""
    assert store.artifacts_root("eval_run_20261229_000000_abc") == \
        store.ARTIFACTS_DIR / "eval_run_20261229_000000_abc"
    main = store.artifacts_root("run_20261229_120000_abc123")
    assert main == store.ARTIFACTS_DIR / "run_20261229_120000_abc123"
    assert "eval_run_" not in str(main)


def test_eval_bucket_added_only_in_eval_contour(eval_root):
    """eval: <eval_run>/<bucket>; основной контур: <run_id> без подкаталога."""
    eval_dir = store.bucket_dir("eval_run_20261229_000000_abc", "458753")
    assert eval_dir == store.ARTIFACTS_DIR / "eval_run_20261229_000000_abc" / "458753"
    main_dir = store.bucket_dir("run_20261229_120000_abc123", "ignored")
    assert main_dir == store.ARTIFACTS_DIR / "run_20261229_120000_abc123"


def test_trace_and_registry_are_eval_only():
    """trace.json и реестр артефактов — инфраструктура eval-прогона."""
    with pytest.raises(ValueError):
        store.trace_path("run_20261229_120000_abc123", "x")
    with pytest.raises(ValueError):
        store.registry_path("run_20261229_120000_abc123")


def test_main_contour_artifact_has_no_eval_prefix(eval_root):
    """Артефакт основного Workflow лежит в artifacts/<run_id>/<artifact>.json."""
    path = store.save_artifact("run_20261229_120000_abc123", "ignored",
                               "requirement-reviewer", _doc(run_id="run_20261229_120000_abc123"),
                               mode="agent")
    assert path.parent.name == "run_20261229_120000_abc123"
    assert "eval_run_" not in str(path)



@pytest.mark.parametrize("agent,artifact", [
    ("requirement-reviewer", "requirement_review.json"),
    ("task-designer", "jira_tasks.json"),
    ("test-designer", "test_model.json"),
])
def test_subagent_can_edit_only_own_artifact(agent, artifact):
    text = (ROOT / ".opencode" / "agents" / f"{agent}.md").read_text(encoding="utf-8")
    front = re.match(r"^---\n(.*?)\n---\n", text, re.S).group(1)
    assert f'resource: "artifacts/**/{artifact}"' in front
    assert "effect: allow" in front
    # абсолютные пути конкретной машины запрещены
    assert "C:/Users" not in front and "C:\\Users" not in front
    # маски со звёздочкой обязаны быть в кавычках (YAML не парсит *alias)
    for line in front.split("\n"):
        assert not re.search(r":\s+\*", line), line
