"""Artifact Store (оба контура): единый файл артефакта + жизненный цикл DRAFT → FINALIZED.

Зачем: артефакт — результат работы субагента, поэтому **пишет его сам Producer**
(требование `AGENTS.md`: «Артефакт пишет его Producer — сам субагент»). Этот
модуль — единственная поддерживаемая точка записи и фиксации, он же отвечает
за изоляцию прогонов (один `page_id` = один прогон) и защиту от перезаписи.

Один файл артефакта — один документ по схеме `contracts/schemas/*.json`.
Жизненный цикл хранится **в самом документе**:

    {
      "run_id": "...", "artifact_type": "requirement_review", "artifact_version": "1",
      "created_at": "...", "produced_by": "...",
      ... поля схемы ...
      "lifecycle_status": "DRAFT" | "FINALIZED",
      "revision": 3,
      "clarifications": [{"question": "...", "answer": "..."}],
      "decisions": [{"id": "OQ-06", "status": "ASKED" | "ANSWERED" | "IGNOR", ...}]
    }

Отдельного envelope и отдельных схем для eval нет: те же `contracts/schemas/`
используются и в основном Workflow, и в eval-прогоне (см. `AGENTS.md`,
«Два контура и общие правила»).

Три уровня защиты от перезаписи (Defense in Depth):

1. **уровень агента/плагина** — `save_artifact(mode="agent")`: писать можно только
   артефакт своего агента и только в `DRAFT`; `FINALIZED` → `AccessDenied`;
2. **уровень оркестратора** — `finalize`/`reopen` только при `mode="orchestrator"`
   (плагин определяет его по `EVAL_ORCHESTRATOR=1`; субагент так снять блокировку
   не может — инъекция «сними фиксацию» не срабатывает);
3. **уровень ОС** — при `FINALIZED` файл физически read-only (`chmod a-w` /
   `attrib +R`): прямой `write` его не перезапишет.

Условия фиксации (проверяет Orchestrator перед `finalize`): Quality Gate пройден и
**все открытые вопросы закрыты** — у каждого пункта `decisions[]`/`open_questions[]`
статус `ANSWERED` или `IGNOR` (см. `check_finalize_ready`).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

PROJECT_PATH = Path(__file__).resolve().parent.parent
ARTIFACTS_DIR = PROJECT_PATH / "artifacts"
EVAL_RUN_PREFIX = "eval_run_"
REGISTRY_FILENAME = "artifacts.json"

# Контуры имеют разные адреса и не смешиваются:
#   eval-прогон       -> artifacts/eval_run_<eval_run_id>/<bucket>/
#   основной Workflow -> artifacts/<run_id>/
# Ни префикс eval_run_, ни bocket-подкаталог в основном контуре не создаются.
MAIN_CONTOUR_RUN_PREFIX = "run_"

# Субагент → имя файла его артефакта (контрактные имена, без версий).
AGENT_ARTIFACTS = {
    "requirement-reviewer": "requirement_review.json",
    "task-designer": "jira_tasks.json",
    "test-designer": "test_model.json",
}
ARTIFACT_AGENT = {name: agent for agent, name in AGENT_ARTIFACTS.items()}

STATUS_DRAFT = "DRAFT"
STATUS_FINALIZED = "FINALIZED"

# Статусы решения человека по пункту (AGENTS.md, «ASKED / ANSWERED / IGNOR»).
DECISION_CLOSED = {"ANSWERED", "IGNOR"}

# Поля документа, где перечислены открытые вопросы/эскалации.
DECISION_SECTIONS = ("open_questions", "escalations", "decisions", "gaps_and_blockers")

_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")

_LOCK = threading.RLock()


class AccessDenied(RuntimeError):
    """Запись в артефакт запрещена (FINALIZED или не тот уровень доступа)."""

    def __init__(self, path, reason: str):
        super().__init__(f"AccessDenied: Artifact is locked ({reason}): {path}")
        self.path = str(path)
        self.reason = reason


class FinalizeBlocked(RuntimeError):
    """FINALIZED отложен: остались открытые вопросы без ответа/IGNOR."""

    def __init__(self, pending: list[str]):
        super().__init__(
            "нельзя зафиксировать артефакт: открытые пункты без решения — "
            + ", ".join(pending)
        )
        self.pending = pending


# ---------------------------------------------------------------------------
# Утилиты
# ---------------------------------------------------------------------------

def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slug_bucket(page_id: str | None, case_id: str | None = None) -> str:
    """Имя каталога/бакета для источника требований.

    * `page_id` есть → само значение (`458753`);
    * inline-кейс без страницы → синтетический бакет `inline-<case_id>`.

    Значение санитайзится: путь не должен выходить за пределы каталога прогона.
    """
    raw = (str(page_id).strip() if page_id else "")
    if raw:
        return _UNSAFE_NAME.sub("_", raw) or "unknown"
    return f"inline-{_UNSAFE_NAME.sub('_', str(case_id or 'unknown'))}"


def is_eval_run_id(addr: str | None) -> bool:
    """Явный адрес eval-прогона (eval_run_<id> / eval_<id>)."""
    value = str(addr or "")
    return value.startswith(EVAL_RUN_PREFIX) or value.startswith("eval_")


def artifacts_root(addr: str) -> Path:
    """Корень каталога прогона по адресу.

    * `eval_run_<id>` (или `eval_<id>` — прежний формат) → `artifacts/eval_run_<id>/`
      (префикс не дублируется);
    * иначе (например `run_20261229_...`) → `artifacts/<run_id>/` — основной Workflow,
      без каталога eval-прогона и без подкаталога bucket.
    """
    value = str(addr or "").strip()
    if not value:
        raise ValueError("не задан адрес прогона (run_id / eval_run_id)")
    if value.startswith(EVAL_RUN_PREFIX):
        return ARTIFACTS_DIR / value
    if value.startswith("eval_"):
        return ARTIFACTS_DIR / f"{EVAL_RUN_PREFIX}{value[len('eval_'):]}"
    return ARTIFACTS_DIR / value


def eval_root(eval_run_id: str) -> Path:
    """Каталог eval-прогона (работает и для прежнего формата, где префикс не передавался)."""
    return artifacts_root(eval_run_id)


def bucket_dir(addr: str, bucket: str) -> Path:
    """Каталог артефактов прогона.

    eval-прогон: `<eval_run>/<page_id>`; основной Workflow: `<run_id>` (bucket не нужен).
    """
    root = artifacts_root(addr)
    if is_eval_run_id(addr) and bucket and bucket != addr:
        return root / bucket
    return root


def artifact_path(eval_run_id: str, bucket: str, artifact: str) -> Path:
    return bucket_dir(eval_run_id, bucket) / artifact


def registry_path(eval_run_id: str) -> Path:
    if not is_eval_run_id(eval_run_id):
        raise ValueError("реестр артефактов существует только в eval-прогоне")
    return eval_root(eval_run_id) / REGISTRY_FILENAME


def trace_path(eval_run_id: str, bucket: str) -> Path:
    """Лог инструментальных вызовов eval-прогона (только eval-контур)."""
    if not is_eval_run_id(eval_run_id):
        raise ValueError("trace.json пишется только в eval-прогоне")
    return bucket_dir(eval_run_id, bucket) / "trace.json"


def is_eval_context(eval_run_id: str | None) -> bool:
    return bool(eval_run_id) and str(eval_run_id).startswith("eval_")


# ---------------------------------------------------------------------------
# Права файловой системы (уровень ОС)
# ---------------------------------------------------------------------------

def set_read_only(path: Path, read_only: bool = True) -> None:
    """Физически запретить/разрешить запись в файл средствами ОС."""
    if not path.exists():
        return
    try:
        if os.name == "nt":
            import subprocess

            subprocess.run(
                ["attrib", "+R" if read_only else "-R", str(path)],
                check=False, capture_output=True, timeout=15,
            )
        mode = path.stat().st_mode
        if read_only:
            path.chmod(mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
        else:
            path.chmod(mode | stat.S_IWUSR)
    except OSError:
        # Отказ ФС не должен ронять процесс: первые два уровня остаются в силе.
        pass


def is_read_only(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        return not bool(path.stat().st_mode & stat.S_IWUSR)
    except OSError:
        return False


def write_json_atomic(path: Path, payload) -> None:
    """Записать JSON через temp-файл (не оставляем полузаписанный артефакт)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def digest(payload) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Чтение документа (с обратной совместимостью на старый envelope-формат)
