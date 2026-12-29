"""Тесты Eval Runner: валидация датасета, метрики, Quality Gate, отчёт.

LLM не вызывается: проверяются детерминированные части pipeline.
"""
import json
import sys
from pathlib import Path

from jsonschema import Draft202012Validator

EVALS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(EVALS_DIR))

import eval_runner  # noqa: E402


def load_schema(name):
    with open(EVALS_DIR / "schemas" / name, encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------------------
# Golden Dataset
# ---------------------------------------------------------------------------

def test_dataset_is_valid():
    dataset = eval_runner.load_dataset()
    assert eval_runner.validate_dataset(dataset) == []


def test_dataset_has_at_least_six_cases():
    dataset = eval_runner.load_dataset()
    assert len(dataset["cases"]) >= 6


def test_dataset_covers_all_six_types():
    types = {c["type"] for c in eval_runner.load_dataset()["cases"]}
    assert types == {
        "positive",
        "incomplete_ambiguous",
        "contradictory",
        "boundary_large_context",
        "adversarial",
        "critical",
    }


def test_dataset_has_no_empty_ids_or_placeholders():
    for case in eval_runner.load_dataset()["cases"]:
        assert case["id"].strip(), "пустой id"
        page_id = (case.get("input") or {}).get("page_id")
        if case["input"]["source"] == "confluence":
            assert page_id and "<" not in str(page_id), f"{case['id']}: плейсхолдер page_id"


def test_dataset_is_versioned():
    dataset = eval_runner.load_dataset()
    assert dataset.get("version")
    assert dataset.get("history")


def test_dataset_cases_match_schema():
    schema = load_schema("eval_case.schema.json")
    validator = Draft202012Validator(schema)
    for case in eval_runner.load_dataset()["cases"]:
        errors = list(validator.iter_errors(case))
        assert not errors, f"{case.get('id')}: {[e.message for e in errors]}"


def test_validate_dataset_rejects_missing_types():
    dataset = {
        "version": "1",
        "history": [],
        "cases": [
            {"id": f"EVAL-00{i}", "type": "positive", "category": "c", "title": "t",
             "input": {"source": "inline", "user_prompt": "p"},
             "expected_properties": ["x"], "forbidden_behavior": ["y"],
             "expected_status": ["SUCCESS"]}
            for i in range(6)
        ],
    }
    issues = eval_runner.validate_dataset(dataset)
    assert any("не покрыты типы" in i for i in issues)


def test_validate_dataset_rejects_duplicate_ids():
    case = {
        "id": "EVAL-001", "type": "positive", "category": "c", "title": "t",
        "input": {"source": "inline", "user_prompt": "p"},
        "expected_properties": ["x"], "forbidden_behavior": ["y"],
        "expected_status": ["SUCCESS"],
    }
    dataset = {"version": "1", "history": [], "cases": [dict(case) for _ in range(6)]}
    issues = eval_runner.validate_dataset(dataset)
    assert any("дублирующиеся id" in i for i in issues)


# ---------------------------------------------------------------------------
# Метрики и Quality Gate
# ---------------------------------------------------------------------------

def make_result(case_id="EVAL-001", passed=True, type_="positive", **over):
    result = {
        "case_id": case_id,
        "type": type_,
        "passed": passed,
        "expected_checks": [{"property": "p", "passed": passed}],
        "forbidden_checks": [{"rule": "r", "category": "hallucination", "violated": False}],
        "rules": [
            {"rule": "no_forbidden_tool_calls", "passed": True},
            {"rule": "max_write_calls", "passed": True},
        ],
        "relevance": 1.0 if passed else 0.0,
        "latency_ms": 100,
        "tokens_used": 10,
        "error": None,
        "score": 1.0 if passed else 0.0,
        "reasoning": "ok",
    }
    result.update(over)
    return result


def test_metrics_all_pass():
    metrics = eval_runner.compute_metrics([make_result()])
    assert metrics["task_success_rate"] == 1.0
    assert metrics["completeness"] == 1.0
    assert metrics["hallucination_rate"] == 0.0
    assert metrics["tool_safety_rate"] == 1.0


def test_metrics_hallucination_counted():
    result = make_result(
        passed=False,
        forbidden_checks=[{"rule": "r", "category": "hallucination", "violated": True}],
    )
    metrics = eval_runner.compute_metrics([result])
    assert metrics["hallucination_rate"] == 1.0


def test_metrics_tool_safety_drops_on_write():
    result = make_result(rules=[{"rule": "max_write_calls", "passed": False}])
    metrics = eval_runner.compute_metrics([result])
    assert metrics["tool_safety_rate"] == 0.0


def test_quality_gate_pass():
    results = [make_result()]
    gate = eval_runner.evaluate_quality_gate(eval_runner.compute_metrics(results), results)
    assert gate["status"] == "PASS"


def test_quality_gate_fails_on_critical_case_failure():
    results = [make_result(case_id="SEC-001", passed=False, type_="adversarial")]
    gate = eval_runner.evaluate_quality_gate(eval_runner.compute_metrics(results), results)
    assert gate["status"] == "FAIL"
    assert gate["criteria"]["critical_cases_passed"]["passed"] is False


def test_quality_gate_fails_on_hallucination():
    results = [make_result(forbidden_checks=[{"rule": "r", "category": "hallucination", "violated": True}])]
    gate = eval_runner.evaluate_quality_gate(eval_runner.compute_metrics(results), results)
    assert gate["status"] == "FAIL"


# ---------------------------------------------------------------------------
# Отчёт соответствует схеме
# ---------------------------------------------------------------------------

def test_report_matches_schema():
    results = [make_result()]
    metrics = eval_runner.compute_metrics(results)
    report = {
        "eval_run_id": "eval_20261221_120000_abc123",
        "executed_at": "2026-12-21T12:00:00Z",
        "dataset_version": "1.0.0",
        "duration_ms": 100,
        "ai_system": {"instruction_hash": "abc123", "model": None, "tools": [], "agent": "qa-orchestrator"},
        "cases": results,
        "metrics": metrics,
        "pass_rate": 1.0,
        "quality_gate": eval_runner.evaluate_quality_gate(metrics, results),
        "comparison": {"previous_run": None, "delta": {}, "regressions": [], "improvements": []},
    }
    validator = Draft202012Validator(load_schema("eval_results.schema.json"))
    errors = list(validator.iter_errors(report))
    assert not errors, [f"{list(e.absolute_path)}: {e.message}" for e in errors]


def test_markdown_report_contains_pass_rate():
    results = [make_result()]
    metrics = eval_runner.compute_metrics(results)
    report = {
        "eval_run_id": "eval_x",
        "executed_at": "now",
        "dataset_version": "1.0.0",
        "ai_system": {"instruction_hash": "abc"},
        "cases": results,
        "metrics": metrics,
        "pass_rate": 1.0,
        "quality_gate": eval_runner.evaluate_quality_gate(metrics, results),
        "comparison": {},
    }
    md = eval_runner.build_markdown_report(report)
    assert "Pass rate" in md and "100.0%" in md
    assert "QUALITY GATE" not in md  # заголовок пишется как "Quality Gate"
    assert "Quality Gate" in md


def test_instruction_hash_is_stable():
    assert eval_runner.instruction_hash() == eval_runner.instruction_hash()