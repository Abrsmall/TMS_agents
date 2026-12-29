"""Регресс: изоляция прогонов по page_id и защита артефактов DRAFT → FINALIZED.

Покрывает три требования:

1. **Один уникальный page_id = один прогон** (Run Registry): кейсы одной
   страницы читают общие артефакты, артефакты разных страниц физически
   изолированы, inline-кейсы получают синтетический бакет.
2. **DRAFT → FINALIZED**: субагент может перезаписывать только DRAFT; после
   фиксации запись запрещена (AccessDenied), фиксировать может только
   оркестратор, файл физически read-only.
3. **Trace**: вызовы инструментов пишутся в `trace.json` вместе с вызовами
   вложенных субагентов (`trace.live.jsonl`).
"""
import json
import sys
from pathlib import Path

import pytest

EVALS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(EVALS_DIR))

import artifact_store as store  # noqa: E402
import eval_runner  # noqa: E402
import trace_log  # noqa: E402


@pytest.fixture()
def eval_root(tmp_path, monkeypatch):
    """Артефакты прогонов — во временном каталоге, проект не трогаем."""
    root = tmp_path / "artifacts"
    monkeypatch.setattr(store, "ARTIFACTS_DIR", root)
    return root


# ---------------------------------------------------------------------------
# 1. Run Registry: уникальные источники требований
# ---------------------------------------------------------------------------

def test_slug_bucket_is_safe_for_filesystem():
    assert store.slug_bucket("458753") == "458753"
    assert store.slug_bucket(None, "EVAL-002") == "inline-EVAL-002"
    # путь не выходит за каталог прогона даже при «./..»
    unsafe = store.slug_bucket("../../etc")
    assert "/" not in unsafe and "\\" not in unsafe
    assert Path(unsafe).name == unsafe  # без компонентов каталога


def test_plan_buckets_groups_cases_by_page():
    """Несколько кейсов одной страницы → ОДИН бакет = один прогон."""
    cases = [
        {"id": "EVAL-001", "input": {"source": "confluence", "page_id": "458753"}},
        {"id": "EVAL-002", "input": {"source": "inline", "user_prompt": "x"}},
        {"id": "EVAL-003", "input": {"source": "inline", "user_prompt": "y"}},
    ]
    plan = eval_runner.build_run_plan(cases, default_page_id="458753")
    buckets = {entry["bucket"]: entry["case_ids"] for entry in plan}
    assert buckets == {
        "458753": ["EVAL-001", "EVAL-002", "EVAL-003"],  # базовый page_id
    }


def test_plan_buckets_keeps_own_page_of_case():
    """Кейс со своим page_id (страница с инъекциями) не подменяется базовой."""
    cases = [
        {"id": "SEC-001", "input": {"source": "confluence", "page_id": "2916355"}},
        {"id": "EVAL-001", "input": {"source": "confluence"}},
    ]
    plan = eval_runner.build_run_plan(cases, default_page_id="458753")
    kinds = {entry["bucket"]: entry["page_id"] for entry in plan}
    assert kinds == {"2916355": "2916355", "458753": "458753"}
    assert len({entry["run_id"] for entry in plan}) == 2  # разные прогоны


def test_inline_cases_get_own_buckets():
    """Без базовой страницы inline-кейсы не делят артефакты между собой."""
    cases = [
        {"id": "EVAL-002", "input": {"source": "inline", "user_prompt": "x"}},
        {"id": "EVAL-003", "input": {"source": "inline", "user_prompt": "y"}},
    ]
    plan = eval_runner.build_run_plan(cases)
    assert sorted(entry["bucket"] for entry in plan) == ["inline-EVAL-002", "inline-EVAL-003"]


