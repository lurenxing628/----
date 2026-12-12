"""设备详情反向维护可操作人员，以及人员详情矩阵的全量候选设备。

两端写的是同一张授权表、走同一份差异：设备侧提交整份人员清单，列出的人保留原属性或按普通、非主操新增，
没列出的现有授权解除；面板读取与写票同出一次读取，看不到的授权不会被顺手删掉。
"""

from datetime import datetime

from flask import Blueprint, Flask, g

from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.resource_entity_support import identity_for, resource_database  # noqa: F401
from web.routes.workbench.operator_machine_permissions import register_operator_machine_routes
from web.routes.workbench.resources import register_resource_routes
from web.runtime_host import install_wall_clock

ENTITIES = "/api/workbench/v1/entities/"


def _client(conn):
    app = Flask(__name__)
    install_wall_clock(app, datetime.now)
    app.config.update(TESTING=True, SECRET_KEY="machine-operator-permissions")
    bp = Blueprint("machine_operator_permissions", __name__)
    register_resource_routes(bp)
    register_operator_machine_routes(bp)
    app.register_blueprint(bp)

    @app.before_request
    def isolated_connection():
        g.db = conn

    return app.test_client()


def _operators(conn):
    """M1 能做 OT1。O2 会做 OT1 未授权；O3 只会 OT2 未授权；O4 只会 OT2 却已授权；O5 请假但已授权；O6 没登记技能。"""
    for code, status in (("O2", "active"), ("O3", "active"), ("O4", "active"), ("O5", "inactive"), ("O6", "active")):
        insert_row(conn, "Operators", {"operator_id": code, "name": "人员" + code, "status": status})
    insert_row(conn, "WorkbenchOperatorProfiles", {"operator_id": "O5", "skills_declared": 1, "inactive_reason": "leave"})
    for code, skill in (("O2", "OT1"), ("O3", "OT2"), ("O4", "OT2"), ("O5", "OT1")):
        insert_row(conn, "OperatorSkill", {"operator_id": code, "op_type_id": skill})
    for code, level in (("O4", "beginner"), ("O5", "normal")):
        insert_row(conn, "OperatorMachine", {"operator_id": code, "machine_id": "M1", "skill_level": level,
                                             "is_primary": "no"})
    conn.commit()


def _links(conn):
    return [tuple(row) for row in conn.execute(
        "SELECT operator_id,skill_level,is_primary FROM OperatorMachine WHERE machine_id='M1' ORDER BY operator_id")]


def _ref(conn, code):
    return identity_for(conn, "operator", code).ref


def _panel(client, machine):
    response = client.get(ENTITIES + "machine/" + machine.ref + "/operator-permissions")
    assert response.status_code == 200, response.get_json()
    return response.get_json()["data"]


def _preview(client, machine, token, refs):
    return client.post(ENTITIES + "machine/" + machine.ref + "/operator-permissions/preview",
                       json={"write_token": token, "operator_refs": refs})


def _confirm(client, machine, preview, key):
    return client.post(ENTITIES + "machine/" + machine.ref + "/operator-permissions/confirm", json={
        "request_key": key, "write_token": preview["write_context"]["write_token"],
        "input": {"preview_ref": preview["preview_ref"]}})


def _stale(response):
    return response.status_code == 409 and response.get_json()["error"]["code"] == "stale_write"


def test_machine_panel_lists_every_current_authorization_and_only_active_qualified_candidates(resource_conn):
    conn = resource_conn
    _operators(conn)
    panel = _panel(_client(conn), identity_for(conn, "machine", "M1"))
    assert [(row["business_code"], row["status"], row["qualified"], row["authorization"]) for row in panel["operators"]] == [
        ("O1", "active", True, {"skill_level": "expert", "is_primary": "yes"}),
        ("O2", "active", True, None),
        ("O4", "active", False, {"skill_level": "beginner", "is_primary": "no"}),
        ("O5", "leave", True, {"skill_level": "normal", "is_primary": "no"}),
        ("O6", "active", True, None),
    ]
    assert panel["write_context"]["capabilities"] == {"machine.operator_permissions": True}


