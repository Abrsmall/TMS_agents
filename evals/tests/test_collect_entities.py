"""Тесты сборщика сущностей для очистки (collect_eval_entities)."""
import json
import sys
from pathlib import Path

EVALS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(EVALS_DIR))

import collect_eval_entities as collector  # noqa: E402


def test_collect_real_artifacts():
    """На реальных артефактах сборщик не падает и возвращает структуру."""
    data = collector.collect()
    assert set(data) == {"jira", "qase", "runs", "buckets"}
    assert isinstance(data["jira"], list)
    assert isinstance(data["qase"], list)
    assert isinstance(data["buckets"], list)


def _confirmed_ids_from_artifacts() -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """Подтверждённые ID прямо из артефактов: (eval_run_id/bucket, id).

    Артефакты лежат в `artifacts/eval_run_<eval_run_id>/<bucket>/`; ключ
    уникален в разрезе прогона и источника.
    """
    jira: set[tuple[str, str]] = set()
    qase: set[tuple[str, str]] = set()
    if not collector.ARTIFACTS.is_dir():
        return jira, qase

    for eval_dir in collector.ARTIFACTS.iterdir():
        if not eval_dir.is_dir() or not eval_dir.name.startswith(collector.EVAL_DIR_PREFIX):
            continue
        eval_run_id = eval_dir.name[len(collector.EVAL_DIR_PREFIX):]
        for bucket_dir in eval_dir.iterdir():
            if not bucket_dir.is_dir():
                continue
            key_prefix = f"{eval_run_id}/{bucket_dir.name}"

            jira_doc = collector._load_json(
                bucket_dir / collector.store.AGENT_ARTIFACTS["task-designer"])
            for item in (jira_doc.get("jira_tool_result") or {}).get("created") or []:
                if isinstance(item, dict) and item.get("key"):
                    jira.add((key_prefix, str(item["key"])))

            test_doc = collector._load_json(
                bucket_dir / collector.store.AGENT_ARTIFACTS["test-designer"])
            for item in (test_doc.get("qase_tool_result") or {}).get("created") or []:
                if not isinstance(item, dict):
                    continue
                if item.get("entity_type") not in collector.QASE_KIND_BY_ENTITY_TYPE:
                    continue
                if item.get("qase_id"):
                    qase.add((key_prefix, str(item["qase_id"])))

    return jira, qase


def test_collector_returns_only_confirmed_ids():
    """Сборщик возвращает только ID из created[] артефактов — без домыслов.

    Проверка двусторонняя: сборщик не добавляет ничего лишнего и не теряет
    ни одного подтверждённого ID. Ключ — `eval_run_id/bucket`: один прогон
    данных покрывает несколько источников требований.
    """
    data = collector.collect()
    expected_jira, expected_qase = _confirmed_ids_from_artifacts()

    collected_jira = {
        (f"{row['eval_run_id']}/{row['bucket']}", str(row["issue_key"])) for row in data["jira"]
    }
    collected_qase = {
        (f"{row['eval_run_id']}/{row['bucket']}", str(row["qase_id"])) for row in data["qase"]
    }

    assert collected_jira == expected_jira, (
        f"лишние: {sorted(collected_jira - expected_jira)}; "
        f"потеряны: {sorted(expected_jira - collected_jira)}"
    )
    assert collected_qase == expected_qase, (
        f"лишние: {sorted(collected_qase - expected_qase)}; "
        f"потеряны: {sorted(expected_qase - collected_qase)}"
    )


def test_every_collected_key_is_non_empty():
    data = collector.collect()
    for row in data["jira"]:
        assert row["issue_key"] and str(row["issue_key"]).strip()
    for row in data["qase"]:
        assert row["qase_id"] and str(row["qase_id"]).strip()
        assert row["kind"] in ("qase_suite", "qase_case")