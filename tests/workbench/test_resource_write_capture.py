"""Resource commands capture their targets and relations without whole-table reads."""

import pytest

from core.errors import BusinessError
from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_query import ResourcePageRequest
from core.services.workbench.resource.operator_machine_permissions import WorkbenchOperatorMachinePermissions
from core.services.workbench.resource.queries import WorkbenchResourceQueryService
from data.repositories.base_repo import BaseRepository
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.resource_entity_support import (
    WRITE_NOW,
    identity_for,
    resource_database,  # noqa: F401
)


def test_single_update_reads_a_bounded_number_of_rows_and_keeps_name_uniqueness(resource_conn, monkeypatch):
    conn = resource_conn
    conn.executemany("INSERT INTO Machines(machine_id,name) VALUES(?,?)", [(f"UNRELATED-{i}", f"machine {i}") for i in range(401)])
    conn.executemany("INSERT INTO Operators(operator_id,name) VALUES(?,?)", [(f"UNRELATED-{i}", f"operator {i}") for i in range(401)])
    conn.commit()
    identity = identity_for(conn, "machine")
    reader = WorkbenchResourceQueryService(conn, "machine")
    normalized = reader.domain.normalize_input("update", {"label": "changed"})
    reads, original = [], BaseRepository.fetchall

    def captured(repo, sql, params=None):
        rows = original(repo, sql, params)
        reads.append((sql, len(rows)))
        return rows

    monkeypatch.setattr(BaseRepository, "fetchall", captured)
    with TransactionManager(conn).transaction():
        preparation = reader.preparation_for("update", normalized, ref=identity.ref)
        checked = preparation.state("machine", preparation.current("machine", identity).entity_key)
        outcome = reader.domain.apply_prepared(reader.domain.prepare("update", normalized, checked, preparation), now=WRITE_NOW)
    assert outcome.result == "committed"
    assert sum(amount for _sql, amount in reads) < 20
    assert not any("FROM Operators" in sql for sql, _amount in reads)
    assert not any("FROM Machines ORDER BY" in sql or "kind IN (" in sql for sql, _amount in reads)
    reads.clear()
    single_reads = []
    orig_fetchone = BaseRepository.fetchone

    def captured_one(repo, sql, params=None):
        row = orig_fetchone(repo, sql, params)
        single_reads.append(sql)
        return row

    monkeypatch.setattr(BaseRepository, "fetchone", captured_one)
    with reader.read_snapshot(capture_fingerprint=False) as scope:
        assert scope.detail(identity.ref).identity.entity_key == identity.entity_key
    assert sum("FROM WorkbenchEntityRefs AS refs CROSS JOIN Machines AS source" in sql for sql in single_reads) == 1
    assert not any("FROM WorkbenchEntityRefs WHERE active=1 AND ref IN (" in sql for sql, _amount in reads)
    assert not any("SELECT * FROM Machines WHERE" in sql for sql, _amount in reads)
    with TransactionManager(conn).transaction(), pytest.raises(BusinessError):
        reader = WorkbenchResourceQueryService(conn, "op_type")
        identity = identity_for(conn, "op_type")
        normalized = reader.domain.normalize_input("update", {"label": "OT2"})
        preparation = reader.preparation_for("update", normalized, ref=identity.ref)
        checked = preparation.state("op_type", preparation.current("op_type", identity).entity_key)
        reader.domain.apply_prepared(reader.domain.prepare("update", normalized, checked, preparation), now=WRITE_NOW)


