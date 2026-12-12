"""报工时人员缺设备授权：只凭技能对得上的人才能选「仅本次临时顶班」或「永久加入授权并提交」。"""

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.personnel.operator_machine_changes import prepare_operator_machine_changes
from core.services.personnel.operator_machine_service import OperatorMachineService
from core.services.workbench.execution.field_report_files_codec import decode_reports, encode_reports
from core.services.workbench.execution.production_report_resources import ReportResourceValidator
from data.repositories.operator_machine_repo import OperatorMachineRepository
from data.repositories.workbench_execution_report_repo import WorkbenchExecutionReportRepository
from tests.workbench.execution_ledger_support import all_rows, publish_official_plan
from tests.workbench.execution_ledger_support import ledger_case as _ledger_fixture  # noqa: F401
from tests.workbench.field_workspace_support import BASE, FieldAPI, success

EXTERNAL_INAPPLICABLE = "外协工序不占本厂设备人员、也不填有效工时：实际设备、实际人员和有效工时请留空；跟进人请填在经办人里。"
NOT_AUTHORIZED = ("人员“O1”的技能能做这道工序，但还没有设备“M1”的操作授权。"
                  "可以选择「仅本次临时顶班」，或「永久加入授权并提交」；也可以先到人员或设备资料里加授权。")


def _skilled_without_authorization(case, operator="O1"):
    """``operator`` 登记了车削（T1）技能，但没有 M1 的授权。"""
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES (?,'T1')", (operator,))
    OperatorMachineRepository(case.conn).remove(operator, "M1")
    case.conn.commit()


def _rejected(case, action, ref, payload):
    with pytest.raises(WorkbenchCommandRejected) as error:
        case.command(action, ref, payload)
    return error.value


def _authorizations(case):
    return [tuple(row) for row in case.conn.execute(
        "SELECT operator_id, machine_id, skill_level, is_primary FROM OperatorMachine ORDER BY operator_id, machine_id")]


def _stored_cover(case, report_ref):
    head = case.conn.execute("SELECT temporary_cover FROM WorkbenchProductionReports WHERE report_ref=?",
                             (report_ref,)).fetchone()[0]
    revisions = [row[0] for row in case.conn.execute(
        "SELECT temporary_cover FROM WorkbenchProductionReportRevisions WHERE report_ref=? ORDER BY sequence",
        (report_ref,))]
    return head, revisions


def test_skilled_operator_without_authorization_reports_once_as_a_temporary_cover(ledger_case):
    case = ledger_case
    _skilled_without_authorization(case)
    task = case.task(1, case.op_id)
    before = all_rows(case.conn)
    error = _rejected(case, "create", task, case.values(1))
    assert (error.code, error.status, error.fields, str(error)) == (
        "operator_machine_not_authorized", 409, ("actual_operator_ref", "actual_machine_ref"), NOT_AUTHORIZED)
    assert all_rows(case.conn) == before

    saved = case.command("create", task, case.values(1, temporary_cover=True))
    row = saved["data"]["rows"][0]
    assert saved["result"] == "committed" and saved["data"]["machine_permissions_added"] == []
    assert _stored_cover(case, row["report_ref"]) == (1, [1])
    assert case.report_projection(row["report_ref"]).temporary_cover is True
    # 临时顶班不加授权。
    assert ("O1", "M1") not in {item[:2] for item in _authorizations(case)}