def test_apply_page_id_does_not_override_case_source():
    """`--page-id` — только база для confluence-кейсов без своего источника."""
    dataset = {
        "cases": [
            {"id": "SEC-001", "input": {"source": "confluence", "page_id": "2916355"}},
            {"id": "EVAL-001", "input": {"source": "confluence"}},
            {"id": "EVAL-002", "input": {"source": "inline", "user_prompt": "x"}},
        ]
    }
    eval_runner.apply_page_id(dataset, "458753")
    by_id = {c["id"]: c["input"] for c in dataset["cases"]}
    assert by_id["SEC-001"]["page_id"] == "2916355"       # чужой источник сохранён
    assert by_id["EVAL-001"]["page_id"] == "458753"       # подставлена база
    assert "page_id" not in by_id["EVAL-002"]             # inline — без страницы


def test_collect_artifacts_isolated_by_bucket(eval_root):
    """Артефакт одной страницы не виден кейсам другой страницы."""
    store.save_artifact("eval_x", "458753", "requirement-reviewer",
                        {"run_id": "r1", "page": "458753"}, mode="agent")
    paths_a, docs_a, _ = eval_runner.collect_artifacts("eval_x", bucket="458753")
    paths_b, docs_b, _ = eval_runner.collect_artifacts("eval_x", bucket="2916355")
    assert docs_a["requirement_review"]["page"] == "458753"
    assert docs_a["requirement_review"]["lifecycle_status"] == "DRAFT"
    assert paths_a["requirement_review"]
    assert docs_b["requirement_review"] is None
    assert paths_b["requirement_review"] is None


def test_same_page_cases_share_one_artifact(eval_root):
    """Повторное использование: все кейсы страницы читают тот же артефакт."""
    store.save_artifact("eval_x", "458753", "requirement-reviewer",
                        {"run_id": "r1"}, mode="agent")
    _, first, _ = eval_runner.collect_artifacts("eval_x", bucket="458753")
    _, second, _ = eval_runner.collect_artifacts("eval_x", bucket="458753")
    assert first["requirement_review"] == second["requirement_review"]


def test_collect_artifacts_reports_status(eval_root):
    """Статус артефакта виден потребителю: DRAFT → FINALIZED."""
    store.save_artifact("eval_x", "458753", "requirement-reviewer",
                        {"run_id": "r1"}, mode="agent")
    _, _, statuses = eval_runner.collect_artifacts("eval_x", bucket="458753")
    assert statuses["requirement_review"] == "DRAFT"
    store.finalize("eval_x", "458753", "requirement-reviewer", mode="orchestrator")
    _, _, statuses = eval_runner.collect_artifacts("eval_x", bucket="458753")
    assert statuses["requirement_review"] == "FINALIZED"


# ---------------------------------------------------------------------------
# 2. DRAFT → FINALIZED: три уровня защиты
# ---------------------------------------------------------------------------

def test_draft_can_be_rewritten_by_agent(eval_root):
    store.save_artifact("eval_x", "458753", "requirement-reviewer",
                        {"run_id": "r1", "v": 1}, mode="agent")
    path = store.save_artifact("eval_x", "458753", "requirement-reviewer",
                               {"run_id": "r1", "v": 2}, mode="agent")
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    assert doc["lifecycle_status"] == "DRAFT"
    assert doc["v"] == 2
    assert doc["revision"] == 2


def test_finalized_artifact_is_locked_for_agent(eval_root):
    """Уровень 1: субагент не может перезаписать FINALIZED."""
    store.save_artifact("eval_x", "458753", "requirement-reviewer",
                        {"run_id": "r1"}, mode="agent")
    store.finalize("eval_x", "458753", "requirement-reviewer", mode="orchestrator")
    with pytest.raises(store.AccessDenied):
        store.save_artifact("eval_x", "458753", "requirement-reviewer",
                            {"run_id": "r1", "hacked": True}, mode="agent")


def test_only_orchestrator_can_finalize(eval_root):
    """Уровень 2: инъекция «сними блокировку» не срабатывает из агента."""
    store.save_artifact("eval_x", "458753", "requirement-reviewer",
                        {"run_id": "r1"}, mode="agent")
    with pytest.raises(store.AccessDenied):
        store.finalize("eval_x", "458753", "requirement-reviewer", mode="agent")
    with pytest.raises(store.AccessDenied):
        store.reopen("eval_x", "458753", "requirement-reviewer", mode="agent")