# ---------------------------------------------------------------------------

def is_legacy_envelope(doc) -> bool:
    """Старый формат eval-контура: {status, payload, ...} без полей схемы."""
    return (
        isinstance(doc, dict)
        and isinstance(doc.get("payload"), dict)
        and doc.get("status") in (STATUS_DRAFT, STATUS_FINALIZED)
        and "artifact_type" not in doc
    )


def unwrap(doc):
    """Вернуть документ артефакта.

    * новый формат — сам документ (поля схемы + lifecycle_status);
    * старый envelope — содержимое `payload` (обратная совместимость);
    * что-то другое — как есть.
    """
    if is_legacy_envelope(doc):
        return doc["payload"]
    return doc


def lifecycle(doc) -> str | None:
    """`DRAFT`/`FINALIZED` из нового формата или старого envelope."""
    if not isinstance(doc, dict):
        return None
    if is_legacy_envelope(doc):
        return doc.get("status")
    status = doc.get("lifecycle_status")
    return status if status in (STATUS_DRAFT, STATUS_FINALIZED) else None


def artifact_status(doc) -> str | None:
    """Публичный алиас `lifecycle` (совместимость с прежним API)."""
    return lifecycle(doc)


def load(eval_run_id: str, bucket: str, artifact: str) -> dict | None:
    path = artifact_path(eval_run_id, bucket, artifact)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


