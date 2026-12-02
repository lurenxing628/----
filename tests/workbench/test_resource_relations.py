"""Relation paging and qualification use one captured set of database facts."""

from datetime import datetime

from flask import Blueprint, Flask, g

from core.infrastructure.transaction import TransactionManager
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
    assert op_type is not None
    path = "/api/workbench/v1/entities/op_type/" + op_type.ref + "/relations"

    def get(status=200, **query):
        response = client.get(path, query_string={"relation": "operators", **query})
        assert response.status_code == status, response.get_json()
        assert response.headers["Cache-Control"] == "no-store"
        return response.get_json()

    def unexpected_reread(*args, **kwargs):
        raise AssertionError("qualification facts were already captured by the relation snapshot")

    monkeypatch.setattr(OperatorQualificationRepository, "read_skill_facts", unexpected_reread)
    sql = []
    conn.set_trace_callback(sql.append)
    first = get(size=2)
    conn.set_trace_callback(None)
    assert sum("WITH selected AS" in statement for statement in sql) == 1
    assert any("COUNT(*) OVER()" in statement for statement in sql)
    assert not any("SELECT COUNT(*)" in statement for statement in sql)
    assert any("ORDER BY selected.operator_id ASC LIMIT 2 OFFSET 0" in statement for statement in sql)
    assert sum("FROM OperatorSkill AS s" in statement for statement in sql) == 1
    assert not any("FROM Operators AS o" in statement for statement in sql)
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
                                   "default_days": 2.0, "status": "active"})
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
        spaced_identity = identities.find_active(kind, spaced)
        plain_identity = identities.find_active(kind, plain)
        assert spaced_identity is not None and plain_identity is not None
        assert by_code[spaced]["ref"] == spaced_identity.ref
        assert by_code[plain]["ref"] == plain_identity.ref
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
    insert_row(conn, "Suppliers", {"supplier_id": "S 1", "name": "supplier-spaced", "default_days": 2.0, "status": "active", "remark": "s1-spc"})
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
                identities.find_active(kind, code),
            )
            for kind, table, key, code in sibling_specs
        }

    siblings_before = capture_siblings()
    g1_spc = identities.find_active("machine_group", "G 1")
    sp1_spc = identities.find_active("shift_profile", "SP 1")
    ot1_spc = identities.find_active("op_type", "OT 1")
    ot_int_spc = identities.find_active("op_type", "OT INT")
    ot_ext_spc = identities.find_active("op_type", "OT EXT")
    m1_spc = identities.find_active("machine", "M 1")
    o1_spc = identities.find_active("operator", "O 1")
    s1_spc = identities.find_active("supplier", "S 1")
    assert (
        g1_spc is not None
        and sp1_spc is not None
        and ot1_spc is not None
        and ot_int_spc is not None
        and ot_ext_spc is not None
        and m1_spc is not None
        and o1_spc is not None
        and s1_spc is not None
    )

    def execute_by_ref(kind, ref, action, payload):
        reader = WorkbenchResourceQueryService(conn, kind)
        normalized = reader.domain.normalize_input(action, payload)
        with TransactionManager(conn).transaction():
            preparation = reader.preparation_for(action, normalized, ref=ref)
            identity = preparation.identity(kind, ref)
            checked = preparation.state(kind, preparation.current(kind, identity).entity_key)
            change = reader.domain.prepare(action, normalized, checked, preparation)
            outcome = reader.domain.apply_prepared(change)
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
    s1_row = dict(conn.execute("SELECT name, default_days, status, remark FROM Suppliers WHERE supplier_id='S 1'").fetchone())
    assert s1_row == {"name": "supplier-spaced-v2", "default_days": 5.5, "status": "inactive", "remark": "s1-spc-v2"}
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
        assert identities.find_active(kind, code) is None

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
        assert supplier is not None
        normalized = reader.domain.normalize_input("update", payload)
        with TransactionManager(conn).transaction():
            preparation = reader.preparation_for("update", normalized, ref=supplier.ref)
            checked = preparation.state("supplier", preparation.current("supplier", supplier).entity_key)
            return reader.domain.apply_prepared(reader.domain.prepare("update", normalized, checked, preparation)).result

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
    assert conn.execute("SELECT default_days FROM Suppliers WHERE supplier_id='S1'").fetchone()[0] == 8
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