def test_grant_adds_an_ordinary_authorization_in_the_same_transaction_as_the_report(ledger_case, monkeypatch):
    case = ledger_case
    _skilled_without_authorization(case)
    task = case.task(1, case.op_id)
    before = all_rows(case.conn)
    original = WorkbenchExecutionReportRepository.append_many

    def fail(self, rows, *, request_key):
        original(self, rows, request_key=request_key)
        raise RuntimeError("injected after append")

    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchExecutionReportRepository, "append_many", fail)
        error = _rejected(case, "create", task, case.values(1, grant_machine_permission=True))
    assert error.code == "storage_failure"
    assert all_rows(case.conn) == before

    saved = case.command("create", task, case.values(1, grant_machine_permission=True))
    assert saved["result"] == "committed"
    assert saved["data"]["machine_permissions_added"] == [{"operator_id": "O1", "machine_id": "M1"}]
    assert _authorizations(case) == [("O1", "M1", "normal", "no")]
    assert _stored_cover(case, saved["data"]["rows"][0]["report_ref"]) == (0, [0])
    # 授权已加上，同一组合的下一条报工（接在上一条之后，同一道工序的报工时段不能重叠）正常通过。
    assert case.command("create", task, case.values(
        1, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T12:00:00"))["result"] == "committed"


def test_grant_on_an_existing_authorization_keeps_its_level_and_primary_flag(ledger_case):
    case = ledger_case
    permissions = OperatorMachineService(case.conn)
    with TransactionManager(case.conn).transaction():
        current = permissions.repo.list_simple_rows_for_operators(["O1"])
        permissions.apply_changes(prepare_operator_machine_changes(
            current, {("O1", "M1"): {"skill_level": "expert", "is_primary": "yes"}}))
    saved = case.command("create", case.task(1, case.op_id), case.values(1, grant_machine_permission=True))
    assert saved["result"] == "committed" and saved["data"]["machine_permissions_added"] == []
    assert _authorizations(case) == [("O1", "M1", "expert", "yes")]


@pytest.mark.parametrize("choice", [{}, {"temporary_cover": True}, {"grant_machine_permission": True}],
                         ids=["plain", "cover", "grant"])
def test_operator_without_declared_skills_or_authorization_gets_no_choice(ledger_case, choice):
    case = ledger_case
    OperatorMachineRepository(case.conn).remove("O1", "M1")
    case.conn.commit()
    before = all_rows(case.conn)
    error = _rejected(case, "create", case.task(1, case.op_id), case.values(1, **choice))
    assert (error.code, error.status) == ("constraint_conflict", 409)
    assert "维护技能或授权" in str(error) and "排产" not in str(error)
    assert all_rows(case.conn) == before


@pytest.mark.parametrize("authorized", [True, False], ids=["authorized", "unauthorized"])
@pytest.mark.parametrize("choice", [{}, {"temporary_cover": True}, {"grant_machine_permission": True}],
                         ids=["plain", "cover", "grant"])
def test_declared_skills_without_the_work_type_refuse_the_operator_before_the_authorization(
        ledger_case, authorized, choice):
    case = ledger_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T2','Milling','internal')")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T2')")
    if not authorized:
        OperatorMachineRepository(case.conn).remove("O1", "M1")
    case.conn.commit()
    error = _rejected(case, "create", case.task(1, case.op_id), case.values(1, **choice))
    assert (error.code, str(error)) == (
        "constraint_conflict", "人员“O1”登记的技能里没有这道工序的工种“T1”。请换人，或先核对技能登记。")


def test_cover_for_an_operator_who_is_authorized_is_a_stale_choice(ledger_case):
    case = ledger_case
    before = all_rows(case.conn)
    error = _rejected(case, "create", case.task(1, case.op_id), case.values(1, temporary_cover=True))
    assert (error.code, error.status) == ("stale_write", 409)
    assert all_rows(case.conn) == before


def test_cover_and_grant_together_are_refused_at_admission(ledger_case):
    case = ledger_case
    error = _rejected(case, "create", case.task(1, case.op_id),
                      case.values(1, temporary_cover=True, grant_machine_permission=True))
    assert (error.code, error.status, error.fields) == (
        "invalid_input", 422, ("temporary_cover", "grant_machine_permission"))


def test_cover_record_keeps_its_flag_for_its_own_pair_only(ledger_case):
    case = ledger_case
    _skilled_without_authorization(case)
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Second operator')")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1')")
    case.conn.commit()
    saved = case.command("create", case.task(1, case.op_id), case.values(1, temporary_cover=True))["data"]["rows"][0]

    # 只改时间：沿用原记录的顶班标志，人员仍缺授权也照样保存。
    retimed = case.command("correct", saved["report_ref"], {
        "original_revision_ref": saved["revision_ref"], "actual_end": "2026-09-09T09:30:00", "reason": "核对完工"})
    assert retimed["result"] == "committed"
    revision = retimed["data"]["rows"][0]["revision_ref"]
    assert _stored_cover(case, saved["report_ref"]) == (1, [1, 1])

    # 换了人又没重新选：顶班只对原来那一对人员设备成立，按未顶班重新核验。
    other = case.ref("operator", "O2")
    error = _rejected(case, "correct", saved["report_ref"], {
        "original_revision_ref": revision, "actual_operator_ref": other, "reason": "换人"})
    assert (error.code, error.fields) == ("operator_machine_not_authorized", ("actual_operator_ref", "actual_machine_ref"))

    # 加上授权后只把标志改回否：不当成“没变”，按正常授权核验后写一条新修订。
    permissions = OperatorMachineService(case.conn)
    with TransactionManager(case.conn).transaction():
        permissions.apply_changes(prepare_operator_machine_changes((), {("O1", "M1"): {}}))
    cleared = case.command("correct", saved["report_ref"], {
        "original_revision_ref": revision, "temporary_cover": False, "reason": "已补授权"})
    assert cleared["result"] == "committed"
    assert _stored_cover(case, saved["report_ref"]) == (0, [1, 1, 0])
    history = case.report_history(saved["report_ref"])["correction_history"]
    assert [item["temporary_cover"] for item in history] == [True, True, False]


