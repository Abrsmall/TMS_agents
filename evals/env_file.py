"""Чтение `.env` проекта как fallback-источника значений.

`.env` — источник для ручных CLI-запусков (eval-прогон, reaper, smoke-скрипты).
Значения из него **не подставляются** в `os.environ` автоматически: кто хочет
учесть `.env`, читает его через `load_env()` / `env_value()`. Приоритет всегда
у настоящей переменной окружения — строка в `.env` только fallback.

Пример: `OPENCODE_BIN` для поиска бинарника opencode
(`eval_runner.resolve_opencode`, `evaluator._resolve_opencode`). Значения
(токены, креды) никогда не логируются.
"""
from __future__ import annotations

from pathlib import Path

PROJECT_PATH = Path(__file__).resolve().parent.parent


def load_env(path: Path | None = None) -> dict[str, str]:
    """Прочитать `.env` в словарь: `KEY=VALUE`; комментарии и пустые строки пропускаются.

    `os.environ` не изменяется. Значения очищаются от окружающих кавычек
    (`KEY="VALUE"` и `KEY='VALUE'` дают `VALUE`). Значения не логируются.
    """
    values: dict[str, str] = {}
    env_path = Path(path) if path is not None else PROJECT_PATH / ".env"
    if not env_path.exists():
        return values
    for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


def env_value(key: str, path: Path | None = None) -> str | None:
    """Значение ключа из `.env` или `None`.

    Только файл: переменные окружения НЕ затрагиваются (приоритет у `os.environ`
    остаётся за вызывающим кодом). `PROJECT_PATH` читается в момент вызова,
    поэтому в тестах подменяется `monkeypatch.setattr(env_file, "PROJECT_PATH", tmp_path)`.
    """
    value = (load_env(path).get(key) or "").strip()
    return value or None