def test_scoped_preparation_batches_selected_refs_and_rechecks_in_the_next_transaction(resource_conn):
    conn = resource_conn
    conn.executemany("INSERT INTO Machines(machine_id,name) VALUES(?,?)", [(f"SELECTED-{i}", f"machine {i}") for i in range(401)])
    conn.commit()
    refs = [row[0] for row in conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND entity_key LIKE 'SELECTED-%'")]
    reader = WorkbenchResourceQueryService(conn, "machine")
    with TransactionManager(conn).transaction():
        preparation = reader.preparation(refs=refs)
        assert len(preparation.facts.raw_lookup("machine", "machine_id")) == 401
        old = preparation.identity("machine", refs[0])
    conn.execute("UPDATE Machines SET name='changed' WHERE machine_id=?", (old.entity_key,))
    conn.commit()
    with TransactionManager(conn).transaction(), pytest.raises(WorkbenchCommandRejected) as error:
        reader.preparation(refs=[old.ref]).current("machine", old)
    assert error.value.code == "stale_write"


@pytest.mark.parametrize("kind,code,op_type", (("machine", "M1", "EXT"), ("supplier", "S1", "OT2")))
def test_selected_relationships_keep_category_and_deleted_identity_rejections(resource_conn, kind, code, op_type):
    conn = resource_conn
    reader = WorkbenchResourceQueryService(conn, kind)
    identity, mismatched = identity_for(conn, kind, code), identity_for(conn, "op_type", op_type)
    normalized = reader.domain.normalize_input("update", {"relationships": {"op_type_refs": [mismatched.ref]}})
    with TransactionManager(conn).transaction(), pytest.raises(WorkbenchCommandRejected) as error:
        preparation = reader.preparation_for("update", normalized, ref=identity.ref)
        checked = preparation.state(kind, preparation.current(kind, identity).entity_key)
        reader.domain.apply_prepared(reader.domain.prepare("update", normalized, checked, preparation), now=WRITE_NOW)
    assert error.value.code == "constraint_conflict"


def test_undeclared_operator_skills_stay_undeclared_until_skill_refs_are_sent(resource_conn):
    conn = resource_conn
    empty_op = identity_for(conn, "operator", "EMPTY")

    # Historical operator with skills_declared=0 and empty skills:
    # 1) Updating remark without skill_refs keeps skills_declared=0;
    # 2) Explicit empty skill_refs (e.g. file import "清除") declares skills_declared=1.
    op_reader = WorkbenchResourceQueryService(conn, "operator")
    normalized_op = op_reader.domain.normalize_input(
        "update", {"fields": {"remark": "keep-fallback"}}
    )
    with TransactionManager(conn).transaction():
        preparation = op_reader.preparation_for("update", normalized_op, ref=empty_op.ref)
        checked = preparation.state("operator", preparation.current("operator", empty_op).entity_key)
        outcome = op_reader.domain.apply_prepared(op_reader.domain.prepare("update", normalized_op, checked, preparation), now=WRITE_NOW)
    assert outcome.result == "committed"
    profile_row = conn.execute(
        "SELECT skills_declared FROM WorkbenchOperatorProfiles WHERE operator_id='EMPTY'"
    ).fetchone()
    assert profile_row is None or profile_row[0] == 0

    empty_op = identity_for(conn, "operator", "EMPTY")
    normalized_clear = op_reader.domain.normalize_input(
        "update", {"relationships": {"skill_refs": []}}
    )
    with TransactionManager(conn).transaction():
        preparation = op_reader.preparation_for("update", normalized_clear, ref=empty_op.ref)
        checked = preparation.state("operator", preparation.current("operator", empty_op).entity_key)
        clear_outcome = op_reader.domain.apply_prepared(op_reader.domain.prepare("update", normalized_clear, checked, preparation), now=WRITE_NOW)
    assert clear_outcome.result == "committed"
    declared_row = conn.execute(
        "SELECT skills_declared FROM WorkbenchOperatorProfiles WHERE operator_id='EMPTY'"
    ).fetchone()
    assert declared_row is not None and declared_row[0] == 1


def test_resource_form_payload_follows_final_choices_for_merge_mode_and_skills():
    """资料表单只按用户最终选择构造写入载荷：外协工种临时选自制再选回外协（含中途刷新），原默认周期规则不被清空，
    最终存成自制时载荷不带它、由命令清除；未登记技能的人勾一项再撤回（含中途刷新）仍是未登记，要明确勾选才登记为没有技能；
    已登记技能的人撤掉全部技能就是登记为没有技能。"""
    from tests.workbench.test_workbench_editor_lifecycle_contract import _SANDBOX_PREAMBLE, _run_node

    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        const skillA = ref(611), skillB = ref(612);
        const sb = createSandbox({});
        const R = sb.ctx.React;
        // 技能选择照真实 Choice 的增删（勾选追加、撤勾过滤），只把候选换成两项固定工种。
        const Choice = ({ field, value, disabled, onChange }) => field.multiple ? R.createElement('div', null, [skillA, skillB].map(option =>
          R.createElement('input', { key: option, type: 'checkbox', 'aria-label': field.label + ' ' + option, checked: value.includes(option), disabled,
            onChange: event => onChange(event.target.checked ? value.concat(option) : value.filter(item => item !== option)) }))) : null;
        sb.ctx.__wbStubs = {
          'ResourceControls.jsx': Object.assign(controlsStub(R), { Choice }),
          'ResourceDetailRelations.jsx': () => null,
          'WorkbenchTerms.js': { op_type_categories: { internal: '自制', external: '外协', both: '自制和外协都可' }, merge_modes: { merged: '整段合并', separate: '逐道计算' },
            refresh_latest: '刷新最新资料', outcomes: { done: x => x } },
          'WorkbenchGuards.js': { useDirtyGuard: () => 'r8-g', confirmLeave: async () => true },
          'WorkbenchFormat.js': { dateTime: String },
        };
        const getMod = sb.load(['shared/contract/kit.js', 'shared/network/read-arrival.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js',
          'shared/session/write-basis.js', 'resource-contract.js', 'ResourceForms.jsx']);
        const { ResourceForms } = getMod('ResourceForms.jsx');
        const { useWriteBasis } = getMod('shared/session/write-basis.js');
        const writeContext = kind => ({ write_token: tok('w'), capabilities: { [kind + '.update']: true }, blocked_reasons: [] });
        const opTypeRead = () => sb.arrive({ meta: { source: 'production' }, warnings: [], data: {
          ref: ref(601), business_code: 'OT-HT', label: '热处理', status: null, fields: { category: 'external', default_merge_mode: 'merged', remark: null },
          relationships: {}, issues: [], write_context: writeContext('op_type') } });
        const operatorRead = (skills, declared) => () => sb.arrive({ meta: { source: 'production' }, warnings: [], data: {
          ref: ref(602), business_code: 'O1', label: '张三', status: 'active', fields: {},
          relationships: { skill_refs: skills, skills: skills.map(item => ({ ref: item, label: '工种' })), skills_declared: declared,
            shift_profile_ref: null, shift_profile: null, machine_permissions: [] },
          issues: [], write_context: writeContext('operator') } });
        // 打开一张编辑表单，按步骤操作后保存，交回实际送出的写入载荷。
        async function saved(kind, read, steps) {
          const sent = [];
          const command = commandStub({ phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null,
            error: null, reset: () => true, abandon() {}, runRefresh: fn => fn(), submit: async (...args) => { sent.push(args[4]); } });
          const first = read();
          function Host() {
            const basis = useWriteBasis(command.ledger, first);
            return R.createElement(ResourceForms, { kind, action: 'update', basis, readLatest: async () => read(), command, onClose() {},
              settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } });
          }
          const m = sb.mount(R.createElement(Host));
          await sb.turns(2);
          for (const step of steps) { step(); await sb.turns(3); }
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns(2);
          m.unmount();
          assert.equal(sent.length, 1, kind + ' 表单送出一次保存');
          return sent[0];
        }
        const select = name => value => sb.change(sb.document.find(n => n.tagName === 'SELECT' && n.attributes.name === name), value);
        const rename = value => () => sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes.name === 'label'), value);
        const tick = (option, checked) => () => sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '技能工种 ' + option), '', checked);
        const refresh = () => sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
        const declareNone = checked => () => sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.parentNode.textContent.startsWith('明确登记为没有技能')), '', checked);

        // 工种：临时选自制再选回外协，只改名称；中途刷新一次也一样。最终存成自制时不带默认周期规则。
        sameJson(await saved('op_type', opTypeRead, [() => select('category')('internal'), () => select('category')('external'), rename('热处理一')]),
          { label: '热处理一' }, '选回外协后原默认周期规则不被清空');
        sameJson(await saved('op_type', opTypeRead, [() => select('category')('internal'), refresh, () => select('category')('external'), rename('热处理二')]),
          { label: '热处理二' }, '选着自制时刷新，选回外协仍保留原默认周期规则');
        sameJson(await saved('op_type', opTypeRead, [() => select('category')('internal')]),
          { fields: { category: 'internal' } }, '最终存成自制时不带默认周期规则，由命令清除');
        // 未登记技能的人：勾一项再撤回仍是未登记；中途刷新一次也一样；明确勾选才登记为没有技能。
        const undeclared = operatorRead([], false);
        sameJson(await saved('operator', undeclared, [tick(skillA, true), tick(skillA, false), rename('张三丰')]),
          { label: '张三丰' }, '勾一项再撤回仍是未登记技能');
        sameJson(await saved('operator', undeclared, [tick(skillA, true), refresh, tick(skillA, false), rename('张三丰')]),
          { label: '张三丰' }, '中途刷新后撤回仍是未登记技能');
        sameJson(await saved('operator', undeclared, [declareNone(true)]),
          { relationships: { skill_refs: [] } }, '明确勾选登记为没有技能');
        // 已登记技能的人撤掉全部技能：登记为没有技能，不出现“明确登记为没有技能”的勾选。
        sameJson(await saved('operator', operatorRead([skillA], true), [tick(skillA, false),
          () => assert(!sb.document.body.textContent.includes('明确登记为没有技能'), '已登记的人不再提供未登记 / 登记为空的切换')]),
          { relationships: { skill_refs: [] } }, '已登记的人撤掉全部技能就是登记为没有技能');
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


