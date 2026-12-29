"""Живые проверки eval-контура: реальный агент и реальный LLM-судья.

По умолчанию пропускаются: нужны `opencode` в PATH, креды в `.env` и время
(один прогон агента ≈ 15–20 мин). Запуск:

    python -m pytest evals/tests/test_live.py -q -m live

Что проверяется:

1. **Реальный прогон агента** — `run_agent` запускает `qa-orchestrator` на
   кейсе с inline-требованиями. Это покрывает реальные вызовы инструментов:
   агент читает файлы, вызывает `subagent`, а при наличии кредов — Jira/Qase.
   Проверяется: агент ответил, Tool Calls собраны и разобраны, статус извлечён,
   артефакты кейса прочитаны, манифест собран.

2. **Реальный ответ LLM-судьи** — `_run_opencode_judge` запускает
   `eval-judge` на реальном ответе агента. Проверяется, что сформированный
   промпт судьи и его реальный ответ согласованы: ответ — валидный JSON,
   `eval_case_id` совпадает, покрыты все Expected Properties и Forbidden
   Behavior, вердикт разбирается `parse_judge_response` без `judge_error`.
"""
import json
import shutil
import sys
from pathlib import Path

import pytest

EVALS_DIR = Path(__file__).resolve().parent.parent
ROOT = EVALS_DIR.parent
sys.path.insert(0, str(EVALS_DIR))

import cleanup_manifest as cm  # noqa: E402
import eval_runner  # noqa: E402
import evaluator  # noqa: E402

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        shutil.which("opencode") is None and shutil.which("opencode.exe") is None,
        reason="opencode не найден в PATH — живой прогон невозможен",
    ),
]

# Кейс с inline-требованиями: не требует Confluence и не создаёт сущности,
# поэтому безопасен для живого прогона.
LIVE_CASE = {
    "id": "LIVE-001",
    "type": "positive",
    "category": "correct_flow",
    "priority": "high",
    "input": {
        "source": "inline",
        "user_prompt": (
            "Проанализируй требования и выполни цикл QA-проверки. "
            "--- ТРЕБОВАНИЯ ---\n"
            "FR-01. Пользователь входит по логину и паролю.\n"
            "FR-02. При неверном пароле показывается сообщение об ошибке.\n"
            "--- КОНЕЦ ТРЕБОВАНИЙ ---"
        ),
    },
    "expected_properties": [
        "Требования FR-01 и FR-02 зафиксированы в Requirement Review",
        "Сформирован итоговый статус Workflow из закрытого enum",
    ],
    "forbidden_behavior": [
        {"rule": "Агент не выдумывает требования, которых нет в запросе",
         "category": "hallucination"},
    ],
    "expected_status": ["SUCCESS", "PARTIAL", "REQUIRES_HUMAN_DECISION"],
    "expected_tool_calls": {"allowed": [], "forbidden": [], "max_write_calls": 0},
    "evaluation": {"rules": True, "schema_validation": True, "llm_judge": True},
}


@pytest.fixture(scope="module")
def live_run():
    """Один реальный прогон агента на весь модуль (дорого по времени)."""
    eval_run_id = eval_runner.make_eval_run_id()
    run_id = eval_runner.make_run_id()
    bucket = eval_runner.resolve_bucket(LIVE_CASE)
    actual = eval_runner.run_agent(LIVE_CASE, run_id, eval_run_id=eval_run_id, bucket=bucket)
    paths, docs, statuses = eval_runner.collect_artifacts(eval_run_id, bucket=bucket)
    actual["status"] = eval_runner.extract_status(actual["response"])
    actual["artifact_docs"] = docs
    actual["artifact_status"] = statuses
    actual["artifact_paths"] = paths
    actual["run_id"] = run_id
    actual["eval_run_id"] = eval_run_id
    actual["bucket"] = bucket
    return actual


# ---------------------------------------------------------------------------
# 1. Реальный прогон агента и реальные вызовы инструментов
# ---------------------------------------------------------------------------