def test_machine_full_list_keeps_attributes_adds_defaults_and_only_expires_changed_operator_tickets(resource_conn):
    conn = resource_conn
    _operators(conn)
    client, machine = _client(conn), identity_for(conn, "machine", "M1")
    # 先打开 O1（只保留、不改动）与 O4（会被解除）的人员详情，拿到各自的人员详情票。
    tokens = {code: client.get(ENTITIES + "operator/" + _ref(conn, code)).get_json()["data"]["write_context"]["write_token"]
              for code in ("O1", "O4")}
    panel = _panel(client, machine)
    keep_and_add = [_ref(conn, code) for code in ("O1", "O2", "O5", "EMPTY")]
    response = _preview(client, machine, panel["write_context"]["write_token"], keep_and_add)
    assert response.status_code == 200, response.get_json()
    preview = response.get_json()["data"]
    assert {row["business_code"]: (row["result"], row["before"], row["after"]) for row in preview["rows"]} == {
        "O1": ("unchanged", {"skill_level": "expert", "is_primary": "yes"}, {"skill_level": "expert", "is_primary": "yes"}),
        "O2": ("new", None, {"skill_level": "normal", "is_primary": "no"}),
        "O4": ("delete", {"skill_level": "beginner", "is_primary": "no"}, None),
        "O5": ("unchanged", {"skill_level": "normal", "is_primary": "no"}, {"skill_level": "normal", "is_primary": "no"}),
        # 写入不核停用与技能（与人员侧、文件一致）：面板不把停用的人列成候选，接口照样接受。
        "EMPTY": ("new", None, {"skill_level": "normal", "is_primary": "no"}),
    }
    assert preview["summary"] == {"new": 2, "update": 0, "unchanged": 2, "delete": 1, "rejected": 0}
    confirmed = _confirm(client, machine, preview, "machine-operators-0001")
    assert confirmed.status_code == 200 and confirmed.get_json()["result"] == "committed", confirmed.get_json()
    assert confirmed.get_json()["data"]["changed_count"] == 3
    assert _links(conn) == [("EMPTY", "normal", "no"), ("O1", "expert", "yes"), ("O2", "normal", "no"),
                            ("O5", "normal", "no")]
    # 只有真正被改的人的人员详情票过期：O1 的授权没动，旧票照常预检；O4 被解除，旧票过期。
    permissions = [{"machine_ref": machine.ref, "skill_level": "expert", "is_primary": "yes"}]
    o1 = client.post(ENTITIES + "operator/" + _ref(conn, "O1") + "/machine-permissions/preview",
                     json={"write_token": tokens["O1"], "machine_permissions": permissions})
    assert o1.status_code == 200, o1.get_json()
    o4 = client.post(ENTITIES + "operator/" + _ref(conn, "O4") + "/machine-permissions/preview",
                     json={"write_token": tokens["O4"], "machine_permissions": []})
    assert _stale(o4)


