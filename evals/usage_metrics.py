"""Метрики прогона агента и eval-прогона (оба уровня).

Что считается:
* **прогон агента** (`bucket`): длительность, токены, стоимость $ — из событий
  `opencode run --format json` (событие `step_finish` несёт tokens/cost);
* **eval-прогон**: сумма по всем прогонам агентов + собственные накладные;
* **судья**: отдельно токены и стоимость, иначе стоимость судьи нельзя
  отделить от стоимости агента.

Стоимость берётся из поля `cost` событий прогона (его отдаёт провайдер);
если провайдер её не отдал (`0`), метрика помечается `cost_estimated: false`.
"""
from __future__ import annotations


def run_metrics(execution: dict) -> dict:
    """Метрики одного прогона агента (по источнику требований)."""
    return {
        "bucket": execution.get("bucket"),
        "page_id": execution.get("page_id"),
        "run_id": execution.get("run_id"),
        "case_id": execution.get("case_id"),
        "executed": bool(execution.get("executed")),
        "duration_ms": int(execution.get("latency_ms") or 0),
        "tokens": int(execution.get("tokens_used") or 0),
        "cost_usd": round(float(execution.get("cost") or 0.0), 6),
    }


def agent_metrics(executions: list[dict]) -> dict:
    """Сводка по всем прогонам агентов."""
    runs = [run_metrics(item) for item in executions if item]
    executed = [item for item in runs if item["executed"]]
    return {
        "runs": runs,
        "executed_runs": len(executed),
        "duration_ms": sum(item["duration_ms"] for item in runs),
        "tokens": sum(item["tokens"] for item in runs),
        "cost_usd": round(sum(item["cost_usd"] for item in runs), 6),
    }


def judge_metrics(judge_runs: list[dict] | None) -> dict:
    """Сводка по судье: токены и стоимость (отдельно от агентов)."""
    runs = list(judge_runs or [])
    return {
        "runs": len(runs),
        "duration_ms": sum(int(item.get("duration_ms") or 0) for item in runs),
        "tokens": sum(int(item.get("tokens_used") or 0) for item in runs),
        "cost_usd": round(sum(float(item.get("cost") or 0.0) for item in runs), 6),
    }


def build_metrics_block(executions: list[dict], judge_runs: list[dict] | None,
                        total_duration_ms: int) -> dict:
    """Блок `metrics.runs`: прогоны агентов + судья + итог eval-прогона."""
    agents = agent_metrics(executions)
    judge = judge_metrics(judge_runs)
    return {
        "agent": agents,
        "judge": judge,
        "eval_run": {
            "duration_ms": int(total_duration_ms),
            "tokens": agents["tokens"] + judge["tokens"],
            "cost_usd": round(agents["cost_usd"] + judge["cost_usd"], 6),
        },
        "currency": "USD",
    }