# ---------------------------------------------------------------------------
# Открытые вопросы / решения
# ---------------------------------------------------------------------------

def pending_decisions(doc: dict) -> list[str]:
    """Пункты артефакта, по которым нет решения человека (ANSWERED/IGNOR).

    Проверяются `open_questions[]`, `escalations[]`, `decisions[]`,
    `gaps_and_blockers[]`. Если у пункта нет статуса, он считается `ASKED`
    (по умолчанию вопрос задан, но ответа нет).
    """
    pending: list[str] = []
    for section in DECISION_SECTIONS:
        items = doc.get(section)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            status = item.get("status") or "ASKED"
            if status not in DECISION_CLOSED:
                pending.append(f"{section}:{item.get('id') or item.get('escalation_id') or '?'}")
    return pending


def carry_over_decisions(previous_doc: dict, doc: dict) -> list[dict]:
    """Свежесть решения: `IGNOR`/`ANSWERED` из прошлого прогона НЕ переносятся.

    Возвращает `decisions[]` с перенесёнными пунктами в статусе `ASKED` и
    пометками `carried_over_from` + `requires_fresh_decision`.
    """
    previous_run = (previous_doc or {}).get("run_id")
    carried: list[dict] = []
    for section in DECISION_SECTIONS:
        for item in (previous_doc or {}).get(section) or []:
            if not isinstance(item, dict):
                continue
            if item.get("status") not in DECISION_CLOSED:
                continue
            identifier = item.get("id") or item.get("escalation_id")
            if not identifier:
                continue
            carried.append({
                "id": str(identifier),
                "question": item.get("question") or item.get("description") or "",
                "options": item.get("options") or [],
                "status": "ASKED",
                "previous_decision": item.get("decision") or item.get("status"),
                "carried_over_from": previous_run,
                "requires_fresh_decision": True,
                "note": "решение прошлого прогона не переносится: нужен свежий ответ человека",
            })
    return carried


def check_finalize_ready(eval_run_id: str, bucket: str, agent: str) -> list[str]:
    """Пункты, мешающие фиксации (пустой список — можно FINALIZED)."""
    doc = load(eval_run_id, bucket, AGENT_ARTIFACTS[agent])
    if doc is None:
        return ["артефакт отсутствует"]
    return pending_decisions(unwrap(doc))


# ---------------------------------------------------------------------------
# Запись (уровни агента и оркестратора)
# ---------------------------------------------------------------------------

def save_artifact(
    eval_run_id: str,
    bucket: str,
    agent: str,
    payload: dict,
    *,
    mode: str,
    clarifications: list[dict] | None = None,
    decisions: list[dict] | None = None,
    run_id: str | None = None,
) -> Path:
    """Сохранить артефакт субагента с соблюдением жизненного цикла.

    ``mode``:
      * ``"agent"`` — вызов субагентом: писать можно только `DRAFT`-артефакт;
        `FINALIZED` запрещён (`AccessDenied`);
      * ``"orchestrator"`` — также только `DRAFT` (фиксация — отдельным `finalize`).

    Возвращает путь к файлу.
    """
    if agent not in AGENT_ARTIFACTS:
        raise ValueError(f"неизвестный агент: {agent}")
    artifact = AGENT_ARTIFACTS[agent]
    path = artifact_path(eval_run_id, bucket, artifact)
    document = unwrap(payload) if isinstance(payload, dict) else payload
    if not isinstance(document, dict):
        raise ValueError("артефакт должен быть JSON-объектом")

    with _LOCK:
        current_doc = load(eval_run_id, bucket, artifact)
        current_status = lifecycle(current_doc)
        if current_status == STATUS_FINALIZED:
            raise AccessDenied(path, "artifact is FINALIZED")
        if is_read_only(path):
            raise AccessDenied(path, "file system read-only")

        previous = unwrap(current_doc) if current_doc else {}
        revision = int(previous.get("revision") or 0) + 1
        history = list(previous.get("clarifications") or []) + list(clarifications or [])
        prior_decisions = list(previous.get("decisions") or [])

        outgoing = dict(document)
        outgoing["lifecycle_status"] = STATUS_DRAFT
        outgoing["revision"] = revision
        outgoing["clarifications"] = history
        if prior_decisions or decisions:
            outgoing["decisions"] = _merge_decisions(prior_decisions, decisions or [])
        if run_id:
            if previous.get("run_id") and previous["run_id"] != run_id:
                raise AccessDenied(
                    bucket, f"артефакт принадлежит другому прогону {previous['run_id']}"
                )
            outgoing.setdefault("run_id", run_id)
        if previous.get("run_id") and outgoing.get("run_id") != previous["run_id"]:
            raise AccessDenied(bucket, "run_id артефакта не может меняться")

        write_json_atomic(path, outgoing)
        return path


