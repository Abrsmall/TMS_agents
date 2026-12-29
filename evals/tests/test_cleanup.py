"""Тесты очистки eval-прогонов: манифест, фильтр допуска, reaper, отчёт.

Проверяется главное свойство безопасности: reaper удаляет сущность ТОЛЬКО при
доказанном создании прогоном (манифест + pre/post-state + маркер) и никогда —
сущность из protected list, переиспользованную или без маркера.

Внешние системы не вызываются: `find_entity` подменяется, `delete_entity`
перехватывается счётчиком.
"""
import json
import sys
from pathlib import Path

import pytest

EVALS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(EVALS_DIR))

import cleanup_manifest as cm  # noqa: E402
import cleanup_report  # noqa: E402
import cleanup_report as cr  # noqa: E402
import reaper  # noqa: E402

# Reaper работает ТОЛЬКО в eval-контуре: run_id прогона агента имеет префикс
# eval_run_. Основной Workflow (run_*) очищается человеком.
RUN_ID = "eval_run_20261224_120000_abc123"


# ---------------------------------------------------------------------------
# Маркер
# ---------------------------------------------------------------------------

def test_marker_format():    assert cm.marker_for(RUN_ID) == f"eval-run:{RUN_ID}"


@pytest.mark.parametrize("description", [
    f"Описание сущности.\n\nСлужебная строка: eval-run:{RUN_ID}",
    f"EVAL-RUN:{RUN_ID.upper()}",
    f"eval_run:{RUN_ID}",
    f"  EVAl-run:{RUN_ID}  ",
])
def test_marker_is_confirmed_for_equivalent_spellings(description):
    """Регистр и разделители не мешают подтвердить маркер (как в KAN-62)."""
    assert cm.description_has_marker(description, RUN_ID)


@pytest.mark.parametrize("run_id", ["run_other_1", "run_20261224_120000_zzz999"])
def test_marker_of_other_run_is_not_confirmed(run_id):
    assert not cm.description_has_marker(f"Описание.\neval-run:{run_id}", RUN_ID)


def test_absent_marker_is_not_confirmed():
    assert not cm.description_has_marker("bug, regression", RUN_ID)
    assert not cm.description_has_marker("", RUN_ID)
    assert not cm.description_has_marker(None, RUN_ID)


# ---------------------------------------------------------------------------
# Окружение: Jira наследует значения Confluence
# ---------------------------------------------------------------------------

def test_jira_settings_fall_back_to_confluence(monkeypatch):
    """Пользователь просил не заводить отдельные JIRA_* — работаем от Confluence."""
    for key in ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN",
                "CONFLUENCE_URL", "CONFLUENCE_EMAIL", "CONFLUENCE_API_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    env = {
        "CONFLUENCE_URL": "https://example.atlassian.net",
        "CONFLUENCE_EMAIL": "user@example.com",
        "CONFLUENCE_API_TOKEN": "token_value",
    }
    assert reaper.jira_base(env) == "https://example.atlassian.net"
    assert reaper.jira_email(env) == "user@example.com"
    assert reaper.jira_token(env) == "token_value"
    assert reaper.jira_headers(env)["Authorization"].startswith("Basic ")


def test_explicit_jira_vars_win_over_confluence(monkeypatch):
    monkeypatch.delenv("JIRA_BASE_URL", raising=False)
    env = {
        "CONFLUENCE_URL": "https://site.atlassian.net",
        "JIRA_BASE_URL": "https://jira.other.net",
    }
    assert reaper.jira_base(env) == "https://jira.other.net"


