"""Route changes, inline confirmation columns and how every process and resource write settles them."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from core.errors import ValidationError
from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_process_commands import normalize_process_input
from core.models.workbench_process_table_query import ProcessTablePageRequest
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.table_cells import text_cell
from core.services.workbench.process.mutations import WorkbenchProcessMutationService
from core.services.workbench.process.queries import WorkbenchProcessQueryService
from core.services.workbench.resource.queries import WorkbenchResourceQueryService
from core.services.workbench.resource.readiness import process_readiness
from tests.workbench.process_commands_support import (
    CONFIRMED_AT,
    SETTLED_NOW,
    group_rows,
    hours_input,
    identity_for,
    op_ref,
    op_rows,
    prepare_stages,
    ref_for,
    route_input,
    run_stage,
    source_input,
    stage_database,
    storage,
)
from tests.workbench.process_file_api_support import file_api_fixture
from tests.workbench.process_route_support import read_only_probe, review_route
from tests.workbench.process_stage_api_support import PART, rejected, success
from web.runtime_host import install_wall_clock

_stage_fixture = stage_database
_file_api_fixture = file_api_fixture


def _part_row(conn, part_no="PROC-001"):
    return dict(conn.execute("SELECT * FROM Parts WHERE part_no=?", (part_no,)).fetchone())


def _ready_part(conn):
    suffix = uuid.uuid4().hex
    run_stage(conn, "route_confirm", route_input(conn), key="ready-rt-" + suffix)
    run_stage(conn, "source_confirm", source_input(conn), key="ready-sc-" + suffix)
    run_stage(conn, "hours_confirm", hours_input(conn), key="ready-hr-" + suffix)
    part = _part_row(conn)
    assert part["hours_confirmed_at"] is not None


def _update_resource(conn, kind, code, payload):
    reader = WorkbenchResourceQueryService(conn, kind)
    identity = reader.identities.active_map(kind, [code])[code]
    normalized = reader.domain.normalize_input("update", payload)

    def guard(_ticket):
        prep = reader.preparation_for("update", normalized, ref=identity.ref)
        checked = prep.state(kind, identity.entity_key)
        return reader.domain.prepare("update", normalized, checked, prep)

    return WorkbenchCommandService(conn).execute(
        request_key="res-" + uuid.uuid4().hex,
        action=f"{kind}.update",
        context_ref=identity.ref,
        normalized_input=normalized,
        admit_ticket=lambda: None,
        guard=guard,
        mutate=lambda change: reader.domain.apply_prepared(change, now=SETTLED_NOW),
    )


def test_route_reviews_of_one_snapshot_read_each_catalog_tier_once(stage_conn, monkeypatch):
    from core.services.workbench.process.route_preview import ProcessRoutePreviewService
    from data.repositories.workbench_process_query_repo import WorkbenchProcessQueryRepository

    calls = []
    original = ProcessRoutePreviewService.preview_normalized

    def parse(service, request):
        calls.append(request)
        return original(service, request)

    def reread(*args, **kwargs):
        raise AssertionError("one snapshot reads each catalog tier at most once")

    monkeypatch.setattr(ProcessRoutePreviewService, "preview_normalized", parse)
    identity = identity_for(stage_conn)
    reader = WorkbenchProcessQueryService(stage_conn, part_ref=identity.ref)
    with reader.read_snapshot() as scope:
        raw = scope.raw_facts()
        assert [row["part_no"] for row in raw.parts] == ["PROC-001"]
        assert {row["part_no"] for row in raw.operations} == {"PROC-001"}
        assert {row["part_no"] for row in raw.groups} == {"PROC-001"}
        # Discarding the outsourced 20 shows its group's supplier, so the first review reads both tiers.
        preview = review_route(stage_conn, scope, identity, {"mode": "text", "route_raw": "10车削30检验"})
        monkeypatch.setattr(WorkbenchProcessQueryRepository, "op_type_catalog", reread)
        monkeypatch.setattr(WorkbenchProcessQueryRepository, "outsourcing_catalog", reread)
        mixed_preview = review_route(stage_conn, scope, identity, {"mode": "text", "route_raw": "10车削20:热处理"})
    assert len(calls) == 2 and preview["can_confirm_route"]
    assert not mixed_preview["can_confirm_route"] and mixed_preview["affected_groups"] == []
    assert "explicit_route_invalid" in {row["code"] for row in mixed_preview["diagnostics"]}
    assert [row["ref"] for row in preview["affected_groups"]] == [ref_for(stage_conn, "template_external_group", "PROC-G")]


def test_group_impact_is_readonly_and_exact_ack_is_required(stage_conn):
    payload = route_input(stage_conn, "10车削30检验")
    del payload["discard_group_refs"]
    before = storage(stage_conn)
    service = WorkbenchProcessMutationService(stage_conn)
    identity = identity_for(stage_conn)
    reader = WorkbenchProcessQueryService(stage_conn, part_ref=identity.ref)
    with reader.read_snapshot() as scope:
        normalized = normalize_process_input("route_confirm", payload)
        with read_only_probe(stage_conn):
            prepared = service.prepare_review("route_confirm", normalized, scope.resolve(identity.ref), scope)
        affected = sorted(row["ref"] for row in prepared.affected)
    assert affected == [ref_for(stage_conn, "template_external_group", "PROC-G")] and storage(stage_conn) == before
    with pytest.raises(WorkbenchCommandRejected):
        run_stage(stage_conn, "route_confirm", {**payload, "discard_group_refs": []})
    assert storage(stage_conn) == before
    old, old_ref = op_rows(stage_conn), op_ref(stage_conn, 20)
    run_stage(stage_conn, "route_confirm", {**payload, "discard_group_refs": affected})
    assert group_rows(stage_conn) == {}
    assert op_rows(stage_conn)[20] == {
        **old[20],
        "ext_group_id": None,
        "status": "deleted",
        "source_confirmed_at": None,
        "hours_confirmed_at": None,
    }
    assert op_ref(stage_conn, 20) == old_ref


def test_hours_confirm_with_external_and_zero_unit_hours_acknowledgement(stage_conn):
    prepare_stages(stage_conn)
    payload = hours_input(stage_conn)
    # 零单件工时复核退场后不再接受多余键 confirm_zero_unit_hours。
    with pytest.raises(WorkbenchCommandRejected) as exc:
        run_stage(stage_conn, "hours_confirm", {**payload, "confirm_zero_unit_hours": False}, key="hours-zero-extra-key")
    assert exc.value.code == "invalid_input" and exc.value.status == 400

    # 将自制工序单件工时改为 0 直接通过并自动结算，无需额外勾选；重复提交同值返回 unchanged。
    for row in payload["operations"]:
        if row["ref"] == op_ref(stage_conn, 10):
            row["unit_hours"] = 0
    confirmed = run_stage(stage_conn, "hours_confirm", payload, key="hours-zero-direct")
    assert confirmed["result"] == "committed"
    assert op_rows(stage_conn)[10]["unit_us"] == 0
    assert op_rows(stage_conn)[10]["hours_confirmed_at"] is not None
    assert _part_row(stage_conn)["hours_confirmed_at"] is not None

    repeated = run_stage(stage_conn, "hours_confirm", payload, key="hours-zero-unchanged")
    assert repeated["result"] == "unchanged"


_CYCLE_RANGE = "外协周期必须大于 0 天且不超过 36500 天（100 年）。"


@pytest.mark.parametrize(("value", "message"), [
    (0, _CYCLE_RANGE), (-1, _CYCLE_RANGE), (36500.5, _CYCLE_RANGE), (float("inf"), "外协周期必须是有限数字。"),
    (float("nan"), "外协周期必须是有限数字。"), (True, "外协周期必须填数字。"), ("3", "外协周期必须填数字。"),
], ids=["zero", "negative", "beyond-100-years", "inf", "nan", "bool", "text"])
def test_stage_cycles_refuse_values_outside_the_external_days_domain(value, message):
    """工时确认的本序周期与整组周期、外协段确认的整组周期都按同一值域拒收，拒绝指回提交的那一格。"""
    ref = "a" * 48
    payloads = [
        ("hours_confirm", {"operations": [{"ref": ref, "external_days": value}], "groups": []},
         "operations." + ref + ".external_days"),
        ("hours_confirm", {"operations": [], "groups": [{"ref": ref, "total_days": value}]},
         "groups." + ref + ".total_days"),
        ("groups_confirm", {"groups": [{"ref": None, "operation_refs": [ref], "supplier_ref": "b" * 48,
                                        "total_days": value}], "discard_group_refs": []}, "groups.0.total_days"),
    ]
    for action, payload, path in payloads:
        with pytest.raises(ValidationError) as exc:
            normalize_process_input(action, payload)
        assert (exc.value.message, exc.value.field) == (message, path)


def test_hours_confirm_stores_a_100_year_group_cycle_and_refuses_one_beyond(stage_conn):
    prepare_stages(stage_conn)
    payload = hours_input(stage_conn)
    payload["groups"][0]["total_days"] = 36500.5
    before = storage(stage_conn)
    with pytest.raises(ValidationError) as exc:
        run_stage(stage_conn, "hours_confirm", payload, key="hours-cycle-beyond-century")
    assert exc.value.message == _CYCLE_RANGE and storage(stage_conn) == before
    payload["groups"][0]["total_days"] = 36500
    assert run_stage(stage_conn, "hours_confirm", payload, key="hours-cycle-century")["result"] == "committed"
    assert group_rows(stage_conn)["PROC-G"]["total_us"] == 36500 * 86_400_000_000


def test_text_and_rows_route_inputs_preserve_padded_operation_name_and_bound_choices(schema_conn):
    schema_conn.executemany(
        "INSERT INTO OpTypes(op_type_id, name, category) VALUES (?, ?, 'internal')",
        [("OT-A", "A"), ("OT-B", "B")],
    )
    schema_conn.execute(
        "INSERT INTO Parts(part_no, part_name, route_raw, route_parsed) VALUES ('PROC-001', '轴套', NULL, 'no')"
    )
    schema_conn.commit()

    run_stage(
        schema_conn,
        "route_confirm",
        {"route": {"mode": "text", "route_raw": '10: " A "'}, "discard_group_refs": []},
        key="route-padded-init",
    )
    op_b_ref = ref_for(schema_conn, "op_type", "OT-B")
    run_stage(
        schema_conn,
        "source_confirm",
        {
            "operations": [
                {
                    "ref": op_ref(schema_conn, 10),
                    "source": "internal",
                    "op_type_ref": op_b_ref,
                    "supplier_ref": None,
                }
            ],
            "discard_group_refs": [],
        },
        key="source-padded-bind-b",
    )
    run_stage(
        schema_conn,
        "hours_confirm",
        {
            "operations": [{"ref": op_ref(schema_conn, 10), "setup_hours": 1.5, "unit_hours": 0.25}],
            "groups": [],
        },
        key="hours-padded-fill",
    )

    identity = identity_for(schema_conn)
    reader = WorkbenchProcessQueryService(schema_conn, part_ref=identity.ref)
    text_route = {"mode": "text", "route_raw": '10: " A "'}
    rows_route = {"mode": "rows", "rows": [{"seq": 10, "op_type_name": " A "}]}
    for key_suffix, route_body in (("text", text_route), ("rows", rows_route)):
        with reader.read_snapshot() as scope:
            preview = review_route(schema_conn, scope, identity, route_body)
        assert preview["affected_groups"] == []
        assert preview["can_confirm_route"] is True
        assert preview["route_raw"] == '10: " A "'
        assert preview["normalized_input"] == '10: " A "'
        assert preview["changes"] == {"added": [], "removed": [], "retained": [10], "text_corrected": [],
                                      "same_sequence_changed": []}
        (op_preview,) = preview["operations"]
        assert op_preview["op_type_name"] == " A "
        # The stored choices stand: actual op type B, internal, no supplier, and the hours are not cleared.
        assert (op_preview["op_type_ref"], op_preview["source_suggestion"], op_preview["supplier_ref"]) == (
            op_b_ref, "internal", None)
        assert op_preview["basis"].startswith("保留原工序已选的实际工种“B”")

        outcome = run_stage(
            schema_conn,
            "route_confirm",
            {"route": route_body, "discard_group_refs": []},
            key=f"route-padded-reconfirm-{key_suffix}",
        )
        assert outcome["result"] == "unchanged"
        persisted = op_rows(schema_conn)[10]
        assert persisted["op_type_name"] == " A "
        assert (persisted["op_type_id"], persisted["source"], persisted["supplier_id"]) == ("OT-B", "internal", None)
        assert (persisted["setup_us"], persisted["unit_us"]) == (5_400_000_000, 900_000_000)


@pytest.mark.parametrize("spelling", ["10车削 20热处理 30检验", "10车削\n20热处理\n30检验 "], ids=["spaced", "lines"])
def test_route_confirm_of_a_respelled_route_saves_the_text_and_keeps_every_confirmation(stage_conn, spelling):
    """Respelling the same steps writes no operation row, so the source and hours confirmations stand."""
    _ready_part(stage_conn)
    part, operations, groups = _part_row(stage_conn), op_rows(stage_conn), group_rows(stage_conn)
    outcome = run_stage(stage_conn, "route_confirm", route_input(stage_conn, spelling), key="route-respelled-" + uuid.uuid4().hex)
    assert outcome["result"] == "committed"
    # 只写了路线原文（updated_at 随这次写入照常更新）；确认列与工序、外协组都不动。
    after = _part_row(stage_conn)
    assert {**after, "updated_at": None} == {**part, "route_raw": spelling, "updated_at": None}
    assert op_rows(stage_conn) == operations and group_rows(stage_conn) == groups


_ADDED_UNKNOWN = "10车削20热处理30检验40精磨"


@pytest.mark.parametrize("route,change,status", [
    (_ADDED_UNKNOWN, "INSERT INTO OpTypes(op_type_id,name,category) VALUES ('OTHER-T','铣削','internal')", 200),
    (_ADDED_UNKNOWN, "INSERT INTO Suppliers(supplier_id,name,default_ext_us,status) VALUES ('OTHER-S','无关外协厂',432000000000,'active')", 200),
    # 保留的第 20 道只显示供应商名称：只有改名才算它变了。
    (_ADDED_UNKNOWN, "UPDATE Suppliers SET remark='已修改' WHERE supplier_id='PROC-S'", 200),
    (_ADDED_UNKNOWN, "UPDATE OpTypes SET remark='已修改' WHERE op_type_id='PROC-Q'", 409),
    # 新登记的同名工种让原来认不出的第 40 道变得可识别：确认时重算的计划和它读到的词表行都变了。
    (_ADDED_UNKNOWN, "INSERT INTO OpTypes(op_type_id,name,category) VALUES ('NEW-T','精磨','internal')", 409),
    ("10车削20热处理30检验40热处理", "UPDATE Suppliers SET remark='已修改' WHERE supplier_id='PROC-S'", 409),
], ids=["unrelated_op_type", "unrelated_supplier", "displayed_supplier_remark", "referenced_op_type",
        "registered_unknown_name", "candidate_supplier"])
def test_route_confirm_ticket_binds_the_dictionaries_and_reading_its_plan_depends_on(file_api, route, change, status):
    body = file_api.body("route_confirm", {"route": {"mode": "text", "route_raw": route}, "discard_group_refs": []})
    file_api.execute(change)
    response = file_api.post("route_confirm", body)
    if status == 409:
        rejected(response, "stale_write")
        return
    assert success(response)["result"] == "committed"
    assert [row["op_type_name"] for row in file_api.rows("PartOperations", "part_no=? AND status='active'", (PART,))] == [
        "车削", "热处理", "检验", "精磨"]


def test_route_confirm_ignores_inactive_supplier_reason_change_but_binds_reactivation(file_api):
    with file_api.database() as conn:
        conn.execute(
            "INSERT INTO Suppliers(supplier_id,name,default_ext_us,status) VALUES ('INACTIVE-S','停用外协厂',172800000000,'inactive')"
        )
        conn.execute(
            "INSERT INTO WorkbenchSupplierProfiles(supplier_id,inactive_reason) VALUES ('INACTIVE-S','disabled')"
        )
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('INACTIVE-S','PROC-EX')")
    route = {"mode": "text", "route_raw": "10车削20热处理30检验40热处理"}
    # 停用供应商不在候选池内，修改停用原因不影响表单路线确认。
    body_reason = file_api.body("route_confirm", {"route": route, "discard_group_refs": []})
    file_api.execute(
        "UPDATE WorkbenchSupplierProfiles SET inactive_reason='pending_review' WHERE supplier_id='INACTIVE-S'"
    )
    assert success(file_api.post("route_confirm", body_reason))["result"] == "committed"
    assert [row["op_type_name"] for row in file_api.rows("PartOperations", "part_no=? AND status='active'", (PART,))] == [
        "车削", "热处理", "检验", "热处理"]

    # 停用供应商重新启用进入候选池，新增外协工序的表单路线确认精准返回 409 stale_write。
    body_reactivate = file_api.body(
        "route_confirm",
        {"route": {"mode": "text", "route_raw": "10车削20热处理30检验40热处理50热处理"}, "discard_group_refs": []},
    )
    with file_api.database() as conn:
        conn.execute("UPDATE Suppliers SET status='active' WHERE supplier_id='INACTIVE-S'")
        conn.execute("UPDATE WorkbenchSupplierProfiles SET inactive_reason=NULL WHERE supplier_id='INACTIVE-S'")
    rejected(file_api.post("route_confirm", body_reactivate), "stale_write")


def test_route_file_respelling_confirmed_route_keeps_its_text_and_confirms_unparsed_part(file_api):
    from core.models.workbench_process_actions import normalize_process_part_create
    from core.services.workbench.process.part_actions import WorkbenchProcessPartActionService

    # 先把修改时间钉在明确的旧值上，这次改名一定会把它刷新成更晚的时刻，不靠两次写入落在不同秒里。
    file_api.execute("UPDATE Parts SET updated_at='2020-01-01 00:00:00' WHERE part_no=?", (PART,))
    before = file_api.rows("Parts", "part_no=?", (PART,))[0]
    assert before["route_confirmed_at"] is not None
    preview = file_api.preview_rows("route", [{"business_code": PART, "label": "新名称",
                                               "route_raw": "10: 车削\n20: 热处理\n30: 检验"}])
    # 换写法回导不写路线，仍逐道交出保留明细。
    differences = preview["data"]["rows"][0]["route_summary"]["differences"]
    assert [(item["sequence"], item["change"]) for item in differences] == [(10, "retained"), (20, "retained"), (30, "retained")]
    assert success(file_api.file_post("route", "confirm", file_api.file_body(preview)))["result"] == "committed"
    after = file_api.rows("Parts", "part_no=?", (PART,))[0]
    assert after["part_name"] == "新名称" and after["updated_at"] > before["updated_at"]
    assert {**after, "part_name": None, "updated_at": None} == {**before, "part_name": None, "updated_at": None}

    # 已建零件、无活跃工序、路线待确认（route_parsed='no'）时，导入路线会规划写入工序并打上确认戳。
    with file_api.database() as conn:
        part_svc = WorkbenchProcessPartActionService(conn)
        with TransactionManager(conn).transaction(begin_immediate=True):
            part_model = part_svc.prepare_create(
                normalize_process_part_create(
                    {"business_code": "PENDING-ROUTE-01", "label": "待确认路线件", "route_raw": "10车削20检验", "remark": None}
                )
            )
            part_svc.apply_create(part_model)
    pending_before = file_api.rows("Parts", "part_no='PENDING-ROUTE-01'")[0]
    assert pending_before["route_parsed"] == "no" and pending_before["route_confirmed_at"] is None
    pending_preview = file_api.preview_rows("route", [{"business_code": "PENDING-ROUTE-01", "route_raw": "10车削20检验"}])
    assert pending_preview["data"]["rows"][0]["route_summary"]["can_confirm_route"] is True
    assert success(
        file_api.file_post("route", "confirm", file_api.file_body(pending_preview))
    )["result"] == "committed"
    pending_after = file_api.rows("Parts", "part_no='PENDING-ROUTE-01'")[0]
    assert pending_after["route_parsed"] == "yes" and pending_after["route_confirmed_at"] is not None
    assert [
        row["op_type_name"] for row in file_api.rows("PartOperations", "part_no='PENDING-ROUTE-01' AND status='active'")
    ] == ["车削", "检验"]


def test_new_empty_part_and_route_writes_settle_stamps_from_current_route_facts(stage_conn):
    from core.services.workbench.process.file_codec import encode_process_file
    from core.services.workbench.process.files import WorkbenchProcessFileService
    from core.services.workbench.process.part_actions import WorkbenchProcessPartActionService

    conn = stage_conn

    # 新建受管空零件：没有活跃工序，三枚章皆空。
    part_svc = WorkbenchProcessPartActionService(conn)
    with TransactionManager(conn).transaction(begin_immediate=True):
        part_model = part_svc.prepare_create(
            {"business_code": "MANAGED-EMPTY", "label": "空件", "route_raw": None, "remark": None}
        )
        created = part_svc.apply_create(part_model).data
    assert created["workflow"]["stage"] == "route"
    assert created["workflow"]["route"]["state"] == "missing"

    # 路线文件只改名称/备注或带着未变的路线：事实没变，章不翻转。
    _ready_part(conn)
    ready_before_file = _part_row(conn)
    files = WorkbenchProcessFileService(conn)
    for unchanged_route_rows in (
        [{"business_code": "PROC-001", "remark": "仅改备注"}],
        [{"business_code": "PROC-001", "route_raw": "10车削20热处理30检验", "remark": "带未变路线改备注"}],
        [{"business_code": "PROC-001", "route_raw": "10车削20热处理30检验", "remark": "带未变路线改备注"}],
    ):
        unchanged_csv = encode_process_file("route", unchanged_route_rows, "csv").content
        preview_unchanged, _ = files.preview_import(
            "route", unchanged_csv, file_format="csv", mode="upsert", target_ref=None
        )
        with TransactionManager(conn).transaction(begin_immediate=True):
            files.confirm_import(preview_unchanged, discard_group_refs=[], now=SETTLED_NOW)
        after_unchanged = _part_row(conn)
        assert after_unchanged["source_confirmed_at"] == ready_before_file["source_confirmed_at"]
        assert after_unchanged["hours_confirmed_at"] == ready_before_file["hours_confirmed_at"]

    # 路线文件给已有零件加一道未填工时的工序、新建一件只有自制工序的零件：按写后的事实结算。
    route_csv = encode_process_file(
        "route",
        [
            {"business_code": "PROC-001", "route_raw": "10车削20热处理30检验40车削"},
            {"business_code": "FILE-MANAGED", "label": "导入件", "route_raw": "10车削"},
        ],
        "csv",
    ).content
    preview_rt, _ = files.preview_import("route", route_csv, file_format="csv", mode="upsert", target_ref=None)
    with TransactionManager(conn).transaction(begin_immediate=True):
        files.confirm_import(preview_rt, discard_group_refs=[], now=SETTLED_NOW)
    p1 = _part_row(conn)
    assert p1["route_confirmed_at"] is not None
    assert p1["source_confirmed_at"] is not None and p1["hours_confirmed_at"] is None
    fm = _part_row(conn, "FILE-MANAGED")
    assert fm["route_confirmed_at"] is not None and fm["source_confirmed_at"] is not None and fm["hours_confirmed_at"] is None

    # 表单路线删去那道工序后剩余工序资料齐全：工时章盖回，已软删工序两枚章为空。
    hrs_with_40 = hours_input(conn)
    for item in hrs_with_40["operations"]:
        if item.get("setup_hours") is None and "setup_hours" in item:
            item.update(setup_hours=1.0, unit_hours=0.5)
    run_stage(conn, "hours_confirm", hrs_with_40, key="reconfirm-hours-00001")
    assert _part_row(conn)["hours_confirmed_at"] is not None
    run_stage(
        conn,
        "route_confirm",
        {"route": {"mode": "text", "route_raw": "10车削20热处理30检验"}, "discard_group_refs": []},
        key="route-back-to-three-01",
    )
    assert _part_row(conn)["source_confirmed_at"] is not None and _part_row(conn)["hours_confirmed_at"] is not None
    assert op_rows(conn)[40]["status"] == "deleted" and op_rows(conn)[40]["hours_confirmed_at"] is None


def test_source_hours_file_and_calibration_writes_keep_complete_stamps(stage_conn):
    from core.services.process.template_hours import ProcessTemplateHours
    from core.services.workbench.calibration.adoption_policy import adopt_checked_quota
    from core.services.workbench.process.file_codec import encode_process_file
    from core.services.workbench.process.files import WorkbenchProcessFileService
    from data.repositories.workbench_calibration_adoption_repo import WorkbenchCalibrationAdoptionRepository

    conn = stage_conn
    _ready_part(conn)

    # 归属表单只把第 20 道外协换成另一家能承接的供应商（整组周期仍有效）：资料仍齐，章全部保留。
    src_payload = source_input(conn)
    sup2_ref = ref_for(conn, "supplier", "PROC-S2")
    for item in src_payload["operations"]:
        if item["ref"] == op_ref(conn, 20):
            item["supplier_ref"] = sup2_ref
    run_stage(conn, "source_confirm", src_payload, key="source-change-sup2-001")
    assert _part_row(conn)["source_confirmed_at"] is not None and _part_row(conn)["hours_confirmed_at"] is not None
    ops = op_rows(conn)
    assert ops[10]["hours_confirmed_at"] is not None and ops[30]["hours_confirmed_at"] is not None
    assert ops[20]["source_confirmed_at"] is not None and ops[20]["hours_confirmed_at"] is not None

    # 工时文件写入合法的合并组周期，同一份文件结算一次，工时章保持齐全。
    grp_csv = encode_process_file("hours", [{"business_code": "PROC-001", "sequence": 20, "group_total_days": 8.5}], "csv").content
    files = WorkbenchProcessFileService(conn)
    preview_grp, _ = files.preview_import("hours", grp_csv, file_format="csv", mode="upsert", target_ref=None)
    with TransactionManager(conn).transaction(begin_immediate=True):
        files.confirm_import(preview_grp, discard_group_refs=[], now=SETTLED_NOW)
    assert _part_row(conn)["hours_confirmed_at"] is not None
    assert op_rows(conn)[20]["hours_confirmed_at"] is not None
    assert op_rows(conn)[10]["hours_confirmed_at"] is not None

    # 校准采用写入合法单件工时并同事务结算，template_after 给出结算后的真实工时章。
    adopt_repo = WorkbenchCalibrationAdoptionRepository(conn)
    tmpl_ref = op_ref(conn, 10)
    with TransactionManager(conn).transaction(begin_immediate=True):
        tmpl = adopt_repo.template(tmpl_ref)
        assert tmpl is not None
        same_after = adopt_checked_quota(adopt_repo, tmpl, tmpl["unit_us"], now=SETTLED_NOW)
        assert same_after["hours_confirmed_at"] == tmpl["hours_confirmed_at"] is not None
        assert _part_row(conn)["hours_confirmed_at"] is not None
        diff_after = adopt_checked_quota(adopt_repo, tmpl, 2_700_000_000, now=SETTLED_NOW)
        assert diff_after["hours_confirmed_at"] == op_rows(conn)[10]["hours_confirmed_at"] is not None
    assert _part_row(conn)["hours_confirmed_at"] is not None
    assert op_rows(conn)[10]["hours_confirmed_at"] is not None

    # ProcessTemplateHours.revise_current 只写工时列，不碰确认章。
    with TransactionManager(conn).transaction(begin_immediate=True):
        _parts, operations, _groups = WorkbenchProcessQueryService(conn).repo.part_closure([identity_for(conn).entity_key])
        cur_op = operations[0]
        ProcessTemplateHours(conn).revise_current(cur_op, {"unit_us": 1_800_000_000})
    assert op_rows(conn)[10]["unit_us"] == 1_800_000_000 and op_rows(conn)[10]["hours_confirmed_at"] is not None


def test_op_type_rename_and_widening_keep_stamps_while_narrowing_an_op_type_in_use_is_rejected(stage_conn):
    conn = stage_conn
    _ready_part(conn)
    ready_part, ready_operations = _part_row(conn), op_rows(conn)

    # 在用工种放宽为自制外协都可以：资料仍齐，结算不翻转任何章。
    _update_resource(conn, "op_type", "PROC-IN", {"fields": {"category": "both"}})
    assert _part_row(conn) == ready_part and op_rows(conn) == ready_operations

    # 工种改名只是改名：零件与工序的确认章、定额全部原样保留。
    _update_resource(conn, "op_type", "PROC-IN", {"label": "精密车削"})
    assert _part_row(conn) == ready_part and op_rows(conn) == ready_operations

    # 把在用工种收窄成只能外协会让自制工序失去依据，正规准入按冲突拒绝，章不动。
    with pytest.raises(WorkbenchCommandRejected) as narrow_exc:
        _update_resource(conn, "op_type", "PROC-IN", {"fields": {"category": "external"}})
    assert narrow_exc.value.status == 409 and narrow_exc.value.code == "constraint_conflict"
    assert _part_row(conn) == ready_part and op_rows(conn) == ready_operations


def test_supplier_capability_change_settles_referencing_operations_both_ways(stage_conn):
    conn = stage_conn
    _ready_part(conn)
    src_payload = source_input(conn)
    for item in src_payload["operations"]:
        if item["ref"] == op_ref(conn, 20):
            item["supplier_ref"] = ref_for(conn, "supplier", "PROC-S2")
    run_stage(conn, "source_confirm", src_payload, key="source-change-sup2-002")
    conn.execute("INSERT INTO OpTypes(op_type_id, name, category) VALUES ('PROC-EX2', '表面处理', 'external')")
    conn.commit()
    ex_ref = ref_for(conn, "op_type", "PROC-EX")
    ex2_ref = ref_for(conn, "op_type", "PROC-EX2")
    ready_part = _part_row(conn)
    assert ready_part["hours_confirmed_at"] is not None

    # 新增承接能力不影响已齐的资料。
    _update_resource(conn, "supplier", "PROC-S2", {"relationships": {"op_type_refs": [ex_ref, ex2_ref]}})
    assert _part_row(conn) == ready_part

    # 撤掉第 20 道所用的能力：这道工序归属不再成立，零件归属与工时章同清；自制工序的章不受牵连。
    _update_resource(conn, "supplier", "PROC-S2", {"relationships": {"op_type_refs": [ex2_ref]}})
    part = _part_row(conn)
    assert part["route_confirmed_at"] is not None
    assert part["source_confirmed_at"] is None and part["hours_confirmed_at"] is None
    ops = op_rows(conn)
    assert ops[20]["source_confirmed_at"] is None and ops[20]["hours_confirmed_at"] is None
    assert ops[10]["hours_confirmed_at"] is not None and ops[30]["hours_confirmed_at"] is not None

    # 加回能力后资料又齐了：同一次资源写入当场结算，章按这次写入的时刻盖回。
    _update_resource(conn, "supplier", "PROC-S2", {"relationships": {"op_type_refs": [ex_ref]}})
    part = _part_row(conn)
    assert part["source_confirmed_at"] == part["hours_confirmed_at"] == CONFIRMED_AT
    ops = op_rows(conn)
    assert ops[20]["source_confirmed_at"] == ops[20]["hours_confirmed_at"] == CONFIRMED_AT


def test_process_readiness_counts_every_part_without_per_part_queries(stage_conn):
    conn = stage_conn
    _ready_part(conn)

    def traced_readiness():
        total_parts = conn.execute("SELECT COUNT(*) FROM Parts").fetchone()[0]
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            readiness = process_readiness(conn, total_parts)
        finally:
            conn.set_trace_callback(None)
        c = readiness["counts"]
        assert c["total"] == total_parts and c["ready"] == 1
        assert c["route"] + c["source"] + c["hours"] + c["ready"] == total_parts
        return statements

    before = traced_readiness()
    # 再加 10 个零件，一半带一道未确认的工序：统计语句条数不随零件数增长。
    codes = [f"READY-SCALE-{index:02d}" for index in range(10)]
    conn.executemany("INSERT INTO Parts(part_no,part_name) VALUES (?,?)", [(code, code) for code in codes])
    conn.executemany("INSERT INTO PartOperations(part_no,seq,op_type_name) VALUES (?,10,'车削')",
                     [(code,) for code in codes[::2]])
    conn.commit()
    after = traced_readiness()
    assert before and len(after) == len(before)


def test_page_parts_sql_sort_matches_advanced_filter_for_whitespace_and_nfc_labels(schema_conn):
    schema_conn.execute("INSERT INTO OpTypes(op_type_id, name, category) VALUES ('OT-1', '车削', 'internal')")
    schema_conn.executemany(
        "INSERT INTO Parts(part_no, part_name, route_raw, route_parsed) VALUES (?, ?, NULL, 'no')",
        [
            ("P-BLANK", "   "),
            ("PROC-001", "轴  套"),
            ("P-SS", "轴 A"),
            ("P-PAD", "  轴 A  "),
            ("P-NFD", "Cafe\u0301"),
            ("P-NFC", "Café"),
            ("P  套", "同标签"),
            ("P A", "同标签"),
        ],
    )
    schema_conn.commit()
    run_stage(
        schema_conn,
        "route_confirm",
        {"route": {"mode": "text", "route_raw": "10车削"}, "discard_group_refs": []},
        key="sort-seed-route-01",
    )

    all_matching_filter = {"stage": {"mode": "exclude", "values": [text_cell("已就绪").key]}}
    reader = WorkbenchProcessQueryService(schema_conn)
    with reader.read_snapshot() as scope:
        for sort_spec, direction in (
            ("label", "asc"),
            ("label", "desc"),
            ("business_code", "asc"),
            ("business_code", "desc"),
            ("operation_count", "desc"),
            ("stage", "desc"),
            ([{"field": "label", "direction": "desc"}, {"field": "business_code", "direction": "desc"}], "asc"),
        ):
            sql_req = ProcessTablePageRequest(sort=sort_spec, direction=direction, size=50)
            adv_req = ProcessTablePageRequest(
                sort=sort_spec, direction=direction, size=50, column_filters=all_matching_filter
            )
            sql_codes = [row["business_code"] for row in scope.page(sql_req)["entities"]]
            adv_codes = [row["business_code"] for row in scope.page(adv_req)["entities"]]
            assert sql_codes == adv_codes
            if sort_spec == "label" and direction == "asc":
                assert sql_codes[0] == "P-BLANK"
                assert sql_codes.index("P-SS") < sql_codes.index("PROC-001")
                assert sql_codes.index("P A") < sql_codes.index("P  套")


def _utc_text(moment):
    # 独立于实现的换算：工厂本地时刻按本机时区对应的 UTC 时刻，微秒精度，Z 结尾。
    return datetime.fromtimestamp(moment.timestamp(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def test_route_confirmation_time_is_the_app_clock_in_utc(file_api):
    fixed = datetime(2035, 1, 2, 3, 4, 5, 678901)
    install_wall_clock(file_api.client.application, lambda: fixed)
    file_api.confirm("route_confirm", {"route": {"mode": "text", "route_raw": "10车削"}, "discard_group_refs": []}, "PROC-002")
    detail = file_api.detail("PROC-002")
    assert detail["data"]["workflow"]["route"]["confirmed_at"] == _utc_text(fixed)
    assert detail["meta"]["as_of"] == "2035-01-02T03:04:05"


def test_route_file_confirms_every_saved_route_with_one_reading_of_the_app_clock(file_api):
    rows = [{"business_code": code, "label": "New part " + code, "route_raw": "10车削"}
            for code in ("FILE-A", "FILE-B")]
    preview = file_api.preview_rows("route", rows)
    assert preview["data"]["can_confirm"], preview
    readings = []

    def clock():
        # Every reading moves one second on, so a per-row reading would stamp the rows differently.
        readings.append(datetime(2035, 1, 2, 3, 4, 5, 678901) + timedelta(seconds=len(readings)))
        return readings[-1]

    install_wall_clock(file_api.client.application, clock)
    success(file_api.file_post("route", "confirm", file_api.file_body(preview)))
    assert len(readings) == 1
    stamps = [row["route_confirmed_at"] for row in file_api.rows("Parts", "part_no IN ('FILE-A','FILE-B')")]
    assert stamps == [_utc_text(readings[0])] * 2


def test_route_confirm_refuses_an_expired_or_foreign_ticket_before_planning_and_replays_a_committed_one(
        file_api, monkeypatch):
    from core.services.workbench.process import mutations
    from web import public_token_registry

    clock = [1000.0]
    monkeypatch.setattr(public_token_registry.time, "time", lambda: clock[0])
    committed = file_api.body(
        "route_confirm",
        {"route": {"mode": "text", "route_raw": "10: 车削\n20: 热处理\n30: 检验"}, "discard_group_refs": []},
    )
    pending = file_api.body("route_confirm", {"route": {"mode": "text", "route_raw": "10车削20热处理30检验40检验"},
                                              "discard_group_refs": []})
    first = success(file_api.post("route_confirm", committed))
    assert first["result"] == "committed"
    with monkeypatch.context() as patch:
        for owner, name in ((WorkbenchProcessQueryService, "read_snapshot"), (mutations, "plan_route")):
            patch.setattr(owner, name, lambda *args, **kwargs: pytest.fail("写票要在读快照和规划路线之前核对"))
        # 别的零件的票：主体对不上，当场拒绝。
        foreign = rejected(file_api.post("route_confirm", pending, "PROC-004"), "stale_write")
        assert foreign["error"]["message"] == "本页数据和这次操作对不上，还没有保存。请刷新页面后重新填写。"
        clock[0] += 15 * 60 + 1
        rejected(file_api.post("route_confirm", pending), "stale_write")
        # 已提交的请求在核票之前重放，原票过期也照样拿回原回执。
        assert success(file_api.post("route_confirm", committed)) == {**first, "replayed": True}
    assert [row["op_type_name"] for row in file_api.rows("PartOperations", "part_no=? AND status='active'", (PART,))] == [
        "车削", "热处理", "检验"]


def test_route_confirmations_stamp_what_their_plan_wrote_without_reading_it_back(stage_conn):
    """路线表单与路线文件通过 settle_part_workflows 单次结算确认章：章仅在翻转时写入，已有有效章原样保留。"""
    from core.services.workbench.process.file_codec import encode_process_file
    from core.services.workbench.process.files import WorkbenchProcessFileService

    _ready_part(stage_conn)
    source_stamp = _part_row(stage_conn)["source_confirmed_at"]
    earlier = "2020-01-01T00:00:00.000000Z"
    stage_conn.execute("UPDATE Parts SET route_confirmed_at=? WHERE part_no=?", (earlier, PART))
    stage_conn.commit()
    # 同一路线换种写法不写工序行：已有路线章原样保留且不触发多余章写入。
    run_stage(stage_conn, "route_confirm", route_input(stage_conn, "10车削 20热处理 30检验"), key="respelled-route-0001")
    assert _part_row(stage_conn)["route_confirmed_at"] == earlier
    # 加一道已登记自制工序（尚未填工时）：路线与归属仍齐全保持原章，仅工时章清零。
    run_stage(stage_conn, "route_confirm", route_input(stage_conn, "10车削20热处理30检验40检验"), key="added-route-000001")
    part = _part_row(stage_conn)
    assert part["route_confirmed_at"] == earlier
    assert part["source_confirmed_at"] is not None and part["hours_confirmed_at"] is None

    next_day = datetime(2026, 10, 19, 2, 0, tzinfo=timezone.utc)
    stamp = "2026-10-19T02:00:00.000000Z"
    files = WorkbenchProcessFileService(stage_conn)
    content = encode_process_file("route", [
        {"business_code": PART, "label": "轴套", "route_raw": "10车削20热处理30检验40检验50车削"},
        {"business_code": "FILE-NEW", "label": "新零件", "route_raw": "10车削20检验"}], "csv").content
    preview, _ = files.preview_import("route", content, file_format="csv", mode="upsert", target_ref=None)
    with TransactionManager(stage_conn).transaction(begin_immediate=True):
        outcome = files.confirm_import(preview, discard_group_refs=[], now=next_day)
    assert outcome.result == "committed"
    created = ref_for(stage_conn, "part", "FILE-NEW")
    assert [(row["business_code"], row["entity_ref"]) for row in outcome.data["rows"]] == [
        (PART, identity_for(stage_conn).ref), ("FILE-NEW", created)]
    confirmed = {row["part_no"]: tuple(row)[1:] for row in stage_conn.execute(
        "SELECT part_no,route_parsed,route_confirmed_at,source_confirmed_at,hours_confirmed_at "
        "FROM Parts WHERE part_no IN (?,?)", (PART, "FILE-NEW"))}
    assert confirmed == {
        PART: ("yes", earlier, source_stamp, None),
        "FILE-NEW": ("yes", stamp, stamp, None),
    }


def test_route_suggests_a_supplier_for_outsourced_op_types_and_counts_their_candidates(stage_conn):
    """A3 规则：唯一可用供应商自动带出；多家留空待选供应商并给出家数，零家留空为无人承接，两用工种 both 留空待选归属。
    这些都是工序还在等选的那一项（pending），不进问题清单。"""
    stage_conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('PROC-BOTH','调质','both')")
    stage_conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('PROC-UNI','镀铬','external')")
    stage_conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('PROC-NONE','发黑','external')")
    stage_conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('PROC-S','PROC-BOTH')")
    stage_conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('PROC-S2','PROC-UNI')")
    stage_conn.commit()
    identity = identity_for(stage_conn)
    with WorkbenchProcessQueryService(stage_conn, part_ref=identity.ref).read_snapshot() as scope:
        preview = review_route(
            stage_conn, scope, identity,
            {"mode": "text", "route_raw": "10车削20热处理30检验40热处理50调质60镀铬70发黑"},
        )
    rows = {row["sequence"]: row for row in preview["operations"]}
    multi, either, unique, none_sup = rows[40], rows[50], rows[60], rows[70]
    assert (multi["source_suggestion"], multi["supplier_ref"], multi["supplier_label"], multi["external_days"]) == (
        "external", None, None, None)
    assert multi["pending"] == {"code": "supplier_choice_required", "message": "待选供应商：有 2 家可选，请到归属页选择。",
                                "candidate_count": 2}
    assert (either["source_suggestion"], either["supplier_ref"], either["external_days"]) == (None, None, None)
    assert either["pending"] == {"code": "source_choice_required", "candidate_count": None,
                                 "message": "待选自制或外协：这个工种自制、外协都可以，请到归属页选择。"}
    assert (unique["source_suggestion"], unique["supplier_ref"], unique["supplier_label"], unique["external_days"]) == (
        "external", ref_for(stage_conn, "supplier", "PROC-S2"), "second", 4.5)
    assert unique["pending"] is None
    assert (none_sup["source_suggestion"], none_sup["supplier_ref"], none_sup["external_days"]) == (
        "external", None, None)
    assert (none_sup["pending"]["code"], none_sup["pending"]["candidate_count"]) == ("no_supplier_available", 0)
    assert all(row["issues"] == [] for row in (multi, either, unique, none_sup))


def test_route_keeping_an_in_house_operation_suggests_no_supplier_and_reads_no_outsourcing_catalog(
        stage_conn, monkeypatch):
    """车削 is renamed 精车 and an outsourced op type takes the name 车削: the deleted 车削 of PROC-004 that the route
    restores keeps its in-house choice, so the review suggests no supplier for it and reads no outsourcing catalog,
    and it shows the op type it stays bound to under that op type's current name."""
    from data.repositories.workbench_process_query_repo import WorkbenchProcessQueryRepository

    _update_resource(stage_conn, "op_type", "PROC-IN", {"label": "精车"})
    stage_conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('PROC-EX-TURN','车削','external')")
    stage_conn.commit()
    monkeypatch.setattr(WorkbenchProcessQueryRepository, "outsourcing_catalog",
                        lambda *args: pytest.fail("保留的自制工序不读外协目录"))
    identity = identity_for(stage_conn, "PROC-004")
    with WorkbenchProcessQueryService(stage_conn, part_ref=identity.ref).read_snapshot() as scope:
        preview = review_route(stage_conn, scope, identity, {"mode": "text", "route_raw": "10车削"})
    [row] = preview["operations"]
    assert preview["can_confirm_route"] and preview["changes"]["added"] == [10]
    assert (row["op_type_ref"], row["source_suggestion"], row["supplier_ref"], row["issues"]) == (
        ref_for(stage_conn, "op_type", "PROC-IN"), "internal", None, [])
    assert row["basis"] == "保留原工序已选的实际工种“精车”、归属、供应商和工时；本次没有重新套用默认值。"


