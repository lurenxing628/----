"""Relation paging and qualification use one captured set of database facts."""

from datetime import datetime

from flask import Blueprint, Flask, g

from core.infrastructure.transaction import TransactionManager
from core.models.duration import DAY_US
from core.services.workbench.resource.queries import WorkbenchResourceQueryService
from data.repositories.operator_qualification_repo import OperatorQualificationRepository
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
from tests._support.gantt_current_js import run_current_js
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.resource_entity_support import identity_for, resource_database  # noqa: F401
from web.routes.workbench.resource_relations import register_resource_relation_routes
from web.runtime_host import install_wall_clock


def test_relation_pages_reuse_captured_facts_and_keep_search_and_errors(resource_conn, monkeypatch):
    conn = resource_conn
    for code, label in (("a-LEGACY", "Alpha"), ("B-EMPTY", "Ä中文"), ("c-MISMATCH", "äother")):
        insert_row(conn, "Operators", {"operator_id": code, "name": label})
        insert_row(conn, "OperatorMachine", {"operator_id": code, "machine_id": "M1"})
    for code in ("B-EMPTY", "c-MISMATCH"):
        insert_row(conn, "WorkbenchOperatorProfiles", {"operator_id": code, "skills_declared": 1})
    insert_row(conn, "OperatorSkill", {"operator_id": "c-MISMATCH", "op_type_id": "OT2"})
    conn.commit()

    app = Flask(__name__)
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="resource-relation-fixture")
    bp = Blueprint("workbench", __name__)
    register_resource_relation_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def isolated_connection():
        g.db = conn

    client = app.test_client()
    op_type = identity_for(conn, "op_type")
    path = "/api/workbench/v1/entities/op_type/" + op_type.ref + "/relations"

    def get(status=200, **query):
        response = client.get(path, query_string={"relation": "operators", **query})
        assert response.status_code == status, response.get_json()
        assert response.headers["Cache-Control"] == "no-store"
        return response.get_json()

    def unexpected_reread(*args, **kwargs):
        raise AssertionError("qualification facts were already captured by the relation snapshot")

    monkeypatch.setattr(OperatorQualificationRepository, "read_skill_facts", unexpected_reread)
    first_sql = []
    conn.set_trace_callback(first_sql.append)
    first = get(size=2)
    conn.set_trace_callback(None)
    # 正常首读确实发出关系页与技能事实查询，下面过期令牌的“零关系读”才不是空判。
    assert any("WITH selected AS" in statement for statement in first_sql)
    assert any("FROM OperatorSkill" in statement for statement in first_sql)
    assert first["data"]["page"] == {"number": 1, "size": 2, "total": 4, "pages": 2,
                                      "sort": [{"field": "business_code", "direction": "asc"}]}
    assert [row["business_code"] for row in first["data"]["entities"]] == ["B-EMPTY", "O1"]
    assert [row["fields"]["qualification_basis"] for row in first["data"]["entities"]] == ["explicit_empty", "explicit_match"]
    second = get(size=2, page=2, snapshot_ref=first["meta"]["snapshot_ref"])
    assert [row["business_code"] for row in second["data"]["entities"]] == ["a-LEGACY", "c-MISMATCH"]
    assert [row["fields"]["qualification_basis"] for row in second["data"]["entities"]] == ["legacy_fallback", "explicit_mismatch"]

    for text, expected in (("ALPHA", ["a-LEGACY"]), ("b-empty", ["B-EMPTY"]), ("Ä", ["B-EMPTY"]),
                           ("ä", ["c-MISMATCH"]), ("中文", ["B-EMPTY"]), ("unmatched", [])):
        result = get(query=text)
        assert [row["business_code"] for row in result["data"]["entities"]] == expected
        assert result["data"]["page"]["total"] == len(expected)

    conn.execute("UPDATE Operators SET name='changed' WHERE operator_id='a-LEGACY'")
    conn.commit()
    stale_sql = []
    conn.set_trace_callback(stale_sql.append)
    stale = get(409, size=2, page=2, snapshot_ref=first["meta"]["snapshot_ref"])
    conn.set_trace_callback(None)
    assert stale["error"]["code"] == "snapshot_stale"
    assert not any("WITH selected AS" in statement or "FROM OperatorSkill" in statement for statement in stale_sql)

    conn.execute("UPDATE OpTypes SET category='both' WHERE op_type_id='OT1'")
    insert_row(conn, "Machines", {"machine_id": "M 1", "name": "spaced-lathe",
                                  "category": "precision", "status": "active"})
    insert_row(conn, "MachineOpTypes", {"machine_id": "M 1", "op_type_id": "OT1"})
    insert_row(conn, "Operators", {"operator_id": "O 1", "name": "spaced-operator", "status": "active"})
    insert_row(conn, "OperatorMachine", {"operator_id": "O 1", "machine_id": "M 1",
                                         "skill_level": "expert", "is_primary": "yes"})
    insert_row(conn, "OperatorSkill", {"operator_id": "O 1", "op_type_id": "OT1",
                                       "skill_level": "normal", "is_primary": "no"})
    insert_row(conn, "Suppliers", {"supplier_id": "S 1", "name": "spaced-supplier",
                                   "default_ext_us": 2 * DAY_US, "status": "active"})
    for supplier_id in ("S1", "S 1"):
        insert_row(conn, "WorkbenchSupplierOpTypes", {"supplier_id": supplier_id, "op_type_id": "OT1"})
    conn.commit()

    identities = WorkbenchIdentityRepository(conn)
    for relation, kind, spaced, plain in (
        ("machines", "machine", "M 1", "M1"),
        ("operators", "operator", "O 1", "O1"),
        ("suppliers", "supplier", "S 1", "S1"),
    ):
        payload = get(relation=relation)
        by_code = {row["business_code"]: row for row in payload["data"]["entities"]}
        assert spaced in by_code and plain in by_code
        found = identities.active_map(kind, [spaced, plain])
        assert by_code[spaced]["ref"] == found[spaced].ref
        assert by_code[plain]["ref"] == found[plain].ref
        assert by_code[spaced]["ref"] != by_code[plain]["ref"]

    assert run_current_js(r"""
const ResourceControls = h.module('ResourceControls.jsx');
let originalReads = 0, entityMapCalls = 0;
const refA = h.reference(1), refB = h.reference(2), missingRef = h.reference(3);
const entities = [
  { ref: refA, label: '车削', status: null, fields: { category: 'internal' } },
  { ref: refB, label: '铣削', status: null, fields: { category: 'both' } }
];
entities.map = function (...args) { entityMapCalls++; return Array.prototype.map.apply(this, args); };
// The choice list answers at the network; its body is this exact envelope, so option rebuilds stay countable on `entities`.
const envelope = h.route.envelope({ entities, page: { number: 1, pages: 1, total: 2, size: 50 } });
h.serve({ 'GET /api/workbench/v1/entities/op_type': () => Object.assign(h.route.json(envelope), { json: async () => envelope }) });
const original = {
  relationships: {
    skill_refs: [refA, missingRef],
    get skills() { originalReads++; return [{ ref: refA, label: '车削' }, { ref: missingRef, label: '原关联工种' }]; }
  }
};
const props = {
  field: { key: 'skill_refs', label: '可做工种', kind: 'op_type', category: 'internal', multiple: true },
  value: [refA, missingRef],
  original,
  onChange() {}
};
const choice = h.mount(ResourceControls.Choice, props);
let tree = await choice.settle();
assert(h.text(tree).includes('铣削') && h.text(tree).includes('原关联工种'), 'The loaded options and the original relation are listed');
const readsBefore = originalReads, mapsBefore = entityMapCalls;
for (const text of ['车', '车削', '车削精']) {
  h.walk(tree).find(node => node.type === 'input' && node.props['aria-label'] === '搜索可做工种').props.onChange({ target: { value: text } });
  tree = choice.update();
  assert.strictEqual(h.walk(tree).find(node => node.type === 'input' && node.props['aria-label'] === '搜索可做工种').props.value, text);
}
assert.strictEqual(originalReads - readsBefore, 0, 'Choice search typing must not rebuild originalByRef');
assert.strictEqual(entityMapCalls - mapsBefore, 0, 'Choice search typing must not rebuild options from response entities');
return true;
""")["result"] is True