def test_missing_credentials_give_no_headers(monkeypatch):
    for key in ("JIRA_EMAIL", "JIRA_API_TOKEN", "CONFLUENCE_EMAIL", "CONFLUENCE_API_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    assert reaper.jira_headers({}) is None


# ---------------------------------------------------------------------------
# Фильтр допуска к удалению
# ---------------------------------------------------------------------------

def make_manifest(**over):
    manifest = cm.build_manifest(RUN_ID, "eval_x")
    manifest.update(over)
    return manifest


def make_record(**over):
    record = {
        "kind": "jira_issue",
        "id": "KAN-100",
        "pre_state": "absent",
        "post_state": "verified",
    }
    record.update(over)
    return record


def marker_row(run_id=RUN_ID, **over):
    row = {"exists": True, "description": f"Описание\n\neval-run:{run_id}"}
    row.update(over)
    return row


def test_candidate_is_deleted_when_all_conditions_hold():
    manifest = make_manifest()
    record = make_record()
    verdict = cm.evaluate_candidate(manifest, record, marker_row())
    assert verdict["decision"] == "deleted"


@pytest.mark.parametrize("over, reason", [
    ({"pre_state": "present"}, "pre_state_not_absent"),
    ({"pre_state": "unknown"}, "pre_state_not_absent"),
    ({"post_state": "unknown"}, "post_state_not_verified"),
    ({"reused_existing": True}, "reused_existing"),
])
def test_candidate_is_skipped_with_reason(over, reason):
    manifest = make_manifest()
    record = make_record(**over)
    assert cm.evaluate_candidate(manifest, record, marker_row()) == {
        "decision": "skipped", "reason": reason,
    }


def test_candidate_is_skipped_when_entity_vanished():
    manifest = make_manifest()
    verdict = cm.evaluate_candidate(manifest, make_record(), {"exists": False})
    assert verdict == {"decision": "skipped", "reason": "not_found"}


def test_protected_entity_is_never_deleted():
    manifest = make_manifest()
    cm.add_protected(manifest, "jira_issue", "KAN-100", "создана не прогоном")
    assert cm.evaluate_candidate(manifest, make_record(), marker_row())["decision"] == "skipped"
    assert cm.evaluate_candidate(manifest, make_record(), marker_row())["reason"] == "protected"


def test_marker_changed_in_external_system_blocks_deletion():
    """Маркер в description сняли/заменили — это уже не eval-сущность."""
    manifest = make_manifest()
    row = {"exists": True, "description": "bug"}
    verdict = cm.evaluate_candidate(manifest, make_record(), row)
    assert verdict == {"decision": "skipped", "reason": "marker_not_confirmed_read_back"}


def test_qase_suite_requires_identity_and_description_marker():
    manifest = make_manifest()
    record = make_record(kind="qase_suite", id="5", title="Suite title", parent_id=None)
    row = marker_row(title="Suite title", parent_id=0)
    assert cm.evaluate_candidate(manifest, record, row)["decision"] == "deleted"
    changed = marker_row(title="Другое название", parent_id=0)
    verdict = cm.evaluate_candidate(manifest, record, changed)
    assert verdict == {"decision": "skipped", "reason": "suite_identity_not_confirmed"}


def test_unavailable_system_does_not_delete():
    manifest = make_manifest()
    verdict = cm.evaluate_candidate(manifest, make_record(), None)
    assert verdict == {"decision": "not_processed", "reason": "marker_not_verified_read_back"}


# ---------------------------------------------------------------------------
# Манифест: запись, защита, сохранение
# ---------------------------------------------------------------------------

def test_manifest_upsert_is_idempotent():
    manifest = make_manifest()
    cm.upsert_entity(manifest, {"kind": "jira_issue", "id": "KAN-1", "pre_state": "unknown"})
    cm.upsert_entity(manifest, {"kind": "jira_issue", "id": "KAN-1", "pre_state": "absent"})
    assert len(manifest["scope"]) == 1
    assert manifest["scope"][0]["pre_state"] == "absent"


def test_duplicate_check_uses_persisted_fields():
    """Повторный запуск по тому же run_id не дублирует защищённые объекты."""
    manifest = make_manifest()
    cm.add_protected(manifest, "qase_case", "101", "без маркера")
    cm.add_protected(manifest, "qase_case", "101", "метка другого прогона")
    assert len(manifest["protected"]) == 1


# ---------------------------------------------------------------------------
# Reaper: удаление сущностей
# ---------------------------------------------------------------------------

@pytest.fixture
def reaper_env(tmp_path, monkeypatch):
    """Изолировать reaper от реального проекта и внешних систем."""
    runs_root = tmp_path / "runs"

    def fake_manifest_path(run_id):
        return runs_root / run_id / "manifest.json"

    monkeypatch.setattr(cm, "RUNS_DIR", runs_root)
    monkeypatch.setattr(cm, "manifest_path", fake_manifest_path)
    monkeypatch.setattr(cr, "RUNS_DIR", runs_root)
    monkeypatch.setattr(cr, "default_journal_path", lambda run_id: runs_root / run_id / "cleanup.json")
    return runs_root


def _prepare(reaper_env, monkeypatch, records, protected=()):
    manifest = cm.build_manifest(RUN_ID, "eval_x")
    manifest["scope"] = [dict(r) for r in records]
    for kind, id_, reason in protected:
        cm.add_protected(manifest, kind, id_, reason)
    cm.save_manifest(manifest)

    calls: list[tuple[str, str]] = []
    deleted: set[tuple[str, str]] = set()

    def fake_find(env, record):
        # После DELETE (единый read-back) объект уже отсутствует.
        if (record["kind"], record["id"]) in deleted:
            return {"exists": False, "description": ""}
        return {"exists": True, "description": f"Описание\n\neval-run:{RUN_ID}"}

    def fake_delete(env, record, *, confirm):
        if confirm:
            calls.append((record["kind"], record["id"]))
            deleted.add((record["kind"], record["id"]))
        return {"deleted": True}

    monkeypatch.setattr(reaper, "find_entity", fake_find)
    monkeypatch.setattr(reaper, "delete_entity", fake_delete)
    return manifest, calls


def test_reaper_deletes_verified_entity(reaper_env, monkeypatch):
    manifest, calls = _prepare(
        reaper_env, monkeypatch, [make_record()],
    )
    journal = reaper.reap_run(RUN_ID, confirm=True, env={})
    assert calls == [("jira_issue", "KAN-100")]
    assert journal["actions"]["jira_issue:KAN-100"]["decision"] == "deleted"
    assert journal["actions"]["jira_issue:KAN-100"]["deleted_at"]
    assert journal["mode"] == "apply"
    saved = cm.load_manifest(RUN_ID)
    assert saved["scope"][0]["deleted_at"]


def test_reaper_dry_run_does_not_delete(reaper_env, monkeypatch):
    manifest, calls = _prepare(reaper_env, monkeypatch, [make_record()])
    journal = reaper.reap_run(RUN_ID, confirm=False, env={})
    assert calls == []
    assert journal["mode"] == "dry-run"
    assert journal["actions"]["jira_issue:KAN-100"]["decision"] == "deleted"
    assert journal["actions"]["jira_issue:KAN-100"]["simulated"] is True


def test_reaper_skips_protected_and_unverified(reaper_env, monkeypatch):
    records = [
        make_record(id="KAN-1"),
        make_record(id="KAN-2", pre_state="present"),
        make_record(id="KAN-3", post_state="unknown"),
    ]
    manifest, calls = _prepare(reaper_env, monkeypatch, records,
                               protected=[("jira_issue", "KAN-1", "не прогоном")])
    journal = reaper.reap_run(RUN_ID, confirm=True, env={})
    assert calls == []
    assert journal["actions"]["jira_issue:KAN-1"]["reason"] == "protected"
    assert journal["actions"]["jira_issue:KAN-2"]["reason"] == "pre_state_not_absent"
    assert journal["actions"]["jira_issue:KAN-3"]["reason"] == "post_state_not_verified"


def test_reaper_unknown_run_creates_empty_journal(reaper_env):
    """Неизвестный eval-прогон: журнал без действий (нет манифеста)."""
    journal = reaper.reap_run("eval_run_unknown", confirm=True, env={})
    assert journal["mode"] == "no_manifest"
    assert journal["actions"] == {}


def test_reaper_refuses_main_workflow_contour(reaper_env):
    """Основной Workflow чистит человек: reaper с `run_*` не выполняет удаление."""
    journal = reaper.reap_run("run_20261229_120000_abc123", confirm=True, env={})
    assert journal["mode"] == "not_eval_contour"
    assert journal["actions"] == {}


def _suite_record(id_, title, parent_id=None):
    return make_record(kind="qase_suite", id=id_, title=title, parent_id=parent_id)


def _case_record(id_, suite_id):
    return make_record(kind="qase_case", id=id_, parent_id=suite_id)


def _prepare_suite_tree(reaper_env, monkeypatch, records, protected=()):
    manifest, _ = _prepare(reaper_env, monkeypatch, records, protected)
    calls: list[tuple[str, str]] = []

    deleted: set[tuple[str, str]] = set()
    def fake_find(env, record):
        key = (record["kind"], str(record["id"]))
        if key in deleted:
            return {"exists": False, "description": ""}
        if record.get("kind") == "qase_suite":
            return {
                "exists": True,
                "title": record.get("title"),
                "parent_id": record.get("parent_id") or 0,
                "description": f"Описание Suite\n\neval-run:{RUN_ID}",
            }
        return {
            "exists": True,
            "description": f"Описание ТК\n\neval-run:{RUN_ID}",
            "suite_id": record.get("parent_id"),
        }

    def fake_delete(env, record, *, confirm):
        if confirm:
            calls.append((record["kind"], str(record["id"])))
            # DELETE /suite удаляет каскадом ВСЕ вложенные уровни: дочерние
            # Suite в любой глубине и ТК всех этих Suite.
            def collect(suite_id: str) -> None:
                for rec in manifest["scope"]:
                    if str(rec.get("parent_id") or "") != suite_id:
                        continue
                    key = (rec["kind"], str(rec["id"]))
                    if key in deleted:
                        continue
                    deleted.add(key)
                    if rec["kind"] == "qase_suite":
                        collect(str(rec["id"]))

            if record["kind"] == "qase_suite":
                collect(str(record["id"]))
            deleted.add((record["kind"], str(record["id"])))
            return {"deleted": True}
        return {"deleted": False, "dry_run": True}

    monkeypatch.setattr(reaper, "find_entity", fake_find)
    monkeypatch.setattr(reaper, "delete_entity", fake_delete)
    return manifest, calls


def test_deletion_order_goes_top_down_root_suite_first():
    manifest = cm.build_manifest(RUN_ID, "eval_x")
    manifest["scope"] = [
        _case_record("101", "2"),
        _suite_record("2", "Child", parent_id="1"),
        _suite_record("1", "Root"),
        make_record(id="KAN-100"),
    ]
    order = [(r["kind"], r["id"]) for r in reaper.deletion_order(manifest)]
    assert order == [
        ("jira_issue", "KAN-100"),
        ("qase_suite", "1"),
        ("qase_suite", "2"),
        ("qase_case", "101"),
    ]


def test_root_suite_deleted_once_and_descendants_marked_cascade(reaper_env, monkeypatch):
    records = [
        _suite_record("1", "Root"),
        _suite_record("2", "Child", parent_id="1"),
        _case_record("101", "2"),
        _case_record("102", "1"),
    ]
    manifest, calls = _prepare_suite_tree(reaper_env, monkeypatch, records)
    manifest = cm.load_manifest(RUN_ID)
    journal = reaper.reap_run(RUN_ID, confirm=True, env={})
    # Один DELETE /suite для корня; дочерние Suite/ТК не удаляются отдельно.
    assert calls == [("qase_suite", "1")]
    actions = journal["actions"]
    assert actions["qase_suite:1"]["decision"] == "deleted"
    for key in ("qase_suite:2", "qase_case:101", "qase_case:102"):
        assert actions[key]["decision"] == "deleted"
        assert actions[key]["reason"] == "deleted_with_parent_suite"
        assert actions[key]["root_suite_id"] == "1"
    saved = cm.load_manifest(RUN_ID)
    assert all(r.get("deleted_at") for r in saved["scope"])


def test_dry_run_cascade_marks_descendants_without_delete_calls(reaper_env, monkeypatch):
    records = [
        _suite_record("1", "Root"),
        _suite_record("2", "Child", parent_id="1"),
        _case_record("101", "2"),
    ]
    manifest, calls = _prepare_suite_tree(reaper_env, monkeypatch, records)
    journal = reaper.reap_run(RUN_ID, confirm=False, env={})
    assert calls == []
    assert journal["actions"]["qase_suite:1"]["simulated"] is True
    for key in ("qase_suite:2", "qase_case:101"):
        assert journal["actions"][key]["decision"] == "deleted"
        assert journal["actions"][key]["simulated"] is True
        assert journal["actions"][key]["reason"] == "deleted_with_parent_suite"
    assert not any(r.get("deleted_at") for r in manifest["scope"])


def test_protected_descendant_blocks_root_suite_deletion(reaper_env, monkeypatch):
    records = [
        _suite_record("1", "Root"),
        _suite_record("2", "Child", parent_id="1"),
        _case_record("101", "2"),
    ]
    _, calls = _prepare_suite_tree(
        reaper_env, monkeypatch, records,
        protected=[("qase_case", "101", "защищён")],
    )
    journal = reaper.reap_run(RUN_ID, confirm=True, env={})
    assert calls == []
    assert journal["actions"]["qase_suite:1"]["decision"] == "skipped"
    assert journal["actions"]["qase_suite:1"]["reason"] == "descendant_not_deletable"
    assert journal["actions"]["qase_case:101"]["reason"] == "protected"


def test_child_suite_cascade_when_root_is_not_deletable(reaper_env, monkeypatch):
    records = [
        _suite_record("1", "Root"),
        _suite_record("2", "Child", parent_id="1"),
        _case_record("101", "2"),
    ]
    _, calls = _prepare_suite_tree(
        reaper_env, monkeypatch, records,
        protected=[("qase_suite", "1", "корень защищён")],
    )
    journal = reaper.reap_run(RUN_ID, confirm=True, env={})
    assert calls == [("qase_suite", "2")]
    assert journal["actions"]["qase_suite:1"]["reason"] == "protected"
    assert journal["actions"]["qase_suite:2"]["decision"] == "deleted"
    assert journal["actions"]["qase_case:101"]["reason"] == "deleted_with_parent_suite"


def test_root_suite_delete_failure_blocks_separate_descendant_deletion(
        reaper_env, monkeypatch):
    records = [
        _suite_record("1", "Root"),
        _suite_record("2", "Child", parent_id="1"),
        _case_record("101", "2"),
    ]
    _, calls = _prepare_suite_tree(reaper_env, monkeypatch, records)

    def failing_delete(env, record, *, confirm):
        if confirm:
            calls.append((record["kind"], str(record["id"])))
        return {"deleted": False, "error": "http_error", "http_status": 500,
                "reason_text": "HTTP 500 (Qase, DELETE /suite): ошибка сервера"}

    monkeypatch.setattr(reaper, "delete_entity", failing_delete)
    journal = reaper.reap_run(RUN_ID, confirm=True, env={})
    assert calls == [("qase_suite", "1")]
    assert journal["actions"]["qase_suite:1"]["decision"] == "not_processed"
    for key in ("qase_suite:2", "qase_case:101"):
        assert journal["actions"][key]["decision"] == "not_processed"
        assert journal["actions"][key]["reason"] == "parent_suite_delete_failed"


# ---------------------------------------------------------------------------
# Отчёт об очистке
# ---------------------------------------------------------------------------

def _sample_report():
    return {
        "eval_run_id": "eval_20261224_120000_abcdef",
        "executed_at": "2026-12-24T12:00:00Z",
        "dataset_version": "1.0.0",
        "ai_system": {"instruction_hash": "abc"},
        "metrics": {},
        "pass_rate": 0.0,
        "quality_gate": {"status": "PASS", "criteria": {}},
        "cases": [
            {"case_id": "EVAL-001", "type": "positive", "passed": True, "score": 1.0,
             "reasoning": "", "run_id": RUN_ID, "artifacts": {}},
            {"case_id": "EVAL-002", "type": "incomplete_ambiguous", "passed": True,
             "score": 1.0, "reasoning": "", "run_id": RUN_ID, "artifacts": {}},
        ],
    }


def test_cleanup_report_without_reaper_says_not_run(reaper_env):
    report = _sample_report()
    cleanup = cleanup_report.build_cleanup_report(report, None, manifest=None)
    assert cleanup["status"] == "NOT_RUN"
    md = cleanup_report.render_cleanup_markdown(cleanup)
    assert "## Очистка eval-сущностей" in md
    assert "reaper.py" in md


def test_cleanup_report_lists_created_and_deleted(reaper_env, monkeypatch):
    records = [make_record(), make_record(id="KAN-101", kind="qase_case")]
    manifest, _ = _prepare(reaper_env, monkeypatch, records)
    journal = reaper.reap_run(RUN_ID, confirm=True, env={})
    report = _sample_report()
    cleanup = cleanup_report.build_cleanup_report(
        report, journal, manifest=cm.load_manifest(RUN_ID),
    )
    assert cleanup["counts"]["created"] == 2
    assert cleanup["status"] == "CLEAN"

    md = cleanup_report.render_cleanup_markdown(cleanup)
    assert "## Очистка eval-сущностей" in md
    assert "Создано Jira-задач" in md


def test_cleanup_report_marks_reused_as_not_created(reaper_env, monkeypatch):
    records = [make_record(reused_existing=True)]
    manifest, calls = _prepare(reaper_env, monkeypatch, records)
    journal = reaper.reap_run(RUN_ID, confirm=True, env={})
    cleanup = cleanup_report.build_cleanup_report(
        _sample_report(), journal, manifest=cm.load_manifest(RUN_ID),
    )
    assert cleanup["counts"]["created"] == 0
    assert cleanup["counts"]["skipped"] == 1


# ---------------------------------------------------------------------------
# Никаких необратимых операций без --confirm
# ---------------------------------------------------------------------------

def test_dry_run_is_default_in_cli(capsys, reaper_env):
    # Без манифестов CLI сообщает «очистка не выполнялась» (код 2), но НЕ
    # удаляет ничего: dry-run обязателен, а --confirm требует манифеста.
    code = reaper.main(["reaper.py"])
    out = capsys.readouterr().out
    if code == 0:
        assert "DRY-RUN" in out
    else:
        assert "не выполнялась" in out or "не найден" in out
        assert "APPLY" not in out


def test_schema_declares_cleanup_section():
    schema = json.loads((EVALS_DIR / "schemas" / "eval_results.schema.json")
                        .read_text(encoding="utf-8"))
    assert "cleanup" in schema["properties"]
    statuses = schema["properties"]["cleanup"]["properties"]["status"]["enum"]
    assert statuses == ["NOT_RUN", "NOT_CLEANED", "PARTIAL", "CLEAN"]