@pytest.mark.parametrize("replace", (False, True))
def test_permission_confirm_replaces_or_clears_operator_machines(resource_conn, replace):
    conn = resource_conn
    insert_row(conn, "Machines", {"machine_id": "M2", "name": "replacement"})
    conn.commit()
    operator = identity_for(conn, "operator")
    replacement = identity_for(conn, "machine", "M2")
    service = WorkbenchOperatorMachinePermissions(conn)
    desired = ([{"machine_ref": replacement.ref, "skill_level": "normal", "is_primary": "yes"}]
               if replace else [])
    actual = service.preview(operator.ref, desired)
    with TransactionManager(conn).transaction():
        result = service.confirm(actual)
    assert result.result == "committed"
    assert [tuple(row) for row in conn.execute("SELECT machine_id FROM OperatorMachine WHERE operator_id='O1'")] == (
        [("M2",)] if replace else [])


def test_selected_relation_export_preview_and_bulk_create_avoid_unbounded_identity_queries(resource_conn):
    from core.services.workbench.resource.files import WorkbenchResourceFileService
    from core.services.workbench.resource.relation_files.files import WorkbenchRelationFileService
    from tests.workbench.resource_file_support import confirm, file_bytes

    conn = resource_conn
    operator = identity_for(conn, "operator", "O1")
    reader = WorkbenchResourceQueryService(conn, "operator")
    relation_files = WorkbenchRelationFileService(conn, "operator_machine", reader=reader)
    trace = []
    conn.set_trace_callback(trace.append)
    try:
        with reader.read_snapshot() as scope:
            arguments, count = relation_files.preview_export(
                scope, "selected", request=ResourcePageRequest(kind="operator"), selected_refs=[operator.ref])
    finally:
        conn.set_trace_callback(None)
    selects = [sql for sql in trace if sql.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 3
    assert arguments["selected_refs"] == [operator.ref] and count == 1

    rows = [(f"OT-BULK-{i:02d}", f"Bulk {i}") for i in range(5)]
    content = file_bytes(rows, headers=("编号", "名称"))
    file_service = WorkbenchResourceFileService(conn, "op_type")
    preview = file_service.preview_import(content, file_format="csv", mode="upsert", category="internal")
    trace.clear()
    conn.set_trace_callback(trace.append)
    try:
        outcome = confirm(conn, "op_type", preview)
    finally:
        conn.set_trace_callback(None)
    assert outcome["result"] == "committed"
    assert len(outcome["data"]["rows"]) == 5
    assert all(item["entity_ref"] for item in outcome["data"]["rows"])
    assert sum("FROM WorkbenchEntityRefs WHERE kind =" in sql and "AND entity_key =" in sql for sql in trace) == 0
    assert sum("FROM WorkbenchEntityRefs WHERE kind =" in sql and "AND active = 1 AND entity_key IN (" in sql for sql in trace) == 1