def test_spaced_existing_resources_can_update_select_relations_and_delete_by_ref(resource_conn):
    conn = resource_conn
    insert_row(conn, "WorkbenchMachineGroups", {"group_id": "G1", "name": "group-plain", "status": "active", "remark": "g1-note"})
    insert_row(conn, "WorkbenchShiftProfiles", {
        "profile_id": "SP1", "name": "shift-plain", "anchor_date": "2026-09-09",
        "cycle_days": 1, "status": "active", "remark": "sp1-note",
    })
    insert_row(conn, "WorkbenchShiftPatternDays", {
        "profile_id": "SP1", "day_offset": 0, "is_rest": 0,
        "periods_json": '[{"start":"08:00","end":"16:00","day_offset":0}]',
    })
    insert_row(conn, "OpTypes", {"op_type_id": "OT_INT", "name": "ot-int-plain", "category": "internal", "remark": "ot-int-note"})
    insert_row(conn, "OpTypes", {"op_type_id": "OT_EXT", "name": "ot-ext-plain", "category": "external", "remark": "ot-ext-note"})

    insert_row(conn, "WorkbenchMachineGroups", {"group_id": "G 1", "name": "group-spaced", "status": "active", "remark": "g1-spc"})
    insert_row(conn, "WorkbenchShiftProfiles", {
        "profile_id": "SP 1", "name": "shift-spaced", "anchor_date": "2026-09-09",
        "cycle_days": 1, "status": "active", "remark": "sp1-spc",
    })
    insert_row(conn, "WorkbenchShiftPatternDays", {
        "profile_id": "SP 1", "day_offset": 0, "is_rest": 0,
        "periods_json": '[{"start":"08:00","end":"16:00","day_offset":0}]',
    })
    insert_row(conn, "OpTypes", {"op_type_id": "OT 1", "name": "ot1-spaced", "category": "both", "remark": "ot1-spc"})
    insert_row(conn, "OpTypes", {"op_type_id": "OT INT", "name": "ot-int-spaced", "category": "internal", "remark": "ot-int-spc"})
    insert_row(conn, "OpTypes", {"op_type_id": "OT EXT", "name": "ot-ext-spaced", "category": "external", "remark": "ot-ext-spc"})
    insert_row(conn, "Machines", {"machine_id": "M 1", "name": "machine-spaced", "category": "general", "status": "active", "remark": "m1-spc"})
    insert_row(conn, "Operators", {"operator_id": "O 1", "name": "operator-spaced", "status": "active", "remark": "o1-spc"})
    insert_row(conn, "Suppliers", {"supplier_id": "S 1", "name": "supplier-spaced", "default_ext_us": 2 * DAY_US, "status": "active", "remark": "s1-spc"})
    # 全厂至少要留一家可用供应商：备一家无关的可用供应商，把 "S 1" 改成待复核、再删掉才不被这条保护拦下。
    insert_row(conn, "Suppliers", {"supplier_id": "S_KEEP", "name": "supplier-keep", "default_ext_us": 2 * DAY_US, "status": "active"})
    conn.commit()

    identities = WorkbenchIdentityRepository(conn)
    sibling_specs = (
        ("machine_group", "WorkbenchMachineGroups", "group_id", "G1"),
        ("shift_profile", "WorkbenchShiftProfiles", "profile_id", "SP1"),
        ("op_type", "OpTypes", "op_type_id", "OT1"),
        ("op_type", "OpTypes", "op_type_id", "OT_INT"),
        ("op_type", "OpTypes", "op_type_id", "OT_EXT"),
        ("machine", "Machines", "machine_id", "M1"),
        ("operator", "Operators", "operator_id", "O1"),
        ("supplier", "Suppliers", "supplier_id", "S1"),
    )

    def capture_siblings():
        return {
            (kind, code): (
                dict(conn.execute(f'SELECT * FROM "{table}" WHERE "{key}"=?', (code,)).fetchone()),
                identity_for(conn, kind, code),
            )
            for kind, table, key, code in sibling_specs
        }

    siblings_before = capture_siblings()
    g1_spc = identity_for(conn, "machine_group", "G 1")
    sp1_spc = identity_for(conn, "shift_profile", "SP 1")
    ot1_spc = identity_for(conn, "op_type", "OT 1")
    ot_int_spc = identity_for(conn, "op_type", "OT INT")
    ot_ext_spc = identity_for(conn, "op_type", "OT EXT")
    m1_spc = identity_for(conn, "machine", "M 1")
    o1_spc = identity_for(conn, "operator", "O 1")
    s1_spc = identity_for(conn, "supplier", "S 1")

    def execute_by_ref(kind, ref, action, payload):
        reader = WorkbenchResourceQueryService(conn, kind)
        normalized = reader.domain.normalize_input(action, payload)
        with TransactionManager(conn).transaction():
            preparation = reader.preparation_for(action, normalized, ref=ref)
            identity = preparation.identity(kind, ref)
            checked = preparation.state(kind, preparation.current(kind, identity).entity_key)
            change = reader.domain.prepare(action, normalized, checked, preparation)
            outcome = reader.domain.apply_prepared(change, now=datetime(2026, 10, 18, 10, 0, 0))
        assert outcome.result == "committed"
        return outcome

    # 6. 按永久 ref 更新含内部空格的 op_type（名称/备注/合并规则）
    out_ot = execute_by_ref(
        "op_type",
        ot1_spc.ref,
        "update",
        {"label": "ot1-spaced-v2", "fields": {"remark": "ot1-spc-v2", "default_merge_mode": "merged"}},
    )
    assert out_ot.data == {"entity_ref": ot1_spc.ref, "business_code": "OT 1"}
    ot1_row = dict(conn.execute("SELECT name, remark FROM OpTypes WHERE op_type_id='OT 1'").fetchone())
    assert ot1_row == {"name": "ot1-spaced-v2", "remark": "ot1-spc-v2"}
    assert conn.execute(
        "SELECT default_merge_mode FROM WorkbenchOpTypePolicies WHERE op_type_id='OT 1'"
    ).fetchone()[0] == "merged"

    # 1, 2, 7. machine 关联选择含内部空格的 machine_group ("G 1") 与自制 op_type ("OT INT")，并按 ref 更新 machine（名称/状态/关联）
    out_m = execute_by_ref(
        "machine",
        m1_spc.ref,
        "update",
        {
            "label": "machine-spaced-v2",
            "fields": {"status": "maintain", "remark": "m1-spc-v2"},
            "relationships": {"group_ref": g1_spc.ref, "op_type_refs": [ot_int_spc.ref]},
        },
    )
    assert out_m.data == {"entity_ref": m1_spc.ref, "business_code": "M 1"}
    m1_row = dict(conn.execute("SELECT name, status, remark FROM Machines WHERE machine_id='M 1'").fetchone())
    assert m1_row == {"name": "machine-spaced-v2", "status": "maintain", "remark": "m1-spc-v2"}
    assert [
        row[0] for row in conn.execute("SELECT op_type_id FROM MachineOpTypes WHERE machine_id='M 1'")
    ] == ["OT INT"]
    assert conn.execute(
        "SELECT group_id FROM WorkbenchMachineGroupMembers WHERE machine_id='M 1'"
    ).fetchone()[0] == "G 1"

    # 3, 4, 8. operator 关联选择含内部空格的 shift_profile ("SP 1") 与自制 op_type ("OT INT")，并按 ref 更新 operator（名称/状态/关联）
    out_o = execute_by_ref(
        "operator",
        o1_spc.ref,
        "update",
        {
            "label": "operator-spaced-v2",
            "fields": {"status": "leave", "remark": "o1-spc-v2"},
            "relationships": {"shift_profile_ref": sp1_spc.ref, "skill_refs": [ot_int_spc.ref]},
        },
    )
    assert out_o.data == {"entity_ref": o1_spc.ref, "business_code": "O 1"}
    o1_row = dict(conn.execute("SELECT name, status, remark FROM Operators WHERE operator_id='O 1'").fetchone())
    assert o1_row == {"name": "operator-spaced-v2", "status": "inactive", "remark": "o1-spc-v2"}
    o1_prof = dict(conn.execute(
        "SELECT shift_profile_id, skills_declared, inactive_reason FROM WorkbenchOperatorProfiles WHERE operator_id='O 1'"
    ).fetchone())
    assert o1_prof == {"shift_profile_id": "SP 1", "skills_declared": 1, "inactive_reason": "leave"}
    assert [
        row[0] for row in conn.execute("SELECT op_type_id FROM OperatorSkill WHERE operator_id='O 1'")
    ] == ["OT INT"]

    # 5, 9. supplier 关联选择含内部空格的外协 op_type ("OT EXT")，并按 ref 更新 supplier（名称/默认周期/状态/关联）
    out_s = execute_by_ref(
        "supplier",
        s1_spc.ref,
        "update",
        {
            "label": "supplier-spaced-v2",
            "fields": {"default_days": 5.5, "status": "pending_review", "remark": "s1-spc-v2"},
            "relationships": {"op_type_refs": [ot_ext_spc.ref]},
        },
    )
    assert out_s.data == {"entity_ref": s1_spc.ref, "business_code": "S 1"}
    s1_row = dict(conn.execute("SELECT name, default_ext_us, status, remark FROM Suppliers WHERE supplier_id='S 1'").fetchone())
    assert s1_row == {"name": "supplier-spaced-v2", "default_ext_us": 11 * DAY_US // 2, "status": "inactive", "remark": "s1-spc-v2"}
    assert conn.execute(
        "SELECT inactive_reason FROM WorkbenchSupplierProfiles WHERE supplier_id='S 1'"
    ).fetchone()[0] == "pending_review"
    assert [
        row[0] for row in conn.execute("SELECT op_type_id FROM WorkbenchSupplierOpTypes WHERE supplier_id='S 1'")
    ] == ["OT EXT"]

    # 解除关联后按永久 ref 删除含内部空格的 machine / operator / supplier / op_type（10, 11, 12, 13）
    execute_by_ref("machine", m1_spc.ref, "update", {"relationships": {"group_ref": None, "op_type_refs": []}})
    execute_by_ref("operator", o1_spc.ref, "update", {"relationships": {"shift_profile_ref": None, "skill_refs": []}})
    execute_by_ref("supplier", s1_spc.ref, "update", {"relationships": {"op_type_refs": []}})

    for kind, ref, code, table, key in (
        ("machine", m1_spc.ref, "M 1", "Machines", "machine_id"),
        ("operator", o1_spc.ref, "O 1", "Operators", "operator_id"),
        ("supplier", s1_spc.ref, "S 1", "Suppliers", "supplier_id"),
        ("op_type", ot1_spc.ref, "OT 1", "OpTypes", "op_type_id"),
        ("op_type", ot_int_spc.ref, "OT INT", "OpTypes", "op_type_id"),
        ("op_type", ot_ext_spc.ref, "OT EXT", "OpTypes", "op_type_id"),
    ):
        deleted = execute_by_ref(kind, ref, "delete", {})
        assert deleted.data == {"entity_ref": ref, "business_code": code}
        assert conn.execute(f'SELECT 1 FROM "{table}" WHERE "{key}"=?', (code,)).fetchone() is None
        assert code not in identities.active_map(kind, [code])

    assert capture_siblings() == siblings_before


def test_supplier_op_types_change_only_when_a_complete_list_is_submitted(resource_conn):
    """外协工种按一份完整列表改：表单不带工种、文件里工种列与现有相同或没有这一列，原工种都不动；明确提交空列表才清空。"""
    from core.models.workbench_resource_file import column_label
    from core.services.workbench.resource.files import WorkbenchResourceFileService
    from tests.workbench.resource_file_support import confirm, file_bytes

    conn = resource_conn
    insert_row(conn, "WorkbenchSupplierOpTypes", {"supplier_id": "S1", "op_type_id": "EXT"})
    conn.commit()
    reader = WorkbenchResourceQueryService(conn, "supplier")

    def op_types():
        return [row[0] for row in conn.execute("SELECT op_type_id FROM WorkbenchSupplierOpTypes WHERE supplier_id='S1'")]

    def updated(payload):
        supplier = identity_for(conn, "supplier", "S1")
        normalized = reader.domain.normalize_input("update", payload)
        with TransactionManager(conn).transaction():
            preparation = reader.preparation_for("update", normalized, ref=supplier.ref)
            checked = preparation.state("supplier", preparation.current("supplier", supplier).entity_key)
            return reader.domain.apply_prepared(
                reader.domain.prepare("update", normalized, checked, preparation),
                now=datetime(2026, 10, 18, 10, 0, 0),
            ).result

    def imported(row, headers):
        preview = WorkbenchResourceFileService(conn, "supplier").preview_import(
            file_bytes([row], headers=tuple(column_label("supplier", key) for key in headers)),
            file_format="csv", mode="upsert", category=None)
        assert not preview.as_dict()["summary"]["rejected"], preview.as_dict()["rows"]
        return confirm(conn, "supplier", preview)["result"]

    assert updated({"fields": {"remark": "只改备注"}}) == "committed" and op_types() == ["EXT"]
    assert imported(("S1", 7, "EXT"), ("business_code", "default_days", "op_type_codes")) == "committed"
    assert op_types() == ["EXT"]
    assert imported(("S1", 8), ("business_code", "default_days")) == "committed" and op_types() == ["EXT"]
    assert conn.execute("SELECT default_ext_us FROM Suppliers WHERE supplier_id='S1'").fetchone()[0] == 8 * DAY_US
    assert updated({"relationships": {"op_type_refs": []}}) == "committed" and op_types() == []


def test_choice_catalog_changes_show_new_entries_until_candidates_reread():
    # 目录维护只从单选的设备组、班次字段打开：回执里删掉的已选项撤选；新建项在候选重读失败期间也留在选项里，重读成功后以候选为准。
    assert run_current_js(r"""
const ResourceControls = h.module('ResourceControls.jsx');
const kept = h.reference(11), removed = h.reference(12), created = h.reference(13);
let entities = [{ ref: kept, label: '一组', status: 'active', fields: {} }, { ref: removed, label: '二组', status: 'active', fields: {} }], fail = false;
h.serve({ 'GET /api/workbench/v1/entities/machine_group': () => fail
  ? h.route.json(h.route.failure('storage_failure', '候选读取失败，请重试。'), 503)
  : h.route.envelope({ entities, page: { number: 1, pages: 1, total: entities.length, size: 50 } }) });
const chosen = [];
let apply = null;
const props = {
  field: { key: 'group_ref', label: '设备组', kind: 'machine_group', catalog: true },
  value: removed, original: { relationships: { group_ref: removed, group: { ref: removed, label: '二组' } } },
  onChange: value => { chosen.push(value); props.value = value; choice.render({ ...props }); }, onCatalog: (_field, applyChanges) => { apply = applyChanges; }, catalogBusy: false
};
const choice = h.mount(ResourceControls.Choice, props);
let tree = await choice.settle();
const button = label => h.walk(tree).find(node => node.type === 'button' && h.text(node) === label);
const options = () => h.text(h.walk(tree).find(node => node.type === 'select'));
button('维护设备组').props.onClick({ currentTarget: {}, preventDefault() {} });
fail = true;
apply([{ ref: removed, deleted: true }, { ref: created, deleted: false, business_code: 'G-3', label: '新建三组', status: 'active', fields: { remark: null } }]);
tree = await choice.settle();
assert.deepStrictEqual(chosen, [''], 'The deleted chosen group is cleared');
assert(h.text(tree).includes('候选读取失败'), 'The failed candidate reread is reported');
assert(options().includes('新建三组') && !options().includes('二组'), 'The created group stays offered and the deleted one is gone while candidates fail: ' + options());
fail = false; entities = [entities[0], { ref: created, label: '新建三组（已入库）', status: 'active', fields: {} }];
button('刷新选项').props.onClick({ currentTarget: {}, preventDefault() {} });
tree = await choice.settle();
assert(options().includes('新建三组（已入库）') && !options().includes('二组'), 'A successful reread replaces the overlay: ' + options());
return true;
""")["result"] is True


def test_projected_related_resources_carry_real_status_and_choice_avoids_false_unavailable(resource_conn):
    """源头投影为关联项交出真实 status 与 fields；Choice 页外已选项按真实状态区分在用/停用/未加载，并退役零读者图标。"""
    from core.services.workbench.resource.projection import project_resource

    conn = resource_conn
    insert_row(conn, "WorkbenchMachineGroups", {"group_id": "G_ON", "name": "在用组", "status": "active"})
    insert_row(conn, "WorkbenchMachineGroups", {"group_id": "G_OFF", "name": "停用组", "status": "inactive"})
    insert_row(conn, "WorkbenchMachineGroupMembers", {"group_id": "G_ON", "machine_id": "M1"})
    insert_row(conn, "Machines", {"machine_id": "M_OFF_GRP", "name": "停用组设备", "category": "general", "status": "active"})
    insert_row(conn, "WorkbenchMachineGroupMembers", {"group_id": "G_OFF", "machine_id": "M_OFF_GRP"})
    insert_row(conn, "WorkbenchShiftProfiles", {
        "profile_id": "SP_OFF", "name": "停用班次", "anchor_date": "2026-09-09", "cycle_days": 1, "status": "inactive",
    })
    insert_row(conn, "WorkbenchShiftPatternDays", {
        "profile_id": "SP_OFF", "day_offset": 0, "is_rest": 0,
        "periods_json": '[{"start":"08:00","end":"16:00","day_offset":0}]',
    })
    insert_row(conn, "WorkbenchOperatorProfiles", {"operator_id": "O1", "shift_profile_id": "SP_OFF", "skills_declared": 1})
    insert_row(conn, "WorkbenchSupplierOpTypes", {"supplier_id": "S1", "op_type_id": "EXT"})
    conn.commit()

    m1_reader = WorkbenchResourceQueryService(conn, "machine")
    m1_id, m1_state = m1_reader.record_state(identity_for(conn, "machine", "M1").ref)
    m1_entity = project_resource("machine", m1_id, m1_state)
    assert m1_entity["relationships"]["group"] == {
        "ref": identity_for(conn, "machine_group", "G_ON").ref,
        "business_code": "G_ON",
        "label": "在用组",
        "status": "active",
        "fields": {},
    }
    assert m1_entity["relationships"]["op_types"] == [{
        "ref": identity_for(conn, "op_type", "OT1").ref,
        "business_code": "OT1",
        "label": "turning",
        "status": None,
        "fields": {"category": "internal"},
    }]

    m_off_id, m_off_state = m1_reader.record_state(identity_for(conn, "machine", "M_OFF_GRP").ref)
    m_off_entity = project_resource("machine", m_off_id, m_off_state)
    assert m_off_entity["relationships"]["group"]["status"] == "inactive"
    assert m_off_entity["relationships"]["group"]["fields"] == {}

    o1_reader = WorkbenchResourceQueryService(conn, "operator")
    o1_id, o1_state = o1_reader.record_state(identity_for(conn, "operator", "O1").ref)
    o1_entity = project_resource("operator", o1_id, o1_state)
    assert o1_entity["relationships"]["shift_profile"]["status"] == "inactive"
    assert o1_entity["relationships"]["shift_profile"]["fields"] == {}
    assert o1_entity["relationships"]["skills"][0]["status"] is None
    assert o1_entity["relationships"]["skills"][0]["fields"] == {"category": "internal"}

    s1_reader = WorkbenchResourceQueryService(conn, "supplier")
    s1_id, s1_state = s1_reader.record_state(identity_for(conn, "supplier", "S1").ref)
    s1_entity = project_resource("supplier", s1_id, s1_state)
    assert s1_entity["relationships"]["op_types"][0]["status"] is None
    assert s1_entity["relationships"]["op_types"][0]["fields"] == {"category": "external"}

    assert run_current_js(r"""
const ResourceControls = h.module('ResourceControls.jsx');
const Icons = h.module('shared/ui/icons.jsx');
const FieldControls = h.module('FieldControls.jsx');

// 图标注册表退役零读者项，FieldControls 不再转导 Icon。
assert.strictEqual('relationLabels' in ResourceControls, false, 'relationLabels 不再对外导出');
assert.strictEqual('Icon' in FieldControls, false, 'FieldControls 不再转导零读者 Icon');
assert.strictEqual(Icons.default, undefined, 'icons.jsx 不再导出无人消费的 default');
for (const retired of ['upload', 'check-check', 'save', 'file-plus']) {
  assert.throws(() => Icons.getIconNodes(retired), err => err.name === 'TypeError');
}
assert(Icons.getIconNodes('plus').length > 0 && Icons.getIconNodes('file-input').length > 0);

const ref1 = h.reference(101), refActive = h.reference(102), refInactive = h.reference(103);
const refOtInternal = h.reference(104), refOtBoth = h.reference(105), refOffMachine = h.reference(106);
let machineSearchHits = [];
h.serve({
  'GET /api/workbench/v1/entities/machine_group': call => h.route.envelope({
    entities: call.query.query === 'G55'
      ? [{ ref: refActive, business_code: 'G55', label: '在用55组', status: 'active', fields: {} }]
      : [{ ref: ref1, business_code: 'G01', label: '第一页组', status: 'active', fields: {} }],
    page: { number: 1, pages: 2, total: 55, size: 50 },
  }),
  'GET /api/workbench/v1/entities/op_type': () => h.route.envelope({
    entities: [],
    page: { number: 1, pages: 1, total: 0, size: 50 },
  }),
  'GET /api/workbench/v1/entities/machine': call => h.route.envelope({
    entities: call.query.query === 'M120'
      ? machineSearchHits
      : [{ ref: ref1, business_code: 'M01', label: '首页车床', status: 'active', fields: { category: 'general' } }],
    page: { number: 1, pages: 2, total: 55, size: 50 },
  }),
});

// 1. 页外在用原关联不误标（停用 / 未确认）；页外真实停用原关联继续标出。
const activeEvents = [];
const activeChoice = h.mount(ResourceControls.Choice, {
  field: { key: 'group_ref', label: '设备组', kind: 'machine_group' },
  value: refActive,
  original: { relationships: { group_ref: refActive, group: { ref: refActive, business_code: 'G55', label: '在用55组', status: 'active', fields: {} } } },
  onChange: (v, meta) => activeEvents.push([v, meta]),
});
let tree = await activeChoice.settle();
const activeText = h.text(h.walk(tree).find(n => n.type === 'select'));
assert(activeText.includes('G55 · 在用55组') && !activeText.includes('停用 / 未确认'), activeText);
h.walk(tree).find(n => n.type === 'select').props.onChange({ target: { value: ref1 } });
h.equal(activeEvents[0], [ref1, { ref: ref1, business_code: 'G01', label: '第一页组', status: 'active', fields: {} }]);
h.walk(tree).find(n => n.type === 'select').props.onChange({ target: { value: '' } });
h.equal(activeEvents[1], ['', null]);
activeChoice.unmount();

const inactiveChoice = h.mount(ResourceControls.Choice, {
  field: { key: 'group_ref', label: '设备组', kind: 'machine_group' },
  value: refInactive,
  original: { relationships: { group_ref: refInactive, group: { ref: refInactive, business_code: 'G56', label: '停用56组', status: 'inactive', fields: {} } } },
  onChange() {},
});
tree = await inactiveChoice.settle();
assert(h.text(h.walk(tree).find(n => n.type === 'select')).includes('G56 · 停用56组（停用 / 未确认）'));
inactiveChoice.unmount();

// 2. 页外合法工种（自制 + 通用）按真实 fields.category 均合规不误标停用；多选 onChange 仅传单参 refs 数组。
const multiCalls = [];
const otChoice = h.mount(ResourceControls.Choice, {
  field: { key: 'op_type_refs', label: '可做工种', kind: 'op_type', category: 'internal', multiple: true },
  value: [refOtInternal, refOtBoth],
  original: {
    relationships: {
      op_type_refs: [refOtInternal, refOtBoth],
      op_types: [
        { ref: refOtInternal, business_code: 'OT55', label: '页外自制', status: null, fields: { category: 'internal' } },
        { ref: refOtBoth, business_code: 'OT56', label: '页外通用', status: null, fields: { category: 'both' } },
      ],
    },
  },
  onChange(...args) { multiCalls.push(args); },
});
tree = await otChoice.settle();
const otLabels = h.walk(tree).filter(n => n.props && n.props.className === 'wb-choice-label').map(h.text);
assert.deepStrictEqual(otLabels, ['OT55 · 页外自制', 'OT56 · 页外通用']);
const firstCheckbox = h.walk(tree).find(n => n.type === 'input' && n.props.type === 'checkbox');
firstCheckbox.props.onChange({ target: { checked: false } });
assert.strictEqual(multiCalls.length, 1);
assert.strictEqual(multiCalls[0].length, 1, '多选 Choice onChange 不再构造无消费者第二参');
assert.deepStrictEqual(multiCalls[0][0], [refOtBoth]);
otChoice.unmount();

// 3. 报工页外已选设备 status=null 不谎报停用；搜索加载到真实 inactive 后立即准确标出。
const fieldChoice = h.mount(ResourceControls.Choice, {
  field: { key: 'actual_machine_ref', label: '实际设备', kind: 'machine' },
  value: refOffMachine,
  selectedMeta: { ref: refOffMachine, business_code: 'M120', label: '精密车床', status: null, fields: {} },
  onChange() {},
});
tree = await fieldChoice.settle();
const fieldSel = h.walk(tree).find(n => n.type === 'select');
assert.strictEqual(fieldSel.props['data-wb-select-search'], 'external', 'P10: 单选 Choice 声明外部搜索入口，抑制下拉内置重复搜索框');
let selText = h.text(fieldSel);
assert(selText.includes('M120 · 精密车床') && !selText.includes('停用 / 未确认'), selText);
machineSearchHits = [{ ref: refOffMachine, business_code: 'M120', label: '精密车床', status: 'inactive', fields: { category: 'precision' } }];
h.walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索实际设备').props.onChange({ target: { value: 'M120' } });
tree = fieldChoice.update();
h.walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索实际设备').props.onKeyDown({ key: 'Enter', preventDefault() {} });
tree = await fieldChoice.settle();
selText = h.text(h.walk(tree).find(n => n.type === 'select'));
assert(selText.includes('M120 · 精密车床（停用 / 未确认）'), selText);
fieldChoice.unmount();

// 4. 翻页/搜索记住 G55 旧名与 active -> 切到不含 G55 的搜索页 -> 刷新最新资料传入新 original（改名+停用）-> 下拉立即更新。
const refreshProps = {
  field: { key: 'group_ref', label: '设备组', kind: 'machine_group' },
  value: refActive,
  original: { relationships: { group_ref: refActive, group: { ref: refActive, business_code: 'G55', label: '在用55组', status: 'active', fields: {} } } },
  onChange() {},
};
const refreshChoice = h.mount(ResourceControls.Choice, refreshProps);
tree = await refreshChoice.settle();
// 搜索 G55 将旧名和 active 写入 known[refActive]
h.walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索设备组').props.onChange({ target: { value: 'G55' } });
tree = refreshChoice.update();
h.walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索设备组').props.onKeyDown({ key: 'Enter', preventDefault() {} });
tree = await refreshChoice.settle();
assert(h.text(h.walk(tree).find(n => n.type === 'select')).includes('G55 · 在用55组'));
// 切到不含 G55 的搜索页（回到首页 G01）
h.walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索设备组').props.onChange({ target: { value: '' } });
tree = refreshChoice.update();
h.walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索设备组').props.onKeyDown({ key: 'Enter', preventDefault() {} });
tree = await refreshChoice.settle();
let refreshedText = h.text(h.walk(tree).find(n => n.type === 'select'));
assert(refreshedText.includes('G55 · 在用55组') && !refreshedText.includes('停用 / 未确认'), refreshedText);
// 模拟父表单「刷新最新资料」传入已改名且停用的新 original
refreshChoice.render({
  ...refreshProps,
  original: { relationships: { group_ref: refActive, group: { ref: refActive, business_code: 'G55', label: '改名55组', status: 'inactive', fields: {} } } },
});
tree = await refreshChoice.settle();
refreshedText = h.text(h.walk(tree).find(n => n.type === 'select'));
assert(refreshedText.includes('G55 · 改名55组（停用 / 未确认）') && !refreshedText.includes('在用55组'), refreshedText);
refreshChoice.unmount();

// 5. P10/A3: 52 条两页真实场景：待发新词禁用旧分页且不擦输入；开目录临时锁定取消防抖发 0 请求；纯关闭解锁原子提交最新词首屏一次；IME 打断回退到最后完整词；目录保存与失败重试走最新完整词首屏。
const all52 = Array.from({ length: 52 }, (_, i) => ({
  ref: h.reference(500 + i),
  business_code: 'G' + String(i + 1).padStart(2, '0'),
  label: '设备组' + String(i + 1).padStart(2, '0'),
  status: 'active',
  fields: {},
}));
const groupCalls = [];
let failGroupList = false;
const page1Snap = 'a'.repeat(32), page2Snap = 'b'.repeat(32);
h.serve({
  'GET /api/workbench/v1/entities/machine_group': call => {
    groupCalls.push({ query: call.query.query || '', page: Number(call.query.page || 1), snapshot_ref: call.query.snapshot_ref });
    if (failGroupList) return h.route.json(h.route.failure('storage_failure', '读取选项失败'), 503);
    const q = call.query.query || '';
    const pageNum = Number(call.query.page || 1);
    const matched = q ? all52.filter(item => item.business_code.includes(q) || item.label.includes(q)) : all52;
    const start = (pageNum - 1) * 50;
    const slice = matched.slice(start, start + 50);
    return h.route.envelope(
      { entities: slice, page: { number: pageNum, size: 50, total: matched.length, pages: Math.max(1, Math.ceil(matched.length / 50)) } },
      { snapshot_ref: pageNum === 1 ? page1Snap : page2Snap }
    );
  },
});
const fakeTimers = new Map();
let timerIdSeq = 0;
const origSetTimeout = h.runtime.setTimeout, origClearTimeout = h.runtime.clearTimeout;
h.runtime.setTimeout = (fn, ms) => { const tid = ++timerIdSeq; fakeTimers.set(tid, { fn, ms }); return tid; };
h.runtime.clearTimeout = tid => { fakeTimers.delete(tid); };
try {
  let capturedApply = null;
  const pagedProps = {
    field: { key: 'group_ref', label: '设备组', kind: 'machine_group', catalog: true },
    value: '',
    disabled: false,
    catalogBusy: false,
    onChange() {},
    onCatalog(_field, applyChanges) { capturedApply = applyChanges; },
  };
  const pagedChoice = h.mount(ResourceControls.Choice, pagedProps);
  tree = await pagedChoice.settle();
  const findSearch = () => h.walk(tree).find(n => n.type === 'input' && n.props['aria-label'] === '搜索设备组');
  const findNextBtn = () => h.walk(tree).find(n => n.type === 'button' && n.props['aria-label'] === '设备组下一页');
  const findCatalogBtn = () => h.walk(tree).find(n => n.type === 'button' && h.text(n) === '维护设备组');
  assert(!h.walk(tree).some(n => n.props && n.props.className === 'rowact'), 'B8: 退役多余单子项 rowact 外壳');
  assert.strictEqual(groupCalls.length, 1);
  assert.strictEqual(findNextBtn().props.disabled, false, '52 条两页初始首屏下一页可用');

  // 输入待发新词 G52：禁用旧分页，不擦用户输入，不发旧词第 2 页请求。
  findSearch().props.onChange({ target: { value: 'G52' } });
  tree = pagedChoice.update();
  assert.strictEqual(fakeTimers.size, 1, '新词进入 250ms 防抖');
  assert.strictEqual(findNextBtn().props.disabled, true, 'P10/A3: 有待发新词时禁用旧分页按钮');
  assert.strictEqual(findSearch().props.value, 'G52', '输入值保持 G52 不被擦除');
  assert.strictEqual(groupCalls.length, 1, '未到期且分页禁用，0 次旧词第 2 页请求');

  // 打开目录维护临时锁定（disabled=true）取消防抖，锁中 0 请求；纯关闭（disabled=false）解锁原子提交新词首屏一次。
  findCatalogBtn().props.onClick({ currentTarget: {}, preventDefault() {} });
  pagedChoice.render({ ...pagedProps, disabled: true, catalogBusy: true });
  tree = await pagedChoice.settle();
  assert.strictEqual(fakeTimers.size, 0, 'P10/A3: 临时锁定取消挂起防抖计时器');
  assert.strictEqual(groupCalls.length, 1, 'P10/A3: 锁定期间发 0 次请求');
  assert.strictEqual(findSearch().props.value, 'G52', 'P10/A3: 临时锁定保留已有完整输入');
  pagedChoice.render({ ...pagedProps, disabled: false, catalogBusy: false });
  tree = await pagedChoice.settle();
  assert.strictEqual(groupCalls.length, 2, 'P10/A3: 纯关闭解锁只发最新词首屏一次，绝不先发旧词请求');
  assert.deepStrictEqual(groupCalls[1], { query: 'G52', page: 1, snapshot_ref: undefined });
  assert(h.text(h.walk(tree).find(n => n.type === 'select')).includes('G52 · 设备组52'));

  // 退回空词并翻页到第 2 页（使用 snapshot_ref 续页），再输入待发新词后改回已应用词取消防抖并恢复翻页。
  findSearch().props.onChange({ target: { value: '' } });
  tree = pagedChoice.update();
  findSearch().props.onKeyDown({ key: 'Enter', preventDefault() {} });
  tree = await pagedChoice.settle();
  assert.strictEqual(groupCalls.length, 3);
  assert.deepStrictEqual(groupCalls[2], { query: '', page: 1, snapshot_ref: undefined });
  assert.strictEqual(findNextBtn().props.disabled, false);
  findNextBtn().props.onClick({ currentTarget: {}, preventDefault() {} });
  tree = await pagedChoice.settle();
  assert.strictEqual(groupCalls.length, 4);
  assert.deepStrictEqual(groupCalls[3], { query: '', page: 2, snapshot_ref: page1Snap });

  // IME 合成中临时锁定打断：回退到最后完整词（G5），解锁仅发一次 G5 首屏请求，不发未完成拼音 G5pi。
  findSearch().props.onChange({ target: { value: 'G5' } });
  tree = pagedChoice.update();
  findSearch().props.onCompositionStart();
  findSearch().props.onChange({ target: { value: 'G5pi' } });
  tree = pagedChoice.update();
  assert.strictEqual(findNextBtn().props.disabled, true, 'IME 合成态禁用旧分页');
  pagedChoice.render({ ...pagedProps, disabled: true, catalogBusy: true });
  tree = await pagedChoice.settle();
  assert.strictEqual(findSearch().props.value, 'G5', 'IME 合成中被锁定打断后以最后完整词为准');
  assert.strictEqual(groupCalls.length, 4);
  pagedChoice.render({ ...pagedProps, disabled: false, catalogBusy: false });
  tree = await pagedChoice.settle();
  assert.strictEqual(groupCalls.length, 5);
  assert.deepStrictEqual(groupCalls[4], { query: 'G5', page: 1, snapshot_ref: undefined });

  // 目录维护保存把资料刷新与待发新词合并为一次首屏读取；读取失败后「刷新选项」重试走最新完整词首屏。
  findSearch().props.onChange({ target: { value: 'G51' } });
  tree = pagedChoice.update();
  findCatalogBtn().props.onClick({ currentTarget: {}, preventDefault() {} });
  pagedChoice.render({ ...pagedProps, disabled: true, catalogBusy: true });
  tree = await pagedChoice.settle();
  failGroupList = true;
  capturedApply([{ ref: h.reference(699), deleted: false, business_code: 'G51N', label: '新建51组', status: 'active', fields: {} }]);
  pagedChoice.render({ ...pagedProps, disabled: false, catalogBusy: false });
  tree = await pagedChoice.settle();
  assert.strictEqual(groupCalls.length, 6, '目录保存与待发新词合成一次首屏读取');
  assert.deepStrictEqual(groupCalls[5], { query: 'G51', page: 1, snapshot_ref: undefined });
  failGroupList = false;
  findSearch().props.onChange({ target: { value: 'G52' } });
  tree = pagedChoice.update();
  h.walk(tree).find(n => n.type === 'button' && h.text(n) === '刷新选项').props.onClick({ currentTarget: {}, preventDefault() {} });
  tree = await pagedChoice.settle();
  assert.strictEqual(groupCalls.length, 7);
  assert.deepStrictEqual(groupCalls[6], { query: 'G52', page: 1, snapshot_ref: undefined });
  pagedChoice.unmount();
} finally {
  h.runtime.setTimeout = origSetTimeout;
  h.runtime.clearTimeout = origClearTimeout;
}
return true;
""")["result"] is True


def test_form_field_cell_choice_and_filter_id_semantics():
    """真实穿透 FieldCell（含 ProcessSourceEditor 待选供应商格）、Choice 单/多选三态及列筛选稳定 ID 契约。"""
    assert run_current_js(r"""
h.runtime.ReactDOM = { createPortal: node => node };
const ResourceControls = h.module('ResourceControls.jsx');
const ProcessSourceEditor = h.module('ProcessSourceEditor.jsx').default;
const BatchTable = h.module('BatchTable.jsx');
const ResourceTableFilter = h.module('ResourceTableFilter.jsx').default;
const ResourceTableFilterModel = h.module('ResourceTableFilterModel.js');
const { createBasisLedger, useWriteBasis } = h.module('shared/session/write-basis.js');
const R = h.runtime.React;

function assertValidUniqueIds(tree, tag) {
  const ids = h.walk(tree).filter(n => n && n.props && n.props.id != null).map(n => n.props.id);
  assert(ids.length > 0 && ids.every(v => typeof v === 'string' && v.length > 0 && !/\s/.test(v)), tag + ': ' + JSON.stringify(ids));
  assert.strictEqual(new Set(ids).size, ids.length, tag + ': duplicate ids ' + JSON.stringify(ids));
}

// 1. 真实 FieldCell（普通输入）：常态 / 报错 / 清错三态均输出同一非空 id，仅报错态附带 aria-invalid 与 aria-describedby。
const fieldCellHost = h.mount(ResourceControls.FieldCell, {
  path: 'operations.op1.setup_hours',
  error: null,
  children: R.createElement('input', { type: 'number', value: '1', onChange() {} }),
});
let tree = fieldCellHost.tree;
assert(tree.type === 'input' && typeof tree.props.id === 'string' && tree.props.id.length > 0, 'FieldCell 常态即注入非空 id');
assert.strictEqual(tree.props['aria-invalid'], undefined);
assert.strictEqual(tree.props['aria-describedby'], undefined);
const stableCellId = tree.props.id;

fieldCellHost.render({
  path: 'operations.op1.setup_hours',
  error: { fields: [{ path: 'operations.op1.setup_hours', message: '换型工时不能为负。' }] },
  children: R.createElement('input', { type: 'number', value: '-1', onChange() {} }),
});
tree = fieldCellHost.tree;
const cellErrInput = h.walk(tree).find(n => n.type === 'input');
const cellErrSpan = h.walk(tree).find(n => n.type === 'span' && n.props.className === 'wb-field-error');
assert.strictEqual(cellErrInput.props.id, stableCellId);
assert.strictEqual(cellErrInput.props['aria-invalid'], true);
assert(cellErrSpan && cellErrSpan.props.id && cellErrInput.props['aria-describedby'] === cellErrSpan.props.id);

fieldCellHost.render({
  path: 'operations.op1.setup_hours',
  error: null,
  children: R.createElement('input', { type: 'number', value: '2', onChange() {} }),
});
tree = fieldCellHost.tree;
assert.strictEqual(tree.props.id, stableCellId);
assert.strictEqual(tree.props['aria-invalid'], undefined);
assert.strictEqual(tree.props['aria-describedby'], undefined);
assert(!h.walk(tree).some(n => n.props && n.props.className === 'wb-field-error'));
fieldCellHost.unmount();

// 2. 真实 ProcessSourceEditor + 真实 FieldCell（A5 回归）：清除外协供应商进入 E.Pending 待选态并保存报错时，
//    外层原生 <span> 稳定承载 id / aria-invalid / aria-describedby，切回自制或选回供应商清错后恢复常态。
const partRef = h.reference(801), opRef = h.reference(802), otRef = h.reference(803), supRef = h.reference(804);
const sourceRead = {
  meta: { snapshot_ref: 's'.repeat(32) },
  data: {
    ref: partRef,
    business_code: 'P-801',
    label: '轴承座',
    write_context: { write_token: 'wt-801', capabilities: {} },
    workflow: { route: { state: 'confirmed' }, source: { state: 'confirmed' }, hours: { state: 'unconfirmed' } },
    supplier_candidates: { [otRef]: [supRef] },
    external_groups: [],
    operations: [{
      ref: opRef, sequence: 10, label: '热处理', status: 'active',
      source: 'external', op_type_ref: otRef, op_type_label: '热处理', op_type_category: 'both',
      supplier_ref: supRef, supplier_label: '华兴热处理', external_group_ref: null,
      confirmation: { source: { state: 'confirmed', confirmed_at: '2026-05-11T08:00:00Z' } },
      issues: [],
    }],
  },
};
const sourceLedger = createBasisLedger();
const sourceCommand = {
  phase: 'idle', busy: false, refreshing: false, unconfirmed: false, error: null, result: null,
  ledger: sourceLedger,
  clearRejection() {},
  async submit() {},
  async replay() {},
};
function SourceEditorHost() {
  const basis = useWriteBasis(sourceLedger, sourceRead);
  return R.createElement(ProcessSourceEditor, {
    basis, command: sourceCommand, guardOwner: 'src-guard', disabled: false, subjectRetired: false,
    onDirty() {}, onOverlay() {}, onResourceCommitted() {}, onReloadPart: async () => null, reloadingPart: false,
  });
}
const sourceMount = h.mount(SourceEditorHost, {});
tree = await sourceMount.settle();
const supplierCellOf = root => {
  const row = h.walk(root).find(n => n.type === 'tr' && n.props['data-process-location'] === opRef);
  return row.children[3];
};
const supplierSpanOf = cell => h.walk(cell).find(n => n.type === 'span' && n.props && n.props.id && n.props.className !== 'wb-field-error');

// 常态（已有供应商）：FieldCell 直接子元素为带稳定 id 的原生 <span>，无错误属性。
let supCell = supplierCellOf(tree);
let supSpan = supplierSpanOf(supCell);
assert.strictEqual(supSpan.type, 'span');
assert(typeof supSpan.props.id === 'string' && supSpan.props.id.length > 0, '供应商格常态有稳定 id');
assert.strictEqual(supSpan.props['aria-invalid'], undefined);
assert.strictEqual(supSpan.props['aria-describedby'], undefined);
const supplierFieldId = supSpan.props.id;

// 清除供应商进入 E.Pending（supplier_choice_required）并点保存触发校验报错。
h.walk(tree).find(n => n.type === 'button' && n.props['aria-label'] === '清除工序 10 供应商').props.onClick({ currentTarget: {}, preventDefault() {} });
tree = await sourceMount.settle();
h.walk(tree).find(n => n.type === 'button' && h.text(n) === '保存归属').props.onClick({ currentTarget: {}, preventDefault() {} });
tree = await sourceMount.settle();
supCell = supplierCellOf(tree);
supSpan = supplierSpanOf(supCell);
const supErrSpan = h.walk(supCell).find(n => n.type === 'span' && n.props.className === 'wb-field-error');
const supPendingPill = h.walk(supSpan).find(n => n.props && n.props['data-process-pending'] === 'supplier_choice_required');
assert.strictEqual(supSpan.type, 'span', '待选态下外层仍为原生 <span>');
assert.strictEqual(supSpan.props.id, supplierFieldId, '报错态保持同一 id');
assert.strictEqual(supSpan.props['aria-invalid'], true, 'A5: 待选供应商报错 DOM 必带 aria-invalid=true');
assert(supErrSpan && supErrSpan.props.id && supSpan.props['aria-describedby'] === supErrSpan.props.id, 'A5: aria-describedby 指向同行错误节点');
assert(supPendingPill, '待选徽标仍保留在原生 <span> 内');

// 清错：打开选商并重新采用供应商后，错误提示与 aria-invalid/aria-describedby 全部清除。
h.serve({
  'GET /api/workbench/v1/entities/supplier': () => h.route.envelope({
    entities: [{ ref: supRef, business_code: 'S-01', label: '华兴热处理', status: 'active', fields: {}, relationships: { op_types: [{ ref: otRef, label: '热处理' }] } }],
    page: { number: 1, pages: 1, total: 1, size: 50 },
  }),
});
h.walk(tree).find(n => n.type === 'button' && n.props['aria-label'] === '选择工序 10 供应商').props.onClick({ currentTarget: {}, preventDefault() {} });
tree = await sourceMount.settle();
h.walk(tree).find(n => n.type === 'button' && n.props['aria-label'] === '采用 华兴热处理').props.onClick({ currentTarget: {}, preventDefault() {} });
tree = await sourceMount.settle();
supCell = supplierCellOf(tree);
supSpan = supplierSpanOf(supCell);
assert.strictEqual(supSpan.props.id, supplierFieldId);
assert.strictEqual(supSpan.props['aria-invalid'], undefined);
assert.strictEqual(supSpan.props['aria-describedby'], undefined);
assert(!h.walk(supCell).some(n => n.props && n.props.className === 'wb-field-error'));
sourceMount.unmount();

// 3. 真实 Choice（单选与多选）：常态 / 报错 / 清错三态下的 id、aria-invalid、aria-describedby 与 label/aria-labelledby。
const refG1 = h.reference(810), refOt1 = h.reference(811), refOt2 = h.reference(812);
h.serve({
  'GET /api/workbench/v1/entities/machine_group': () => h.route.envelope({
    entities: [{ ref: refG1, business_code: 'G1', label: '一组', status: 'active', fields: {} }],
    page: { number: 1, pages: 1, total: 1, size: 50 },
  }),
  'GET /api/workbench/v1/entities/op_type': () => h.route.envelope({
    entities: [
      { ref: refOt1, business_code: 'OT1', label: '车削', status: 'active', fields: { category: 'internal' } },
      { ref: refOt2, business_code: 'OT2', label: '磨削', status: 'active', fields: { category: 'internal' } },
    ],
    page: { number: 1, pages: 1, total: 2, size: 50 },
  }),
});

const singleProps = { field: { key: 'group_ref', label: '设备组', kind: 'machine_group' }, value: '', error: null, onChange() {} };
const singleMount = h.mount(ResourceControls.Choice, singleProps);
tree = await singleMount.settle();
assertValidUniqueIds(tree, 'Choice-single-normal');
let sel = h.walk(tree).find(n => n.type === 'select');
let lbl = h.walk(tree).find(n => n.type === 'label' && n.props.htmlFor === sel.props.id);
assert(sel && typeof sel.props.id === 'string' && sel.props.id.length > 0);
assert(lbl && lbl.props.htmlFor === sel.props.id && sel.props['aria-invalid'] === undefined && sel.props['aria-describedby'] === undefined);
const singleId = sel.props.id;

singleMount.render({ ...singleProps, error: { fields: [{ path: 'relationships.group_ref', message: '请选择设备组。' }] } });
tree = await singleMount.settle();
sel = h.walk(tree).find(n => n.type === 'select');
lbl = h.walk(tree).find(n => n.type === 'label' && n.props.htmlFor === sel.props.id);
let choiceErr = h.walk(tree).find(n => n.type === 'span' && n.props.className === 'wb-field-error');
assert.strictEqual(sel.props.id, singleId);
assert(lbl && lbl.props.htmlFor === sel.props.id, 'B-03: 单选报错态 label.htmlFor 仍精确等于 select.id');
assert.strictEqual(sel.props['aria-invalid'], true);
assert(choiceErr && typeof choiceErr.props.id === 'string' && choiceErr.props.id.length > 0);
assert.strictEqual(sel.props['aria-describedby'], choiceErr.props.id);

singleMount.render({ ...singleProps, error: null });
tree = await singleMount.settle();
sel = h.walk(tree).find(n => n.type === 'select');
lbl = h.walk(tree).find(n => n.type === 'label' && n.props.htmlFor === sel.props.id);
assert.strictEqual(sel.props.id, singleId);
assert(lbl && lbl.props.htmlFor === sel.props.id);
assert.strictEqual(sel.props['aria-invalid'], undefined);
assert.strictEqual(sel.props['aria-describedby'], undefined);
assert(!h.walk(tree).some(n => n.props && n.props.className === 'wb-field-error'));
singleMount.unmount();

const multiProps = { field: { key: 'skill_refs', label: '技能工种', kind: 'op_type', multiple: true }, value: [refOt1], error: null, onChange() {} };
const multiMount = h.mount(ResourceControls.Choice, multiProps);
tree = await multiMount.settle();
assertValidUniqueIds(tree, 'Choice-multi-normal');
const assertMultiChecks = root => {
  const optionLabels = h.walk(root).filter(n => n.type === 'label' && n.props.className && n.props.className.includes('wb-choice-option'));
  assert.strictEqual(optionLabels.length, 2, '多选应渲染 2 个复选框选项');
  return optionLabels.map(node => {
    const input = h.walk(node).find(child => child.type === 'input' && child.props.type === 'checkbox');
    assert(input && typeof input.props.id === 'string' && input.props.id.length > 0, 'B-03: 多选复选框 input 具备非空 id');
    assert.strictEqual(node.props.htmlFor, input.props.id, 'B-03: 多选 label.htmlFor 精确匹配复选框 input.id');
    return input.props.id;
  });
};
let grp = h.walk(tree).find(n => n.type === 'div' && n.props.role === 'group');
let grpTitle = h.walk(tree).find(n => n.type === 'span' && n.props.className === 'wb-field-label');
assert(grp && typeof grp.props.id === 'string' && grp.props.id.length > 0, 'B-03: 多选组 div[role="group"] 具备非空 id');
assert(grpTitle && grpTitle.props.id && grp.props['aria-labelledby'] === grpTitle.props.id);
assert(!h.walk(tree).some(n => n.type === 'label' && n.props.htmlFor === grp.props.id), '多选 Choice 绝不把 label htmlFor 指向 div');
const multiCheckIds = assertMultiChecks(tree);
assert.strictEqual(grp.props['aria-invalid'], undefined);
assert.strictEqual(grp.props['aria-describedby'], undefined);
const multiGroupId = grp.props.id;

multiMount.render({ ...multiProps, error: { fields: [{ path: 'relationships.skill_refs', message: '至少选一项技能。' }] } });
tree = await multiMount.settle();
grp = h.walk(tree).find(n => n.type === 'div' && n.props.role === 'group');
choiceErr = h.walk(tree).find(n => n.type === 'span' && n.props.className === 'wb-field-error');
assert.strictEqual(grp.props.id, multiGroupId);
assert.deepStrictEqual(assertMultiChecks(tree), multiCheckIds);
assert.strictEqual(grp.props['aria-invalid'], true);
assert(choiceErr && typeof choiceErr.props.id === 'string' && choiceErr.props.id.length > 0);
assert.strictEqual(grp.props['aria-describedby'], choiceErr.props.id);

multiMount.render({ ...multiProps, error: null });
tree = await multiMount.settle();
grp = h.walk(tree).find(n => n.type === 'div' && n.props.role === 'group');
assert.strictEqual(grp.props.id, multiGroupId);
assert.deepStrictEqual(assertMultiChecks(tree), multiCheckIds);
assert.strictEqual(grp.props['aria-invalid'], undefined);
assert.strictEqual(grp.props['aria-describedby'], undefined);
assert(!h.walk(tree).some(n => n.props && n.props.className === 'wb-field-error'));
multiMount.unmount();

// 4. 列筛选搜索过滤后稳定 ID 不漂移（B8/B-03 回归）：同时核验 BatchTable.ColumnFilter 与 ResourceTableFilter 的 label.htmlFor 与 input.id。
const checkboxPairsBy = (root, predicate, keyOf) => {
  const pairs = new Map();
  for (const label of h.walk(root).filter(predicate)) {
    const input = h.walk(label).find(child => child.type === 'input' && child.props.type === 'checkbox');
    assert(input && typeof input.props.id === 'string' && input.props.id.length > 0 && !/\s/.test(input.props.id), '列筛选复选框具备有效非空 input.id');
    assert.strictEqual(label.props.htmlFor, input.props.id, '列筛选 label.htmlFor 必等于实际 input.id');
    pairs.set(keyOf(label), { htmlFor: label.props.htmlFor, inputId: input.props.id });
  }
  return pairs;
};
h.serve({
  'POST /api/workbench/v1/entities/batch/facets': () => h.route.envelope({ field: 'status', values: ['pending', 'processing', 'completed'], count: 3 }),
});
const cfMount = h.mount(BatchTable.ColumnFilter, {
  scope: { query: '', status: '', ready_status: '', focus: '', batch_ids: '', column_filters: {} },
  field: 'status',
  onApply() {},
  onClose() {},
});
tree = await cfMount.settle();
assertValidUniqueIds(tree, 'BatchColumnFilter-before');
const cfPairs = root => checkboxPairsBy(root, n => n.type === 'label' && n.props.htmlFor, n => h.text(n));
const beforeBatchIds = cfPairs(tree);
assert.strictEqual(beforeBatchIds.size, 3);
const secondLabel = Array.from(beforeBatchIds.keys())[1];
const secondOriginalPair = beforeBatchIds.get(secondLabel);
assert.ok(beforeBatchIds.has(secondLabel) && secondOriginalPair && secondOriginalPair.inputId);
h.walk(tree).find(n => n.type === 'input' && n.props.type === 'search').props.onChange({ target: { value: secondLabel } });
tree = cfMount.update();
const afterBatchIds = cfPairs(tree);
assert.strictEqual(afterBatchIds.size, 1);
assert.ok(afterBatchIds.has(secondLabel) && afterBatchIds.get(secondLabel).inputId);
assert.deepStrictEqual(afterBatchIds.get(secondLabel), secondOriginalPair, 'B8/B-03: BatchTable.ColumnFilter 过滤后同一列值 htmlFor 与 input.id 均不漂移');
cfMount.unmount();

const facetAll = [
  { key: '10 mm', label: '10 mm', count: 3 },
  { key: '外径 20/碳钢', label: '外径 20/碳钢', count: 5 },
];
h.serve({
  'POST /api/workbench/v1/entities/material/facets': call => {
    const q = (call.body && call.body.query) || '';
    const opts = q ? facetAll.filter(item => item.label.includes(q)) : facetAll;
    return h.route.envelope({ options: opts, page: { number: 1, pages: 1, total: opts.length, size: 100 } });
  },
});
const ownerStub = {
  isConnected: true, disabled: false, scrollLeft: 0, scrollTop: 0, parentElement: null,
  style: { getPropertyValue: () => '', getPropertyPriority: () => '', setProperty() {} },
  closest: () => null, contains: () => false,
  getClientRects: () => [{ width: 10, height: 10 }],
  getBoundingClientRect: () => ({ left: 10, top: 10, bottom: 30, right: 80 }),
};
const rtfMount = h.mount(ResourceTableFilter, {
  column: { key: 'spec', title: '规格' },
  kind: 'material',
  baseScope: {},
  scopeKey: 'k1',
  preparedRule: { rule: ResourceTableFilterModel.ruleSet(null), error: null },
  matchingCount: 8,
  owner: ownerStub,
  onFilter() {},
  onClose() {},
});
tree = await rtfMount.settle();
assertValidUniqueIds(tree, 'ResourceTableFilter-before');
const rtfPairs = root => checkboxPairsBy(root, n => n.type === 'label' && n.props['data-facet-key'], n => n.props['data-facet-key']);
const beforeRtfIds = rtfPairs(tree);
assert.strictEqual(beforeRtfIds.size, 2);
assert.ok(beforeRtfIds.has('外径 20/碳钢') && beforeRtfIds.get('外径 20/碳钢').inputId);
h.walk(tree).find(n => n.type === 'input' && n.props.type === 'text').props.onChange({ target: { value: '碳钢' } });
tree = rtfMount.update();
h.walk(tree).find(n => n.type === 'button' && n.props['aria-label'] === '搜索列值').props.onClick({ currentTarget: {}, preventDefault() {} });
tree = await rtfMount.settle();
assertValidUniqueIds(tree, 'ResourceTableFilter-after');
const afterRtfIds = rtfPairs(tree);
assert.strictEqual(afterRtfIds.size, 1);
assert.ok(afterRtfIds.has('外径 20/碳钢') && afterRtfIds.get('外径 20/碳钢').inputId);
assert.deepStrictEqual(afterRtfIds.get('外径 20/碳钢'), beforeRtfIds.get('外径 20/碳钢'), 'B8/B-03: ResourceTableFilter 搜索后同一 option.key 的 htmlFor 与 input.id 均不漂移且不含空白');
rtfMount.unmount();

return true;
""")["result"] is True