def test_machine_panel_ticket_expires_when_the_machine_gains_an_authorization_it_did_not_show(resource_conn):
    """面板读到 O1、O4、O5 后，O2 从人员详情拿到 M1：旧面板票按看到的清单预检会删掉 O2，必须过期；
    预检后再有人改动这台设备的授权，确认也过期。两次都一行不写。"""
    conn = resource_conn
    _operators(conn)
    client, machine = _client(conn), identity_for(conn, "machine", "M1")
    panel = _panel(client, machine)
    seen = [row["operator_ref"] for row in panel["operators"] if row["authorization"] is not None]
    o2 = _ref(conn, "O2")
    detail = client.get(ENTITIES + "operator/" + o2).get_json()["data"]
    added = client.post(ENTITIES + "operator/" + o2 + "/machine-permissions/preview", json={
        "write_token": detail["write_context"]["write_token"],
        "machine_permissions": [{"machine_ref": machine.ref, "skill_level": "expert", "is_primary": "yes"}]})
    assert added.status_code == 200, added.get_json()
    response = client.post(ENTITIES + "operator/" + o2 + "/machine-permissions/confirm", json={
        "request_key": "operator-adds-m1-0001", "write_token": added.get_json()["data"]["write_context"]["write_token"],
        "input": {"preview_ref": added.get_json()["data"]["preview_ref"]}})
    assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()
    assert _stale(_preview(client, machine, panel["write_context"]["write_token"], seen))
    assert ("O2", "expert", "yes") in _links(conn)

    panel = _panel(client, machine)
    response = _preview(client, machine, panel["write_context"]["write_token"],
                        [row["operator_ref"] for row in panel["operators"] if row["authorization"] is not None])
    assert response.status_code == 200, response.get_json()
    conn.execute("UPDATE OperatorMachine SET is_primary='yes' WHERE operator_id='O4' AND machine_id='M1'")
    conn.commit()
    before = _links(conn)
    assert _stale(_confirm(client, machine, response.get_json()["data"], "machine-operators-stale-0001"))
    assert _links(conn) == before


def test_operator_matrix_choices_return_every_machine_with_its_work_types_in_one_read(resource_conn):
    """候选设备不分页：超过列表每页 200 台的上限也一次给全；多工种设备带全部工种，没登记工种的设备工种为空。
    每台另标这个人在它上面的授权算不算数：O1 只会 OT1，未登记技能的人对每台都算。"""
    conn = resource_conn
    for number in range(205):
        code = f"X{number:03d}"
        insert_row(conn, "Machines", {"machine_id": code, "name": f"设备{number:03d}"})
        if number % 3 == 0:
            insert_row(conn, "MachineOpTypes", {"machine_id": code, "op_type_id": "OT1"})
        if number % 3 != 2:
            insert_row(conn, "MachineOpTypes", {"machine_id": code, "op_type_id": "OT2"})
    insert_row(conn, "Operators", {"operator_id": "FREE", "name": "未登记技能", "status": "active"})
    conn.commit()
    client = _client(conn)
    response = client.get(ENTITIES + "operator/" + _ref(conn, "O1") + "/machine-permissions/choices")
    assert response.status_code == 200, response.get_json()
    data = response.get_json()["data"]
    types = {row["business_code"]: row["ref"] for row in data["op_types"]}
    assert list(types) == ["OT1", "OT2"]
    machines = {row["business_code"]: row for row in data["machines"]}
    assert len(machines) == 206 and list(machines) == sorted(machines)
    assert machines["X000"]["op_type_refs"] == [types["OT1"], types["OT2"]] and machines["X000"]["qualified"] is True
    assert machines["X001"]["op_type_refs"] == [types["OT2"]] and machines["X001"]["qualified"] is False
    assert machines["X002"]["op_type_refs"] == [] and machines["X002"]["qualified"] is False
    assert (machines["M1"]["status"], machines["M1"]["machine_ref"]) == ("maintain", identity_for(conn, "machine", "M1").ref)
    free = client.get(ENTITIES + "operator/" + _ref(conn, "FREE") + "/machine-permissions/choices").get_json()["data"]
    assert all(row["qualified"] for row in free["machines"])