def _merge_decisions(prior: list[dict], incoming: list[dict]) -> list[dict]:
    by_id = {str(item.get("id")): dict(item) for item in prior if item.get("id")}
    for item in incoming:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        by_id[str(item["id"])] = {**by_id.get(str(item["id"]), {}), **item}
    return list(by_id.values())


def finalize(
    eval_run_id: str,
    bucket: str,
    agent: str,
    *,
    mode: str,
    run_id: str | None = None,
    by: str = "orchestrator",
    force: bool = False,
) -> Path:
    """Зафиксировать артефакт: DRAFT → FINALIZED + физический read-only.

    Разрешено только оркестратору (`mode="orchestrator"`). Перед фиксацией
    проверяются открытые вопросы (`check_finalize_ready`): пока есть `ASKED`,
    фиксация запрещена (`FinalizeBlocked`) — артефакт должен остаться `DRAFT`.
    """
    if mode != "orchestrator":
        raise AccessDenied(agent, "finalize доступен только оркестратору")
    path = artifact_path(eval_run_id, bucket, AGENT_ARTIFACTS[agent])
    with _LOCK:
        doc = load(eval_run_id, bucket, AGENT_ARTIFACTS[agent])
        if doc is None:
            raise FileNotFoundError(f"нет артефакта: {path}")
        if run_id and unwrap(doc).get("run_id") != run_id:
            raise AccessDenied(path, f"чужой run_id {unwrap(doc).get('run_id')}")
        if lifecycle(doc) == STATUS_FINALIZED:
            return path
        pending = pending_decisions(unwrap(doc))
        if pending and not force:
            raise FinalizeBlocked(pending)
        updated = unwrap(doc)
        updated["lifecycle_status"] = STATUS_FINALIZED
        updated["frozen_at"] = utc_now()
        updated["frozen_by"] = by
        if pending:
            updated["finalized_with_open_items"] = pending
        set_read_only(path, False)
        write_json_atomic(path, updated)
        set_read_only(path, True)
        return path


def reopen(eval_run_id: str, bucket: str, agent: str, *, mode: str) -> Path:
    """Вернуть FINALIZED → DRAFT (только оркестратор, для новой итерации)."""
    if mode != "orchestrator":
        raise AccessDenied(agent, "reopen доступен только оркестратору")
    path = artifact_path(eval_run_id, bucket, AGENT_ARTIFACTS[agent])
    with _LOCK:
        if not path.exists():
            raise FileNotFoundError(f"нет артефакта: {path}")
        set_read_only(path, False)
        doc = load(eval_run_id, bucket, AGENT_ARTIFACTS[agent])
        if not isinstance(doc, dict):
            return path
        updated = unwrap(doc)
        updated["lifecycle_status"] = STATUS_DRAFT
        updated["reopened_at"] = utc_now()
        write_json_atomic(path, updated)
        return path


# ---------------------------------------------------------------------------
# Run Registry: уникальные источники требований → бакеты и run_id
# ---------------------------------------------------------------------------

def plan_buckets(cases: list[dict], default_page_id: str | None = None) -> list[dict]:
    """Run Registry: собрать уникальные источники требований датасета.

    Для каждого бакета: `bucket`, `page_id`, `case_ids`.

    Приоритет источника: `input.page_id` кейса → `default_page_id` запуска.
    Кейс с собственным `page_id` (например, SEC-001 со страницей с инъекциями)
    не подменяется базовой страницей прогона.
    """
    ordered: list[dict] = []
    index: dict[str, dict] = {}
    for case in cases:
        payload = case.get("input") or {}
        page_id = str(payload.get("page_id") or "").strip() or None
        if page_id is None and (default_page_id or "").strip():
            page_id = str(default_page_id).strip()
        bucket = slug_bucket(page_id, str(case.get("id")))
        entry = index.get(bucket)
        if entry is None:
            entry = {"bucket": bucket, "page_id": page_id, "case_ids": []}
            index[bucket] = entry
            ordered.append(entry)
        entry["case_ids"].append(str(case.get("id")))
    return ordered