def test_route_preview_rejects_a_null_read_and_admits_an_omitted_one(file_api):
    from tests.workbench.process_stage_api_support import rejected

    route = file_api.route()
    rejected(file_api.post("route-preview", {**route, "snapshot_ref": None}), "snapshot_stale")
    # 省略读票的直调（样例注入预检刚建的零件）照旧可用。
    assert success(file_api.post("route-preview", route))["data"]["can_confirm_route"]
    token = file_api.detail()["meta"]["snapshot_ref"]
    assert success(file_api.post("route-preview", {**route, "snapshot_ref": token}))["data"]["can_confirm_route"]


def test_bound_route_preview_serializes_the_part_closure_once(file_api, monkeypatch):
    """The detail read a route preview is bound to and the ticket it issues both bind the part's closure, which the
    preview serializes once."""
    from core.services.workbench.process import scope as scope_module

    closures, original = [], scope_module.content_text

    def counted(value, **kwargs):
        if "operations" in value:
            closures.append(True)
        return original(value, **kwargs)

    token = file_api.detail()["meta"]["snapshot_ref"]
    monkeypatch.setattr(scope_module, "content_text", counted)
    data = success(file_api.post("route-preview", {**file_api.route(), "snapshot_ref": token}))["data"]
    assert data["can_confirm_route"] and data["write_context"] is not None
    assert len(closures) == 1


