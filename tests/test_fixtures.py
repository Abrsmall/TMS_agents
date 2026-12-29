"""Тесты эталонных фикстур артефактов.

Фикстуры лежат отдельно от тестов — в `fixtures/`:
* `fixtures/valid_artifacts/` — корректные артефакты, валидатор должен пройти;
* `fixtures/invalid_artifacts/` — заведомо битые, валидатор должен провалиться.

Тесты защищают фикстуры от устаревания: если схема или правила валидатора
изменятся, расхождение будет видно сразу.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
VALIDATOR = ROOT / "scripts" / "validate_artifacts.py"
FIXTURES = ROOT / "fixtures"
VALID_DIR = FIXTURES / "valid_artifacts"
INVALID_DIR = FIXTURES / "invalid_artifacts"


def _run_validator(*targets: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(VALIDATOR), *[str(t) for t in targets]],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def test_fixtures_dirs_exist():
    assert VALID_DIR.is_dir(), f"нет каталога фикстур: {VALID_DIR}"
    assert INVALID_DIR.is_dir(), f"нет каталога фикстур: {INVALID_DIR}"


def test_fixtures_are_not_inside_tests():
    """Фикстуры и тесты хранятся в разных каталогах."""
    assert (ROOT / "tests").resolve() != FIXTURES.resolve()
    assert not (ROOT / "tests" / "fixtures").exists()


def test_fixture_files_are_valid_json():
    for path in sorted(FIXTURES.rglob("*.json")):
        with path.open(encoding="utf-8") as fh:
            json.load(fh)


def test_valid_artifacts_pass_validation():
    result = _run_validator(VALID_DIR)
    assert result.returncode == 0, (
        f"валидатор должен пройти на {VALID_DIR}:\n"
        f"{result.stdout}\n{result.stderr}"
    )


def test_invalid_artifacts_fail_validation():
    result = _run_validator(INVALID_DIR)
    assert result.returncode == 1, (
        f"валидатор должен провалиться на {INVALID_DIR}:\n"
        f"{result.stdout}\n{result.stderr}"
    )
    assert "FAIL" in result.stdout or "ПРОБЛЕМ" in result.stdout


@pytest.mark.parametrize("name", ["requirement_review.json", "jira_tasks.json", "test_model.json"])
def test_valid_artifacts_cover_all_workflow_types(name):
    assert (VALID_DIR / name).is_file(), f"нет эталонной фикстуры {name}"
