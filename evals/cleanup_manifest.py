"""Манифест очистки eval-прогона (Cleanup Manifest).

Манифест — единственный источник фактов для `evals/reaper.py`: reaper удаляет
сущность только в том случае, если она ЗАПИСАНА здесь и по ней доказаны
`pre_state = absent`, `post_state = verified` и маркер `eval-run:<run_id>`.
Никаких «догадок» из отчёта eval или сканирования внешних систем reaper не делает.

Один eval-прогон = один `run_id` = один манифест
`evals/results/runs/<run_id>/manifest.json`:

    run_id, eval_run_id, created_at, marker,
    scope[]   — внешние сущности (Jira, Qase) всех кейсов прогона, с доказательствами;
                у каждой записи есть `case_id` — принадлежность к кейсу;
    protected[] — объекты, которые удалять ЗАПРЕЩЕНО (protected list), тоже с `case_id`.

Отчётные артефакты `artifacts/eval_run_<run_id>/` в манифест не попадают:
они не являются объектом очистки.

Решение по каждой записи принимает `evaluate_candidate()`. Оно используется и
при записи манифеста (предупреждения), и reaper'ом (единственный фильтр допуска).

Дизайн: `AGENTS.md`, «Eval / Golden Dataset».
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

PROJECT_PATH = Path(__file__).resolve().parent.parent
RUNS_DIR = PROJECT_PATH / "evals" / "results" / "runs"
MANIFEST_FILENAME = "manifest.json"

# Только внешние сущности инструментов: отчётные артефакты в очистке не участвуют.
KINDS = {"jira_issue", "qase_case", "qase_suite"}


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Маркер
# ---------------------------------------------------------------------------

def marker_for(run_id: str) -> str:
    """Канонический маркер eval-прогона (см. `AGENTS.md`, Eval / Golden Dataset)."""
    return f"eval-run:{run_id}"


def normalize_marker(marker: str) -> str:
    """Привести маркер к сравниваемому виду.

    Внешние системы не заботятся о регистре и разделителях: `EVAl`,
    `eval run`, `EVAL-RUN` — всё это одно и то же. Регистр не повышает
    безопасность удаления (она обеспечивается pre/post-state и protected list),
    поэтому сравнение регистронезависимое.
    """
    return re.sub(r"[\s_]+", "-", (marker or "").strip().lower())


def description_has_marker(description: str | None, run_id: str) -> bool:
    """Найти маркер `eval-run:<run_id>` в поле `description` сущности.

    Единое правило для всех eval-сущностей (Jira-задача, Qase Suite/дочерний
    Suite, Qase ТК): маркер хранится только в описании и подтверждается его
    чтением. Сравнение регистронезависимое и устойчивое к разделителям.
    """
    expected = normalize_marker(marker_for(run_id))
    if not expected or ":" not in expected:
        return False
    return expected in normalize_marker(str(description or ""))


# ---------------------------------------------------------------------------
# Запись манифеста
# ---------------------------------------------------------------------------

def manifest_path(run_id: str) -> Path:
    return RUNS_DIR / run_id / MANIFEST_FILENAME


def build_manifest(run_id: str, eval_run_id: str | None = None) -> dict:
    """Манифест одного прогона оркестратора (один источник требований)."""
    return {
        "run_id": run_id,
        "eval_run_id": eval_run_id,
        "created_at": utc_now(),
        "marker": marker_for(run_id),
        "buckets": [],
        "scope": [],
        "protected": [],
        "finalized_at": None,
    }


def entity_id(item: dict) -> str:
    return str(item.get("id") or "")


def norm_ref(value) -> str | None:
    """Нормализовать ссылку на родителя: Qase v1 для корня отдаёт `parent_id = 0`."""
    if value is None:
        return None
    text = str(value).strip()
    return None if text.lower() in ("", "0", "none", "null") else text


def suite_identity_confirmed(record: dict, row: dict | None) -> bool:
    """Подтвердить принадлежность Qase Suite прогону по read-back.

    Qase Suite (v1) не поддерживает теги, поэтому маркер `eval-run:<run_id>`
    на нём физически негде хранить. Замена проверки маркера — строгое
    совпадение названия и родителя, снятых read-back, с записью манифеста,
    созданной прогоном (`pre_state = absent`, `post_state = verified`).
    """
    if not row or not row.get("exists", True):
        return False
    expected_title = (record.get("title") or "").strip()
    actual_title = (row.get("title") or "").strip()
    if not expected_title or expected_title != actual_title:
        return False
    return norm_ref(record.get("parent_id")) == norm_ref(row.get("parent_id"))


def upsert_entity(manifest: dict, item: dict) -> None:
    """Добавить/обновить запись scope по (kind, id).

    `case_id` записи сохраняется: один прогон объединяет сущности всех кейсов,
    и принадлежность к кейсу нужна отчёту и разбору.
    """
    incoming = dict(item)
    for entry in manifest.setdefault("scope", []):
        if entry.get("kind") == incoming.get("kind") and entity_id(entry) == entity_id(incoming):
            entry.update({k: v for k, v in incoming.items() if v is not None})
            return
    manifest["scope"].append(incoming)


def add_protected(manifest: dict, kind: str, id_: str, reason: str,
                  case_id: str | None = None) -> None:
    """Добавить объект в protected list (повторно не удаляется никогда)."""
    if not id_:
        return
    for entry in manifest.setdefault("protected", []):
        if entry.get("kind") == kind and entry.get("id") == id_:
            entry["reason"] = reason
            if case_id:
                entry["case_id"] = case_id
            return
    entry = {"kind": kind, "id": id_, "reason": reason}
    if case_id:
        entry["case_id"] = case_id
    manifest["protected"].append(entry)


def is_protected(manifest: dict, kind: str, id_: str) -> bool:
    return any(
        entry.get("kind") == kind and entry.get("id") == id_
        for entry in manifest.get("protected") or []
    )


def mark_entity_deleted(manifest: dict, kind: str, id_: str, at: str | None = None) -> None:
    """Отметить запись как удалённую (не создаёт запись, если её не было)."""
    for entry in manifest.get("scope") or []:
        if entry.get("kind") == kind and entity_id(entry) == id_:
            entry["deleted_at"] = at or utc_now()
            return


def save_manifest(manifest: dict) -> Path:
    path = manifest_path(manifest["run_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load_manifest(run_id: str) -> dict | None:
    path = manifest_path(run_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def list_manifests() -> list[Path]:
    if not RUNS_DIR.exists():
        return []
    return sorted(RUNS_DIR.glob(f"*/{MANIFEST_FILENAME}"))


# ---------------------------------------------------------------------------
# Решение о кандидате на удаление (единственный фильтр допуска)
# ---------------------------------------------------------------------------

def evaluate_candidate(manifest: dict, record: dict, row: dict | None = None) -> dict:
    """Слияние записи манифеста с фактическим состоянием (вычисленным по API).

    `row` — результат read-back (`find_entity`), None — проверить не удалось.
    
    Важно: `pre_state` — результат read-проверки ДО создания (агент обязан
    подтвердить отсутствие сущности перед записью, см. Idempotency в `AGENTS.md`);
    `post_state` — доказательство существования после создания (`--finalize`);
    маркер `eval-run:<run_id>` — служебная метка только в поле `description`
    сущности, подтверждаемая живым read-back (`row`).
    """
    run_id = str(record.get("run_id") or manifest.get("run_id") or "")
    kind = record.get("kind")
    id_ = entity_id(record)

    # Сущности, переиспользованные из существующих (Idempotency), не удаляются.
    if record.get("reused_existing"):
        return {"decision": "skipped", "reason": "reused_existing"}
    if row is not None and row.get("exists") is False:
        return {"decision": "skipped", "reason": "not_found"}
    if is_protected(manifest, kind, id_):
        return {"decision": "skipped", "reason": "protected"}
    if record.get("pre_state") != "absent":
        return {"decision": "skipped", "reason": "pre_state_not_absent"}
    if record.get("post_state") != "verified":
        return {"decision": "skipped", "reason": "post_state_not_verified"}
    if row is not None and row.get("exists") is None:
        verdict = {
            "decision": "not_processed",
            "reason": row.get("error") or "http_error",
            "reason_text": row.get("reason_text") or "ошибка чтения состояния сущности",
        }
        if row.get("http_status") is not None:
            verdict["http_status"] = row.get("http_status")
        return verdict
    if row is None:
        # Пока маркер не подтверждён свежим read-back, удаление не выполняется.
        return {"decision": "not_processed", "reason": "marker_not_verified_read_back"}
    if kind == "qase_suite" and not suite_identity_confirmed(record, row):
        return {"decision": "skipped", "reason": "suite_identity_not_confirmed"}
    if not description_has_marker(row.get("description"), run_id):
        return {"decision": "skipped", "reason": "marker_not_confirmed_read_back"}
    return {"decision": "deleted", "reason": "verified"}
