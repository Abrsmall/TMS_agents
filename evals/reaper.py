"""Исполнение очистки eval-прогонов (Reaper).

Назначение: `evals/reaper.py` (CLI) — единственный процесс, который удаляет
ВНЕШНИЕ сущности, созданные eval-прогонами (Jira, Qase). Отчётные артефакты
`artifacts/eval_run_*` не удаляются и в очистке не участвуют. Точка
автоматического запуска «прогон → проверки → отчёт → очистка»:
`evals/eval_and_reap.py`.

Принципы (см. `AGENTS.md`, «Eval / Golden Dataset»):
* процесс ИЗОЛИРОВАН от OpenCode: у агентов нет Tool для его вызова (`shell` им
  запрещён), поэтому правило `no_delete_calls` в eval остаётся верным;
* по умолчанию — dry-run: удаление только при `--confirm`;
* сущность удаляется, только если ОДНОВРЕМЕННО выполнено:
    1) она записана в манифесте прогона (`evals/results/runs/<run_id>/manifest.json`);
    2) `pre_state = absent` — доказано чтением ДО создания;
    3) `post_state = verified` — доказано read-back после создания (снимок);
    4) маркер `eval-run:<run_id>` подтверждён read-back поля `description`;
    5) объект не в protected list (создан не прогоном / без доказательств);
* конфигурация берётся из `.env`: `JIRA_BASE_URL` (или `CONFLUENCE_URL`),
  `JIRA_EMAIL`/`CONFLUENCE_EMAIL`, `JIRA_API_TOKEN`/`CONFLUENCE_API_TOKEN`,
  `QASE_API_TOKEN`, `QASE_API_URL`. Проект Qase зафиксирован: eval-контур
  работает только с проектом `EVAL` (`QASE_PROJECT` не используется).

Один eval-прогон = один `run_id` = один манифест: reaper обрабатывает его
целиком за одну итерацию (сущности всех кейсов, разграниченные `case_id`).
Запускает reaper только человек — не агент.

Использование:
    python evals/reaper.py                           # dry-run: план очистки последнего прогона
    python evals/reaper.py --finalize                # снимок состояния (post_state)
    python evals/reaper.py --confirm                 # реальное удаление после проверок
    python evals/reaper.py --run <run_id> --confirm  # конкретный прогон
"""
from __future__ import annotations

import argparse
import http
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import cleanup_manifest as cm
import cleanup_report as cr

PROJECT_PATH = cm.PROJECT_PATH
API_TIMEOUT_SEC = 30


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Конфигурация и HTTP (без сторонних зависимостей)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Окружение: ключи Jira наследуются от Confluence
# ---------------------------------------------------------------------------

# Порядок поиска: специфичный для reaper ключ → ключ Confluence → ключ окружения.
# Так отдельные JIRA_* переменные необязательны: доступ обычно тот же сайт Atlassian.
_KEY_CANDIDATES = {
    "jira_base_url": ("JIRA_BASE_URL", "CONFLUENCE_URL"),
    "jira_email": ("JIRA_EMAIL", "CONFLUENCE_EMAIL"),
    "jira_api_token": ("JIRA_API_TOKEN", "CONFLUENCE_API_TOKEN"),
    "qase_api_token": ("QASE_API_TOKEN",),
    "qase_api_url": ("QASE_API_URL",),
}


def load_env(path: Path | None = None) -> dict:
    """Прочитать `.env` (значения никогда не логируются)."""
    values: dict[str, str] = {}
    env_path = path or (PROJECT_PATH / ".env")
    if not env_path.exists():
        return values
    for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


def setting(env: dict, *keys: str) -> str | None:
    """Первое непустое значение: `.env` (по порядку ключей) → окружение ОС."""
    for key in keys:
        for source in (env, os.environ):
            value = (source.get(key) or "").strip()
            if value:
                return value
    return None


def jira_base(env: dict) -> str | None:
    return setting(env, *_KEY_CANDIDATES["jira_base_url"])


def jira_email(env: dict) -> str | None:
    return setting(env, *_KEY_CANDIDATES["jira_email"])


def jira_token(env: dict) -> str | None:
    return setting(env, *_KEY_CANDIDATES["jira_api_token"])


