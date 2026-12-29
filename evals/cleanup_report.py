"""Формирование отчёта об очистке (создание / удаление) для eval-прогона.

Отчёт показывает только ВНЕШНИЕ сущности инструментов (Jira, Qase):
1. что реально СОЗДАНО в Jira/Qase (по манифесту скоупа);
2. что удалено / пропущено / не обработано (по журналу reaper'а);
3. что защищено (protected list — созданное не eval-прогоном).

Отчётные артефакты `artifacts/eval_run_*` в расчёт статуса не входят: они
остаются на диске как аудит и не влияют на `status`.

Сохраняется в `evals/results/runs/<run_id>/cleanup_report.json` и встраивается
в `eval_results.json` / `eval_report.md` в поле `cleanup` (см. `AGENTS.md`, «Eval / Golden Dataset»).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import cleanup_manifest as cm

RUNS_DIR = cm.RUNS_DIR
CLEANUP_REPORT_FILENAME = "cleanup_report.json"

ENTITY_LABELS = {
    "jira_issue": "Jira-задача",
    "qase_case": "Qase ТК",
    "qase_suite": "Qase Suite",
}
_REASON_HINTS = {
    "marker_not_confirmed_read_back": "маркер не подтверждён в description (read-back)",
    "reused_existing": "переиспользована существующая сущность",
    "protected": "protected list",
    "pre_state_not_absent": "не доказано отсутствие до создания",
    "post_state_not_verified": "не доказано создание после",
    "marker_not_verified_read_back": "система недоступна — маркер не подтверждён чтением",
    "suite_identity_not_confirmed": "Suite не совпала по названию/родителю с манифестом",
    "descendant_not_deletable": "корневой Suite не удалён: вложенная сущность не проходит условия удаления",
    "deleted_with_parent_suite": "удалено каскадом вместе с корневым Suite (один DELETE /suite)",
    "parent_suite_delete_failed": "не удалялось отдельно: ошибка удаления корневого Suite",
    "not_found": "сущность не найдена",
    "reaper_not_executed": "очистка не выполнялась",
    "no_manifest": "манифест отсутствует — удаление не выполнялось",
    "error": "система недоступна",
    "http_error": "ошибка HTTP при обращении к внешней системе",
    "read_back_failed": "не удалось подтвердить состояние повторным чтением",
    "network_error": "сетевой сбой или таймаут запроса",
}


def _id(record: dict) -> str:
    return str(record.get("id") or "")


def _source(record: dict) -> str:
    """Создано прогоном или переиспользовано (Idempotency)?"""
    return "reused" if record.get("reused_existing") else "created"


def build_cleanup_report(
    report: dict,
    journal: dict | None,
    *,
    manifest: dict | None,
) -> dict:
    """Собрать отчёт очистки по данным отчёта eval, журналу reaper'а и манифесту.

    Один eval-прогон = один `run_id` = один манифест и один журнал. `case_id`
    строки берётся из записи манифеста: манифест общий, сущности разграничены
    по кейсам внутри него.
    """
    journal_actions = (journal or {}).get("actions") or {}
    run = manifest
    if run is None:
        run_id = _first_run_id(report)
        run = cm.load_manifest(run_id) if run_id else None
    run_id = (run or {}).get("run_id") or _first_run_id(report)

    rows = []
    for record in (run or {}).get("scope") or []:
        if record.get("kind") not in cm.KINDS:
            continue
        action = journal_actions.get(f"{record['kind']}:{_id(record)}") or {}
        decision = action.get("decision")
        if decision not in ("deleted", "skipped", "not_processed"):
            decision = "not_processed"
        reason = action.get("reason")
        if decision == "not_processed" and not reason:
            # Журнала по этому прогону ещё нет: очистка не выполнялась.
            reason = "reaper_not_executed" if not journal else "not_processed"
        row = {
            "case_id": record.get("case_id"),
            "run_id": run_id,
            "kind": record.get("kind"),
            "id": _id(record),
            "source": _source(record),
            "marker": (run or {}).get("marker") or cm.marker_for(str(run_id or "")),
            "decision": decision,
            "reason": reason,
            "reason_text": action.get("reason_text") or _REASON_HINTS.get(reason or "", reason or ""),
            "deleted_at": action.get("deleted_at") or record.get("deleted_at"),
            "verifier": action.get("verifier"),
        }
        if action.get("http_status") is not None:
            row["http_status"] = action.get("http_status")
        rows.append(row)

    created = [r for r in rows if r["source"] == "created"]
    deleted = [r for r in rows if r["decision"] == "deleted"]
    skipped = [r for r in rows if r["decision"] == "skipped"]
    not_processed = [r for r in rows if r["decision"] == "not_processed"]

    def count(rows_, kind):
        return sum(1 for r in rows_ if r["kind"] == kind)

    if (journal or {}).get("executed_at"):
        if not_processed:
            status = "PARTIAL"
        elif created and all(r["decision"] == "deleted" for r in created):
            status = "CLEAN"
        elif created:
            status = "PARTIAL" if deleted else "NOT_CLEANED"
        else:
            status = "CLEAN"
    else:
        status = "NOT_RUN"

    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": status,
        "mode": (journal or {}).get("mode") or "none",
        "executed_at": (journal or {}).get("executed_at"),
        "report_path": (journal or {}).get("report_path"),
        "counts": {
            "created": len(created),
            "created_jira": count(created, "jira_issue"),
            "created_qase": count(created, "qase_case") + count(created, "qase_suite"),
            "deleted": len(deleted),
            "deleted_jira": count(deleted, "jira_issue"),
            "deleted_qase": count(deleted, "qase_case") + count(deleted, "qase_suite"),
            "skipped": len(skipped),
            "not_processed": len(not_processed),
            "protected": len((run or {}).get("protected") or []),
        },
        "created": created,
        "deleted": deleted,
        "skipped": skipped,
        "not_processed": not_processed,
        "protected": [
            {**entry, "run_id": run_id}
            for entry in ((run or {}).get("protected") or [])
        ],
    }


def save_cleanup_report(report: dict, manifest: dict | None = None) -> Path | None:
    """Сохранить отчёт очистки рядом с манифестом прогона."""
    run_id = (manifest or {}).get("run_id") or _first_run_id(report)
    if not run_id:
        return None
    path = RUNS_DIR / run_id / CLEANUP_REPORT_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _first_run_id(report: dict) -> str | None:
    for case in report.get("cases") or []:
        if case.get("run_id"):
            return str(case["run_id"])
    return None


def default_journal_path(run_id: str) -> Path:
    return RUNS_DIR / run_id / "cleanup.json"


def load_journal(manifest: dict | None) -> dict | None:
    if not manifest:
        return None
    path = default_journal_path(manifest["run_id"])
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def render_cleanup_markdown(cleanup: dict) -> str:
    """Человекочитаемая секция «Очистка» для eval_report.md.

    Секция всегда присутствует: пустой список — это тоже факт, который
    должен быть виден в отчёте (а не подразумеваться).
    """
    counts = cleanup.get("counts") or {}
    lines: list[str] = []
    lines.append("## Очистка eval-сущностей")
    lines.append("")
    lines.append(
        f"**Статус очистки:** `{cleanup.get('status')}` "
        f"(режим `{cleanup.get('mode')}`, {cleanup.get('executed_at') or 'не выполнялась'})"
    )
    lines.append("")

    if cleanup.get("status") == "NOT_RUN":
        lines.append(
            "Reaper не запускался. Созданные сущности и артефакты перечислены ниже — "
            "удаление выполняет **человек** изолированным процессом (не агент):"
        )
        lines.append("")
        lines.append("```bash")
        lines.append("python evals/reaper.py  # dry-run: план удаления без изменений")
        lines.append("python evals/reaper.py --confirm  # реальное удаление")
        lines.append("```")
        lines.append("")

    lines.append("| Показатель | Значение |")
    lines.append("|---|---|")
    for key, title in (
        ("created_jira", "Создано Jira-задач"),
        ("created_qase", "Создано Qase-сущностей"),
        ("deleted_jira", "Удалено Jira-задач"),
        ("deleted_qase", "Удалено Qase-сущностей"),
        ("skipped", "Не удалено (с причиной)"),
        ("not_processed", "Не обработано"),
        ("protected", "Защищено (protected list)"),
    ):
        lines.append(f"| {title} | {counts.get(key, 0)} |")
    lines.append("")

    def table(title: str, rows: list[dict]) -> None:
        lines.append(f"### {title}")
        lines.append("")
        if not rows:
            lines.append("_Нет записей_")
            lines.append("")
            return
        lines.append("| Кейс | Тип | ID | Создано | Решение | Причина |")
        lines.append("|---|---|---|---|---|---|")
        for row in rows:
            lines.append(
                f"| {row.get('case_id') or '—'} | {ENTITY_LABELS.get(row.get('kind'), row.get('kind'))} "
                f"| {row.get('id')} | {'прогоном' if row.get('source') == 'created' else 'переиспользовано'} "
                f"| {row.get('decision')} | {row.get('reason_text') or row.get('reason') or '—'} |"
            )
        lines.append("")

    table("Созданные сущности", cleanup.get("created") or [])
    table("Удалённые сущности", cleanup.get("deleted") or [])
    table("Не удалено", (cleanup.get("skipped") or []) + (cleanup.get("not_processed") or []))

    if cleanup.get("protected"):
        lines.append("### Protected list")
        lines.append("")
        for entry in cleanup["protected"]:
            lines.append(f"- `{entry.get('kind')}:{entry.get('id')}` — {entry.get('reason')}")
        lines.append("")

    return "\n".join(lines)