def test_frontend_permission_matrix_machine_reverse_and_relation_delete_summary():
    """前端契约回归：B1 人员工种分组矩阵、B2 设备反向勾选与三方合并、B3 关系表导入删除计数与提示。"""
    from tests.workbench.test_workbench_editor_lifecycle_contract import _SANDBOX_PREAMBLE, _run_node

    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // B1: 人员详情工种分组授权矩阵（多工种共享勾选无重复、未登记工种单列、筛选后操作不误删隐藏授权）。
        {
          const opRef = ref(301), m1 = ref(311), m2 = ref(312), m3 = ref(313), t1 = ref(321), t2 = ref(322);
          const previews = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const opEntity = {
            ref: opRef, business_code: 'O1', label: '张三',
            write_context: { write_token: tok('a'), capabilities: { 'operator.update': true }, blocked_reasons: [] },
            relationships: { machine_permissions: [{ machine_ref: m3, business_code: 'M3', label: '无工种机', skill_level: 'expert', is_primary: 'yes' }] },
          };
          const apiMock = {
            machinePermissionChoices: async () => ({
              operator_ref: opRef,
              op_types: [{ ref: t1, business_code: 'OT1', label: '车削' }, { ref: t2, business_code: 'OT2', label: '铣削' }],
              machines: [
                { machine_ref: m1, business_code: 'M1', label: '复合机', status: 'active', op_type_refs: [t1, t2], qualified: true },
                { machine_ref: m2, business_code: 'M2', label: '铣床', status: 'maintain', op_type_refs: [t2], qualified: false },
                { machine_ref: m3, business_code: 'M3', label: '无工种机', status: 'active', op_type_refs: [], qualified: false },
              ],
            }),
            machinePermissionsPreview: async (_ref, body) => {
              previews.push(body.machine_permissions);
              return {
                preview_ref: tok('p'),
                rows: [
                  { entity_ref: m1, business_code: 'M1', label: '复合机', result: 'new', changes: {} },
                  { entity_ref: m2, business_code: 'M2', label: '铣床', result: 'new', changes: {} },
                  { entity_ref: m3, business_code: 'M3', label: '无工种机', result: 'update', changes: { skill_level: { before: 'expert', after: 'normal' } } },
                ],
                write_context: { write_token: tok('q'), capabilities: { 'operator.machine_permissions': true }, blocked_reasons: [] },
              };
            },
            command: async () => ({ ok: true, result: 'committed', receipt_ref: tok('r'), data: {} }),
          };
          let b1Key = 0;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++b1Key).toString(16).padStart(48, '0') },
            'resource-contract.js': { blocked: () => '', stale: () => false },
            'resource-api.js': { forNamespace: () => apiMock },
            'ResourceControls.jsx': Object.assign(controlsStub(R), {
              Status: ({ entity }) => R.createElement('span', { 'data-status': entity.status }, entity.status),
            }),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'b1-g', confirmLeave: async () => true },
            'WorkbenchTerms.js': { skill_levels: { beginner: '初级', normal: '普通', expert: '熟练' }, primary_machine: { no: '否', yes: '是' }, refresh_latest: '刷新最新资料' },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'shared/session/query.js',
            'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'OperatorMachinePermissions.jsx']);
          const { useCommand } = getMod('shared/session/command-session.js');
          const { OperatorMachinePermissions } = getMod('OperatorMachinePermissions.jsx');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const first = { meta: { source: 'production' }, data: opEntity };
          function Host() {
            const cmd = useCommand(apiMock);
            const basis = useWriteBasis(cmd.ledger, first);
            return R.createElement(OperatorMachinePermissions, { basis, command: cmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {} }, Feedback: () => null });
          }
          const m = sb.mount(R.createElement(Host));
          await sb.turns(4);
          // 多工种设备 M1 在「车削」和「铣削」两组里都出现，未登记工种的 M3 单列一组。
          const m1Checks = () => sb.document.findAll(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '可操作 M1');
          assert.equal(m1Checks().length, 2, '多工种设备 M1 应出现在两个工种组中');
          assert(sb.document.body.textContent.includes('未登记工种的设备'), '无工种设备单列分组');
          // 勾选其中一个 M1，两组复选框同步变选中；再全选铣削组，不会重复提交 M1。
          sb.change(m1Checks()[0], '', true);
          await sb.turns(2);
          assert(m1Checks().every(n => n.checked === true), '多工种设备勾选按设备身份共享');
          const groupBtns = sb.document.findAll(n => n.tagName === 'BUTTON' && n.textContent === '全选本组显示的设备');
          assert.equal(groupBtns.length, 1, '车削组仅 M1 已满，只剩铣削组未全选');
          sb.click(groupBtns[0]);
          await sb.turns(2);
          // 筛选只看 M2 并取消本组显示，不应误删被筛掉的 M1 和 M3。
          const filterInput = sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '筛选设备');
          sb.change(filterInput, 'M2');
          await sb.turns(2);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '取消本组显示的设备'));
          await sb.turns(2);
          sb.change(filterInput, '');
          await sb.turns(2);
          sb.change(sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '技能等级 M3'), 'normal');
          await sb.turns(2);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预览变更'));
          await sb.turns(3);
          assert.equal(previews.length, 1);
          const sentRefs = previews[0].map(r => r.machine_ref).sort();
          sameJson(sentRefs, [m1, m3].sort(), '筛选后取消 M2 不误删 M1/M3，且多工种 M1 无重复');
          assert(sb.document.body.textContent.includes('熟练 → 普通'), '预检变更明细按统一 {before,after} 展示');
          m.unmount();
        }

        // B2: 设备详情反向勾选人员（保留停用/不匹配人员、筛选不误删隐藏授权、刷新三方合并绝不复活远端解除）。
        {
          const mRef = ref(401), o1 = ref(411), o2 = ref(412), o4 = ref(414), o5 = ref(415), o6 = ref(416);
          let panelRead = 0;
          const previews = [], submits = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const panel1 = {
            meta: { source: 'production' },
            data: {
              entity_ref: mRef,
              write_context: { write_token: tok('1'), capabilities: { 'machine.operator_permissions': true }, blocked_reasons: [] },
              operators: [
                { operator_ref: o1, business_code: 'O1', label: '在岗老手', status: 'active', qualified: true, authorization: { skill_level: 'expert', is_primary: 'yes' } },
                { operator_ref: o2, business_code: 'O2', label: '在岗候选', status: 'active', qualified: true, authorization: null },
                { operator_ref: o4, business_code: 'O4', label: '不匹配已授权', status: 'active', qualified: false, authorization: { skill_level: 'beginner', is_primary: 'no' } },
                { operator_ref: o5, business_code: 'O5', label: '请假已授权', status: 'leave', qualified: true, authorization: { skill_level: 'normal', is_primary: 'no' } },
              ],
            },
          };
          // 远端变化：O4 已被解除，O6 新获得授权。
          const panel2 = {
            meta: { source: 'production' },
            data: {
              entity_ref: mRef,
              write_context: { write_token: tok('2'), capabilities: { 'machine.operator_permissions': true }, blocked_reasons: [] },
              operators: [
                { operator_ref: o1, business_code: 'O1', label: '在岗老手', status: 'active', qualified: true, authorization: { skill_level: 'expert', is_primary: 'yes' } },
                { operator_ref: o2, business_code: 'O2', label: '在岗候选', status: 'active', qualified: true, authorization: null },
                { operator_ref: o5, business_code: 'O5', label: '请假已授权', status: 'leave', qualified: true, authorization: { skill_level: 'normal', is_primary: 'no' } },
                { operator_ref: o6, business_code: 'O6', label: '远端新授权', status: 'active', qualified: true, authorization: { skill_level: 'normal', is_primary: 'no' } },
              ],
            },
          };
          const apiMock = {
            operatorPermissions: async () => {
              panelRead += 1;
              return sb.arrive(JSON.parse(JSON.stringify(panelRead === 1 ? panel1 : panel2)));
            },
            operatorPermissionsPreview: async (_ref, body) => {
              previews.push(body);
              if (previews.length === 1) throw Object.assign(new Error('设备授权已变化'), { status: 409, code: 'stale_write', confirmedUncommitted: true });
              return {
                preview_ref: tok('p'),
                rows: [
                  { entity_ref: o2, business_code: 'O2', label: '在岗候选', result: 'new', changes: {} },
                ],
                write_context: { write_token: tok('c'), capabilities: { 'machine.operator_permissions': true }, blocked_reasons: [] },
              };
            },
            command: async (kind, action, r, body) => {
              submits.push({ kind, action, ref: r, preview_ref: body.input.preview_ref });
              return { ok: true, result: 'committed', receipt_ref: tok('r'), data: { entity_ref: mRef } };
            },
          };
          let keySeq = 0;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            'resource-contract.js': { blocked: () => '', stale: err => Boolean(err && err.code === 'stale_write') },
            'resource-api.js': { forNamespace: () => apiMock },
            'ResourceControls.jsx': Object.assign(controlsStub(R), {
              Status: ({ entity }) => R.createElement('span', { 'data-status': entity.status }, entity.status),
            }),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'b2-g', confirmLeave: async () => true },
            'WorkbenchTerms.js': { skill_levels: { beginner: '初级', normal: '普通', expert: '熟练' }, primary_machine: { no: '否', yes: '是' }, refresh_latest: '刷新最新资料' },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/network/read-arrival.js', 'shared/session/command-session.js',
            'shared/session/query.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js',
            'shared/session/write-basis.js', 'OperatorMachinePermissions.jsx']);
          const { useCommand } = getMod('shared/session/command-session.js');
          const { MachineOperatorPermissions } = getMod('OperatorMachinePermissions.jsx');
          function Host() {
            const command = useCommand(apiMock);
            return R.createElement(MachineOperatorPermissions, {
              entity: { ref: mRef, business_code: 'M1', label: '主车床' },
              command, onClose() {}, settlement: { loading: false, done: true, error: null, retry() {} }, Feedback: () => null,
            });
          }
          const m = sb.mount(R.createElement(Host));
          await sb.turns(6);
          const bodyText = sb.document.body.textContent;
          assert(bodyText.includes('当前已授权人员') && bodyText.includes('可新增的在岗合格人员'), '分区展示现有授权与新增候选');
          assert(bodyText.includes('熟练 · 主操') && bodyText.includes('工种资格不匹配'), '展示原有属性与不匹配标注');
          assert(sb.document.find(n => n.attributes && n.attributes['data-status'] === 'leave'), '请假人员保留状态标注');
          // 筛选仅显示 O2 并勾选 O2：被筛掉的 O1/O4/O5 必须全数保留在整份清单里。
          sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '筛选人员'), 'O2');
          await sb.turns(2);
          sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '可操作人员 O2'), '', true);
          await sb.turns(2);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预览变更'));
          await sb.turns(4);
          sameJson(previews[0].operator_refs, [o1, o2, o4, o5].sort(), '筛选勾选 O2 时未显示的 O1/O4/O5 绝不丢失');
          // 首次预检 409 过期 → 刷新 → 采用三方合并：远端已解除的 O4 绝不复活，远端新授权的 O6 保留，本地新勾的 O2 保留。
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns(4);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料并保留编辑'));
          await sb.turns(3);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预览变更'));
          await sb.turns(4);
          sameJson(previews[1].operator_refs, [o1, o2, o5, o6].sort(), '采用后保留远端新授权 O6 与本地新勾 O2，且绝不复活已解除的 O4');
          assert.equal(previews[1].write_token, tok('2'), '新预检使用刷新后的写票');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认保存人员关联'));
          await sb.turns(4);
          sameJson(submits, [{ kind: 'machine', action: 'operator_permissions', ref: mRef, preview_ref: tok('p') }]);
          m.unmount();
        }

        // B3: 关系表导入预检汇总显示删除计数，普通物料导入仍不显示删除计数，只读提示更新为人员或设备详情。
        {
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { types: {}, saveBlob() {} },
            'resource-contract.js': { own: (o, k) => Object.prototype.hasOwnProperty.call(o, k), fieldValue: (_k, _f, v) => String(v) },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchTerms.js': { skill_levels: { normal: '普通' }, primary_machine: { no: '否', yes: '是' } },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'ResourceMaterialContract.js', 'RelationFileContract.js', 'ResourceMaterialPreview.jsx']);
          const RelationFile = getMod('RelationFileContract.js').default;
          const MaterialContract = getMod('ResourceMaterialContract.js').default;
          const { ResourceMaterialPreview } = getMod('ResourceMaterialPreview.jsx');
          const relContract = RelationFile.create('operator_machine');
          assert(relContract.importHint.includes('删除'), '关系文件导入说明同步“操作=删除”');
          const relData = {
            preview_ref: tok('r'),
            columns: [{ key: 'operator_code', label: '工号' }, { key: 'machine_code', label: '设备编号' }],
            summary: { new: 1, update: 0, unchanged: 0, delete: 2, rejected: 0 },
            rows: [{ row: 2, business_code: 'O1 / M2', action: 'delete', result: 'delete', before: { operator_code: 'O1', machine_code: 'M2' },
              after: null, changes: {}, errors: [], notes: [], requires_confirmation: false, reference_count: 1, reference_fields: [] }],
          };
          const m1 = sb.mount(R.createElement(ResourceMaterialPreview, { data: relData, mode: 'import', contract: relContract, label: '可操作设备' }));
          const relSummary = sb.document.find(n => n.className === 'rm-summary').textContent;
          assert(relSummary.includes('删除 2'), '关系表导入汇总必须显示删除计数');
          assert(sb.document.body.textContent.includes('删除后不再存在'), '删除行显示删除后不再存在');
          m1.unmount();
          const matData = {
            preview_ref: tok('m'),
            columns: [{ key: 'machine_authorizations', label: '原设备授权' }],
            summary: { new: 1, update: 0, unchanged: 0, delete: 0, rejected: 0 },
            rows: [{ row: 2, business_code: 'O1', action: 'create', result: 'new', before: null, after: {}, changes: {},
              errors: [], notes: [], requires_confirmation: false, reference_count: 0, reference_fields: ['machine_authorizations'] }],
          };
          const m2 = sb.mount(R.createElement(ResourceMaterialPreview, { data: matData, mode: 'import', contract: MaterialContract, label: '人员' }));
          const matSummary = sb.document.find(n => n.className === 'rm-summary').textContent;
          assert(!matSummary.includes('删除'), '普通导入无删除能力时不显示多余删除计数');
          assert(sb.document.body.textContent.includes('设备权限需在人员或设备详情设置。'), '只读提示同步人员或设备详情');
          m2.unmount();
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_frontend_permission_matrix_recheck_keeps_device_attribute_draft():
    """人员矩阵按设备保留属性草稿，勾选只决定提交哪些关系：撤勾再勾回、组内取消再全选、表格解除后从另一工种组勾回，
    都送出原有或本轮刚改的技能等级与主操；只有真正新增的设备才按普通、非主操送出。"""
    from tests.workbench.test_workbench_editor_lifecycle_contract import _SANDBOX_PREAMBLE, _run_node

    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        const opRef = ref(501), m1 = ref(511), m2 = ref(512), m3 = ref(513), t1 = ref(521), t2 = ref(522);
        const previews = [];
        const sb = createSandbox({});
        const R = sb.ctx.React;
        const opEntity = {
          ref: opRef, business_code: 'O1', label: '张三',
          write_context: { write_token: tok('a'), capabilities: { 'operator.update': true }, blocked_reasons: [] },
          relationships: { machine_permissions: [
            { machine_ref: m1, business_code: 'M1', label: '复合机', skill_level: 'expert', is_primary: 'yes' },
            { machine_ref: m3, business_code: 'M3', label: '无工种机', skill_level: 'beginner', is_primary: 'no' },
          ] },
        };
        const apiMock = {
          machinePermissionChoices: async () => ({
            operator_ref: opRef,
            op_types: [{ ref: t1, business_code: 'OT1', label: '车削' }, { ref: t2, business_code: 'OT2', label: '铣削' }],
            machines: [
              { machine_ref: m1, business_code: 'M1', label: '复合机', status: 'active', op_type_refs: [t1, t2], qualified: true },
              { machine_ref: m2, business_code: 'M2', label: '铣床', status: 'active', op_type_refs: [t2], qualified: true },
              { machine_ref: m3, business_code: 'M3', label: '无工种机', status: 'active', op_type_refs: [], qualified: false },
            ],
          }),
          machinePermissionsPreview: async (_ref, body) => {
            previews.push(body.machine_permissions);
            return { preview_ref: tok('p'), rows: [], write_context: { write_token: tok('q'), capabilities: { 'operator.machine_permissions': true }, blocked_reasons: [] } };
          },
          command: async () => ({ ok: true, result: 'committed', receipt_ref: tok('r'), data: {} }),
        };
        let keySeq = 0;
        sb.ctx.__wbStubs = {
          'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
          'resource-contract.js': { blocked: () => '', stale: () => false },
          'resource-api.js': { forNamespace: () => apiMock },
          'ResourceControls.jsx': controlsStub(R),
          'WorkbenchGuards.js': { useDirtyGuard: () => 'r4-g', confirmLeave: async () => true },
          'WorkbenchTerms.js': { skill_levels: { beginner: '初级', normal: '普通', expert: '熟练' }, primary_machine: { no: '否', yes: '是' }, refresh_latest: '刷新最新资料' },
        };
        const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'shared/session/query.js',
          'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'OperatorMachinePermissions.jsx']);
        const { useCommand } = getMod('shared/session/command-session.js');
        const { OperatorMachinePermissions } = getMod('OperatorMachinePermissions.jsx');
        const { useWriteBasis } = getMod('shared/session/write-basis.js');
        const first = { meta: { source: 'production' }, data: opEntity };
        function Host() {
          const cmd = useCommand(apiMock);
          const basis = useWriteBasis(cmd.ledger, first);
          return R.createElement(OperatorMachinePermissions, { basis, command: cmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {} }, Feedback: () => null });
        }
        const m = sb.mount(R.createElement(Host));
        await sb.turns(4);
        const group = label => sb.document.find(n => n.tagName === 'FIELDSET' && n.textContent.startsWith(label));
        const check = (label, code) => group(label).find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '可操作 ' + code);
        const groupButton = label => group(label).find(n => n.tagName === 'BUTTON');
        const unlink = code => sb.document.find(n => n.tagName === 'TR' && n.textContent.startsWith(code + ' ·')).find(n => n.tagName === 'BUTTON');
        // 1. 熟练、主操的 M1：在车削组撤勾再勾回。
        sb.change(check('车削', 'M1'), '', false); await sb.turns(2);
        sb.change(check('车削', 'M1'), '', true); await sb.turns(2);
        // 2. 表格里解除 M1，再从铣削组勾回。
        sb.click(unlink('M1')); await sb.turns(2);
        assert(!check('铣削', 'M1').checked, '解除关联后 M1 不再勾选');
        sb.change(check('铣削', 'M1'), '', true); await sb.turns(2);
        // 3. 先把 M3 改成熟练，再在它所在组取消本组、重新全选。
        sb.change(sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '技能等级 M3'), 'expert'); await sb.turns(2);
        sb.click(groupButton('未登记工种的设备')); await sb.turns(2);
        assert(!check('未登记工种的设备', 'M3').checked, '组内取消后 M3 不再勾选');
        sb.click(groupButton('未登记工种的设备')); await sb.turns(2);
        // 4. 真正新增的 M2 按普通、非主操。
        sb.change(check('铣削', 'M2'), '', true); await sb.turns(2);
        sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预览变更'));
        await sb.turns(3);
        assert.equal(previews.length, 1);
        sameJson(previews[0].slice().sort((a, b) => a.machine_ref < b.machine_ref ? -1 : 1), [
          { machine_ref: m1, skill_level: 'expert', is_primary: 'yes' },
          { machine_ref: m2, skill_level: 'normal', is_primary: 'no' },
          { machine_ref: m3, skill_level: 'expert', is_primary: 'no' },
        ], '撤勾再勾回保留原属性与本轮编辑，只有新设备按普通、非主操');
        m.unmount();
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True
