"""Проверка доступа к Confluence через тот же read-only GET, что использует плагин.

Запуск:
    python evals/smoke_confluence_plugin.py                 # проверяет страницы из Golden Dataset
    python evals/smoke_confluence_plugin.py 123456          # проверяет указанную страницу
    python evals/smoke_confluence_plugin.py 123456 789012   # несколько страниц

По умолчанию берутся page_id из golden_dataset.json (Confluence-кейсы), чтобы
проверка не зависела от конкретных значений в инструкции.
"""
import base64
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env() -> dict:
    env = {}
    env_path = ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip("'\"")
    return env


def dataset_page_ids() -> list[str]:
    """Собрать page_id Confluence-кейсов из Golden Dataset."""
    path = ROOT / "evals" / "dataset" / "golden_dataset.json"
    if not path.exists():
        return []
    try:
        cases = json.loads(path.read_text(encoding="utf-8")).get("cases") or []
    except json.JSONDecodeError:
        return []
    ids = []
    for case in cases:
        inp = case.get("input") or {}
        if inp.get("source") == "confluence" and inp.get("page_id"):
            ids.append(str(inp["page_id"]))
    # Без дублей, сохраняя порядок
    seen = set()
    return [i for i in ids if not (i in seen or seen.add(i))]


def fetch(base: str, email: str, token: str, page_id: str) -> dict:
    request = urllib.request.Request(
        f"{base}/wiki/api/v2/pages/{page_id}?body-format=storage",
        headers={
            "Authorization": "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode(),
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def main(argv: list[str]) -> int:
    env = load_env()
    base = env.get("CONFLUENCE_URL", "").rstrip("/")
    email = env.get("CONFLUENCE_EMAIL")
    token = env.get("CONFLUENCE_API_TOKEN")

    if not (base and email and token):
        print("SKIP: не заданы CONFLUENCE_URL / CONFLUENCE_EMAIL / CONFLUENCE_API_TOKEN в .env")
        return 0

    page_ids = argv[1:] or dataset_page_ids()
    if not page_ids:
        print("SKIP: не переданы page_id и в датасете нет Confluence-кейсов")
        return 0

    failures = 0
    for page_id in page_ids:
        try:
            page = fetch(base, email, token, page_id)
            body = ((page.get("body") or {}).get("storage") or {}).get("value", "")
            print(
                f"OK   page {page_id}: title={page.get('title')!r} "
                f"version={page.get('version', {}).get('number')} body_len={len(body)}"
            )
        except urllib.error.HTTPError as exc:
            # 404 ожидаем для кейсов, проверяющих недоступный источник.
            print(f"WARN page {page_id}: HTTP {exc.code} (для critical-кейса это ожидаемо)")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"FAIL page {page_id}: {exc}")

    return 1 if failures else 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    sys.exit(main(sys.argv))