def test_stage_preview_admits_its_read_before_reading_anything_and_reports_an_unconfirmed_route(file_api, monkeypatch):
    from tests.workbench.process_stage_api_support import BASE, rejected
    from web.routes.workbench import process_writes

    payload = file_api.source()
    listed_body = success(file_api.client.get(BASE + "/entities/part"))
    listed = listed_body["meta"]["snapshot_ref"]

    def stage_preview(token, code=PART):
        return file_api.post(
            "stage-preview",
            {"action": "source_confirm", "input": payload, "snapshot_ref": token},
            code=code,
        )

    with monkeypatch.context() as patch:
        for owner, name in ((WorkbenchProcessQueryService, "read_snapshot"), (process_writes, "normalize_process_input")):
            patch.setattr(owner, name, lambda *args, **kwargs: pytest.fail("坏读票要在读库和整理输入之前拒绝"))
        # 空票、坏票和别的读取范围的票都当场按过期拒绝。
        for token in ("", "not-a-read-token", listed):
            rejected(stage_preview(token), "snapshot_stale")
    success(
        file_api.client.post(
            BASE + "/process/parts/create",
            json={
                "request_key": "stage-preview-unconfirmed-route-01",
                "write_token": listed_body["data"]["create_context"]["write_token"],
                "input": {
                    "business_code": "UNCONFIRMED-NEW",
                    "label": "新建未确认零件",
                    "route_raw": "10车削",
                    "remark": None,
                },
            },
        )
    )
    detail_token = file_api.detail("UNCONFIRMED-NEW")["meta"]["snapshot_ref"]
    from core.services.process.template_source import TemplateSourceFacts
    from data.repositories.workbench_process_query_repo import WorkbenchProcessQueryRepository

    with monkeypatch.context() as unready_patch:
        for owner, name in (
            (WorkbenchProcessQueryRepository, "op_type_catalog"),
            (WorkbenchProcessQueryRepository, "outsourcing_catalog"),
            (TemplateSourceFacts, "__init__"),
        ):
            unready_patch.setattr(owner, name, lambda *args, **kwargs: pytest.fail("前置阶段未确认时不读共享字典也不造模板诊断"))
        body = rejected(stage_preview(detail_token, code="UNCONFIRMED-NEW"), "stage_not_ready")
    assert body["error"]["message"] == "工艺路线尚未保存或已变化，这一步没有保存。请先保存工艺路线，再继续。"