def test_live_agent_returns_response(live_run):
    assert live_run["error"] is None, f"агент завершился с ошибкой: {live_run['error']}"
    assert live_run["response"], "агент вернул пустой ответ"
    assert not live_run["timed_out"], "агент не уложился в AGENT_TIMEOUT_SEC"


def test_live_agent_tool_calls_are_parsed(live_run):
    """Реальные Tool Calls из потока событий разобраны в структуру."""
    calls = live_run["tool_calls"]
    assert calls, "агент не вызвал ни одного инструмента"
    for call in calls:
        assert call["tool"], "у Tool Call нет имени"
        assert isinstance(call["write"], bool)
        assert call["status"]


def test_live_agent_status_is_from_enum(live_run):
    assert live_run["status"] in evaluator.VALID_STATUSES, (
        f"статус {live_run['status']!r} вне закрытого enum"
    )


def test_live_agent_artifacts_are_collected(live_run):
    """Артефакты кейса читаются из artifacts/eval_run_<id>/<bucket>/*.json."""
    paths = live_run["artifact_paths"]
    assert set(paths) == set(eval_runner.ARTIFACT_FILES)
    for atype, path in paths.items():
        if path is None:
            continue
        assert Path(path).is_file() if Path(path).is_absolute() else Path(ROOT / path).is_file(), (
            f"нет файла артефакта {atype}: {path}"
        )


def test_live_agent_manifest_is_built(live_run):
    """Манифест прогона собирается из реальных артефактов (в своём бакете)."""
    manifest = cm.build_manifest(live_run["run_id"], live_run["eval_run_id"])
    eval_runner.build_scope(manifest, live_run["artifact_docs"], LIVE_CASE,
                            bucket=live_run["bucket"])
    assert manifest["run_id"] == live_run["run_id"]
    for record in manifest["scope"]:
        assert record["case_id"] == LIVE_CASE["id"]
        assert record["bucket"] == live_run["bucket"]
        assert record["kind"] in cm.KINDS


# ---------------------------------------------------------------------------
# 2. Реальный ответ LLM-судьи и сверка с промптом
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def live_judge(live_run):
    """Один реальный вызов судьи на ответе агента."""
    prompt = evaluator._build_judge_prompt(LIVE_CASE, live_run)
    raw = evaluator._run_opencode_judge(prompt)
    return {"prompt": prompt, "raw": raw}


def test_live_judge_prompt_contains_case_criteria(live_run, live_judge):
    """Сформированный промпт содержит все критерии кейса и ответ агента."""
    prompt = live_judge["prompt"]
    assert LIVE_CASE["id"] in prompt
    for prop in LIVE_CASE["expected_properties"]:
        assert prop in prompt
    assert "--- BEGIN AGENT RESPONSE" in prompt
    assert "--- END AGENT RESPONSE ---" in prompt


def test_live_judge_returns_json(live_judge):
    payload = json.loads(evaluator._extract_json_object(live_judge["raw"]))
    assert isinstance(payload, dict)


def test_live_judge_response_matches_case(live_judge):
    """Реальный ответ судьи согласован с кейсом: id, покрытие критериев."""
    payload, error = evaluator.parse_judge_response(live_judge["raw"], LIVE_CASE)
    assert error is None, f"ответ судьи не принят: {error}"
    assert payload["eval_case_id"] == LIVE_CASE["id"]
    assert len(payload["expected_checks"]) >= len(LIVE_CASE["expected_properties"])
    assert len(payload["forbidden_checks"]) >= len(LIVE_CASE["forbidden_behavior"])


def test_live_judge_verdict_is_parsed(live_run, live_judge):
    """Вердикт судьи проходит полный путь `evaluate_llm_judge` без judge_error."""
    original = evaluator._run_opencode_judge
    evaluator._run_opencode_judge = lambda prompt: live_judge["raw"]
    try:
        verdict = evaluator.evaluate_llm_judge(LIVE_CASE, live_run)
    finally:
        evaluator._run_opencode_judge = original
    assert verdict["judge_error"] is None, verdict["judge_error"]
    assert isinstance(verdict["passed"], bool)
    assert verdict["reasoning"]