def test_cover_record_later_authorized_still_retimes_as_the_same_cover(ledger_case):
    """顶班记的是当时缺授权临时顶的班：之后给这个人加了授权，同一对人员设备的原报工改时间仍按顶班保存。"""
    case = ledger_case
    _skilled_without_authorization(case)
    saved = case.command("create", case.task(1, case.op_id), case.values(1, temporary_cover=True))["data"]["rows"][0]
    permissions = OperatorMachineService(case.conn)
    with TransactionManager(case.conn).transaction():
        permissions.apply_changes(prepare_operator_machine_changes((), {("O1", "M1"): {}}))
    retimed = case.command("correct", saved["report_ref"], {
        "original_revision_ref": saved["revision_ref"], "actual_end": "2026-09-09T09:30:00", "reason": "核对完工"})
    assert retimed["result"] == "committed"
    assert _stored_cover(case, saved["report_ref"]) == (1, [1, 1])
    # 同一对人员设备的原顶班报工显式再给一次顶班也一样；新报工对已有授权的人带顶班仍是依据已变。
    again = case.command("correct", saved["report_ref"], {
        "original_revision_ref": retimed["data"]["rows"][0]["revision_ref"], "actual_end": "2026-09-09T09:45:00",
        "temporary_cover": True, "reason": "再核对完工"})
    assert again["result"] == "committed"
    assert _stored_cover(case, saved["report_ref"]) == (1, [1, 1, 1])
    before = all_rows(case.conn)
    error = _rejected(case, "create", case.task(1, case.op_id), case.values(1, temporary_cover=True))
    assert (error.code, error.status) == ("stale_write", 409)
    assert all_rows(case.conn) == before


def test_cover_correction_to_another_authorized_operator_is_a_stale_choice(ledger_case):
    case = ledger_case
    _skilled_without_authorization(case)
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Second operator')")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id,skill_level,is_primary) VALUES ('O2','M1','normal','no')")
    case.conn.commit()
    saved = case.command("create", case.task(1, case.op_id), case.values(1, temporary_cover=True))["data"]["rows"][0]
    before = all_rows(case.conn)
    error = _rejected(case, "correct", saved["report_ref"], {
        "original_revision_ref": saved["revision_ref"], "actual_operator_ref": case.ref("operator", "O2"),
        "temporary_cover": True, "reason": "换人"})
    assert (error.code, error.status) == ("stale_write", 409)
    assert all_rows(case.conn) == before


def test_a_cover_row_does_not_vouch_for_a_later_plain_row_of_the_same_pair(ledger_case):
    case = ledger_case
    _skilled_without_authorization(case)
    machine, operator = case.ref("machine", "M1"), case.ref("operator", "O1")
    with case.ledger.read_snapshot() as scope:
        task = case.ledger.repo.task_headers([case.task(1, case.op_id)])[case.task(1, case.op_id)]
        operation = case.ledger.load(scope, [task["operation_ref"]])["operations"][task["operation_ref"]]
        validator = ReportResourceValidator(case.conn)
        validator.preload({machine, operator})
        values = case.values(1)
        assert validator.validate(operation, values, temporary_cover=True, grant_permission=False,
                                  previous=None, from_file=False) is None
        assert validator.validate(operation, values, temporary_cover=False, grant_permission=True,
                                  previous=None, from_file=False) == ("O1", "M1")
        with pytest.raises(WorkbenchCommandRejected) as error:
            validator.validate(operation, values, temporary_cover=False, grant_permission=False,
                               previous=None, from_file=False)
    assert error.value.code == "operator_machine_not_authorized"


def _external_task(case):
    """B1 第 2 道是外协热处理，排在第 2 版正式计划里；返回它的任务。"""
    conn = case.conn
    conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T_EXT','热处理','external')")
    conn.execute("INSERT INTO Suppliers(supplier_id,name,default_days) VALUES ('S1','外协一厂',2)")
    conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T_EXT')")
    external = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
        "VALUES ('OP_EXT','B1',2,'T_EXT','热处理','external','S1',2)").lastrowid
    publish_official_plan(conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-06T08:00:00", "end_time": "2026-09-06T10:00:00"},
        {"op_id": external, "machine_id": None, "operator_id": None,
         "start_time": "2026-09-07T09:00:00", "end_time": "2026-09-09T12:00:00"}])
    conn.commit()
    return case.task(2, external)


