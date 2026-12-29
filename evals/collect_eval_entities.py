"""Собрать список сущностей, созданных eval-прогонами, для последующей очистки.

Сканирует артефакты eval-прогонов `artifacts/eval_run_<eval_run_id>/<bucket>/`,
где `bucket` — источник требований (`<page_id>` или `inline-<case_id>`).
Внутри бакета лежит по одному артефакту субагента (`requirement_review.json`,
`jira_tasks.json`, `test_model.json`) в envelope-формате
(`status` + `payload`); извлекается `payload`. Артефакты обычного Workflow
(`artifacts/run_*`) не читаются. Никаких запросов к Jira/Qase не делает —
только читает артефакты.

Источник данных — тот же, что у `eval_runner.build_scope` (по нему работает
очистка): `jira_tool_result.created[]` и `qase_tool_result.created[]`
(`entity_type` = `suite` / `child_suite` / `test_case` + `qase_id`).
Дерево `test_suites` для сбора Qase-сущностей не используется: у Suite там нет
`qase_id`, поэтому Suite терялись.

Использование:
    python evals/collect_eval_entities.py

Вывод — только в консоль. Машинно-читаемые данные для очистки уже есть в
манифестах прогонов (`evals/results/runs/<run_id>/manifest.json`).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import artifact_store as store

ROOT = Path(__file__).resolve().parent.parent
ARTIFACTS = ROOT / "artifacts"
EVAL_DIR_PREFIX = store.EVAL_RUN_PREFIX

# entity_type из qase_tool_result.created -> вид сущности в отчёте.
QASE_KIND_BY_ENTITY_TYPE = {
    "suite": "qase_suite",
    "child_suite": "qase_suite",
    "test_case": "qase_case",
}


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    if not isinstance(doc, dict):
        return {}
    # Артефакт хранится в envelope-обёртке: содержимое — в payload.
    return store.unwrap(doc)


def _is_reused(item: dict) -> bool:
    return bool(item.get("reused_existing_id") or item.get("duplicate_of"))


def _scan_bucket(eval_run_id: str, bucket_dir: Path) -> dict:
    """Сущности одного бакета (источника требований)."""
    jira_doc = _load_json(bucket_dir / store.AGENT_ARTIFACTS["task-designer"])
    test_doc = _load_json(bucket_dir / store.AGENT_ARTIFACTS["test-designer"])
    return {"jira": jira_doc, "test": test_doc}


def collect() -> dict:
    """Собрать созданные прогонами сущности Jira/Qase из артефактов eval-прогонов."""
    result = {"jira": [], "qase": [], "runs": [], "buckets": []}

    if not ARTIFACTS.exists():
        return result

    for eval_dir in sorted(p for p in ARTIFACTS.iterdir() if p.is_dir()):
        if not eval_dir.name.startswith(EVAL_DIR_PREFIX):
            continue
        eval_run_id = eval_dir.name[len(EVAL_DIR_PREFIX):]
        run_entry = {"eval_run_id": eval_run_id, "jira_created": 0, "qase_created": 0,
                     "buckets": []}
        for bucket_dir in sorted(p for p in eval_dir.iterdir() if p.is_dir()):
            bucket = bucket_dir.name
            if bucket.startswith(("_", ".")):
                continue
            docs = _scan_bucket(eval_run_id, bucket_dir)
            if not docs["jira"] and not docs["test"]:
                continue
            entry = {"eval_run_id": eval_run_id, "bucket": bucket,
                     "jira_created": 0, "qase_created": 0}

            for item in (docs["jira"].get("jira_tool_result") or {}).get("created") or []:
                if not isinstance(item, dict) or not item.get("key"):
                    continue
                result["jira"].append({
                    "eval_run_id": eval_run_id,
                    "bucket": bucket,
                    "run_id": docs["jira"].get("run_id"),
                    "local_id": item.get("local_id"),
                    "issue_key": item.get("key"),
                    "summary": item.get("summary"),
                    "reused_existing": _is_reused(item),
                })
                entry["jira_created"] += 1

            qase_result = docs["test"].get("qase_tool_result") or {}
            project = qase_result.get("project_code")
            for item in qase_result.get("created") or []:
                if not isinstance(item, dict):
                    continue
                kind = QASE_KIND_BY_ENTITY_TYPE.get(item.get("entity_type"))
                qase_id = item.get("qase_id")
                if not kind or not qase_id:
                    continue
                result["qase"].append({
                    "eval_run_id": eval_run_id,
                    "bucket": bucket,
                    "run_id": docs["test"].get("run_id"),
                    "kind": kind,
                    "entity_type": item.get("entity_type"),
                    "qase_id": str(qase_id),
                    "local_id": item.get("local_id"),
                    "title": item.get("title") or item.get("name"),
                    "parent_qase_id": item.get("parent_qase_id") or item.get("qase_parent_suite_id"),
                    "project": project,
                    "reused_existing": _is_reused(item),
                })
                entry["qase_created"] += 1

            if entry["jira_created"] or entry["qase_created"]:
                result["buckets"].append(entry)
                run_entry["jira_created"] += entry["jira_created"]
                run_entry["qase_created"] += entry["qase_created"]
                run_entry["buckets"].append(bucket)

        if run_entry["jira_created"] or run_entry["qase_created"]:
            result["runs"].append(run_entry)

    return result


def main(argv: list[str]) -> int:
    data = collect()

    print("=== СУЩНОСТИ, СОЗДАННЫЕ EVAL-ПРОГОНАМИ ===\n")
    if not data["jira"] and not data["qase"]:
        print("Подтверждённых внешних ID не найдено: в artifacts/eval_run_*/<bucket>/ нет "
              "записей в jira_tool_result.created / qase_tool_result.created.")
        return 0

    print(f"Jira-задачи ({len(data['jira'])}):")
    for row in data["jira"]:
        reused = " (переиспользована)" if row.get("reused_existing") else ""
        print(f"  {row['issue_key']:<12} местный ID={row['local_id']}  "
              f"{row['eval_run_id']}/{row['bucket']}  run={row['run_id']}{reused}")

    suites = [r for r in data["qase"] if r["kind"] == "qase_suite"]
    cases = [r for r in data["qase"] if r["kind"] == "qase_case"]
    print(f"\nQase Suite ({len(suites)}):")
    for row in suites:
        reused = " (переиспользован)" if row.get("reused_existing") else ""
        parent = f" parent={row['parent_qase_id']}" if row.get("parent_qase_id") else ""
        print(f"  suite_id={row['qase_id']:<10} {str(row['title'])[:60]}"
              f"{parent}  {row['eval_run_id']}/{row['bucket']}{reused}")
    print(f"\nQase-кейсы ({len(cases)}):")
    for row in cases:
        reused = " (переиспользован)" if row.get("reused_existing") else ""
        print(f"  case_id={row['qase_id']:<10} {str(row['title'])[:60]}  "
              f"{row['eval_run_id']}/{row['bucket']}{reused}")

    return 0


if __name__ == "__main__":
    import sys

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

    sys.exit(main(sys.argv))