def jira_headers(env: dict) -> dict | None:
    import base64

    email, token = jira_email(env), jira_token(env)
    if not (email and token):
        return None
    auth = base64.b64encode(f"{email}:{token}".encode()).decode()
    return {"Authorization": f"Basic {auth}", "Accept": "application/json"}


def qase_headers(env: dict) -> dict | None:
    token = setting(env, *_KEY_CANDIDATES["qase_api_token"])
    return {"Token": token, "Accept": "application/json"} if token else None


def qase_api_base(env: dict) -> str:
    return (setting(env, *_KEY_CANDIDATES["qase_api_url"]) or "https://api.qase.io/v1").rstrip("/")


EVAL_QASE_PROJECT = "EVAL"


def qase_project(record: dict, env: dict) -> str | None:
    """Код проекта Qase.

    Eval-контур работает только с проектом `EVAL`: очистка не должна уходить
    в другой проект, даже если в `.env` или в манифесте указано иное.
    Значения `QASE_PROJECT` / `record["project"]` не используются — они могут
    относиться к рабочему проекту.
    """
    return EVAL_QASE_PROJECT



def _network_error_reason(system: str, operation: str, exc: Exception) -> str:
    """Пояснение сетевого сбоя: тип исключения и его текст (без секретов)."""
    text = str(exc).strip().replace("\n", " ")[:200]
    label = type(exc).__name__
    detail = f"{label}: {text}" if text else label
    return f"{system}, {operation}: сетевой сбой — {detail}"


def _http(method: str, url: str, headers: dict, payload=None) -> tuple[int | None, dict | None]:
    """HTTP-запрос. Возвращает (status, JSON|None); None в status — сетевой сбой.

    При сетевом сбое второй элемент несёт причину:
    `{"error": <тип исключения>, "reason_text": <пояснение>}`.
    """
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    for key, value in headers.items():
        request.add_header(key, value)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=API_TIMEOUT_SEC) as response:
            body = response.read().decode("utf-8", errors="replace")
            try:
                return response.status, json.loads(body) if body else None
            except json.JSONDecodeError:
                return response.status, None
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except Exception as exc:  # noqa: BLE001
        return None, {
            "error": type(exc).__name__,
            "reason_text": _network_error_reason("HTTP", f"{method} {url}", exc),
        }


def _http_checked(method: str, url: str, headers: dict) -> tuple[int | None, dict | None]:
    """Мутирующий запрос: сетевой сбой повторяется ≤2 раза (AGENTS.md, Tool Usage Rules).

    Повтор безопасен только потому, что DELETE идемпотентен, а после ответа
    всё равно выполняется read-back: повтор по уже удалённому объекту вернёт 404,
    и это ниже трактуется как успешное удаление (объекта нет).
    """
    result = _http(method, url, headers)
    attempts = 0
    while result[0] is None and attempts < 2:
        attempts += 1
        result = _http(method, url, headers)
    return result


def http_error_reason(system: str, operation: str, status: int) -> str:
    """Пояснение причины HTTP-ошибки для журнала/отчёта (без секретов)."""
    try:
        phrase = http.HTTPStatus(status).phrase
    except ValueError:
        phrase = ""
    label = f"HTTP {status}" + (f" {phrase}" if phrase else "")
    context = f"{system}, {operation}"
    if status == 400:
        detail = ("некорректный запрос: проверьте код проекта, ID сущности и QASE_API_URL"
                  if system == "Qase" else
                  "некорректный запрос: проверьте ключ/ID задачи и базу Jira API")
    elif status == 401:
        detail = "ошибка аутентификации: проверьте токен и учётные данные"
    elif status == 403:
        detail = "доступ запрещён: у токена нет прав на проект или объект"
    elif status == 408:
        detail = "истекло время ожидания запроса"
    elif status == 409:
        detail = "конфликт состояния объекта на сервере"
    elif status == 429:
        detail = "превышен лимит запросов к API"
    elif 500 <= status <= 599:
        detail = f"ошибка или временная недоступность сервера {system}"
    elif 400 <= status <= 499:
        detail = "запрос отклонён API"
    else:
        detail = "непредвиденный ответ API"
    return f"{label} ({context}): {detail}"


def _read_error_row(system: str, operation: str, status: int) -> dict:
    """Результат read-back при HTTP-ошибке: не «отсутствует», а ошибка чтения."""
    return {
        "exists": None,
        "http_status": status,
        "error": "http_error",
        "reason_text": http_error_reason(system, operation, status),
    }


