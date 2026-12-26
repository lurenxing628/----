"""只读健康检查、停机与运行日志路由契约。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import app as app_mod
from tests._support.excel_templates import point_env_at_shared
from web.bootstrap import factory as factory_mod

_LOGS_API = "/api/workbench/v1/system/logs"


def _seed_log(client, name: str, text: str) -> Path:
    path = Path(client.application.config["LOG_DIR"]) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _read_logs(client, **query) -> dict:
    resp = client.get(_LOGS_API, query_string=dict(file="aps_error.log", **query) if "file" not in query else query)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    payload = resp.get_json()
    assert payload["ok"] and "scope" not in payload["data"]
    return payload["data"]


def _source(data: dict, name: str) -> dict:
    return next(row for row in data["sources"] if row["source"] == name)


def test_system_health_and_shutdown_routes(tmp_path, monkeypatch) -> None:
    for k, v in (
        ("APS_ENV", "production"),
        ("APS_DB_PATH", str(tmp_path / "aps.db")),
        ("APS_LOG_DIR", str(tmp_path / "logs")),
        ("APS_BACKUP_DIR", str(tmp_path / "backups")),
        ("SECRET_KEY", "aps-health-contract-test-key"),
    ):
        monkeypatch.setenv(k, v)
    point_env_at_shared(monkeypatch)
    assert not hasattr(app_mod, "app")
    shutdown_state, calls = [True], []
    monkeypatch.setattr(
        factory_mod,
        "request_runtime_server_shutdown",
        lambda logger=None: calls.append(shutdown_state[0]) or shutdown_state[0],
    )
    app = factory_mod.create_app_core()
    app.config["APS_RUNTIME_SHUTDOWN_TOKEN"] = "aps-shutdown-route-token"
    monkeypatch.setattr(
        factory_mod, "get_connection", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应触库"))
    )
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应直连 SQLite")))

    with app.test_client() as client:
        health = client.get("/system/health")
        assert health.status_code == 200 and "application/json" in str(health.headers.get("Content-Type") or "")
        payload = json.loads(health.get_data(as_text=True))
        assert payload["app"] == "aps" and payload["status"] == "ok"
        assert type(payload["contract_version"]) is int and payload["contract_version"] == 1
        assert isinstance(payload["timestamp"], str) and payload["timestamp"].strip()

        def _post(token: str, addr: str):
            return client.post(
                "/system/runtime/shutdown",
                headers={"X-APS-Shutdown-Token": token},
                environ_overrides={"REMOTE_ADDR": addr},
            )

        remote_denied = _post("aps-shutdown-route-token", "10.0.0.8")
        assert remote_denied.status_code == 403 and remote_denied.get_json() == {"app": "aps", "status": "forbidden"}
        token_denied = _post("wrong-token", "127.0.0.1")
        assert token_denied.status_code == 403 and token_denied.get_json() == {"app": "aps", "status": "forbidden"}
        ok = _post("aps-shutdown-route-token", "127.0.0.1")
        assert ok.status_code == 202 and ok.get_json()["status"] == "shutting_down"
        shutdown_state[0] = False
        unavail = _post("aps-shutdown-route-token", "127.0.0.1")
        assert unavail.status_code == 503 and unavail.get_json()["status"] == "shutdown_unavailable"
        assert calls == [True, False]


def test_runtime_logs_routes_are_readonly_whitelisted_and_filter_entries(app_client) -> None:
    rules = [
        r
        for r in app_client.application.url_map.iter_rules()
        if str(r).startswith("/system/runtime-logs") or str(r).startswith(_LOGS_API)
    ]
    assert rules and all("POST" not in (r.methods or set()) for r in rules)
    assert app_client.get("/system/runtime-logs").status_code == 404
    assert app_client.post("/system/runtime-logs").status_code == 404
    assert app_client.post(_LOGS_API).status_code == 405

    bad = app_client.get(_LOGS_API, query_string={"file": "../etc/passwd"})
    assert (
        bad.status_code == 400
        and bad.get_json()["error"]["code"] == "invalid_input"
        and bad.get_json()["committed"] is False
    )

    err_log = _seed_log(
        app_client,
        "aps_error.log",
        "2026-06-11 10:00:00 [ERROR] web [r.py:1]:\n  旧报错\n2026-06-11 11:00:00 [ERROR] web [r.py:2]:\n  新报错\n",
    )
    before = err_log.read_bytes()
    err_data = _read_logs(app_client)
    joined = "\n".join(row["summary"] + "\n" + row["body"] for row in err_data["rows"])
    assert len(err_data["rows"]) == 2 and joined.index("新报错") < joined.index("旧报错")
    assert all("write_context" not in row for row in err_data["rows"]) and err_log.read_bytes() == before

    _seed_log(
        app_client,
        "aps.log",
        "2026-06-11 10:00:00 [INFO] web [r.py:1]: 备份完成\n"
        "2026-06-11 10:00:01 [WARNING] web [r.py:2]: 排产偏慢\n"
        "2026-06-11 10:00:02 [ERROR] web [r.py:3]: 备份失败\n",
    )
    filtered = _read_logs(app_client, file="aps.log", level="ERROR", query="备份")
    assert len(filtered["rows"]) == 1 and "备份失败" in filtered["rows"][0]["summary"]
    launcher = Path(app_client.application.config["LOG_DIR"]) / "launcher.log"
    if launcher.exists():
        launcher.unlink()
    assert _source(_read_logs(app_client, file="launcher.log"), "launcher.log")["state"] == "missing"

    with closing(sqlite3.connect(app_client.application.config["DATABASE_PATH"])) as conn, conn:
        conn.execute(
            "INSERT INTO OperationLogs(log_level,module,action,detail) VALUES ('INFO','system','logs_cleanup',?)",
            ('{"deleted_count": 2, "kept_days": 30}',),
        )
    op_data = _read_logs(app_client, file="OperationLogs")
    assert _source(op_data, "OperationLogs")["state"] == "available"
    assert '"deleted_count":2' in "\n".join(row["body"] for row in op_data["rows"])
