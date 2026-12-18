"""Replay the sample's real write contracts on an isolated production HTTP app."""

import json
import sqlite3
import subprocess
import sys
import textwrap
import threading
from datetime import date, timedelta

import pytest

from tests._support.paths import REPO_ROOT
from tests._support.wufenchang_business import SKIP_WITHOUT_WUFENCHANG_DEMO
from web.bootstrap.factory import create_app_core
from web.bootstrap.runtime_server import create_runtime_server
from web.bootstrap.sample_data import sample_blueprint
from web.bootstrap.sample_http import BASE, SampleAPIError, SampleClient, SampleProgress
from web.bootstrap.sample_injection import inject_sample, main


@pytest.fixture
def sample_server(tmp_path, monkeypatch):
    database = tmp_path / "db" / "aps.db"
    for key, value in (("APS_DB_PATH", database), ("APS_LOG_DIR", tmp_path / "logs"),
                       ("APS_BACKUP_DIR", tmp_path / "backups"), ("APS_EXCEL_TEMPLATE_DIR", tmp_path / "templates")):
        monkeypatch.setenv(key, str(value))
    monkeypatch.setenv("APS_ENV", "production")
    app = create_app_core()
    server = create_runtime_server(app, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield "http://127.0.0.1:" + str(server.server_port), database
    finally:
        server.shutdown()
        thread.join(timeout=10)
        server.server_close()


def _assert_saved_business(report, database, batches, operations):
    assert report["state"] == "seeded" and report["exercise_state"] == "not_run"
    assert report["counts"]["batches"] == batches
    assert report["counts"]["operations"] == batches * operations
    with sqlite3.connect(str(database)) as connection:
        assert connection.execute("SELECT count(*) FROM Batches").fetchone()[0] == batches
        assert connection.execute("SELECT count(*) FROM BatchOperations").fetchone()[0] == batches * operations
        assert connection.execute("SELECT count(*) FROM Schedule").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM ExternalGroups WHERE merge_mode='merged'").fetchone()[0] > 0
        assert connection.execute("SELECT count(*) FROM OperatorMachine").fetchone()[0] > 24
        assert connection.execute("SELECT count(*) FROM WorkbenchCommandReceipts").fetchone()[0] > batches
        # 建批即按模板生成工序，不再逐批补一次“从工艺更新工序”。
        assert connection.execute("SELECT count(*) FROM WorkbenchCommandReceipts WHERE action LIKE 'batch.sync%'").fetchone()[0] == 0
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()


def test_small_sample_saves_real_receipts_and_scoped_constraints(sample_server, tmp_path):
    base_url, database = sample_server
    output = tmp_path / "small-sample.json"
    report = inject_sample(base_url, output, batch_count=2, operation_count=12)
    _assert_saved_business(report, database, 2, 12)
    persisted = json.loads(output.read_text(encoding="utf-8"))
    assert persisted["counts"] == report["counts"]
    assert all(set(refs) == {str(seq) for seq in range(1, 13)} for refs in report["operation_refs"].values())
    assert persisted["operation_refs"] == report["operation_refs"]
    client = SampleClient(base_url)
    for ref in report["refs"]["part"].values():
        assert client.get(BASE + "/entities/part/" + ref)["workflow"]["ready"]
    for ref in report["refs"]["batch"].values():
        detail = client.get(BASE + "/entities/batch/" + ref)
        assert len(detail["operations"]) == 12
        assert detail["template"]["ready"] is True and detail["template"]["diagnostics"] == []
        assert "complete" not in detail["template"]
    night = client.get(BASE + "/entities/shift_profile/" + report["refs"]["shift_profile"]["CS-SHIFT-NIGHT"])
    work = next(day for day in night["fields"]["pattern"] if not day["is_rest"])
    assert work["periods"] == [{"start": "20:00", "end": "00:00", "day_offset": 0},
                               {"start": "00:30", "end": "04:30", "day_offset": 1}]
    with sqlite3.connect(str(database)) as connection:
        assert connection.execute("SELECT count(*) FROM BatchMaterialStages").fetchone()[0] == 2
        assert connection.execute("SELECT count(*) FROM BatchMaterialArrivals").fetchone()[0] == 2
        assert connection.execute("SELECT count(*) FROM MachineDowntimes WHERE status='active'").fetchone()[0] == 24
        assert connection.execute("SELECT count(*) FROM OperatorCalendar WHERE day_type='holiday'").fetchone()[0] == 16


@pytest.mark.perf
def test_full_sample_injects_five_thousand_operations(sample_server, tmp_path):
    base_url, database = sample_server
    report = inject_sample(base_url, tmp_path / "full-sample.json")
    _assert_saved_business(report, database, 100, 50)


def test_failed_receipt_is_preserved_without_retry(sample_server, tmp_path):
    base_url, database = sample_server
    client = SampleClient(base_url)
    progress = SampleProgress(tmp_path / "failure.json", client)
    with pytest.raises(SampleAPIError):
        progress.step("invalid-write", lambda: client.command(BASE + "/entities/op_type/create",
                       {"write_token": "expired"}, {"business_code": "NO-WRITE", "label": "不会保存", "fields": {}}))
    persisted = json.loads((tmp_path / "failure.json").read_text(encoding="utf-8"))
    assert persisted["state"] == "failed" and persisted["request_count"] == 1
    assert persisted["steps"][0]["response"]["committed"] is False
    with sqlite3.connect(str(database)) as connection:
        assert connection.execute("SELECT count(*) FROM OpTypes").fetchone()[0] == 0


def test_cli_refuses_formal_payload_before_reading_runtime(tmp_path):
    with pytest.raises(RuntimeError, match="正式数据"):
        main(tmp_path)
    assert not (tmp_path / "user-data").exists()


def test_default_dates_include_synthetic_history_and_future():
    blueprint = sample_blueprint(batch_count=2, operation_count=12)
    reference = date.today()
    anchor = reference - timedelta(days=14)
    while anchor.weekday() >= 5:
        anchor += timedelta(days=1)
    assert blueprint["metadata"]["anchor_date"] == anchor.isoformat()
    assert blueprint["metadata"]["synthetic_business_data"] is True
    assert blueprint["schedule_window"]["start_date"] < reference.isoformat() < blueprint["schedule_window"]["end_date"]
    assert len(blueprint["calendar_days"]) == 81


@SKIP_WITHOUT_WUFENCHANG_DEMO
def test_wufenchang_demo_blueprint_inputs_pass_production_admission():
    from core.models.workbench_calendar import normalize_calendar_input
    from core.models.workbench_downtime import normalize_downtime
    from core.models.workbench_operator_calendar import normalize_operator_calendar_input
    from tools.wufenchang_demo.blueprint import demo_blueprint

    blueprint = demo_blueprint(start_date="2026-09-14")
    assert blueprint["machine_downtimes"]
    for item in blueprint["machine_downtimes"]:
        normalized = normalize_downtime("create", item["fields"])
        assert normalized["end_us"] > normalized["start_us"]
        assert normalized["reason_code"] == "maintenance"
    for day in blueprint["calendar_days"]:
        normalize_calendar_input("upsert", day)
    for leave in blueprint["operator_calendar_days"]:
        normalize_operator_calendar_input("upsert", {"date": leave["date"], "fields": leave["fields"]})


# 五分厂样板库建库宿主：日志文件与环境变量的收尾（宿主状态是进程级的，在子进程里核）
_SERVE_PROBE = textwrap.dedent("""
    import json, logging, os, sys
    from pathlib import Path
    from tools.wufenchang_demo.builder import serve_database

    keys = ("APS_ENV", "APS_DB_PATH", "APS_LOG_DIR", "APS_BACKUP_DIR", "APS_EXCEL_TEMPLATE_DIR")
    os.environ["APS_ENV"] = "before"
    for key in keys[1:]:
        os.environ.pop(key, None)
    environment = {key: os.environ.get(key) for key in keys}
    aps, werkzeug = logging.getLogger("APS"), logging.getLogger("werkzeug")
    aps_handlers, aps_level, werkzeug_level = list(aps.handlers), aps.level, werkzeug.level
    report = {}
    for case in ("normal", "error", "drain"):
        workspace = (Path(sys.argv[1]) / case).resolve()
        try:
            with serve_database(workspace / "db" / "aps.db", workspace) as (_url, app):
                app_logger = app.logger
                opened = {id(handler): handler for logger in (aps, app_logger) for handler in logger.handlers
                          if isinstance(handler, logging.FileHandler)
                          and handler.baseFilename.startswith(str(workspace))}
                assert all(handler.stream is not None for handler in opened.values())
                if case == "error":
                    raise ValueError("probe")
                if case == "drain":
                    app.extensions["workbench_request_lifecycle"].shutdown = lambda timeout: False
        except ValueError as exc:
            assert case == "error" and str(exc) == "probe"
        except RuntimeError as exc:
            assert case == "drain" and "业务请求尚未结束" in str(exc)
        else:
            assert case == "normal"
        assert all(handler.stream is None for handler in opened.values())
        assert not any(handler in logger.handlers for logger in (aps, app_logger) for handler in opened.values())
        assert aps.handlers == aps_handlers and aps.level == aps_level and werkzeug.level == werkzeug_level
        assert {key: os.environ.get(key) for key in keys} == environment
        assert workspace.is_dir()
        report[case] = len(opened)
    print(json.dumps(report))
""")


@SKIP_WITHOUT_WUFENCHANG_DEMO
def test_wufenchang_builder_host_releases_its_log_files_and_environment_on_every_exit(tmp_path):
    completed = subprocess.run([sys.executable, "-c", _SERVE_PROBE, str(tmp_path)], cwd=str(REPO_ROOT),
                               capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout.splitlines()[-1]) == {"normal": 2, "error": 2, "drain": 2}