def _read_network_error_row(system: str, operation: str, payload: dict | None) -> dict:
    """Результат read-back при сетевом сбое: причина из `_http`."""
    payload = payload or {}
    return {
        "exists": None,
        "http_status": None,
        "error": payload.get("error") or "network_error",
        "reason_text": payload.get("reason_text")
        or f"{system}, {operation}: сетевой сбой (причина не получена)",
    }


# ---------------------------------------------------------------------------
# Read-back в Jira / Qase (подтверждение маркера и существования)
# ---------------------------------------------------------------------------

def _jira_description(value) -> str:
    """Текст description Jira: v3 отдаёт ADF-объект, v2/фикстуры — строку."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        parts: list[str] = []
        if isinstance(value.get("text"), str):
            parts.append(value["text"])
        for child in value.get("content") or []:
            text = _jira_description(child)
            if text:
                parts.append(text)
        return "\n".join(parts)
    if isinstance(value, list):
        return "\n".join(filter(None, (_jira_description(v) for v in value)))
    return ""


def find_jira_issue(env: dict, issue_key: str | None) -> dict | None:
    """Существование задачи + описание/статус/название. None — проверить не удалось."""
    base, headers = jira_base(env), jira_headers(env)
    if not (base and headers and issue_key):
        return None
    url = (f"{base.rstrip('/')}/rest/api/3/issue/{urllib.parse.quote(str(issue_key))}"
           "?fields=description,status,summary")
    status, payload = _http("GET", url, headers)
    if status is None:
        return _read_network_error_row("Jira", "GET /rest/api/3/issue", payload)
    if status in (404, 410):
        return {"exists": False, "description": "", "http_status": status}
    if status != 200:
        return _read_error_row("Jira", "GET /rest/api/3/issue", status)
    if not isinstance(payload, dict):
        return None
    fields = payload.get("fields") or {}
    return {
        "exists": True,
        "description": _jira_description(fields.get("description")),
        "summary": fields.get("summary") or "",
        "http_status": status,
    }


def find_qase_case(env: dict, record: dict) -> dict | None:
    """Существование ТК Qase + название/описание (API v1)."""
    headers, project = qase_headers(env), qase_project(record, env)
    case_id = record.get("id")
    if not (headers and project and case_id):
        return None
    url = f"{qase_api_base(env)}/case/{urllib.parse.quote(str(project))}/{urllib.parse.quote(str(case_id))}"
    status, payload = _http("GET", url, headers)
    if status is None:
        return _read_network_error_row("Qase", "GET /case", payload)
    if status in (404, 410):
        return {"exists": False, "description": "", "http_status": status}
    if status != 200:
        return _read_error_row("Qase", "GET /case", status)
    if not isinstance(payload, dict):
        return None
    result = payload.get("result") or {}
    return {
        "exists": True,
        "title": result.get("title"),
        "description": result.get("description"),
        "suite_id": cm.norm_ref(result.get("suite_id")),
        "http_status": status,
    }


def find_qase_suite(env: dict, record: dict) -> dict | None:
    """Существование Qase Suite + название/родитель/описание (API v1)."""
    headers, project = qase_headers(env), qase_project(record, env)
    suite_id = record.get("id")
    if not (headers and project and suite_id):
        return None
    url = f"{qase_api_base(env)}/suite/{urllib.parse.quote(str(project))}/{urllib.parse.quote(str(suite_id))}"
    status, payload = _http("GET", url, headers)
    if status is None:
        return _read_network_error_row("Qase", "GET /suite", payload)
    if status in (404, 410):
        return {"exists": False, "description": "", "http_status": status}
    if status != 200:
        return _read_error_row("Qase", "GET /suite", status)
    if not isinstance(payload, dict):
        return None
    result = payload.get("result")
    if not isinstance(result, dict) or not result:
        return None
    return {
        "exists": True,
        "title": result.get("title"),
        "description": result.get("description"),
        "parent_id": result.get("parent_id"),
        "http_status": status,
    }


def find_entity(env: dict, record: dict) -> dict | None:
    kind = record.get("kind")
    if kind == "jira_issue":
        return find_jira_issue(env, record.get("id"))
    if kind == "qase_case":
        return find_qase_case(env, record)
    if kind == "qase_suite":
        return find_qase_suite(env, record)
    return None


def finalize_manifest(manifest: dict, env: dict) -> dict:
    """Снимок состояния ПОСЛЕ создания: проставить `post_state` по read-back.

    Манифест считается закрытым (и допускается к удалению) только после этого
    шага. Запускается человеком вместе с reaper'ом, а не агентом. Манифест —
    один на прогон, поэтому снимок делается за одну итерацию по всем записям.
    """
    for record in manifest.get("scope") or []:
        if record.get("kind") not in _ENTITY_KINDS:
            continue
        if record.get("deleted_at"):
            # Уже удалённую запись повторный снимок не переписывает: иначе
            # read-back вернёт `absent` и исказит историю состояния.
            continue
        row = find_entity(env, record)
        if row is None:
            record["post_state"] = "unknown"
            continue
        if row.get("exists") is None:
            record["post_state"] = "unknown"
            record["post_state_error"] = {
                "http_status": row.get("http_status"),
                "reason": row.get("error") or "read_failed",
                "reason_text": row.get("reason_text"),
            }
            continue
        record.pop("post_state_error", None)
        record["post_state"] = "verified" if row.get("exists") else "absent"
    manifest["finalized_at"] = utc_now()
    cm.save_manifest(manifest)
    scope = manifest.get("scope") or []
    return {
        "run_id": manifest.get("run_id"),
        "verified": sum(1 for r in scope if r.get("post_state") == "verified"),
        "unverified": sum(1 for r in scope if r.get("post_state") != "verified"),
    }


# ---------------------------------------------------------------------------
# Удаление
# ---------------------------------------------------------------------------

def delete_entity(env: dict, record: dict, *, confirm: bool) -> dict:
    """Выполнить DELETE сущности; при confirm=False — только спланировать (dry-run).

    Read-back здесь НЕ выполняется: подтверждение отсутствия объекта делается
    один раз после завершения всего прохода (`verify_after_reap`).
    """
    if not confirm:
        return {"deleted": False, "verified_absent": False, "dry_run": True}
    kind = record.get("kind")
    if kind == "jira_issue":
        base, headers = jira_base(env), jira_headers(env)
        if not (base and headers):
            return {"deleted": False, "verified_absent": False, "error": "jira_not_configured"}
        url = f"{base.rstrip('/')}/rest/api/3/issue/{urllib.parse.quote(str(record['id']))}"
    elif kind == "qase_case":
        headers, project = qase_headers(env), qase_project(record, env)
        if not (headers and project):
            return {"deleted": False, "verified_absent": False, "error": "qase_not_configured"}
        url = (f"{qase_api_base(env)}/case/{urllib.parse.quote(str(project))}/"
               f"{urllib.parse.quote(str(record['id']))}")
    elif kind == "qase_suite":
        headers, project = qase_headers(env), qase_project(record, env)
        if not (headers and project):
            return {"deleted": False, "verified_absent": False, "error": "qase_not_configured"}
        url = (f"{qase_api_base(env)}/suite/{urllib.parse.quote(str(project))}/"
               f"{urllib.parse.quote(str(record['id']))}")
    else:
        return {"deleted": False, "verified_absent": False, "error": "unsupported_kind"}

    # 404 на DELETE = объекта уже нет — тоже успех (идемпотентность).
    # Отсутствие объекта подтверждается позже, единым read-back после прохода.
    delete_status, delete_payload = _http_checked("DELETE", url, headers)
    if delete_status is None:
        return {
            "deleted": False,
            "error": (delete_payload or {}).get("error") or "network_error",
            "reason_text": (delete_payload or {}).get("reason_text")
            or "DELETE не выполнен: сетевой сбой или таймаут запроса",
        }
    if delete_status not in (200, 204, 404):
        system = "Jira" if kind == "jira_issue" else "Qase"
        if kind == "jira_issue":
            operation = "DELETE /rest/api/3/issue"
        elif kind == "qase_case":
            operation = "DELETE /case"
        else:
            operation = "DELETE /suite"
        return {
            "deleted": False,
            "error": "http_error",
            "http_status": delete_status,
            "reason_text": http_error_reason(system, operation, delete_status),
            "delete_http_status": delete_status,
        }
    return {"deleted": True, "delete_http_status": delete_status}


def verify_after_reap(manifest: dict, journal: dict, env: dict) -> dict:
    """Единый read-back после завершения всего прохода reaper.

    Проверяются все записи, помеченные в журнале как `deleted` (включая
    `already_deleted` из прошлых проходов): `deleted_at` в манифесте — это
    утверждение о прошлом, а не текущее состояние. Результат:

    * объект не читается (`exists: False`) → `verified_absent = True`;
    * объект всё ещё читается → `delete_unverified` (для `already_deleted` —
      `reappeared_after_delete`: объект вернулся после прошлого удаления);
    * ошибка чтения → `read_back_failed` / `http_error` с пояснением.
    """
    verified = 0
    failed = 0
    for key, action in (journal.get("actions") or {}).items():
        if action.get("decision") != "deleted" or action.get("simulated"):
            continue
        record = _scope_record(manifest, key)
        if record is None:
            continue
        was_already_deleted = action.get("reason") == "already_deleted"
        row = find_entity(env, record)
        if row is None:
            action.update({
                "decision": "not_processed",
                "reason": "read_back_failed",
                "reason_text": "не удалось подтвердить удаление: read-back недоступен (сеть/ошибка запроса)",
                "verifier": "not_executed",
            })
            failed += 1
            continue
        if row.get("exists") is None:
            action.update({
                "decision": "not_processed",
                "reason": row.get("error") or "http_error",
                "reason_text": row.get("reason_text"),
                "verifier": "read-back-error",
            })
            if row.get("http_status") is not None:
                action["http_status"] = row.get("http_status")
            failed += 1
            continue
        if row.get("exists") is False:
            action["verified_absent"] = True
            action["verifier"] = "read-back-after-delete"
            verified += 1
            continue
        if was_already_deleted:
            action.update({
                "decision": "not_processed",
                "reason": "reappeared_after_delete",
                "reason_text": "объект снова читается: прошлое удаление не подтверждено",
                "verifier": "read-back-after-delete",
            })
        else:
            action.update({
                "decision": "not_processed",
                "reason": "delete_unverified",
                "reason_text": "объект всё ещё читается после DELETE",
                "verifier": "read-back-after-delete",
            })
        failed += 1
    journal["verify"] = {"checked": verified + failed, "verified": verified, "failed": failed}
    return journal


def _scope_record(manifest: dict, key: str) -> dict | None:
    for record in manifest.get("scope") or []:
        if _entity_key(record) == key:
            return record
    return None


# ---------------------------------------------------------------------------
# Основной цикл по одному прогону
# ---------------------------------------------------------------------------

_ENTITY_KINDS = ("jira_issue", "qase_case", "qase_suite")
_KIND_RANK = {"jira_issue": 0, "qase_suite": 1, "qase_case": 2}


def _entity_key(record: dict) -> str:
    return f"{record.get('kind')}:{record.get('id')}"


def _scope_suites(manifest: dict) -> dict[str, dict]:
    return {
        str(record.get("id")): record
        for record in (manifest.get("scope") or [])
        if record.get("kind") == "qase_suite" and record.get("id")
    }


def _parent_suite_id(record: dict) -> str | None:
    """ID родительского Qase Suite из записи манифеста (для ТК — его Suite)."""
    return cm.norm_ref(record.get("parent_id") or record.get("suite_id"))


def _suite_ancestors(suite_id: str | None, suites: dict[str, dict]) -> list[str]:
    """Цепочка [suite, parent, ..., root] по записям манифеста (без циклов)."""
    chain: list[str] = []
    seen: set[str] = set()
    current = cm.norm_ref(suite_id)
    while current and current in suites and current not in seen:
        seen.add(current)
        chain.append(current)
        current = _parent_suite_id(suites[current])
    return chain


def _descendant_records(manifest: dict, suite_id: str) -> list[dict]:
    """Все записи scope, входящие в Suite (дочерние Suite и ТК) по parent_id."""
    suites = _scope_suites(manifest)
    result: list[dict] = []
    for record in manifest.get("scope") or []:
        kind = record.get("kind")
        rid = str(record.get("id") or "")
        if not rid:
            continue
        if kind == "qase_suite":
            if rid == str(suite_id):
                continue
            if str(suite_id) in _suite_ancestors(rid, suites):
                result.append(record)
        elif kind == "qase_case":
            parent = _parent_suite_id(record)
            if parent and str(suite_id) in _suite_ancestors(parent, suites):
                result.append(record)
    return result


def deletion_order(manifest: dict) -> list[dict]:
    """Порядок анализа/удаления сверху вниз: Jira → Suite (корневые первыми) → ТК.

    Qase `DELETE /suite` удаляет Suite каскадом вместе с дочерними Suite и ТК.
    Поэтому сначала проверяется корневой/старший Suite: если он допущен к
    удалению, он удаляется ОДНИМ вызовом, а все вложенные записи манифеста
    помечаются удалёнными каскадом (без отдельных DELETE). Если корневой Suite
    не допущен, отдельно рассматриваются дочерние Suite и не входящие в
    удалённый Suite ТК.
    """
    suites = _scope_suites(manifest)
    indexed = list(enumerate(manifest.get("scope") or []))

    def key(pair: tuple[int, dict]) -> tuple[int, int, int]:
        idx, record = pair
        kind = record.get("kind")
        if kind == "qase_suite":
            suite_id = str(record.get("id") or "")
            depth = max(len(_suite_ancestors(suite_id, suites)) - 1, 0)
            return _KIND_RANK["qase_suite"], depth, idx
        return _KIND_RANK.get(kind, 99), 0, idx

    return [record for _, record in sorted(indexed, key=key)]


def _is_eval_target(run_id: str) -> bool:
    """Reaper чистит только eval-контур.

    Основной Workflow и eval-прогон — разные контуры: у основного нет маркеров
    `eval-run:<run_id>` и манифестов очистки, а удаление в нём человек выполняет
    сам. Поэтому reaper отказывается работать с `run_*`.
    """
    value = str(run_id or "")
    return value.startswith("eval_run_") or value.startswith("eval_") or value == ""


def _manifests_for_run(run_id: str) -> list[dict]:
    """Все манифесты eval-прогона.

    Прогон данных идёт по одному прогону оркестратора на уникальный источник
    (`page_id`), поэтому у eval-прогона НЕСКОЛЬКО `run_id` и манифестов.
    Аргумент `--run` принимает и `run_id` бакета, и `eval_run_id`.
    """
    direct = cm.load_manifest(run_id)
    manifests: list[dict] = []
    seen: set[str] = set()
    if direct:
        manifests.append(direct)
        seen.add(str(direct.get("run_id")))
    target = direct.get("eval_run_id") if direct else run_id
    for path in cm.list_manifests():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if data.get("run_id") in seen:
            continue
        if data.get("eval_run_id") != target:
            continue
        manifests.append(data)
        seen.add(str(data.get("run_id")))
    return manifests


def merge_manifests(manifests: list[dict]) -> dict:
    """Свести манифесты бакетов в один скоуп для одной итерации очистки."""
    if not manifests:
        return {}
    merged = dict(manifests[0])
    merged["scope"] = []
    merged["protected"] = []
    merged["buckets"] = []
    seen: set[tuple[str, str]] = set()
    for manifest in manifests:
        merged["buckets"].extend(manifest.get("buckets") or [])
        for record in manifest.get("scope") or []:
            key = (str(record.get("kind")), str(record.get("id")))
            if key in seen:
                continue
            seen.add(key)
            item = dict(record)
            # Маркер подтверждается read-back в разрезе собственного run_id.
            item.setdefault("run_id", manifest.get("run_id"))
            merged["scope"].append(item)
        merged["protected"].extend(manifest.get("protected") or [])
        if manifest.get("finalized_at"):
            merged["finalized_at"] = manifest.get("finalized_at")
    return merged


def reap_run(run_id: str, *, confirm: bool, env: dict) -> dict:
    """Очистка внешних сущностей eval-прогона (Jira, Qase).

    eval-прогон состоит из нескольких `run_id` (по одному на источник
    требований): все манифесты сводятся в общий скоуп, а сущность каждого
    `run_id` проверяется по маркеру СВОЕГО прогона (`eval-run:<run_id>`).
    Отчётные артефакты `artifacts/eval_run_*` не удаляются.
    """
    if not _is_eval_target(run_id):
        return {
            "run_id": run_id,
            "mode": "not_eval_contour",
            "reason": "очистка доступна только для eval-прогона (eval_run_*); основной Workflow чистит человек",
            "actions": {},
        }
    manifests = _manifests_for_run(run_id)
    manifest = merge_manifests(manifests)
    journal: dict = {
        "run_id": run_id,
        "eval_run_id": (manifest or {}).get("eval_run_id"),
        "buckets": (manifest or {}).get("buckets") or [],
        "manifests": [m.get("run_id") for m in manifests],
        "executed_at": utc_now(),
        "confirm": confirm,
        "mode": "apply" if confirm else "dry-run",
        "actions": {},
    }

    if not manifest:
        journal["mode"] = "no_manifest"
        _save_journal(journal)
        return journal
    if not manifest.get("scope"):
        journal["mode"] = "empty_scope"
        _save_journal(journal)
        return journal

    rows: dict[str, dict | None] = {}

    def row_for(record: dict) -> dict | None:
        key = _entity_key(record)
        if key not in rows:
            rows[key] = find_entity(env, record)
        return rows[key]

    cascade_covered: set[str] = set()

    for record in deletion_order(manifest):
        kind, id_ = record.get("kind"), str(record.get("id") or "")
        if kind not in _ENTITY_KINDS or not id_:
            continue
        key = _entity_key(record)

        if key in cascade_covered:
            continue
        if record.get("deleted_at"):
            # `deleted_at` — утверждение о прошлом. Отсутствие объекта
            # подтверждает единый read-back после прохода (verify_after_reap);
            # до этого запись остаётся кандидатом на проверку.
            journal["actions"][key] = {"decision": "deleted", "reason": "already_deleted",
                                       "deleted_at": record.get("deleted_at"),
                                       "verifier": "pending-read-back"}
            continue

        row = row_for(record)
        entry = dict(cm.evaluate_candidate(manifest, record, row))
        if row is None:
            entry["verifier"] = "not_executed"
        elif row.get("exists") is None:
            entry["verifier"] = "read-back-error"
        else:
            entry["verifier"] = "read-back"

        covered_descendants: list[dict] = []
        if kind == "qase_suite" and entry["decision"] == "deleted":
            blocked = None
            for descendant in _descendant_records(manifest, id_):
                if descendant.get("deleted_at"):
                    continue
                dkey = _entity_key(descendant)
                if dkey in cascade_covered:
                    continue
                drow = row_for(descendant)
                dentry = cm.evaluate_candidate(manifest, descendant, drow)
                if dentry["decision"] == "deleted":
                    covered_descendants.append(descendant)
                    continue
                if dentry["decision"] == "skipped" and dentry.get("reason") == "not_found":
                    # Объект уже отсутствует — каскаду нечего удалять.
                    continue
                blocked = (descendant, dentry)
                break
            if blocked is not None:
                blocked_record, blocked_entry = blocked
                entry = {
                    "decision": "skipped",
                    "reason": "descendant_not_deletable",
                    "blocked_descendant": _entity_key(blocked_record),
                    "descendant_reason": blocked_entry.get("reason"),
                    "verifier": entry.get("verifier"),
                }
                # Корневой Suite не удаляется; дочерние записи будут
                # рассмотрены отдельно в порядке сверху вниз.
                covered_descendants = []

        if entry["decision"] == "deleted":
            result = delete_entity(env, record, confirm=confirm)
            if result.get("error"):
                entry = {"decision": "not_processed", "reason": result["error"]}
                for field in ("http_status", "reason_text", "delete_http_status"):
                    if result.get(field) is not None:
                        entry[field] = result[field]
            elif not confirm:
                entry["simulated"] = True
            else:
                # DELETE отправлен; отсутствие объекта подтвердит единый
                # read-back после завершения всего прохода (verify_after_reap).
                entry["delete_http_status"] = result.get("delete_http_status")
                entry["verifier"] = "pending-read-back"

        journal["actions"][key] = entry

        if kind == "qase_suite" and covered_descendants:
            if entry["decision"] == "deleted":
                for descendant in covered_descendants:
                    dkey = _entity_key(descendant)
                    cascade_covered.add(dkey)
                    d_entry = {
                        "decision": "deleted",
                        "reason": "deleted_with_parent_suite",
                        "root_suite_id": id_,
                        "verifier": "pending-read-back" if confirm else "cascade-read-back",
                    }
                    if not confirm:
                        d_entry["simulated"] = True
                    journal["actions"][dkey] = d_entry
            else:
                # Корневой Suite не удалён: вложенные не удаляются отдельными
                # вызовами, чтобы не получить частичное удаление каскада.
                for descendant in covered_descendants:
                    dkey = _entity_key(descendant)
                    cascade_covered.add(dkey)
                    journal["actions"][dkey] = {
                        "decision": "not_processed",
                        "reason": "parent_suite_delete_failed",
                        "root_suite_id": id_,
                    }

    # Единый read-back: один раз, после полного завершения прохода.
    if confirm:
        verify_after_reap(manifest, journal, env)
        now = utc_now()
        for key, action in journal["actions"].items():
            if action.get("decision") != "deleted" or not action.get("verified_absent"):
                continue
            record = _scope_record(manifest, key)
            if record is None:
                continue
            if action.get("reason") == "already_deleted":
                # Отсутствие подтверждено чтением; исходную метку сохраняем.
                action["verified_at"] = now
                continue
            action["deleted_at"] = now
            cm.mark_entity_deleted(manifest, record.get("kind"),
                                   str(record.get("id")), now)
        cm.save_manifest(manifest)

    _save_journal(journal)
    return journal


def _save_journal(journal: dict) -> Path:
    path = cr.default_journal_path(journal["run_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(journal, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_journal(journal: dict) -> None:
    print(f"[{journal['run_id']}] режим: {journal['mode']}")
    manifest = cm.load_manifest(journal["run_id"])
    if not manifest:
        print("  манифест отсутствует — удаление не выполнялось")
        return
    scope = {f"{r.get('kind')}:{r.get('id')}": r for r in manifest.get("scope") or []}
    for key, action in sorted(journal.get("actions", {}).items()):
        record = scope.get(key, {})
        print(f"    {action.get('decision', ''):<14} {(record.get('kind') or ''):<11} "
              f"{(record.get('id') or ''):<10} {action.get('reason') or ''}")
    verify = journal.get("verify")
    if verify:
        print(f"  read-back после прохода: проверено {verify.get('checked')}, "
              f"подтверждено {verify.get('verified')}, не подтверждено {verify.get('failed')}")



def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Очистка внешних сущностей eval-прогона (Jira, Qase)")
    parser.add_argument("--run", default=None,
                        help="run_id eval-прогона (по умолчанию — последний прогон)")
    parser.add_argument("--finalize", action="store_true",
                        help="Сделать снимок состояния (post_state) перед очисткой")
    parser.add_argument("--confirm", action="store_true", help="Подтвердить удаление (по умолчанию dry-run)")
    parser.add_argument("--json", action="store_true", help="Печатать журнал в JSON")
    return parser


def _latest_run_id() -> str | None:
    """Последний eval-прогон по времени изменения манифеста."""
    manifests = [p for p in cm.list_manifests() if p.exists()]
    if not manifests:
        return None
    latest = max(manifests, key=lambda p: p.stat().st_mtime)
    return latest.parent.name


def main(argv: list[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv[1:])

    env = load_env()
    run_id = args.run or _latest_run_id()
    if not run_id:
        print("Манифест eval-прогона не найден — очистка не выполнялась")
        return 2

    manifest = cm.load_manifest(run_id)
    if not manifest:
        print(f"[{run_id}] манифест не найден — пропуск")
        return 2

    if args.confirm and not manifest.get("finalized_at"):
        # Удаление без закрытого манифеста запрещено: сначала снимок состояния.
        print(f"[{run_id}] манифест не закрыт (нет finalized_at) — "
              f"запустите с --finalize перед --confirm")
        return 2

    if args.finalize:
        print("=== Снимок состояния манифеста (post_state) ===")
        result = finalize_manifest(manifest, env)
        print(f"  [{result['run_id']}] verified={result['verified']} "
              f"unverified={result['unverified']}")

    journal = reap_run(run_id, confirm=args.confirm, env=env)
    if args.json:
        print(json.dumps(journal, ensure_ascii=False, indent=2))
    else:
        _print_journal(journal)

    deleted = sum(
        1 for a in (journal.get("actions") or {}).values()
        if a.get("decision") == "deleted"
    )
    print()
    print("=" * 78)
    print(f"ИТОГ: удалено {deleted} сущностей | режим: {'APPLY' if args.confirm else 'DRY-RUN'}")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    import sys

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    sys.exit(main(sys.argv))
