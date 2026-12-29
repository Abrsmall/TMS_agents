"""Единая точка: Eval-прогон → отчёт → проверки → очистка (одним запуском).

Порядок зафиксирован и важен (см. `AGENTS.md`, «Eval / Golden Dataset»):
1. `eval_runner` прогоняет датасет и сохраняет отчёт (`eval_results.json`,
   `eval_report.md`) — отчёт пишется ДО очистки, иначе результаты пропадут;
2. запускаются проверки: `scripts/validate_artifacts.py` (валидатор) и
   автотесты eval-контура (`pytest evals/tests`) — при их наличии;
3. `reaper --finalize` делает снимок состояния (post_state) и одним проходом
   очищает ВНЕШНИЕ сущности (Jira, Qase) всего прогона; при `--confirm` —
   реальное удаление. Отчётные артефакты `artifacts/eval_run_*` не удаляются;
4. отчёт eval дополняется секцией «Очистка» и переписывается.

Запускает ТОЛЬКО человек: ни eval-прогон, ни reaper не вызываются агентом и не
входят в его флоу. Reaper — внешний по отношению к OpenCode процесс.

Использование:
    python evals/eval_and_reap.py                 # прогон + проверки + dry-run очистки
    python evals/eval_and_reap.py --confirm       # реальное удаление после проверок
    python evals/eval_and_reap.py --skip-eval     # только проверки + очистка
    python evals/eval_and_reap.py --no-judge      # прогон без LLM-судьи
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

PROJECT_PATH = Path(__file__).resolve().parent.parent
EVALS_DIR = Path(__file__).resolve().parent
RESULTS_DIR = EVALS_DIR / "results"
RESULTS_JSON = RESULTS_DIR / "eval_results.json"
RESULTS_MD = RESULTS_DIR / "eval_report.md"

# Внешние предохранители на каждый шаг (внутренние лимиты агента/судьи
# срабатывают раньше — это защита от зависания самого процесса шага).
STEP_TIMEOUTS = {
    # Полный датасет: 9 кейсов × (агент 1200 с + судья ≤3×600 с) ≈ 7,5 ч в пределе,
    # по факту один кейс ≈ 16,5 мин → прогон ≈ 2,5 ч. 3 ч — с запасом.
    "eval": int(os.environ.get("EVAL_STEP_TIMEOUT_SEC", "10800")),
    # Валидатор и pytest идут секунды; 15 мин — явный признак зависания.
    "checks": int(os.environ.get("EVAL_CHECK_TIMEOUT_SEC", "900")),
    # Reaper: на каждый HTTP-запрос уже есть 30 с; 30 мин покрывает сотни сущностей.
    "reaper": int(os.environ.get("EVAL_REAPER_TIMEOUT_SEC", "1800")),
}

sys.path.insert(0, str(EVALS_DIR))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass


def run_step(title: str, cmd: list[str], *, timeout: int | None = None) -> tuple[bool, str]:
    """Запустить шаг с внешним timeout; при превышении — FAILED, а не падение."""
    print(f"\n=== {title} ===")
    print(" ".join(cmd))
    try:
        proc = subprocess.run(cmd, cwd=str(PROJECT_PATH), capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        partial = ""
        if exc.stdout:
            partial = exc.stdout if isinstance(exc.stdout, str) else exc.stdout.decode("utf-8", "replace")
        if partial:
            print(partial.strip()[-4000:])
        print(f"→ FAILED (timeout {timeout} с): шаг прерван")
        return False, f"timeout {timeout} с"
    except OSError as exc:  # noqa: BLE001
        print(f"Не удалось запустить: {exc}")
        return False, str(exc)
    output = (proc.stdout or "") + (proc.stderr or "")
    print(output.strip()[-4000:])
    ok = proc.returncode == 0
    print(f"→ {'OK' if ok else f'FAILED (код {proc.returncode})'}")
    return ok, output


def _report_run_id(report: dict) -> str | None:
    """Любой run_id прогона: манифестов теперь несколько (один на page_id).

    Reaper принимает и `eval_run_id` — он соберёт все манифесты прогона.
    """
    if report.get("eval_run_id"):
        return str(report["eval_run_id"])
    for case in report.get("cases") or []:
        if case.get("run_id"):
            return str(case["run_id"])
    return None


def _pytest_available() -> bool:
    try:
        import pytest  # noqa: F401
    except ImportError:
        return False
    return True


def cm_load_for_cleanup(run_id: str | None) -> dict | None:
    """Свести манифесты всех бакетов прогона (`eval_run_id`) в один скоуп."""
    if not run_id:
        return None
    import cleanup_manifest
    import reaper

    direct = cleanup_manifest.load_manifest(run_id)
    if direct and not direct.get("buckets"):
        # Одиночный манифест старого формата.
        return direct
    manifests = reaper._manifests_for_run(run_id)
    return reaper.merge_manifests(manifests) or direct


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Eval + проверки + очистка")
    parser.add_argument("--only", action="append", default=None, help="Передать eval_runner --only")
    parser.add_argument("--no-judge", action="store_true", help="Передать eval_runner --no-judge")
    parser.add_argument("--page-id", default=None,
                        help="pageId Confluence — источник требований (передаётся eval_runner)")
    parser.add_argument("--skip-eval", action="store_true", help="Не запускать eval_runner")
    parser.add_argument("--reuse-run", default=None,
                        help="Только Evaluate поверх готовых артефактов (eval_run_id)")
    parser.add_argument("--generate-only", action="store_true",
                        help="Только Execute & Freeze (без Assert & Score)")
    parser.add_argument("--confirm", action="store_true", help="Реальное удаление (по умолчанию dry-run)")
    parser.add_argument("--skip-tests", action="store_true", help="Не запускать автотесты/валидатор")
    args = parser.parse_args(argv[1:])

    from cleanup_manifest import load_manifest
    from cleanup_report import build_cleanup_report, load_journal, render_cleanup_markdown, save_cleanup_report

    eval_ok = True
    eval_exit = 0
    if not args.skip_eval:
        cmd = [sys.executable, str(EVALS_DIR / "eval_runner.py")]
        if args.only:
            for case_id in args.only:
                cmd += ["--only", case_id]
        if args.no_judge:
            cmd.append("--no-judge")
        if args.page_id:
            cmd += ["--page-id", str(args.page_id)]
        if args.reuse_run:
            cmd += ["--reuse-run", str(args.reuse_run)]
        if args.generate_only:
            cmd.append("--generate-only")
        eval_ok, _ = run_step("1/4 Eval-прогон", cmd, timeout=STEP_TIMEOUTS["eval"])
        eval_exit = 0 if eval_ok else 1

    checks_ok = True
    if not args.skip_tests:
        ok1, _ = run_step(
            "2/4 Валидатор артефактов и отчётов",
            [sys.executable, str(PROJECT_PATH / "scripts" / "validate_artifacts.py"),
             "artifacts", "evals/results/eval_results.json"],
            timeout=STEP_TIMEOUTS["checks"],
        )
        if _pytest_available():
            ok2, _ = run_step("2/4 Автотесты eval-контура",
                              [sys.executable, "-m", "pytest", "evals/tests", "-q"],
                              timeout=STEP_TIMEOUTS["checks"])
        else:
            ok2 = True
        checks_ok = ok1 and ok2

    # --- Reaper: снимок состояния (--finalize) + очистка в один проход ---
    # eval-прогон = один eval_run_id и НЕСКОЛЬКО run_id (по одному на
    # page_id). Reaper по eval_run_id соберёт все манифесты прогона;
    # очистка касается только внешних сущностей (Jira, Qase).
    reaper_cmd = [sys.executable, str(EVALS_DIR / "reaper.py"), "--finalize"]
    report_for_cleanup = None
    if RESULTS_JSON.exists():
        report_for_cleanup = json.loads(RESULTS_JSON.read_text(encoding="utf-8"))
        run_id = _report_run_id(report_for_cleanup)
        if run_id:
            reaper_cmd += ["--run", run_id]
    if args.confirm:
        reaper_cmd.append("--confirm")
    reaper_ok, _ = run_step("3/4 Очистка eval-сущностей (reaper)", reaper_cmd,
                            timeout=STEP_TIMEOUTS["reaper"])

    # --- Отчёт очистки встраивается в eval-отчёт ------------------------
    if RESULTS_JSON.exists():
        report = report_for_cleanup or json.loads(RESULTS_JSON.read_text(encoding="utf-8"))
        run_id = _report_run_id(report)
        manifest = cm_load_for_cleanup(run_id) if run_id else None
        journal = load_journal(manifest) if manifest else None
        cleanup = build_cleanup_report(report, journal, manifest=manifest)

        report["cleanup"] = cleanup
        RESULTS_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

        if manifest:
            save_cleanup_report(cleanup, manifest)

        if RESULTS_MD.exists():
            md = RESULTS_MD.read_text(encoding="utf-8")
            section = render_cleanup_markdown(cleanup)
            marker = "## Очистка eval-сущностей"
            md = md.split(marker)[0].rstrip() + "\n\n" + section
            RESULTS_MD.write_text(md, encoding="utf-8")

        print("\n=== 4/4 Отчёт очистки ===")
        print(f"Статус очистки: {cleanup['status']} | удалено: {cleanup['counts']['deleted']}")

    print()
    print("=" * 78)
    mode = "APPLY" if args.confirm else "DRY-RUN"
    print(f"Eval: {'PASS' if eval_ok else 'FAIL'} | Проверки: {'OK' if checks_ok else 'FAIL'} "
          f"| Reaper: {'OK' if reaper_ok else 'код != 0'} | режим очистки: {mode}")
    print("=" * 78)
    return eval_exit if not eval_ok else (0 if checks_ok and reaper_ok else 1)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
