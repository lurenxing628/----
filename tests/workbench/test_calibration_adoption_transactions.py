"""Adoption commits, replays and competing transactions on real SQLite connections."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from core.models.duration import HOUR_US
from core.models.workbench_calibration import MAX_SAMPLES
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.execution.production_report_void_dependencies import adopted_quota_impacts
from tests.workbench.calibration_adoption_support import INTENT, KEY, connect, service, snapshot, token
from tests.workbench.calibration_adoption_support import adoption_case as _adoption_case  # noqa: F401
from tests.workbench.calibration_adoption_support import ready_adoption_case as _ready_case  # noqa: F401
from tests.workbench.template_lineage_support import completed
from tests.workbench.template_lineage_support import ledger_fixture as _ledger_fixture  # noqa: F401
from tests.workbench.template_lineage_support import lineage_case as _lineage_case  # noqa: F401


def test_confirm_commits_and_the_same_key_replays_with_an_expired_token(ready_adoption_case):
    case = ready_adoption_case
    write_token = token(case)
    result = service(case.conn).confirm(case.template_ref, write_token, KEY, INTENT)
    assert result["result"] == "committed" and not result["replayed"]
    replayed = service(case.conn).confirm(case.template_ref, "expired-token", KEY, INTENT)
    assert replayed == {**result, "replayed": True}


def test_http_preview_takes_no_input_and_returns_none(ready_adoption_case):
    """预检只核建议与完工记录：请求体是空对象，回包不带原因与经办人；带着旧的 input 来预检按格式不符拒绝。"""
    case = ready_adoption_case
    base = "/api/workbench/v1/calibration/" + case.template_ref
    before = snapshot(case.conn)
    preview = case.client.post(base + "/adopt-preview", json={})
    assert preview.status_code == 200, preview.get_json()
    data = preview.get_json()["data"]
    assert data["validation"]["can_adopt"] and "input" not in data
    legacy = case.client.post(base + "/adopt-preview", json={"input": INTENT})
    assert legacy.status_code == 400, legacy.get_json()
    assert snapshot(case.conn) == before


@pytest.mark.parametrize(("field", "value"), [("reason", "x" * 2001), ("declared_operator", " ")])
def test_http_confirm_points_at_the_reason_or_operator_field(ready_adoption_case, field, value):
    case = ready_adoption_case
    base = "/api/workbench/v1/calibration/" + case.template_ref
    write_token = token(case)
    before = snapshot(case.conn)
    message = "请填写经办人（最多 100 字）；采用原因可以不填，填写时最多 2000 字。"
    response = case.client.post(base + "/adopt", json={"write_token": write_token, "request_key": KEY,
                                                       "input": {**INTENT, field: value}})
    assert response.status_code == 422, response.get_json()
    error = response.get_json()["error"]
    assert (error["code"], error["message"], error["fields"]) == ("invalid_input", message, [{"path": field, "message": message}])
    assert snapshot(case.conn) == before


def test_http_confirm_rejects_the_retired_confirm_key(ready_adoption_case):
    case = ready_adoption_case
    base = "/api/workbench/v1/calibration/" + case.template_ref
    write_token = token(case)
    before = snapshot(case.conn)
    response = case.client.post(base + "/adopt", json={"write_token": write_token, "request_key": KEY,
                                                       "input": {**INTENT, "confirm": True}})
    assert response.status_code == 400, response.get_json()
    assert response.get_json()["error"]["code"] == "invalid_input"
    assert snapshot(case.conn) == before


def test_one_preview_takes_any_reason_and_operator_and_records_the_default_note_without_reason(ready_adoption_case):
    """写票只绑定采用依据：预检后改原因或经办人不让预检过期；不填原因时落库与回执都是缺省说明。"""
    case = ready_adoption_case
    write_token = token(case)
    result = service(case.conn).confirm(case.template_ref, write_token, KEY, {"declared_operator": " 质检员 "})
    assert result["result"] == "committed"
    assert (result["data"]["reason"], result["data"]["declared_operator"]) == ("采用实绩中位数校准定额", "质检员")
    stored = case.conn.execute("SELECT reason, declared_operator FROM WorkbenchCalibrationAdoptions").fetchone()
    assert tuple(stored) == ("采用实绩中位数校准定额", "质检员")
    receipt = json.loads(case.conn.execute(
        "SELECT input_json FROM WorkbenchCommandReceipts WHERE request_key=?", (KEY,)).fetchone()[0])
    assert receipt == {"reason": "采用实绩中位数校准定额", "declared_operator": "质检员"}


def test_competing_connections_reject_second_adoption_from_same_preview(ready_adoption_case):
    case = ready_adoption_case
    write_token = token(case)
    barrier = Barrier(2)

    def worker(index):
        conn = connect(case)
        try:
            with case.app.app_context():
                barrier.wait(timeout=5)
                try:
                    return service(conn).confirm(
                        case.template_ref, write_token, KEY if index == 0 else KEY + "-other", INTENT
                    )
                except WorkbenchCommandRejected as error:
                    return {"code": error.code}
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, (0, 1)))
    successes = [row for row in results if row.get("ok")]
    assert len(successes) == 1
    assert [row for row in results if not row.get("ok")] == [{"code": "stale_write"}]
    assert case.conn.execute("SELECT count(*) FROM WorkbenchCalibrationAdoptions").fetchone()[0] == 1
    assert case.conn.execute("SELECT count(*) FROM WorkbenchCommandReceipts WHERE action='calibration.adopt'").fetchone()[0] == 1


def test_report_revision_change_rejects_preview_with_the_same_recommendation(ready_adoption_case):
    case = ready_adoption_case
    _, extra_reports = completed(case, [3] * (MAX_SAMPLES + 1), prefix="OLDER-SAMPLE", version=3)
    before = service(case.conn).preview(case.template_ref)
    before_exclusions = {row["code"]: row["count"] for row in before["suggestion"]["exclusion_reasons"]}
    assert before_exclusions["outside_recent_20"] == 6
    selected_reports = {ref for sample in before["samples"] for ref in sample["report_refs"]}
    unselected = next(row for row in extra_reports if row["report_ref"] not in selected_reports)
    original = case.report_projection(unselected["report_ref"])
    case.command("correct", original.report_ref,
                 {"remark": "Checked the original record", "original_revision_ref": original.revision_ref,
                  "reason": "Corrected the record note", "declared_operator": "Reviewer"})
    after = service(case.conn).preview(case.template_ref)
    assert after["validation"]["can_adopt"]
    assert after["suggestion"] == before["suggestion"]
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        service(case.conn).confirm(case.template_ref, before["write_context"]["write_token"], KEY, INTENT)
    assert rejected.value.code == "stale_write"
    assert case.conn.execute("SELECT count(*) FROM WorkbenchCalibrationAdoptions").fetchone()[0] == 0


def test_adoption_keeps_raw_reports_once_and_binds_source_versions(ready_adoption_case):
    case = ready_adoption_case
    preview = service(case.conn).preview(case.template_ref)
    # 预览对外按小时给单件工时；采用依据里的入选样本存整数微秒。
    assert sorted(sample["unit_hours"] for sample in preview["samples"]) == [1.0, 2.0, 3.0, 4.0, 5.0]
    assert not any("unit_us" in sample for sample in preview["samples"])
    result = service(case.conn).confirm(case.template_ref, preview["write_context"]["write_token"], KEY, INTENT)
    archived = case.conn.execute("SELECT evidence_json FROM WorkbenchCalibrationAdoptions").fetchone()[0]
    evidence = json.loads(archived)
    assert sorted(sample["unit_us"] for sample in evidence["samples"]) == [hours * HOUR_US for hours in (1, 2, 3, 4, 5)]
    assert all(type(sample["unit_us"]) is int for sample in evidence["samples"])
    assert not any("unit_hours" in sample for sample in evidence["samples"])
    binding = evidence["snapshot"]
    assert binding["schema_version"] == 2 and "facts_fingerprint" not in binding
    assert isinstance(binding["source_constraints"], list)
    assert json.loads(binding["suggestion"]["template_snapshot"]) == {
        "source_ref": case.template_ref, "revision": result["data"]["template_revision_before"]}
    assert len(binding["source_revisions"]) >= len(evidence["samples"])
    for sample in evidence["samples"]:
        revision = json.loads(sample["sample_revision"])
        assert revision["source_ref"] == sample["sample_ref"]
        assert revision["report_revision_refs"] == sample["report_revision_refs"]
        assert revision["lineage"]["evidence_ref"] == sample["lineage_evidence_ref"]
        assert revision["lineage"]["source_eligible"] is True
        assert revision["lineage"]["instance_modified"] is False
        assert not {"birth_event_id", "event_ids", "reports"}.intersection(revision["lineage"])
        assert not {"reports", "execution", "instance_snapshot"}.intersection(revision)
        assert len(sample["reports"]) == 1
    assert all(set(row) == {"sample_ref", "sample_revision", "eligible", "exclusion_reasons"}
               for row in binding["source_revisions"])
    sample = evidence["samples"][0]
    impacts = adopted_quota_impacts(case.conn, sample["report_refs"][0], sample["sample_ref"])
    assert [row["adoption_ref"] for row in impacts] == [result["data"]["adoption_ref"]]
    assert impacts[0]["message"] == "这次报工已作为工时定额采用依据记入历史，不能撤销"


def test_stale_calibration_snapshot_after_later_report_returns_409_not_500(ready_adoption_case):
    from datetime import datetime

    from flask import Blueprint, g

    from web.routes.workbench.calibration import register_calibration_routes

    case = ready_adoption_case
    bp = Blueprint("calibration_stale_snapshot_test", __name__)
    register_calibration_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def _bind_db():
        g.db = case.conn

    client = case.app.test_client()
    initial = client.get("/api/workbench/v1/calibration")
    assert initial.status_code == 200, initial.get_json()
    snapshot_ref = initial.get_json()["meta"]["snapshot_ref"]
    case.now = datetime(2099, 1, 1, 12, 0, 0)
    completed(case, [4], prefix="LATER-REPORT", version=3)
    stale = client.get("/api/workbench/v1/calibration", query_string={"snapshot_ref": snapshot_ref})
    assert stale.status_code == 409, stale.get_json()
    assert stale.get_json()["error"]["code"] == "snapshot_stale"


def test_preview_and_confirm_read_in_the_transaction_build_in_the_read_slot_and_write_after_it(lineage_case, monkeypatch):
    """Production routes: stored facts inside the read transaction, evidence built, encoded and checked against the
    write token after it while the read slot is held; the write lock, taken only after the slot is released, only
    re-checks the token is live before writing that unchanged evidence."""
    from contextlib import contextmanager
    from datetime import datetime

    from flask import Blueprint, Flask, g

    from core.models import workbench_calibration_adoption as evidence_model
    from core.services.workbench.calibration import adoption
    from web.routes.workbench import calibration_adoption as routes
    from web.routes.workbench import read_context
    from web.routes.workbench.read_budget import PLAN_READ_SLOTS
    from web.runtime_host import install_wall_clock

    case = lineage_case
    completed(case, [1, 2, 3, 4, 5])
    template_ref = case.ref("template_operation", str(case.template_id))
    app = Flask("calibration-adoption-lifecycle")
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="calibration-adoption-lifecycle", WORKBENCH_CALIBRATION_ADOPTION_ENABLED=True)
    bp = Blueprint("calibration_adoption_lifecycle", __name__)
    routes.register_calibration_adoption_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def database():
        g.db = case.conn

    events, original_slot = [], PLAN_READ_SLOTS.slot

    @contextmanager
    def tracked_slot(*args, **kwargs):
        with original_slot(*args, **kwargs):
            events.append("slot")
            try:
                yield
            finally:
                events.append("released")

    def tracked(name, original):
        def call(*args, **kwargs):
            events.append((name, case.conn.in_transaction))
            return original(*args, **kwargs)
        return call

    from web.routes.workbench import write_context

    monkeypatch.setattr(PLAN_READ_SLOTS, "slot", tracked_slot)
    for owner, name, label in ((adoption, "read_evidence_facts", "read"), (adoption, "build_evidence", "build"),
                               (evidence_model, "canonical_json", "encode"), (adoption, "content_text", "bind"),
                               (read_context, "content_text", "serialize"), (routes, "issue_write_context", "issue"),
                               (routes, "admit_write_context", "admit"),
                               (write_context.AdmittedWriteContext, "confirm", "confirm"),
                               (write_context.AdmittedWriteContext, "confirm_live", "live")):
        monkeypatch.setattr(owner, name, tracked(label, getattr(owner, name)))
    client = app.test_client()
    base = "/api/workbench/v1/calibration/" + template_ref

    preview = client.post(base + "/adopt-preview", json={})
    assert preview.status_code == 200, preview.get_json()
    assert preview.get_json()["data"]["validation"]["can_adopt"] is True
    built = ["slot", ("read", True), ("build", False), ("encode", False)]
    assert events == built + ["released", ("bind", False), ("issue", False)]
    events.clear()
    confirmed = client.post(base + "/adopt", json={"write_token": preview.get_json()["data"]["write_context"]["write_token"],
                                                   "request_key": KEY, "input": INTENT})
    assert confirmed.status_code == 200, confirmed.get_json()
    assert confirmed.get_json()["result"] == "committed"
    # 第 0 步纯内存验票先于读额度与查库；依据文本与写票在读事务外、读额度内核对；库在读取后没变，写锁里只复核写票未过期并写入。
    assert events == [("admit", False)] + built + [("bind", False), ("confirm", False), ("live", False), "released",
                                                   ("live", True)]
    assert case.conn.execute("SELECT count(*) FROM WorkbenchCalibrationAdoptions").fetchone()[0] == 1


def test_confirm_reads_evidence_again_when_a_sample_report_changes_after_its_read(ready_adoption_case, monkeypatch):
    from core.services.workbench.calibration import adoption

    case = ready_adoption_case
    write_token = token(case)
    original_build, builds = adoption.build_evidence, []

    def build(facts):
        builds.append(case.conn.in_transaction)
        if len(builds) == 1:
            # 依据已在锁外读完，拿写锁前一条入选报工被更正：锁内不能沿用这份依据。
            report = case.report_projection(case.reports[0]["report_ref"])
            case.command("correct", report.report_ref,
                         {"remark": "Corrected before the adoption lock", "original_revision_ref": report.revision_ref,
                          "reason": "Verified the production record", "declared_operator": "Reviewer"})
        return original_build(facts)

    monkeypatch.setattr(adoption, "build_evidence", build)
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        service(case.conn).confirm(case.template_ref, write_token, KEY, INTENT)
    assert rejected.value.code == "stale_write"
    assert builds == [False, False]
    assert case.conn.execute("SELECT count(*) FROM WorkbenchCalibrationAdoptions").fetchone()[0] == 0


@pytest.mark.parametrize("drifts", [1, 2], ids=["unrelated-commit-retries", "drift-twice-stale"])
def test_confirm_builds_evidence_outside_any_transaction_while_another_writer_commits(ready_adoption_case, monkeypatch,
                                                                                      drifts):
    """三段式采用确认：读事务外生成依据时本线程没有 SQLite 事务、本连接不发一条 SQL，生产默认 DELETE 回滚日志模式下
    另一条连接（busy_timeout=200ms）能立刻 BEGIN IMMEDIATE → INSERT → COMMIT。那次提交推进了写入标记：漂移一轮时
    锁外重读重算后照常写入采用记录；连续两轮漂移返回 snapshot_stale，采用记录与命令回执一行都不写。"""
    import sqlite3
    from contextlib import closing

    from core.infrastructure.transaction import has_active_transaction_on_current_thread
    from core.services.workbench.calibration import adoption

    case = ready_adoption_case
    write_token = token(case)
    windows, original_build = [], adoption.build_evidence

    def build_outside_transactions(facts):
        window = {"in_transaction": has_active_transaction_on_current_thread() or case.conn.in_transaction, "sql": []}
        case.conn.set_trace_callback(window["sql"].append)
        try:
            if len(windows) < drifts:
                with closing(sqlite3.connect(case.db_path, timeout=0.2, isolation_level=None)) as other:
                    other.execute("PRAGMA busy_timeout = 200")
                    window["journal_mode"] = other.execute("PRAGMA journal_mode").fetchone()[0]
                    other.execute("BEGIN IMMEDIATE")
                    other.execute("INSERT INTO Operators(operator_id,name) VALUES (?,?)",
                                  ("LOCK-FREE-" + str(len(windows)), "并发写者"))
                    other.execute("COMMIT")
            return original_build(facts)
        finally:
            case.conn.set_trace_callback(None)
            windows.append(window)

    monkeypatch.setattr(adoption, "build_evidence", build_outside_transactions)
    if drifts == 1:
        result = service(case.conn).confirm(case.template_ref, write_token, KEY, INTENT)
        assert result["result"] == "committed" and not result["replayed"]
    else:
        with pytest.raises(WorkbenchCommandRejected) as rejected:
            service(case.conn).confirm(case.template_ref, write_token, KEY, INTENT)
        assert (rejected.value.code, rejected.value.status) == ("snapshot_stale", 409)

    assert [(window["in_transaction"], window["sql"]) for window in windows] == [(False, [])] * 2
    assert [window["journal_mode"] for window in windows[:drifts]] == ["delete"] * drifts
    assert not case.conn.in_transaction
    assert case.conn.execute("SELECT COUNT(*) FROM Operators WHERE operator_id LIKE 'LOCK-FREE-%'").fetchone()[0] == drifts
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchCalibrationAdoptions").fetchone()[0] == (1 if drifts == 1 else 0)
    assert (service(case.conn).commands.repo.get(KEY) is None) is (drifts == 2)


def test_audit_records_the_commit_time_apart_from_the_evidence_time(ready_adoption_case):
    """采用时间取写入那一刻；依据生成时间仍是读依据时的时刻，两者同为秒级本地时间。"""
    from datetime import timedelta

    from tests.workbench.execution_ledger_support import NOW

    case = ready_adoption_case
    write_token = token(case)
    committed_at = NOW + timedelta(minutes=7, seconds=3, microseconds=456)
    times = iter([NOW, committed_at])
    result = service(case.conn, clock=lambda: next(times)).confirm(case.template_ref, write_token, KEY, INTENT)
    assert result["result"] == "committed"
    stored = case.conn.execute("SELECT generated_at, adopted_at FROM WorkbenchCalibrationAdoptions").fetchone()
    assert tuple(stored) == (NOW.isoformat(timespec="seconds"), committed_at.isoformat(timespec="seconds"))


def test_evidence_time_is_read_after_the_template_read_pins_the_snapshot(ready_adoption_case, monkeypatch):
    """预检与确认都在读快照里、模板首查定格快照之后才取依据的判断时间；采用时间另在写锁里取。"""
    from data.repositories.workbench_calibration_adoption_repo import WorkbenchCalibrationAdoptionRepository
    from tests.workbench.execution_ledger_support import NOW

    case = ready_adoption_case
    events = []
    read_template = WorkbenchCalibrationAdoptionRepository.template

    def template(repo, template_operation_ref):
        events.append("template")
        return read_template(repo, template_operation_ref)

    def clock():
        events.append("clock")
        return NOW

    monkeypatch.setattr(WorkbenchCalibrationAdoptionRepository, "template", template)
    adopting = service(case.conn, clock=clock)
    write_token = adopting.preview(case.template_ref)["write_context"]["write_token"]
    assert events == ["template", "clock"]
    events.clear()
    assert adopting.confirm(case.template_ref, write_token, KEY, INTENT)["result"] == "committed"
    assert events == ["template", "clock", "clock"]


def test_calibration_adoption_disabled_rejects_bad_token_with_stale_write_before_503(ready_adoption_case):
    """BM-5：标定采用未开通时，坏票先返 409 stale_write，合法票才返 503 calibration_adoption_not_connected。"""
    case = ready_adoption_case
    valid_token = token(case)
    disabled = service(case.conn, integration_enabled=False)
    with pytest.raises(WorkbenchCommandRejected) as bad:
        disabled.confirm(case.template_ref, "bad-calibration-token", "bm5-cal-bad-token-01", INTENT)
    assert (bad.value.code, bad.value.status) == ("stale_write", 409)
    with pytest.raises(WorkbenchCommandRejected) as unavailable:
        disabled.confirm(case.template_ref, valid_token, "bm5-cal-valid-token-01", INTENT)
    assert (unavailable.value.code, unavailable.value.status) == ("calibration_adoption_not_connected", 503)