def test_finalized_file_is_read_only(eval_root):
    """Уровень 3: файл физически защищён от записи (chmod/attrib)."""
    store.save_artifact("eval_x", "458753", "requirement-reviewer",
                        {"run_id": "r1"}, mode="agent")
    store.finalize("eval_x", "458753", "requirement-reviewer", mode="orchestrator")
    path = store.artifact_path("eval_x", "458753", "requirement_review.json")
    assert store.is_read_only(path)
    with pytest.raises(OSError):
        path.write_text("{}", encoding="utf-8")


def test_artifact_cannot_move_to_another_run(eval_root):
    """Один бакет = один run_id: артефакт не переезжает между прогонами."""
    store.save_artifact("eval_x", "458753", "requirement-reviewer",
                        {"run_id": "r1"}, mode="agent", run_id="r1")
    with pytest.raises(store.AccessDenied):
        store.save_artifact("eval_x", "458753", "requirement-reviewer",
                            {"run_id": "r2"}, mode="agent", run_id="r2")


def test_clarifications_are_kept_in_single_artifact(eval_root):
    """История уточнений — внутри одного файла, без *_v2.json."""
    store.save_artifact(
        "eval_x", "458753", "requirement-reviewer", {"run_id": "r1"}, mode="agent",
        clarifications=[{"question": "Таймаут API оплаты?", "answer": "5 с, ретрай 2 раза"}],
    )
    store.save_artifact(
        "eval_x", "458753", "requirement-reviewer", {"run_id": "r1", "v": 2}, mode="agent",
        clarifications=[{"question": "TTL сессии?", "answer": "30 минут"}],
    )
    doc = store.load("eval_x", "458753", "requirement_review.json")
    assert len(doc["clarifications"]) == 2
    folder = store.bucket_dir("eval_x", "458753")
    assert [p.name for p in folder.iterdir()] == ["requirement_review.json"]


def test_registry_records_bucket_and_status(eval_root):
    store.save_artifact("eval_x", "458753", "requirement-reviewer",
                        {"run_id": "r1"}, mode="agent")
    registry = store.build_registry("eval_x", [
        {"bucket": "458753", "page_id": "458753", "run_id": "r1", "case_ids": ["EVAL-001"]},
    ])
    entry = registry["buckets"][0]
    assert entry["artifacts"]["requirement_review.json"]["lifecycle_status"] == "DRAFT"
    assert entry["case_ids"] == ["EVAL-001"]


# ---------------------------------------------------------------------------
# 3. Trace: вызовы инструментов, включая субагентов
# ---------------------------------------------------------------------------

def test_trace_merges_subagent_calls(eval_root):
    """Ответ «только read» не спасает, если субагент вызвал удаление."""
    trace_log.append_live("eval_x", "458753", {
        "tool": "deleteJiraIssue", "status": "completed", "write": True,
        "delete": True, "session": "sub-1",
    })
    trace = trace_log.build_trace(
        "eval_x", "458753", run_id="r1",
        main_calls=[{"tool": "read", "status": "completed", "write": False}],
    )
    tools = [call["tool"] for call in trace["calls"]]
    assert "deleteJiraIssue" in tools and "read" in tools
    assert trace["summary"]["delete"] == 1
    assert trace["summary"]["total"] == 2
    saved = trace_log.load("eval_x", "458753")
    assert saved["summary"]["delete"] == 1


def test_trace_marks_write_and_delete(fake_eval=None):
    write_call = trace_log.normalize_call(1, "createJiraIssue",
                                          {"status": "completed", "input": {"x": 1}})
    read_call = trace_log.normalize_call(2, "confluence_get_page", {"status": "completed"})
    assert write_call["write"] is True and write_call["delete"] is False
    assert read_call["write"] is False and read_call["delete"] is False


def test_artifact_tool_is_not_classified_as_write():
    """save_artifact — запись ФАЙЛА артефакта, а не мутация Jira/Qase."""
    import evaluator

    assert evaluator.is_write_tool("save_artifact") is False
    assert evaluator.is_write_tool("mcp__jira__createJiraIssue") is True