def test_external_operation_takes_no_hours_cover_or_grant(ledger_case):
    case = ledger_case
    task = _external_task(case)
    payload = {"actual_start": "2026-09-07T09:00:00", "actual_end": "2026-09-09T12:00:00", "completed_quantity": 10}
    before = all_rows(case.conn)
    # 外协不填的三项（有效工时、实际设备、实际人员）任填一项，以及顶班、申请授权，都按同一条拒绝。
    for extra in ({"effective_processing_hours": 8}, {"actual_machine_ref": case.ref("machine", "M1")},
                  {"actual_operator_ref": case.ref("operator", "O1")}, {"temporary_cover": True},
                  {"grant_machine_permission": True}):
        error = _rejected(case, "create", task, dict(payload, **extra))
        assert (error.code, str(error)) == ("constraint_conflict", EXTERNAL_INAPPLICABLE)
    assert all_rows(case.conn) == before
    assert case.command("create", task, payload)["result"] == "committed"


EXTERNAL_FILE_INAPPLICABLE = (
    "外协工序不占本厂设备人员、也不填有效工时：请把文件里的有效加工工时、实际设备和实际人员这几格清除后重新预检。"
)


def _issues_csv_rows(api, preview):
    import csv
    from io import StringIO

    response = api.client.get(BASE + "/files/errors", query_string={"preview_ref": preview["preview_ref"]})
    assert response.status_code == 200
    return list(csv.DictReader(StringIO(response.data.decode("utf-8-sig"))))


def test_external_report_file_row_with_hours_is_refused_on_its_own_row(ledger_case):
    """报工 Excel 里外协那一行顺手填了有效工时：预检只拒这一行且不提经办人，页面与 CSV 同源；清空工时后可导入。"""
    case = ledger_case
    task = _external_task(case)
    api = FieldAPI(case)
    reading = api.read()
    template = api.client.post(BASE + "/files/template",
                               json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]})
    [row] = [item["values"] for item in decode_reports(template.data, parsed_times={}) if item["values"]["task_ref"] == task]
    filled = dict(row, report_no="", completed_quantity=10, actual_start="2026-09-07T09:00:00",
                  actual_end="2026-09-09T12:00:00", planned_machine_label=None, planned_operator_label=None)
    before = all_rows(case.conn)
    refused = success(api.upload(encode_reports([dict(filled, effective_processing_hours=8)], summaries=(), metadata=())))["data"]
    assert refused["can_confirm"] is False
    assert [(line["result"], [(error["code"], error["message"]) for error in line["errors"]]) for line in refused["rows"]] == [
        ("rejected", [("constraint_conflict", EXTERNAL_FILE_INAPPLICABLE)])]
    assert "经办人" not in EXTERNAL_FILE_INAPPLICABLE
    csv_rows = _issues_csv_rows(api, refused)
    assert [item["问题说明"] for item in csv_rows] == [EXTERNAL_FILE_INAPPLICABLE]
    assert all_rows(case.conn) == before
    accepted = success(api.upload(encode_reports([dict(filled, effective_processing_hours=None)], summaries=(),
                                                 metadata=())))["data"]
    assert accepted["can_confirm"] is True and [line["result"] for line in accepted["rows"]] == ["create"]


def test_report_file_unauthorized_skilled_operator_guides_field_or_master_data_and_matches_csv(ledger_case):
    """报工文件里有技能但无设备授权：不让人在文件窗选顶班/加授权，指引到现场记录或人员/设备资料维护后重新预检，且与 CSV 同源。"""
    case = ledger_case
    _skilled_without_authorization(case)
    api = FieldAPI(case)
    reading = api.read()
    template = api.client.post(BASE + "/files/template",
                               json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]})
    [row] = [item["values"] for item in decode_reports(template.data, parsed_times={})]
    filled = dict(row, completed_quantity=1, actual_start="2026-09-09T08:00:00",
                  actual_end="2026-09-09T09:00:00", effective_processing_hours=1,
                  machine_label="M1", operator_label="O1", planned_machine_label="M1", planned_operator_label="O1")
    preview = success(api.upload(encode_reports([filled], summaries=(), metadata=())))["data"]
    assert preview["can_confirm"] is False
    [error] = preview["rows"][0]["errors"]
    assert error["code"] == "operator_machine_not_authorized"
    assert "可以选择「仅本次临时顶班」" not in error["message"]
    assert "现场记录" in error["message"] and "人员或设备资料" in error["message"] and "重新预检" in error["message"]
    csv_rows = _issues_csv_rows(api, preview)
    assert [item["问题说明"] for item in csv_rows] == [error["message"]]


def test_field_detail_marks_the_cover_report_and_each_revision(ledger_case):
    case = ledger_case
    _skilled_without_authorization(case)
    api = FieldAPI(case)
    task = api.task()
    body = api.body(task["execution"]["write_context"], case.values(1, temporary_cover=True))
    assert success(api.client.post(BASE + "/tasks/" + task["task_ref"] + "/reports", json=body))["result"] == "committed"
    record = api.task()["execution"]["reports"][0]
    assert record["temporary_cover"] is True
    assert [item["temporary_cover"] for item in record["correction_history"]] == [True]