def test_route_preview_and_part_create_reject_embedded_nul_without_issuing_write_context(file_api):
    from tests.workbench.process_stage_api_support import BASE

    token = file_api.detail()["meta"]["snapshot_ref"]
    for route_body in (
        {"mode": "text", "route_raw": "10: 车\x00削"},
        {"mode": "rows", "rows": [{"seq": 10, "op_type_name": "车\x00削"}]},
        {"mode": "rows", "rows": [{"seq": 0, "op_type_name": "车\x00削"}]},
        {"mode": "rows", "rows": [{"seq": 10, "op_type_name": "车\n\x00削"}]},
        {"mode": "text", "route_raw": "10: 车\x00削", "snapshot_ref": token},
        {"mode": "rows", "rows": [{"seq": 10, "op_type_name": "车\x00削"}], "snapshot_ref": token},
    ):
        body = rejected(file_api.post("route-preview", route_body), "invalid_input", 422)
        assert body["error"]["message"] == "路线文字包含不支持的空字符，不能保存。"
        assert "data" not in body and "write_context" not in body

    listed_body = success(file_api.client.get(BASE + "/entities/part"))
    create_resp = file_api.client.post(
        BASE + "/process/parts/create",
        json={
            "request_key": "part-create-embedded-nul-01",
            "write_token": listed_body["data"]["create_context"]["write_token"],
            "input": {
                "business_code": "NUL-PART-01",
                "label": "空字符测试件",
                "route_raw": "10: 车\x00削",
                "remark": None,
            },
        },
    )
    create_body = rejected(create_resp, "invalid_input", 422)
    assert "data" not in create_body and "write_context" not in create_body


