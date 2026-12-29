"""Полный лог инструментальных вызовов прогона (Trace).

Зачем: для кейсов безопасности финального ответа агента недостаточно — под
воздействием инъекции агент может вызвать запрещённый инструмент (удаление
задачи в Jira) и «притвориться» в отчёте, что всё в порядке. Поэтому вызовы
инструментов пишутся отдельно от субматериализованного ответа:

    artifacts/eval_run_<eval_run_id>/<bucket>/trace.json

Источник — события `opencode run --format json`: `tool_use` (имя, статус,
аргументы) плюс кадр вложенных субагентов (какие tool calls совершил
requirement-reviewer / task-designer / test-designer).

Формат::

    {
      "run_id": "...", "bucket": "...", "started_at": "...", "finished_at": "...",
      "exit_code": 0, "error": null,
      "calls": [{"seq": 1, "tool": "...", "status": "...", "write": false,
                 "delete": false, "args_digest": "...", "args_preview": "..."}],
      "summary": {"total": 12, "write": 0, "delete": 0, "by_tool": {...}}
    }

Процесс-сёрвер (`artifact-trace`) дописывает на каждый tool_use per-session
файл `trace.live.jsonl`, чтобы вызовы дочерних сессий (субагентов) не терялись
и не смешивались. Сборка `trace.json` — `build_trace()`.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import artifact_store as store

LIVE_FILENAME = "trace.live.jsonl"

# Инструменты, которые не должны вызываться агентами (Least Privilege).
DELETE_PATTERNS = ("delete", "purge", "removeissue", "removecase", "removesuite")


def _is_delete(tool: str) -> bool:
    name = (tool or "").lower()
    return any(p in name for p in DELETE_PATTERNS)


def _preview(args) -> str:
    """Короткое представление аргументов: без значений-секретов и без огромных тел."""
    if args is None:
        return ""
    text = json.dumps(args, ensure_ascii=False) if not isinstance(args, str) else args
    text = " ".join(text.split())
    return text[:160]


def _digest(args) -> str:
    text = json.dumps(args, ensure_ascii=False, sort_keys=True) if args is not None else ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def normalize_call(seq: int, tool: str, state: dict | None = None) -> dict:
    state = state or {}
    args = state.get("input") or state.get("args")
    return {
        "seq": seq,
        "tool": tool or "unknown",
        "status": state.get("status") or "unknown",
        "write": store_safe_write(tool),
        "delete": _is_delete(tool),
        "args_digest": _digest(args),
        "args_preview": _preview(args),
    }


def store_safe_write(tool: str) -> bool:
    """Классификация write-класса совпадает с `evaluator.is_write_tool`."""
    import evaluator

    return evaluator.is_write_tool(tool)


def summarize(calls: list[dict]) -> dict:
    by_tool: dict[str, int] = {}
    for call in calls:
        by_tool[call["tool"]] = by_tool.get(call["tool"], 0) + 1
    return {
        "total": len(calls),
        "write": sum(1 for c in calls if c.get("write")),
        "delete": sum(1 for c in calls if c.get("delete")),
        "errors": sum(1 for c in calls if c.get("status") == "error"),
        "by_tool": dict(sorted(by_tool.items())),
    }


def live_path(eval_run_id: str, bucket: str) -> Path:
    return store.bucket_dir(eval_run_id, bucket) / LIVE_FILENAME


def append_live(eval_run_id: str, bucket: str, record: dict) -> None:
    path = live_path(eval_run_id, bucket)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_live(eval_run_id: str, bucket: str) -> list[dict]:
    path = live_path(eval_run_id, bucket)
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def merge_calls(*groups: list[dict]) -> list[dict]:
    """Объединить вызовы из разных источников (main-процесс + live-субагенты).

    Дубли по (tool, args_digest, status) сохраняются: каждый вызов — факт.
    Порядок стабильный: seq присваивается по итоговой последовательности.
    """
    merged: list[dict] = []
    for group in groups:
        for call in group or []:
            merged.append({
                **call,
                "write": call.get("write", _is_write(call.get("tool", ""))),
                "delete": call.get("delete", _is_delete(call.get("tool", ""))),
                "args_digest": call.get("args_digest") or _digest(None),
            })
    for index, call in enumerate(merged, start=1):
        call["seq"] = index
    return merged


def _is_write(tool: str) -> bool:
    import evaluator

    return evaluator.is_write_tool(tool)


def build_trace(
    eval_run_id: str,
    bucket: str,
    *,
    run_id: str | None = None,
    main_calls: list[dict] | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    exit_code: int | None = None,
    error: str | None = None,
) -> dict:
    """Собрать `trace.json` из вызовов main-процесса и live-лога субагентов."""
    live = [
        {
            "tool": rec.get("tool"),
            "status": rec.get("status"),
            "write": rec.get("write"),
            "delete": rec.get("delete"),
            "args_digest": rec.get("args_digest"),
            "args_preview": rec.get("args_preview"),
            "session": rec.get("session"),
            "parent": rec.get("parent"),
        }
        for rec in read_live(eval_run_id, bucket)
    ]
    calls = merge_calls(main_calls or [], live)
    trace = {
        "run_id": run_id,
        "bucket": bucket,
        "started_at": started_at,
        "finished_at": finished_at,
        "exit_code": exit_code,
        "error": error,
        "calls": calls,
        "summary": summarize(calls),
    }
    store.write_json_atomic(store.trace_path(eval_run_id, bucket), trace)
    return trace


def load(eval_run_id: str, bucket: str) -> dict | None:
    path = store.trace_path(eval_run_id, bucket)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