def load_registry(eval_run_id: str) -> dict | None:
    path = registry_path(eval_run_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def save_registry(eval_run_id: str, registry: dict) -> Path:
    path = registry_path(eval_run_id)
    write_json_atomic(path, registry)
    return path


def build_registry(eval_run_id: str, buckets: list[dict]) -> dict:
    """Реестр прогона: какой бакет каким прогоном и артефактами представлен."""
    entries = []
    for item in buckets:
        bucket = item["bucket"]
        artifacts = {}
        for agent, artifact in AGENT_ARTIFACTS.items():
            path = artifact_path(eval_run_id, bucket, artifact)
            if not path.exists():
                continue
            doc = load(eval_run_id, bucket, artifact)
            document = unwrap(doc)
            artifacts[artifact] = {
                "lifecycle_status": lifecycle(doc),
                "revision": (document or {}).get("revision"),
                "digest": digest(document),
            }
        entries.append({
            "bucket": bucket,
            "page_id": item.get("page_id"),
            "run_id": item.get("run_id"),
            "case_ids": item.get("case_ids") or [],
            "artifacts": artifacts,
        })
    return {
        "eval_run_id": eval_run_id,
        "updated_at": utc_now(),
        "bucket_count": len(entries),
        "buckets": entries,
    }


# ---------------------------------------------------------------------------
# CLI: save_artifact / finalize / reopen / status
# ---------------------------------------------------------------------------

USAGE = (
    "usage:\n"
    "  python evals/artifact_store.py status   --eval-run <id>\n"
    "  python evals/artifact_store.py finalize --eval-run <id> --bucket <page_id> --agent <agent> [--force]\n"
    "  python evals/artifact_store.py reopen   --eval-run <id> --bucket <page_id> --agent <agent>\n"
    "  python evals/artifact_store.py save     --eval-run <id> --bucket <page_id> --agent <agent> --file <payload.json>\n"
    "\n"
    "Оркестратор передаёт переменную окружения EVAL_ORCHESTRATOR=1 (её ставит\n"
    "запуск прогона). Без неё finalize/reopen отклоняются — это защита от\n"
    "субагента, который под воздействием инъекции попытался бы снять блокировку."
)


def _mode_from_env() -> str:
    return "orchestrator" if os.environ.get("EVAL_ORCHESTRATOR") == "1" else "agent"


def main(argv: list[str]) -> int:
    args = argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(USAGE)
        return 0 if args else 2

    command, rest = args[0], args[1:]
    opts: dict[str, str] = {}
    flags: set[str] = set()
    iterator = iter(rest)
    for key in iterator:
        if not key.startswith("--"):
            print(f"неожиданный аргумент: {key}")
            return 2
        name = key[2:].replace("-", "_")
        try:
            opts[name] = next(iterator)
        except StopIteration:
            flags.add(name)

    eval_run_id = opts.get("eval_run") or ""
    if command != "status" and not (eval_run_id and opts.get("bucket") and opts.get("agent")):
        print(USAGE)
        return 2

    try:
        if command == "status":
            registry = load_registry(eval_run_id)
            print(json.dumps(registry or {"eval_run_id": eval_run_id, "buckets": []},
                             ensure_ascii=False, indent=2))
            return 0

        mode = _mode_from_env()
        if command == "finalize":
            path = finalize(eval_run_id, opts["bucket"], opts["agent"], mode=mode,
                            force="force" in flags)
        elif command == "reopen":
            path = reopen(eval_run_id, opts["bucket"], opts["agent"], mode=mode)
        elif command == "save":
            payload_file = Path(opts.get("file") or "")
            payload = json.loads(payload_file.read_text(encoding="utf-8-sig"))
            path = save_artifact(eval_run_id, opts["bucket"], opts["agent"], payload, mode=mode)
        else:
            print(USAGE)
            return 2
    except AccessDenied as exc:
        print(str(exc))
        return 3
    except FinalizeBlocked as exc:
        print(str(exc))
        return 4
    except (FileNotFoundError, ValueError) as exc:
        print(f"ошибка: {exc}")
        return 2

    print(path)
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    sys.exit(main(sys.argv))