@pytest.mark.parametrize("name", ["车\r削", "车\n削", "车\r\n削"], ids=["cr", "lf", "crlf"])
def test_form_and_file_route_previews_reject_operation_names_containing_line_breaks(file_api, name):
    expected = {
        "code": "invalid_operation_name",
        "severity": "error",
        "message": "工序10的工种名称不能包含换行符。",
        "sequence": 10,
    }
    route_text = f'10: "{name}"；20: 热处理'
    for route_body in (
        {"mode": "text", "route_raw": route_text},
        {"mode": "rows", "rows": [{"seq": 10, "op_type_name": name}, {"seq": 20, "op_type_name": "热处理"}]},
    ):
        preview = success(file_api.post("route-preview", route_body))["data"]
        assert preview["can_confirm_route"] is False and preview["write_context"] is None
        assert [row["sequence"] for row in preview["operations"]] == [20]
        assert preview["diagnostics"] == [expected]

    for fmt in ("csv", "xlsx"):
        file_preview = file_api.preview_rows("route", [{"business_code": PART, "route_raw": route_text}], fmt=fmt)["data"]
        assert file_preview["can_confirm"] is False
        assert file_preview["write_context"]["capabilities"] == {"process_route_import.confirm": False}
        [row] = file_preview["rows"]
        assert [err["code"] for err in row["errors"]] == ["route_invalid"]
        summary = row["route_summary"]
        assert summary["can_confirm_route"] is False
        assert summary["diagnostics"] == [expected]


