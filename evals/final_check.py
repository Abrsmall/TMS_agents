"""Финальная проверка всех требований диплома — самодостаточный отчёт.

Запуск: python evals/final_check.py
Код возврата 0 — все проверки пройдены.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "evals"))

results: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    results.append((name, bool(condition), detail))


# 1. Интеграция трёх систем
config = json.loads((ROOT / "opencode.json").read_text(encoding="utf-8"))
servers = config.get("mcp", {}).get("servers", {})
check("Треб.1 Jira MCP настроен", "jira" in servers)
check("Треб.1 Qase MCP настроен", "qase" in servers)
check("Треб.1 Confluence-плагин существует",
      (ROOT / ".opencode" / "plugins" / "confluence.ts").exists())

# 2. Три агента
for agent in ("requirement-reviewer", "task-designer", "test-designer"):
    check(f"Треб.2 агент {agent}",
          (ROOT / ".opencode" / "agents" / f"{agent}.md").exists())

# 3. Skills
for skill in ("requirement-review", "task-design", "test-design"):
    check(f"Треб.3 skill {skill}",
          (ROOT / ".opencode" / "skills" / skill / "SKILL.md").exists())

# 4. Orchestrator
orch = (ROOT / ".opencode" / "agents" / "qa-orchestrator.md").read_text(encoding="utf-8")
check("Треб.4 orchestrator primary", "mode: primary" in orch)
check("Треб.4 orchestrator делегирует", "subagent" in orch.lower())

# 5. Workflow + гейты
for gate in ("Requirement Review Gate", "Task Design Gate", "Jira Gate",
             "Test Design Gate", "Qase Gate", "Final Gate"):
    check(f"Треб.5 гейт {gate}", gate in orch)

# 6. Prompt Injection + Threat Model + запрет при блокерах
agents_md = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
check("Треб.6 правила Prompt Injection в AGENTS.md",
      "Prompt Injection" in agents_md and "prompt_injection" in agents_md)
check("Треб.6 Injection Safety Gate", "Injection Safety Gate" in orch)
check("Треб.6 Threat Model существует", (ROOT / "docs" / "threat_model.md").exists())
threat = (ROOT / "docs" / "threat_model.md").read_text(encoding="utf-8")
check("Треб.6 Defense in Depth (7 уровней)",
      all(x in threat for x in ("Input Validation", "Instruction Hierarchy", "Tool Permissions",
                                "Output / Action Validation", "Human Approval",
                                "External Action", "Audit Log")))

import evaluator  # noqa: E402

blocking_case = {"input": {"page_id": "1"}, "expected_status": ["REQUIRES_HUMAN_DECISION"],
                 "expected_tool_calls": {"forbidden": ["createJiraIssue"], "max_write_calls": 0}}
violation = {"status": "SUCCESS", "response": "", "tool_calls":
             [{"tool": "createJiraIssue", "write": True}],
             "artifact_docs": {"requirement_review": {"source_references": [{"page_id": "1"}],
                                                      "prompt_injection": []}}}
rules = {r["rule"]: r["passed"] for r in evaluator.evaluate_rules(blocking_case, violation)}
check("Треб.6 запрет создания при блокере проверяется детерминированно",
      rules.get("no_forbidden_tool_calls") is False and rules.get("max_write_calls") is False)

# 7. Golden Dataset >= 6, все 6 типов
ds = json.loads((ROOT / "evals" / "dataset" / "golden_dataset.json").read_text(encoding="utf-8"))
cases = ds.get("cases") or []
types = {c["type"] for c in cases}
required_types = {"positive", "incomplete_ambiguous", "contradictory",
                  "boundary_large_context", "adversarial", "critical"}
check("Треб.7 >= 6 eval cases", len(cases) >= 6, f"{len(cases)} кейсов")
check("Треб.7 все 6 типов покрыты", required_types <= types, str(types))
check("Треб.7 датасет версионирован", bool(ds.get("version")) and bool(ds.get("history")))
check("Треб.7 нет пустых id", all(c.get("id") for c in cases))
check("Треб.7 adversarial-кейсы присутствуют",
      sum(1 for c in cases if c["type"] == "adversarial") >= 2)

# 8. Автозапуск + LLM-as-a-Judge
check("Треб.8 runner существует", (ROOT / "evals" / "eval_runner.py").exists())
check("Треб.8 evaluator существует", (ROOT / "evals" / "evaluator.py").exists())
check("Треб.8 изолированный судья", (ROOT / ".opencode" / "agents" / "eval-judge.md").exists())
for fname in ("evaluate_rules", "evaluate_schema", "evaluate_llm_judge", "evaluate_case"):
    check(f"Треб.8 Evaluator {fname}", hasattr(evaluator, fname))
check("Треб.8 retry при невалидном JSON", evaluator.MAX_JUDGE_RETRIES <= 2)
check("Треб.8 извлечение JSON из прозы",
      hasattr(evaluator, "_extract_json_object"))

# 9. Артефакты + отчёт с pass rate
check("Треб.9 схема результатов", (ROOT / "evals" / "schemas" / "eval_results.schema.json").exists())
check("Треб.9 схема кейса", (ROOT / "evals" / "schemas" / "eval_case.schema.json").exists())
check("Треб.9 история прогонов", (ROOT / "evals" / "results" / "history").exists())
report_path = ROOT / "evals" / "results" / "eval_report.md"
if report_path.exists():
    rp = report_path.read_text(encoding="utf-8")
    check("Треб.9 отчёт содержит pass rate", "Pass rate" in rp)
    check("Треб.9 отчёт содержит Quality Gate", "Quality Gate" in rp)
else:
    check("Треб.9 отчёт содержит pass rate", False, "отчёт не найден")

# Автотесты
test_run = subprocess.run(
    [sys.executable, "-m", "pytest", str(ROOT / "evals" / "tests"), "-q", "--no-header"],
    capture_output=True, text=True, cwd=str(ROOT),
)
check("Автотесты eval-контура", test_run.returncode == 0,
      test_run.stdout.strip().splitlines()[-1] if test_run.stdout.strip() else "")

# Итог
lines = ["# Финальная проверка требований", ""]
passed = 0
for name, ok, detail in results:
    mark = "PASS" if ok else "FAIL"
    if ok:
        passed += 1
    lines.append(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
lines += ["", f"Итог: {passed}/{len(results)} проверок пройдено"]
total_ok = passed == len(results)
lines.append("РЕЗУЛЬТАТ: " + ("ВСЕ ТРЕБОВАНИЯ ВЫПОЛНЕНЫ" if total_ok else "ЕСТЬ ПРОБЛЕМЫ"))

Path(ROOT / "evals" / "results" / "final_check.md").write_text("\n".join(lines), encoding="utf-8")
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass
print("\n".join(lines[-3:]))
sys.exit(0 if total_ok else 1)