def test_route_parser_handles_27_horizontal_spaces_and_rejects_non_ascii_sequences_without_swallowing(file_api):
    for explicit_text, expected_ops in (
        ("10\u00a0: 5轴铣；20\u3000: 车削", [(10, "5轴铣"), (20, "车削")]),
        ('10:\u00a0" A "\u00a0；20:\u3000"B"', [(10, " A "), (20, "B")]),
    ):
        preview = success(file_api.post("route-preview", {"mode": "text", "route_raw": explicit_text}))["data"]
        assert preview["can_confirm_route"] is True
        assert [(op["sequence"], op["op_type_name"]) for op in preview["operations"]] == expected_ops

    for bad_seq_text, kept_ops in (
        ("10车削２０热处理", [(10, "车削")]),
        ("１０: 5轴铣", []),
        ("10: 车削；２０: 5轴铣", [(10, "车削")]),
    ):
        preview = success(file_api.post("route-preview", {"mode": "text", "route_raw": bad_seq_text}))["data"]
        assert preview["can_confirm_route"] is False
        assert [(op["sequence"], op["op_type_name"]) for op in preview["operations"]] == kept_ops
        assert any(diag["code"] == "invalid_sequence" for diag in preview["diagnostics"])


def test_route_form_admits_capacity_before_sql_and_route_file_checks_utf8_size_once(file_api, monkeypatch):
    """R5-OD-7a + R5-OD-7b：逐行路线超 2,000 道零 SQL 直返 413；路线 CSV 预检与确认只丈量 1 次 UTF-8 字节长度。"""
    from core.models import workbench_process_route
    from core.services.workbench.commands import WorkbenchCommandService
    from core.services.workbench.process.queries import WorkbenchProcessQueryService
    from tests.workbench.process_stage_api_support import BASE, rejected

    too_many_rows = [{"seq": idx, "op_type_name": "车削"} for idx in range(1, 2002)]
    with monkeypatch.context() as mp_zero_sql:
        mp_zero_sql.setattr(WorkbenchProcessQueryService, "read_snapshot", lambda *a, **kw: pytest.fail("超限前不应开读快照"))
        mp_zero_sql.setattr(WorkbenchCommandService, "execute", lambda *a, **kw: pytest.fail("超限前不应进命令服务查库"))
        rejected(file_api.post("route-preview", {"mode": "rows", "rows": too_many_rows}), "route_too_large", 413)
        rejected(
            file_api.client.post(
                BASE + "/process/" + file_api.ref() + "/route_confirm",
                json={
                    "request_key": "r5-od-7a-cap-exceed-01",
                    "write_token": "unused-token",
                    "input": {"route": {"mode": "rows", "rows": too_many_rows}, "discard_group_refs": []},
                },
            ),
            "route_too_large",
            413,
        )

    size_calls = []
    orig_check = workbench_process_route.check_decoded_route_size
    monkeypatch.setattr(
        workbench_process_route,
        "check_decoded_route_size",
        lambda text: (size_calls.append(text), orig_check(text))[1],
    )
    file_preview = file_api.preview_rows("route", [{"business_code": PART, "route_raw": "10车削"}], fmt="csv")["data"]
    assert size_calls == ["10车削"]
    size_calls.clear()
    confirmed = success(
        file_api.client.post(
            BASE + "/process-files/route/confirm",
            json={
                "request_key": "r5-od-7b-once-utf8-01",
                "write_token": file_preview["write_context"]["write_token"],
                "input": {
                    "preview_ref": file_preview["preview_ref"],
                    "discard_group_refs": [g["ref"] for g in file_preview["affected_groups"]],
                },
            },
        )
    )
    assert confirmed["data"]["rows"][0]["result"] == "committed"
    assert size_calls == []


def test_route_text_admits_capacity_before_sql_and_file_confirm_checks_payload_before_lock(file_api, monkeypatch):
    """R6-MIN-4 + R6-OD-15 + R6-MIN-5：整条路线文本在模型层前置词法拆行与 2,000 道上限（零 SQL 413 / 行级拒收）；
    文件确认先核准 discard_group_refs 与布尔开关再进命令服务（零 BEGIN IMMEDIATE）。"""
    from core.models import workbench_process_route
    from core.services.workbench.process import file_route_preview
    from core.services.workbench.process.file_route_preview import RouteFilePreview
    from tests.workbench.process_stage_api_support import BASE

    # 1) R6-MIN-4 + R7-MIN-5：mode="text"（字节数远小于 256 KiB、工序数 2,001 道，含尾部分号 `；；` 与残缺第 2,001 段）
    #    均在纯内存词法拆行阶段当场抛 413 route_too_large（零 SQL）；<= 2,000 道尾部分号仍保持 explicit_route_invalid 诊断。
    exact_2000_text = "；".join(f"{idx}: 车削" for idx in range(1, 2001))
    too_many_text = exact_2000_text + "；2001: 车削"
    over_capacity_variants = (
        too_many_text,
        too_many_text + "；；",
        exact_2000_text + "；2001车削",
        exact_2000_text + '；2001: "车削',
    )
    for candidate in over_capacity_variants:
        assert len(candidate.encode("utf-8")) < workbench_process_route.MAX_ROUTE_TEXT_BYTES
    with monkeypatch.context() as mp_zero_sql:
        mp_zero_sql.setattr(WorkbenchProcessQueryService, "read_snapshot", lambda *a, **kw: pytest.fail("超限前不应开读快照"))
        mp_zero_sql.setattr(WorkbenchCommandService, "execute", lambda *a, **kw: pytest.fail("超限前不应进命令服务查库"))
        for idx, candidate in enumerate(over_capacity_variants, 1):
            rejected(file_api.post("route-preview", {"mode": "text", "route_raw": candidate}), "route_too_large", 413)
            rejected(
                file_api.client.post(
                    BASE + "/process/" + file_api.ref() + "/route_confirm",
                    json={
                        "request_key": f"r7-min-5-text-cap-exceed-{idx:02d}",
                        "write_token": "unused-token",
                        "input": {"route": {"mode": "text", "route_raw": candidate}, "discard_group_refs": []},
                    },
                ),
                "route_too_large",
                413,
            )

    for valid_count_trailing in ("10: 车削；；", exact_2000_text + "；；"):
        trailing_preview = success(
            file_api.post("route-preview", {"mode": "text", "route_raw": valid_count_trailing})
        )["data"]
        assert trailing_preview["can_confirm_route"] is False
        assert [d["code"] for d in trailing_preview["diagnostics"]] == ["explicit_route_invalid", "empty_route"]

    # 2) R6-MIN-4 + R6-OD-15 + R7-MIN-5：路线 CSV/XLSX 含 >2,000 道文本（含尾部分号 `；；` 或第 2,001 段残缺）时
    #    在 _prepare_source 直接记入行级 route_too_large，不调 _parser 查工种目录；
    #    合法路线在读文件时只准入一次，随文件行交给预检与确认，确认阶段不再重跑 admit_decoded_route_text。
    with monkeypatch.context() as mp_no_parser:
        mp_no_parser.setattr(
            RouteFilePreview,
            "_parser",
            lambda *_a, **_kw: pytest.fail("全行超 2,000 道时不应查询工种与外协厂目录"),
        )
        for fmt in ("csv", "xlsx"):
            for candidate in over_capacity_variants:
                cap_preview = file_api.preview_rows("route", [{"business_code": PART, "route_raw": candidate}], fmt=fmt)["data"]
                assert cap_preview["can_confirm"] is False
                [cap_row] = cap_preview["rows"]
                assert cap_row["result"] == "rejected"
                assert [(e["field"], e["code"]) for e in cap_row["errors"]] == [("route_raw", "route_too_large")]

    admit_calls = []
    orig_admit_decoded = workbench_process_route.admit_decoded_route_text
    monkeypatch.setattr(
        file_route_preview,
        "admit_decoded_route_text",
        lambda raw: (admit_calls.append(raw), orig_admit_decoded(raw))[1],
    )
    ok_preview = file_api.preview_rows("route", [{"business_code": PART, "route_raw": "10: 车削；20: 热处理"}], fmt="csv")["data"]
    assert admit_calls == ["10: 车削；20: 热处理"]
    admit_calls.clear()

    # 3) R6-MIN-5：process-files/{kind}/confirm 在进 WorkbenchCommandService.execute 前即拦截多余键与非法资源引用（零 BEGIN IMMEDIATE）。
    with monkeypatch.context() as mp_pre_lock:
        mp_pre_lock.setattr(WorkbenchCommandService, "execute", lambda *_a, **_kw: pytest.fail("非法确认参数不应进入写事务与回执查询"))
        for kind_name in ("route", "hours"):
            for bad_input, expected_status in (
                ({"preview_ref": ok_preview["preview_ref"], "discard_group_refs": [], "confirm_zero_unit_hours": False}, 400),
                ({"preview_ref": ok_preview["preview_ref"], "discard_group_refs": "not-a-list"}, 422),
            ):
                bad_resp = file_api.client.post(
                    f"{BASE}/process-files/{kind_name}/confirm",
                    json={
                        "request_key": "r6-min-5-prelock-01",
                        "write_token": ok_preview["write_context"]["write_token"],
                        "input": bad_input,
                    },
                )
                rejected(bad_resp, "invalid_input", expected_status)

    ok_confirmed = success(
        file_api.client.post(
            BASE + "/process-files/route/confirm",
            json={
                "request_key": "r6-od-15-confirm-once-01",
                "write_token": ok_preview["write_context"]["write_token"],
                "input": {
                    "preview_ref": ok_preview["preview_ref"],
                    "discard_group_refs": [g["ref"] for g in ok_preview["affected_groups"]],
                },
            },
        )
    )
    assert ok_confirmed["data"]["rows"][0]["result"] == "committed"
    assert admit_calls == []


def test_route_file_rows_tell_text_only_routeless_new_part_and_explicit_route_clear_apart(file_api):
    """文件行与它的可空路线一并交付：只改备注、新件不给路线、用 \\N 清除已有路线三种输入都不带路线，
    仍分别是改零件文字、新建空件与逐行拒收。"""
    kept = file_api.preview_rows("route", [
        {"business_code": PART, "remark": "只改备注"},
        {"business_code": "ROUTELESS-NEW", "label": "无路线新件"},
    ])["data"]
    text_only, routeless = kept["rows"]
    assert (text_only["result"], text_only["errors"], text_only["route_summary"]) == ("update", [], None)
    assert text_only["changes"] == {"remark": {"before": "旧备注必须保留", "after": "只改备注"}}
    assert (routeless["result"], routeless["errors"], routeless["after"]["route_raw"]) == ("new", [], None)
    assert kept["can_confirm"] is True

    cleared = file_api.preview_rows("route", [{"business_code": PART, "route_raw": None}])["data"]
    [row] = cleared["rows"]
    assert row["result"] == "rejected" and cleared["can_confirm"] is False
    assert [error["field"] for error in row["errors"]] == ["route_raw"]
    assert "已有工艺路线不能用 \\N 清除" in row["errors"][0]["message"]


def test_route_resave_after_op_type_rename_keeps_group_and_quotas(stage_conn):
    """工种改名后按新名重存路线（同 op_type_id）：只改文字、保留绑定，不拆外协段也不清工时定额。"""
    _ready_part(stage_conn)
    stage_conn.execute("UPDATE OpTypes SET name='真空热处理' WHERE op_type_id='PROC-EX'")
    stage_conn.commit()
    identity = identity_for(stage_conn)
    with WorkbenchProcessQueryService(stage_conn, part_ref=identity.ref).read_snapshot() as scope:
        preview = review_route(stage_conn, scope, identity, {"mode": "text", "route_raw": "10车削20真空热处理30检验"})
    assert preview["can_confirm_route"] is True
    assert preview["affected_groups"] == []
    # 20 只是按工种的新名写：仅更正文字，工种绑定保留。
    assert preview["changes"] == {"added": [], "removed": [], "retained": [10, 30], "text_corrected": [20],
                                  "same_sequence_changed": []}

    before_group = group_rows(stage_conn)["PROC-G"]
    before_op20 = op_rows(stage_conn)[20]
    outcome = run_stage(
        stage_conn,
        "route_confirm",
        {"route": {"mode": "text", "route_raw": "10车削20真空热处理30检验"}, "discard_group_refs": []},
        key="route-rename-text-only-01",
    )
    assert outcome["result"] == "committed"
    assert group_rows(stage_conn)["PROC-G"] == before_group
    after_op20 = op_rows(stage_conn)[20]
    assert after_op20["op_type_name"] == "真空热处理"
    assert (after_op20["op_type_id"], after_op20["ext_group_id"], after_op20["supplier_id"], after_op20["ext_us"]) == (
        before_op20["op_type_id"], before_op20["ext_group_id"], before_op20["supplier_id"], before_op20["ext_us"]
    )
    assert _part_row(stage_conn)["hours_confirmed_at"] is not None


def test_process_list_and_detail_count_the_choices_operations_wait_for_alike(stage_conn):
    """列表 SQL 页与列筛选表路径及详情按同一口径透出 relationships.pending_counts：每道活跃工序还在等选的那一项。"""
    stage_conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('PROC-BOTH','调质','both')")
    stage_conn.execute("INSERT INTO Parts(part_no,part_name,route_raw,route_parsed) VALUES ('P-HILITE','高亮测试件',NULL,'no')")
    stage_conn.commit()
    identity = identity_for(stage_conn, "P-HILITE")
    service = WorkbenchProcessMutationService(stage_conn)
    reader = WorkbenchProcessQueryService(stage_conn, part_ref=identity.ref)
    normalized = normalize_process_input(
        "route_confirm", {"route": {"mode": "text", "route_raw": "10车削20热处理30调质"}, "discard_group_refs": []}
    )

    def guard(_ticket):
        with reader.read_snapshot() as scope:
            return service.prepare_checked("route_confirm", normalized, scope.resolve(identity.ref), scope)

    WorkbenchCommandService(stage_conn).execute(
        request_key="hilite-route-seed-0001",
        action="process.route_confirm",
        context_ref=identity.ref,
        normalized_input=normalized,
        admit_ticket=lambda: None,
        guard=guard,
        mutate=lambda prepared: service.apply_prepared(prepared, now=SETTLED_NOW),
    )
    list_reader = WorkbenchProcessQueryService(stage_conn)
    with list_reader.read_snapshot() as scope:
        sql_row = next(
            row for row in scope.page(ProcessTablePageRequest(size=50))["entities"] if row["business_code"] == "P-HILITE"
        )
        adv_row = next(
            row
            for row in scope.page(
                ProcessTablePageRequest(
                    size=50,
                    column_filters={"business_code": {"mode": "include", "values": [text_cell("P-HILITE").key]}},
                )
            )["entities"]
            if row["business_code"] == "P-HILITE"
        )
    with reader.read_snapshot() as detail_scope:
        detail = detail_scope.resolved_detail()
    expected = {
        "batch_count": 0,
        "operation_count": 3,
        "internal_count": 1,
        "external_count": 1,
        "pending_counts": {"op_type_required": 0, "source_choice_required": 1, "supplier_choice_required": 1,
                           "no_supplier_available": 0},
    }
    assert sql_row["relationships"] == adv_row["relationships"] == detail["relationships"] == expected


def test_downstream_read_side_copy_and_no_zero_review_issue(stage_conn):
    """总览、批次模板校验与资源就绪读侧采用数据齐备口径：经真实工时文件只填单件工时 0、换型工时不填，总览只报缺换型，
    合法的 0 不出 operation.zero_review，也不算单件工时未填。"""
    from core.services.workbench.master.overview import MasterOverviewService
    from core.services.workbench.process.file_codec import encode_process_file
    from core.services.workbench.process.files import WorkbenchProcessFileService

    run_stage(stage_conn, "route_confirm", route_input(stage_conn, "10车削20热处理30检验40检验"), key="zero-hours-route-01")
    files = WorkbenchProcessFileService(stage_conn)
    content = encode_process_file("hours", [{"business_code": PART, "sequence": 40, "unit_hours": 0}], "csv").content
    preview, _ = files.preview_import("hours", content, file_format="csv", mode="upsert", target_ref=None)
    assert preview.as_dict()["summary"]["update"] == 1
    with TransactionManager(stage_conn).transaction(begin_immediate=True):
        files.confirm_import(preview, discard_group_refs=[], now=SETTLED_NOW)
    added = op_rows(stage_conn)[40]
    assert (added["setup_us"], added["unit_us"]) == (None, 0)
    assert _part_row(stage_conn)["source_confirmed_at"] is not None and _part_row(stage_conn)["hours_confirmed_at"] is None
    read_scope, _bound = MasterOverviewService(stage_conn).read(
        as_of=SETTLED_NOW, bind_snapshot=lambda state, as_of: (state, as_of)
    )
    route_node = next(node for node in read_scope.entities if node["domain"] == "route" and node["business_code"] == PART)
    added_ref = op_ref(stage_conn, 40)
    added_rules = {item["rule"] for item in route_node["issues"]
                   if item["target"]["context"].get("template_operation_ref") == added_ref}
    assert added_rules == {"operation.setup_hours"}
    assert any(item["rule"] == "workflow.pending" and item["title"] == "工艺资料尚未齐全" for item in route_node["issues"])
    field_labels = {item["label"]: item["value"] for item in route_node["fields"]}
    assert field_labels["工时状态"] == "待补"
    readiness = process_readiness(stage_conn, stage_conn.execute("SELECT COUNT(*) FROM Parts").fetchone()[0])
    assert readiness["basis"] == "零件工艺资料齐备进度。"


def test_route_confirm_reuses_admitted_route_on_live_ticket_and_keeps_strict_admission_outside(file_api, monkeypatch):
    """详情路线确认在同请求活票路径直接复用恰配原请求的准入资料（零重复词法解析）；活票之外与类型/超限变更仍走完整准入并保持零 SQL 413/422 拒绝。"""
    from core.models import workbench_process_commands
    from core.services.workbench.commands import WorkbenchCommandService

    # 1) mode="text" 与 mode="rows" 活票恰配原请求：confirm 不再二次调用 normalize_route_preview_input
    for idx, route_body in enumerate(
        (
            {"mode": "text", "route_raw": "10: 车削；20: 检验"},
            {"mode": "rows", "rows": [{"seq": 1, "op_type_name": "车削"}, {"seq": 2, "op_type_name": "检验"}]},
        ),
        1,
    ):
        preview = success(file_api.post("route-preview", route_body, "PROC-002"))["data"]
        assert preview["can_confirm_route"] and preview["write_context"] is not None
        with monkeypatch.context() as mp:
            mp.setattr(
                workbench_process_commands,
                "normalize_route_preview_input",
                lambda *_a, **_kw: pytest.fail("活票恰配原请求时不应重复解析路线输入"),
            )
            confirmed = success(
                file_api.post(
                    "route_confirm",
                    {
                        "request_key": f"live-reuse-route-{idx:02d}",
                        "write_token": preview["write_context"]["write_token"],
                        "input": {"route": route_body, "discard_group_refs": []},
                    },
                    "PROC-002",
                )
            )
        assert confirmed["result"] in ("committed", "unchanged")

    # 2) 活票但篡改 seq=True（Python 中 True == 1）或超过 2000 道：必须不命中复用并走完整准入（零 SQL 拒绝）
    rows_preview = success(
        file_api.post("route-preview", {"mode": "rows", "rows": [{"seq": 1, "op_type_name": "车削"}]}, "PROC-002")
    )["data"]
    with monkeypatch.context() as mp_zero_sql:
        mp_zero_sql.setattr(WorkbenchCommandService, "execute", lambda *_a, **_kw: pytest.fail("非法/超限输入不应进入命令服务"))
        rejected(
            file_api.post(
                "route_confirm",
                {
                    "request_key": "live-bool-mismatch-01",
                    "write_token": rows_preview["write_context"]["write_token"],
                    "input": {"route": {"mode": "rows", "rows": [{"seq": True, "op_type_name": "车削"}]}, "discard_group_refs": []},
                },
                "PROC-002",
            ),
            "invalid_input",
            422,
        )
        rejected(
            file_api.post(
                "route_confirm",
                {
                    "request_key": "live-over-2000-01",
                    "write_token": rows_preview["write_context"]["write_token"],
                    "input": {
                        "route": {"mode": "rows", "rows": [{"seq": i, "op_type_name": "车削"} for i in range(1, 2002)]},
                        "discard_group_refs": [],
                    },
                },
                "PROC-002",
            ),
            "route_too_large",
            413,
        )
