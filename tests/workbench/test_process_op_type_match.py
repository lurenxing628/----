"""工艺路线未绑工种三入口合一（文件同文重导、详情路线保存、工艺列表一键批量匹配）与前端契约测试。"""

import json
import uuid

import pytest

from core.models.duration import DAY_US, HOUR_US
from tests._support.node_runtime_support import run_node
from tests.workbench.process_file_api_support import file_api_fixture
from tests.workbench.process_stage_api_support import BASE, rejected, success
from tests.workbench.test_process_pending_choices import _create_resource, _route

_file_api_fixture = file_api_fixture

_EMPTY_PART = "PROC-002"
# 104 序已录入的工时（0.5 小时准备、1.25 小时单件）与外协供应商改后的默认周期（9.5 天），按存储整数微秒写入与核对。
_SETUP_US, _UNIT_US = HOUR_US // 2, HOUR_US * 5 // 4
_SUPPLIER_CYCLE_US = DAY_US * 19 // 2


def _create_part(api, code, label="测试零件"):
    listed = success(api.client.get(BASE + "/entities/part"))
    token = listed["data"]["create_context"]["write_token"]
    resp = api.client.post(
        BASE + "/process/parts/create",
        json={
            "request_key": f"create-part-{code}-{uuid.uuid4().hex}",
            "write_token": token,
            "input": {"business_code": code, "label": label},
        },
    )
    return success(resp)["data"]["entity_ref"]


def _seed_compact_with_unbound(api, *, part_no=_EMPTY_PART, create_op_types=True):
    """先登记“面铣”，保存含 104面铣（已绑）与 200钳工（未登记）的紧凑路线并录入 104 序工时，再后补“4面铣”和“钳工”。"""
    if create_op_types:
        _create_resource(api, "op_type", "OP-MILL", "面铣", {"category": "internal"})
    api.confirm("route_confirm", _route("104面铣200钳工"), part_no)
    api.execute("UPDATE PartOperations SET setup_us=?, unit_us=? WHERE part_no=? AND seq=104", (_SETUP_US, _UNIT_US, part_no))
    ops_before = {row["seq"]: row for row in api.rows("PartOperations", "part_no=? AND status='active'", (part_no,))}
    assert ops_before[104]["op_type_id"] == "OP-MILL"
    assert ops_before[200]["op_type_id"] is None and ops_before[200]["source"] is None
    if create_op_types:
        _create_resource(api, "op_type", "OP-MILL4", "4面铣", {"category": "internal"})
        _create_resource(api, "op_type", "OP-FITTER", "钳工", {"category": "internal"})
    return ops_before


def _assert_bound_and_preserved(api, ops_before, *, part_no=_EMPTY_PART, expected_raw="104面铣200钳工"):
    part = api.rows("Parts", "part_no=?", (part_no,))[0]
    assert part["route_raw"] == expected_raw
    assert part["source_confirmed_at"] is not None
    ops_after = {row["seq"]: row for row in api.rows("PartOperations", "part_no=? AND status='active'", (part_no,))}
    assert ops_after[104]["id"] == ops_before[104]["id"]
    assert ops_after[104]["op_type_id"] == "OP-MILL"
    assert (ops_after[104]["setup_us"], ops_after[104]["unit_us"]) == (_SETUP_US, _UNIT_US)
    assert ops_after[200]["id"] == ops_before[200]["id"]
    assert ops_after[200]["op_type_id"] == "OP-FITTER"
    assert ops_after[200]["source"] == "internal"


def test_file_reimport_identical_compact_route_binds_unbound_without_ambiguity_or_rewrite(file_api, monkeypatch):
    """入口 1：同文路线文件重导（含首尾空白）全程 0 次 route_tokens 分词，104面铣不报 4面铣歧义且保留工时，
    200钳工原地补绑并保留原 id 与原文；改文行照常走词法准入。"""
    from core.models import workbench_process_route

    ops_before = _seed_compact_with_unbound(file_api)
    token_calls = []
    orig_route_tokens = workbench_process_route.route_tokens
    monkeypatch.setattr(
        workbench_process_route,
        "route_tokens",
        lambda normalized: (token_calls.append(normalized), orig_route_tokens(normalized))[1],
    )
    preview = file_api.preview_rows("route", [{"business_code": _EMPTY_PART, "route_raw": " 104面铣200钳工 "}])
    assert preview["data"]["can_confirm"], preview
    assert token_calls == [], f"同文重导预检不应触发 route_tokens 分词: {token_calls}"
    [row] = preview["data"]["rows"]
    assert row["result"] == "update" and row["errors"] == []
    assert row["after"]["route_raw"] == "104面铣200钳工"
    summary = row["route_summary"]
    assert summary["can_confirm_route"] and summary["diagnostics"] == []
    assert [(item["sequence"], item["change"]) for item in summary["differences"]] == [(104, "retained"), (200, "changed")]
    receipt = success(file_api.file_post("route", "confirm", file_api.file_body(preview)))
    assert receipt["result"] == "committed"
    assert token_calls == [], f"同文重导确认不应触发 route_tokens 分词: {token_calls}"
    _assert_bound_and_preserved(file_api, ops_before)

    # 改文行照常走词法准入，触发 route_tokens 分词。
    changed = file_api.preview_rows("route", [{"business_code": _EMPTY_PART, "route_raw": "104面铣200钳工300面铣"}])
    assert changed["data"]["can_confirm"] is False
    assert len(token_calls) > 0, "改文紧凑路线行必须照常走词法准入"


def test_file_reimport_surrounding_unicode_whitespace_stored_route_binds_unbound_with_zero_tokenization(
    file_api, monkeypatch
):
    """存量路线带首尾 Unicode 空白时，文件传入首尾空白不同的同文走双端去空白免分词通道，原地补绑并逐字节保真原 route_raw；
    超过 MAX_ROUTE_TEXT_BYTES 的空白填充文本仍走字节上限拒收。"""
    from core.models import workbench_process_route
    from core.models.process_route_text import MAX_ROUTE_TEXT_BYTES

    stored_raw = "\u3000104面铣200钳工\u00a0"
    _create_resource(file_api, "op_type", "OP-MILL", "面铣", {"category": "internal"})
    file_api.confirm("route_confirm", _route(stored_raw), _EMPTY_PART)
    file_api.execute("UPDATE PartOperations SET setup_us=?, unit_us=? WHERE part_no=? AND seq=104", (_SETUP_US, _UNIT_US, _EMPTY_PART))
    ops_before = {row["seq"]: row for row in file_api.rows("PartOperations", "part_no=? AND status='active'", (_EMPTY_PART,))}
    assert ops_before[104]["op_type_id"] == "OP-MILL"
    assert ops_before[200]["op_type_id"] is None
    _create_resource(file_api, "op_type", "OP-MILL4", "4面铣", {"category": "internal"})
    _create_resource(file_api, "op_type", "OP-FITTER", "钳工", {"category": "internal"})

    token_calls = []
    orig_route_tokens = workbench_process_route.route_tokens
    monkeypatch.setattr(
        workbench_process_route,
        "route_tokens",
        lambda normalized: (token_calls.append(normalized), orig_route_tokens(normalized))[1],
    )

    incoming_raw = "\u00a0104面铣200钳工\u3000"
    preview = file_api.preview_rows("route", [{"business_code": _EMPTY_PART, "route_raw": incoming_raw}], fmt="csv")
    assert preview["data"]["can_confirm"] is True, preview
    assert token_calls == [], f"双端去空白同文重导预检不应触发 route_tokens 分词: {token_calls}"
    [row] = preview["data"]["rows"]
    assert row["result"] == "update" and row["errors"] == []
    assert row["after"]["route_raw"] == stored_raw
    assert "route_raw" not in row["changes"]

    receipt = success(file_api.file_post("route", "confirm", file_api.file_body(preview)))
    assert receipt["result"] == "committed"
    assert token_calls == [], f"双端去空白同文重导确认不应触发 route_tokens 分词: {token_calls}"
    _assert_bound_and_preserved(file_api, ops_before, expected_raw=stored_raw)

    # 空白填充超过 MAX_ROUTE_TEXT_BYTES 时绝不绕过字节预算
    oversized = (" " * (MAX_ROUTE_TEXT_BYTES + 1)) + "104面铣200钳工"
    too_large = file_api.preview_rows("route", [{"business_code": _EMPTY_PART, "route_raw": oversized}], fmt="csv")["data"]
    assert too_large["can_confirm"] is False
    assert [(e["field"], e["code"]) for e in too_large["rows"][0]["errors"]] == [("route_raw", "route_too_large")]


def test_file_sparse_update_without_route_raw_does_not_trigger_clear_error(file_api):
    """稀疏更新（CSV 不含 route_raw 列）仅改零件名称/备注，绝不误入 _route 报 \\N 清除错误。"""
    _seed_compact_with_unbound(file_api)
    preview = file_api.preview_rows("route", [{"business_code": _EMPTY_PART, "label": "仅改名零件"}])
    assert preview["data"]["can_confirm"], preview
    [row] = preview["data"]["rows"]
    assert row["result"] == "update" and row["errors"] == [] and row["route_summary"] is None


def test_file_reimport_synonymous_structured_route_binds_unbound_without_rewriting_compact_raw(file_api):
    """入口 1b：文件同义回导（rewrite_synonymous_raw=False）原地补绑且保留存量紧凑 route_raw。"""
    ops_before = _seed_compact_with_unbound(file_api)
    preview = file_api.preview_rows("route", [{"business_code": _EMPTY_PART, "route_raw": "104: 面铣\n200: 钳工"}])
    assert preview["data"]["can_confirm"], preview
    [row] = preview["data"]["rows"]
    assert row["result"] == "update" and row["errors"] == []
    assert row["after"]["route_raw"] == "104面铣200钳工"
    receipt = success(file_api.file_post("route", "confirm", file_api.file_body(preview)))
    assert receipt["result"] == "committed"
    _assert_bound_and_preserved(file_api, ops_before, expected_raw="104面铣200钳工")


def test_detail_form_save_identical_keeps_compact_raw_and_explicit_edit_rewrites_raw_with_bind_unbound(file_api):
    """入口 2：两份通过正常路线命令创建的零件，分别覆盖未编辑重存保真紧凑原文、显式编辑等价两行文本写新原文并原地补绑。"""
    edited_part = "PROC-002-EDIT"
    _create_part(file_api, edited_part, "等价改原文零件")
    _create_resource(file_api, "op_type", "OP-MILL", "面铣", {"category": "internal"})
    ops_same = _seed_compact_with_unbound(file_api, part_no=_EMPTY_PART, create_op_types=False)
    ops_edited = _seed_compact_with_unbound(file_api, part_no=edited_part, create_op_types=False)
    _create_resource(file_api, "op_type", "OP-MILL4", "4面铣", {"category": "internal"})
    _create_resource(file_api, "op_type", "OP-FITTER", "钳工", {"category": "internal"})

    preview_compact = success(
        file_api.post("route-preview", {"mode": "text", "route_raw": "104面铣200钳工"}, _EMPTY_PART)
    )["data"]
    assert preview_compact["can_confirm_route"] and preview_compact["diagnostics"] == []
    assert preview_compact["changes"]["same_sequence_changed"] == [200]
    receipt_same = file_api.confirm("route_confirm", _route("104面铣200钳工"), _EMPTY_PART)
    assert receipt_same["result"] == "committed"
    _assert_bound_and_preserved(file_api, ops_same, part_no=_EMPTY_PART, expected_raw="104面铣200钳工")

    # 第二份正常零件验证详情显式编辑等价新格式（rewrite_synonymous_raw=True 且新文本 != 存量原文）：写新 route_raw 与 bind_unbound 同时生效
    receipt_edited = file_api.confirm("route_confirm", _route("104: 面铣\n200: 钳工"), edited_part)
    assert receipt_edited["result"] == "committed"
    _assert_bound_and_preserved(file_api, ops_edited, part_no=edited_part, expected_raw="104: 面铣\n200: 钳工")


def test_bulk_match_op_types_preview_confirm_and_stale_guard(file_api):
    """入口 3：工艺列表一键批量匹配支持空 refs 全筛与显式 refs、原地补绑、防过期与幂等重放（不返回无消费 columns）。"""
    ops_before = _seed_compact_with_unbound(file_api)
    listed = success(file_api.client.get(BASE + "/entities/part"))
    snap = listed["meta"]["snapshot_ref"]

    # 未勾选（refs=[]）自动扫当前筛选下的待补工种零件
    preview = success(
        file_api.client.post(
            BASE + "/process/parts/match-op-types-preview",
            json={"refs": [], "scope": {}, "snapshot_ref": snap},
        )
    )["data"]
    assert preview["can_confirm"] is True
    assert "columns" not in preview
    assert preview["summary"]["update"] == 1
    assert [r["business_code"] for r in preview["rows"] if r["result"] == "update"] == [_EMPTY_PART]
    matched_row = next(r for r in preview["rows"] if r["result"] == "update")
    assert matched_row["sequence"] == 200 and matched_row["resolved_source"] == "internal"

    # 若在预检后改了工种，确认必须被写票拦下（409 stale_write）
    _create_resource(file_api, "op_type", "OP-EXTRA", "临时工种", {"category": "internal"})
    stale_resp = file_api.client.post(
        BASE + "/process/parts/match-op-types-confirm",
        json={
            "request_key": "match-stale-" + uuid.uuid4().hex,
            "write_token": preview["write_context"]["write_token"],
            "input": {"preview_ref": preview["preview_ref"]},
        },
    )
    rejected(stale_resp, "stale_write", 409)

    # 显式勾选零件重新预检并确认
    listed2 = success(file_api.client.get(BASE + "/entities/part"))
    preview2 = success(
        file_api.client.post(
            BASE + "/process/parts/match-op-types-preview",
            json={"refs": [file_api.ref(code=_EMPTY_PART)], "scope": {}, "snapshot_ref": listed2["meta"]["snapshot_ref"]},
        )
    )["data"]
    assert preview2["summary"]["update"] == 1
    cmd = {
        "request_key": "match-ok-" + uuid.uuid4().hex,
        "write_token": preview2["write_context"]["write_token"],
        "input": {"preview_ref": preview2["preview_ref"]},
    }
    confirmed = success(file_api.client.post(BASE + "/process/parts/match-op-types-confirm", json=cmd))
    assert confirmed["result"] == "committed"
    # 回执只带预检摘要计数与实际补绑的零件数、工序数，不带逐工序明细
    assert confirmed["data"] == {"summary": preview2["summary"], "updated_part_count": 1, "updated_operation_count": 1}
    # 首发响应、持久回执与同 request_key 重放三者一致
    (stored,) = file_api.rows("WorkbenchCommandReceipts", "request_key=?", (cmd["request_key"],))
    assert json.loads(stored["outcome_json"]) == {key: confirmed[key] for key in ("result", "data", "warnings")}
    replayed = success(file_api.client.post(BASE + "/process/parts/match-op-types-confirm", json=cmd))
    assert replayed == dict(confirmed, replayed=True)
    _assert_bound_and_preserved(file_api, ops_before)


@pytest.mark.parametrize("drifts", [1, 2], ids=["unrelated-commit-retries", "drift-twice-stale"])
def test_bulk_match_confirm_plans_outside_any_transaction_while_another_writer_commits(file_api, monkeypatch, drifts):
    """三段式批量匹配确认：读事务外按读到的路线重新规划并核对预检时本线程没有 SQLite 事务、本连接不发一条 SQL，生产默认
    DELETE 回滚日志模式下另一条连接（busy_timeout=200ms）能立刻 BEGIN IMMEDIATE → INSERT → COMMIT。那次提交推进了写入
    标记：漂移一轮时锁外重读重算后照常补绑；连续两轮漂移返回 snapshot_stale，工序与命令回执一行都不写。"""
    import sqlite3
    from contextlib import closing

    from core.infrastructure.transaction import has_active_transaction_on_current_thread
    from core.services.workbench.process.op_type_match import WorkbenchProcessOpTypeMatchService

    ops_before = _seed_compact_with_unbound(file_api)
    snapshot_ref = success(file_api.client.get(BASE + "/entities/part"))["meta"]["snapshot_ref"]
    preview = success(file_api.client.post(BASE + "/process/parts/match-op-types-preview",
                                           json={"refs": [], "scope": {}, "snapshot_ref": snapshot_ref}))["data"]
    assert preview["summary"]["update"] == 1
    db_path = file_api.client.application.config["DATABASE_PATH"]
    windows, check = [], WorkbenchProcessOpTypeMatchService.check_confirm

    def check_outside_transactions(service, *args, **kwargs):
        window = {"in_transaction": has_active_transaction_on_current_thread() or service.conn.in_transaction, "sql": []}
        service.conn.set_trace_callback(window["sql"].append)
        try:
            if len(windows) < drifts:
                with closing(sqlite3.connect(db_path, timeout=0.2, isolation_level=None)) as other:
                    other.execute("PRAGMA busy_timeout = 200")
                    window["journal_mode"] = other.execute("PRAGMA journal_mode").fetchone()[0]
                    other.execute("BEGIN IMMEDIATE")
                    other.execute("INSERT INTO Materials(material_id,name) VALUES (?,?)",
                                  ("LOCK-FREE-" + str(len(windows)), "并发写者"))
                    other.execute("COMMIT")
            return check(service, *args, **kwargs)
        finally:
            service.conn.set_trace_callback(None)
            windows.append(window)

    monkeypatch.setattr(WorkbenchProcessOpTypeMatchService, "check_confirm", check_outside_transactions)
    cmd = {"request_key": "match-lock-free-" + uuid.uuid4().hex, "write_token": preview["write_context"]["write_token"],
           "input": {"preview_ref": preview["preview_ref"]}}
    response = file_api.client.post(BASE + "/process/parts/match-op-types-confirm", json=cmd)

    assert [(window["in_transaction"], window["sql"]) for window in windows] == [(False, [])] * 2
    assert [window["journal_mode"] for window in windows[:drifts]] == ["delete"] * drifts
    assert len(file_api.rows("Materials", "material_id LIKE 'LOCK-FREE-%'")) == drifts
    receipts = file_api.rows("WorkbenchCommandReceipts", "request_key=?", (cmd["request_key"],))
    if drifts == 1:
        assert success(response)["result"] == "committed" and len(receipts) == 1
        _assert_bound_and_preserved(file_api, ops_before)
    else:
        rejected(response, "snapshot_stale", 409)
        assert receipts == []
        ops_after = {row["seq"]: row for row in file_api.rows("PartOperations", "part_no=? AND status='active'",
                                                               (_EMPTY_PART,))}
        assert ops_after == ops_before


def test_prep_ui_contracts_for_navigation_return_to_op_type_match_and_hints():
    """锁定前端契约：基础资料纯分类跳转与 return_to 返回、工种分类导入提示、以及一键匹配工种弹窗完整闭环。"""
    script = r"""
    'use strict';
    const assert = require('node:assert/strict');
    const fs = require('node:fs');
    const path = require('node:path');
    const vm = require('node:vm');
    const { compile } = require('./scripts/workbench/compile.cjs');
    const { createHookHost } = require('./tests/_support/hook_host.cjs');

    const appDir = path.join(process.cwd(), 'frontend/workbench/app');
    const readSrc = name => ({ path: name, code: fs.readFileSync(path.join(appDir, name), 'utf8') });
    const ref48 = n => n.toString(16).padStart(48, '0');
    const tok32 = ch => ch.repeat(32);

    function makeHooks() {
      const host = createHookHost(), mounted = host.scope();
      const React = {
        Fragment: 'fragment',
        createElement: (type, props, ...children) => ({ type, props: { ...(props || {}), children } }),
        createContext: value => ({ Provider: 'context-provider', _currentValue: value }),
        useContext: ctx => ctx._currentValue,
        ...host.hooks,
      };
      return { React, render: (fn, id = 'root') => mounted.render(id, fn), flush: mounted.flush, unmount: mounted.unmount };
    }
    const textOf = n => {
      if (n === null || n === undefined || typeof n === 'boolean') return '';
      if (typeof n === 'string' || typeof n === 'number') return String(n);
      if (Array.isArray(n)) return n.map(textOf).join('');
      if (typeof n === 'object' && n.props) return textOf(n.props.children) + textOf(n.props.footer);
      return '';
    };
    const findAll = (n, pred, out = []) => {
      if (!n || typeof n !== 'object') return out;
      if (Array.isArray(n)) { n.forEach(c => findAll(c, pred, out)); return out; }
      if (pred(n)) out.push(n);
      if (n.props) { findAll(n.props.footer, pred, out); findAll(n.props.children, pred, out); }
      return out;
    };
    const flushAsync = async () => { for (let i = 0; i < 6; i++) await Promise.resolve(); };

    (async () => {
      // 1. ResourceFileContract op_type internal vs external hints (single source via WorkbenchTerms, two-way per-row rule)
      {
        const ctx = vm.createContext({
          console, Object, Array, String, Number, Boolean, Date, JSON, RegExp, Error, Set, Map,
          __wbStubs: { 'WorkbenchTerms.js': { skill_levels: {}, primary_machine: {}, op_type_categories: { internal: '自制', external: '外协', both: '自制和外协都可' } } },
        });
        const compiled = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'ResourceMaterialContract.js', 'ResourceFileContract.js'].map(readSrc), check_combined: false });
        for (const out of compiled.outputs) vm.runInContext(out.code, ctx, { filename: out.path });
        const { create } = ctx.__wbRuntime.getModule('ResourceFileContract.js');
        const intC = create('op_type', 'internal');
        const extC = create('op_type', 'external');
        assert(intC.importHint.includes('自制或自制和外协都可') && intC.importHint.includes('默认自制') && intC.importHint.includes('按每行实际归属决定是否可填外协周期策略'));
        assert(intC.templateHint.includes('外协周期策略和备注要清空'));
        assert(extC.importHint.includes('外协或自制和外协都可') && extC.importHint.includes('默认外协') && extC.importHint.includes('按每行实际归属决定是否可填外协周期策略'));
        assert(extC.templateHint.includes('外协周期策略和备注要清空'));
      }

      // 2. ResourceWorkspace.navigation pure-kind + return_to + read_view.detail strict entity_ref + ResourceLive return button + Toolbar catalog button
      {
        const h = makeHooks(), navigated = [], openedCatalogs = [];
        const noop = () => null;
        const ctx = vm.createContext({
          console, Object, Array, String, Number, Boolean, Date, JSON, RegExp, Error, Promise, Set, Map, AbortController, DOMException,
          React: h.React,
          __wbStubs: {
            'CalendarFileContract.js': { labels: {} },
            'RelationFileContract.js': { labels: {} },
            'resource-api.js': {
              forNamespace: () => ({ listPage: async () => ({ meta: { snapshot_ref: tok32('a') }, warnings: [], data: { entities: [], page: { number: 1, size: 20, total: 0 }, create_context: { write_token: tok32('b'), capabilities: {}, blocked_reasons: [] } } }) }),
              useCounts: () => ({ counts: {}, summary: {} }),
            },
            'shared/session/command-session.js': { useCommand: () => ({ phase: 'idle', busy: false, ledger: { observe() {} }, reset: () => true }) },
            'ResourceControls.jsx': { Button: 'button', Icon: 'icon', ErrorBox: 'error', Issues: 'issues', Modal: 'modal' },
            'ResourceForms.jsx': { Detail: noop, Feedback: noop, SavedNotice: noop, savedNotice: () => ({}) },
            'ResourceTables.jsx': Object.assign(noop, { Pager: noop }),
            'ResourceTableFilterModel.js': { rules: v => v || {} },
            'ProcessReadView.js': { read: v => v },
            'ResourceRail.jsx': noop,
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'ResourceMetrics.jsx': noop,
            'OperatorMachinePermissions.jsx': Object.assign(noop, { Machine: noop }),
            'MachineDowntimePanel.jsx': noop,
            'OperatorCalendarPanel.jsx': noop,
            'ProcessWorkspace.jsx': noop,
            'ResourceCalendar.jsx': noop,
            'ResourceCatalog.jsx': noop,
            'CalendarFileActions.jsx': noop,
            'RelationFileActions.jsx': noop,
            'ResourceMaterialActions.jsx': noop,
            'ResourceFileActions.jsx': noop,
          },
        });
        ctx.window = ctx;
        const compiled = compile({
          sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'ResourceWorkspace.jsx', 'ResourceLive.jsx'].map(readSrc),
          check_combined: false,
        });
        for (const out of compiled.outputs) vm.runInContext(out.code, ctx, { filename: out.path });
        const { ResourceWorkspace } = ctx.__wbRuntime.getModule('ResourceWorkspace.jsx');
        const { ResourceLive } = ctx.__wbRuntime.getModule('ResourceLive.jsx');

        const pureMachine = ResourceWorkspace.navigation({ source: 'production', kind: 'machine', return_to: { view: 'run', context: { ready_check: true } } });
        assert.equal(pureMachine.error, undefined);
        assert.equal(pureMachine.node, 'machine');
        const badPartStage = ResourceWorkspace.navigation({ source: 'production', kind: 'part', stage: 'route' });
        assert(badPartStage.error, 'part with stage must still require entity_ref');
        const badReadDetail = ResourceWorkspace.navigation({
          source: 'production', kind: 'machine',
          read_view: {
            scope: { query: '', status: '', page: 1, size: 20, sort: 'business_code', direction: 'asc' },
            selected_refs: [], sort_active: false, detail: { kind: 'machine' },
          },
        });
        assert(badReadDetail.error, 'read_view.detail without entity_ref must still be rejected');

        const liveTree = h.render(() => ResourceLive({
          onNavigate: (view, navCtx) => navigated.push([view, navCtx]),
          initialContext: { source: 'production', kind: 'machine', return_to: { view: 'run', context: { ready_check: true } } },
        }), 'live');
        const backBtn = findAll(liveTree, n => n.type === 'button' && textOf(n) === '返回排产检查')[0];
        assert(backBtn, 'ResourceLive renders return button for return_to');
        backBtn.props.onClick();
        assert.deepEqual(navigated, [['run', { ready_check: true }]]);

        // Render ResourceWorkspace directly for machine node and check Toolbar renders 维护设备组 and invokes single-arg openCatalog (no dummy callbacks)
        const wsHost = { supports: () => true, attachedFiles: () => [], openCatalog: (...args) => openedCatalogs.push(args) };
        const wsTree = h.render(() => ResourceWorkspace({ host: wsHost, onNavigate: noop, admittedTarget: pureMachine }), 'ws');
        const toolbarNode = findAll(wsTree, n => typeof n.type === 'function' && n.type.name === 'Toolbar')[0];
        assert(toolbarNode, 'ResourceWorkspace renders Toolbar');
        const tbTree = h.render(() => toolbarNode.type(toolbarNode.props), 'tb');
        const catalogBtn = findAll(tbTree, n => n.type === 'button' && textOf(n) === '维护设备组')[0];
        assert(catalogBtn, 'Toolbar renders 维护设备组 for machine');
        catalogBtn.props.onClick();
        assert.deepEqual(openedCatalogs, [['machine_group']]);
        h.unmount();
      }

      // 2b. return_to preservation in page context snapshots for ResourceWorkspace, ProcessWorkspace, and ResourceCalendar
      {
        const snapshots = [];
        const h = makeHooks();
        const noop = () => null;
        const ret = { view: 'run', context: { ready_check: true } };
        const ctx = vm.createContext({
          console, Object, Array, String, Number, Boolean, Date, JSON, RegExp, Error, Promise, Set, Map, AbortController, DOMException,
          React: h.React,
          __wbStubs: {
            'resource-api.js': {
              forNamespace: () => ({
                listPage: async () => ({ meta: { snapshot_ref: tok32('a') }, warnings: [], data: { entities: [], page: { number: 1, size: 20, total: 0 }, create_context: null } }),
                query: async () => ({ meta: { snapshot_ref: tok32('b') }, warnings: [], data: { days: [{ date: '2026-10-01', day: 1, weekday: 3, explicit: false, is_today: false }], stats: { work_days: 0, configured: 0, overrides: 0, weekend_rest: 0 }, default_periods: [], as_of: '2026-10-01T00:00:00' } }),
              }),
              useCounts: () => ({ counts: {}, summary: { loading: false, error: null, result: null, reload() {} } }),
            },
            'ProcessAPI.js': {
              listPage: async () => ({ meta: { snapshot_ref: tok32('c') }, warnings: [], data: { entities: [], page: { number: 1, size: 20, total: 0 }, metrics: { counts: { total: 0, route: 0, source: 0, hours: 0, ready: 0 } }, create_context: null } }),
            },
            'shared/session/command-session.js': { useCommand: () => ({ phase: 'idle', busy: false, ledger: { observe() {}, usable: () => true }, reset: () => true }) },
            'shared/session/query.js': {
              useQuery: () => ({
                result: { meta: { snapshot_ref: tok32('a') }, warnings: [], data: { entities: [], page: { number: 1, size: 20, total: 0 }, metrics: { counts: { total: 0, route: 0, source: 0, hours: 0, ready: 0 } }, days: [{ date: '2026-10-01', day: 1, weekday: 3, explicit: false, is_today: false }], stats: { work_days: 0, configured: 0, overrides: 0, weekend_rest: 0 }, default_periods: [], as_of: '2026-10-01T00:00:00', create_context: null } },
                shown: null, loading: false, error: null, reload() {},
              }),
            },
            'ResourceControls.jsx': { Button: 'button', Icon: 'icon', ErrorBox: 'error', Issues: 'issues', Modal: 'modal', EmptyState: 'empty' },
            'ResourceForms.jsx': { Detail: noop, Feedback: noop, SavedNotice: noop, savedNotice: () => ({}) },
            'ResourceTables.jsx': Object.assign(noop, { Pager: noop }),
            'ResourceTableFilterModel.js': { rules: v => v || {} },
            'ResourceTableHeader.jsx': noop,
            'ProcessControls.jsx': noop,
            'ProcessFileActions.jsx': noop,
            'ProcessCollectionActions.jsx': noop,
            'ProcessOpTypeMatchDialog.jsx': noop,
            'ProcessSupplierReassignDialog.jsx': noop,
            'ProcessDetail.jsx': noop,
            'ResourceRail.jsx': noop,
            'ResourceMetrics.jsx': noop,
            'OperatorMachinePermissions.jsx': Object.assign(noop, { Machine: noop }),
            'MachineDowntimePanel.jsx': noop,
            'OperatorCalendarPanel.jsx': noop,
            'CalendarContract.js': { path: 'calendar', tag: () => ({ tone: 'work', text: '工作' }), periodsText: () => '', periodHours: () => 0 },
            'CalendarFields.jsx': { Policy: noop },
            'CalendarDefaultsDialog.jsx': noop,
            'CalendarDayDialog.jsx': noop,
            'CalendarRangeDialog.jsx': noop,
            'WorkbenchFormat.js': { number: String, dateTime: String, hoursMinutes: () => '' },
            'WorkbenchTerms.js': { personal_calendar: '个人日历', data_as_of: String, operation_sources: {} },
            'WorkbenchPageContext.jsx': { useSnapshot(value, enabled) { if (enabled) snapshots.push(value); } },
          },
        });
        ctx.window = ctx;
        const compiled = compile({
          sources: ['shared/contract/kit.js', 'resource-contract.js', 'ProcessContract.js', 'ProcessActionContract.js', 'ProcessFileContract.js', 'ProcessReadView.js', 'shared/session/write-basis.js', 'ResourceWorkspace.jsx', 'ProcessWorkspace.jsx', 'ResourceCalendar.jsx'].map(readSrc),
          check_combined: false,
        });
        for (const out of compiled.outputs) vm.runInContext(out.code, ctx, { filename: out.path });
        const { ResourceWorkspace } = ctx.__wbRuntime.getModule('ResourceWorkspace.jsx');
        const { ProcessWorkspace } = ctx.__wbRuntime.getModule('ProcessWorkspace.jsx');
        const { ResourceCalendar } = ctx.__wbRuntime.getModule('ResourceCalendar.jsx');

        const host = { supports: () => true, attachedFiles: () => [], openCatalog() {} };
        const machineTarget = ResourceWorkspace.navigation({ source: 'production', kind: 'machine', return_to: ret });
        h.render(() => ResourceWorkspace({ host, onNavigate: noop, admittedTarget: machineTarget, renderPart: noop, renderCalendar: noop }), 'ret-res');
        assert.deepEqual(snapshots.at(-1).return_to, ret, 'ResourceWorkspace snapshot preserves return_to');

        h.render(() => ProcessWorkspace({ onCommitted: noop, onNavigate: noop, returnTo: ret, admittedContext: { source: 'production', kind: 'part' } }), 'ret-proc');
        assert.deepEqual(snapshots.at(-1).return_to, ret, 'ProcessWorkspace snapshot preserves return_to');

        h.render(() => ResourceCalendar({
          onCommitted: noop, onOpenFile: noop, returnTo: ret,
          admittedContext: { source: 'production', kind: 'calendar', month: '2026-10' },
          summaryState: { loading: false, error: null, result: null, reload() {} },
        }), 'ret-cal');
        assert.deepEqual(snapshots.at(-1).return_to, ret, 'ResourceCalendar snapshot preserves return_to');
        h.unmount();
      }

      // 3. ProcessOpTypeMatchDialog preview -> confirm -> onCommitted
      {
        const { commandStub } = require('./tests/_support/command_stub.cjs');
        const h = makeHooks(), submittedCalls = [], committedNotices = [];
        const pRef = ref48(1), previewRef = tok32('a'), token = tok32('b');
        const cmd = commandStub({
          phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false,
          isUnconfirmed: () => false, runRefresh: fn => fn(),
          submit(kind, action, ref, writeContext, input) {
            submittedCalls.push({ kind, action, ref, writeContext, input });
            cmd.phase = 'done';
            cmd.result = { result: 'committed', receipt_ref: tok32('c'), warnings: [], data: { summary: { new: 0, update: 1, unchanged: 0, delete: 0, rejected: 0 }, updated_part_count: 1, updated_operation_count: 1 } };
          },
          reset: () => true,
        });
        const ctx = vm.createContext({
          console, Object, Array, String, Number, Boolean, Date, JSON, RegExp, Error, Promise, Set, Map, AbortController, DOMException,
          setTimeout: () => 0, clearTimeout() {},
          React: h.React,
          __wbStubs: {
            'ProcessAPI.js': {
              matchOpTypesPreview: async () => ({
                warnings: [],
                data: {
                  preview_ref: previewRef,
                  can_confirm: true,
                  expires_at: new Date(Date.now() + 600000).toISOString(),
                  summary: { total: 1, update: 1, unchanged: 0, rejected: 0 },
                  rows: [{
                    row: 1, entity_ref: pRef, business_code: 'P-1', label: '壳体', sequence: 200,
                    op_type_name: '钳工', resolved_source: 'internal', supplier_label: null, external_days: null,
                    result: 'update', reason: '已自动匹配已登记同名工种。',
                  }],
                  write_context: { write_token: token, expires_at: new Date(Date.now() + 600000).toISOString(), capabilities: { 'process.match_op_types_confirm': true }, blocked_reasons: [] },
                },
              }),
            },
            'ProcessContract.js': { sourceLabel: s => s === 'internal' ? '自制' : '外协' },
            'ResourceTableFilterModel.js': { rules: v => v || {} },
            'WorkbenchFormat.js': { number: String },
            'WorkbenchTerms.js': {},
            'ResourceControls.jsx': { Button: 'button', Modal: 'modal', ErrorBox: 'error', Issues: 'issues' },
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'g-match', confirmLeave: async () => true },
            'shared/network/transport.js': { requestKey: p => p + '-' + tok32('d') },
          },
        });
        ctx.window = ctx;
        const compiled = compile({
          sources: ['shared/contract/kit.js', 'resource-contract.js', 'ProcessActionContract.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'shared/session/preview-session.js', 'ProcessOpTypeMatchDialog.jsx'].map(readSrc),
          check_combined: false,
        });
        for (const out of compiled.outputs) vm.runInContext(out.code, ctx, { filename: out.path });
        const { ProcessOpTypeMatchDialog } = ctx.__wbRuntime.getModule('ProcessOpTypeMatchDialog.jsx');
        const req = { refs: [], scope: {}, page_size: 20, snapshot_ref: tok32('e') };
        const renderDialog = () => h.render(() => ProcessOpTypeMatchDialog({
          request: req,
          command: cmd,
          onClose() {},
          onCommitted: res => committedNotices.push(res),
        }), 'dlg');

        renderDialog();
        h.flush();
        await flushAsync();
        let tree = renderDialog();
        const mpNode = findAll(tree, n => typeof n.type === 'function' && n.type.name === 'MatchPreview')[0];
        const mpTree = mpNode ? h.render(() => mpNode.type(mpNode.props), 'mp') : null;
        assert(mpTree && textOf(mpTree).includes('可匹配 1'), 'Preview summary shows matchable operation count');
        const confirmBtn = findAll(tree, n => n.type === 'button' && textOf(n) === '确认匹配')[0];
        assert(confirmBtn && !confirmBtn.props.disabled && !confirmBtn.props.reason, 'Confirm button enabled for confirmable preview');
        confirmBtn.props.onClick();
        await flushAsync();
        tree = renderDialog();
        h.flush();
        assert.equal(submittedCalls.length, 1);
        assert.equal(submittedCalls[0].kind, 'process_bulk');
        assert.equal(submittedCalls[0].action, 'match_op_types');
        assert.equal(submittedCalls[0].input.preview_ref, previewRef);
        assert.equal(committedNotices.length, 1);
        assert(textOf(tree).includes('已匹配 1 个零件、1 道工序'));
        h.unmount();
      }

      console.log(JSON.stringify({ ok: true }));
    })().catch(err => { console.error(err); process.exit(1); });
    """
    completed = run_node(["-"], input=script, label="Prep UI contracts")
    assert json.loads(completed.stdout.strip()) == {"ok": True}


def test_outsourced_bind_unbound_skips_default_segments_but_binds_supplier_fingerprint(file_api, monkeypatch):
    """外协补绑（bind_unbound）只写四字段、绝不触发自动建外协段；写票指纹签入读取的外协供方目录、不签默认合并策略；空选批量
    匹配列筛选走轻量身份查询。"""
    from core.services.workbench.facts.table_cells import text_cell
    from data.repositories.workbench_process_query_repo import WorkbenchProcessQueryRepository
    from web.routes.workbench.navigation_metadata import NAVIGATION_RULES

    # 1) 月历恢复规则允许 return_to
    cal_rule = next(r for r in NAVIGATION_RULES["process"]["restore"] if r["when"] == {"is": {"kind": "calendar"}})
    assert "return_to" in cal_rule["fields"]

    # 2) 用三份正常通过路线命令创建的零件分别验证空 refs 批量匹配、显式选择与详情补绑（避免手工修改受控中间态）
    form_part, pick_part = "PROC-002-FORM", "PROC-002-PICK"
    _create_part(file_api, form_part, "详情补绑验证件")
    _create_part(file_api, pick_part, "显式补绑验证件")
    for part_no in (_EMPTY_PART, form_part, pick_part):
        file_api.confirm("route_confirm", _route("10镀铬20镀铬"), part_no)
    _create_resource(
        file_api, "op_type", "OP-CHROME", "镀铬", {"category": "external", "default_merge_mode": "merged"}
    )
    file_api.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('PROC-S','OP-CHROME')")

    # 3) 空选批量匹配带 business_code 列筛选不触发 part_table_summaries / batch_counts
    col_filters = {"business_code": {"mode": "include", "values": [text_cell(_EMPTY_PART).key]}}
    listed = success(file_api.client.get(BASE + "/entities/part", query_string={"column_filters": json.dumps(col_filters)}))
    with monkeypatch.context() as mp:
        mp.setattr(
            WorkbenchProcessQueryRepository,
            "part_table_summaries",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("批量匹配列筛选不应走 part_table_summaries")),
        )
        mp.setattr(
            WorkbenchProcessQueryRepository,
            "batch_counts",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("批量匹配列筛选不应查 Batches")),
        )
        preview = success(
            file_api.client.post(
                BASE + "/process/parts/match-op-types-preview",
                json={
                    "refs": [],
                    "scope": {"column_filters": col_filters},
                    "snapshot_ref": listed["meta"]["snapshot_ref"],
                },
            )
        )["data"]
    assert preview["can_confirm"] is True and preview["summary"]["update"] == 2
    assert all("外协段" not in row["reason"] for row in preview["rows"])

    # 4) 修改补绑实际读取的供应商默认周期：详情补绑、显式 refs、空 refs 三类补绑票都检出变化并返回 409 stale_write；
    #    空 refs 票过期在锁外先核版本号、零全表扫描。
    form_prev = success(
        file_api.post("route-preview", {"mode": "text", "route_raw": "10镀铬20镀铬"}, _EMPTY_PART)
    )["data"]
    assert all("外协段" not in op["basis"] for op in form_prev["operations"])
    listed_policy = success(file_api.client.get(BASE + "/entities/part"))
    explicit_prev = success(
        file_api.client.post(
            BASE + "/process/parts/match-op-types-preview",
            json={"refs": [file_api.ref(code=_EMPTY_PART)], "scope": {}, "snapshot_ref": listed_policy["meta"]["snapshot_ref"]},
        )
    )["data"]
    file_api.execute("UPDATE Suppliers SET default_ext_us=? WHERE supplier_id='PROC-S'", (_SUPPLIER_CYCLE_US,))
    stale_form = file_api.post(
        "route_confirm",
        {
            "request_key": "bind-ext-stale-" + uuid.uuid4().hex,
            "write_token": form_prev["write_context"]["write_token"],
            "input": {"route": {"mode": "text", "route_raw": "10镀铬20镀铬"}, "discard_group_refs": []},
        },
        _EMPTY_PART,
    )
    rejected(stale_form, "stale_write", 409)
    stale_explicit = file_api.client.post(
        BASE + "/process/parts/match-op-types-confirm",
        json={
            "request_key": "bind-explicit-stale-" + uuid.uuid4().hex,
            "write_token": explicit_prev["write_context"]["write_token"],
            "input": {"preview_ref": explicit_prev["preview_ref"]},
        },
    )
    rejected(stale_explicit, "stale_write", 409)
    from core.services.workbench.process.scope import ProcessFactScope

    with monkeypatch.context() as mp_fast_stale:
        mp_fast_stale.setattr(
            ProcessFactScope,
            "matching_part_codes",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("空 refs 票已过期应先在轻量版本核验拦截，不得扫描全表")),
        )
        stale_empty = file_api.client.post(
            BASE + "/process/parts/match-op-types-confirm",
            json={
                "request_key": "bind-empty-stale-" + uuid.uuid4().hex,
                "write_token": preview["write_context"]["write_token"],
                "input": {"preview_ref": preview["preview_ref"]},
            },
        )
    rejected(stale_empty, "stale_write", 409)

    # 5) 只切换默认合并策略（WorkbenchOpTypePolicies，不碰 OpTypes/Suppliers）：显式选择零件的补绑票照常确认，四字段按
    #    供应商现行周期补齐，不建外协段。
    listed_pick = success(file_api.client.get(BASE + "/entities/part"))
    pick_prev = success(
        file_api.client.post(
            BASE + "/process/parts/match-op-types-preview",
            json={"refs": [file_api.ref(code=pick_part)], "scope": {}, "snapshot_ref": listed_pick["meta"]["snapshot_ref"]},
        )
    )["data"]
    assert file_api.rows("WorkbenchOpTypePolicies", "op_type_id='OP-CHROME'")[0]["default_merge_mode"] == "merged"
    file_api.execute("UPDATE WorkbenchOpTypePolicies SET default_merge_mode='separate' WHERE op_type_id='OP-CHROME'")
    picked = success(
        file_api.client.post(
            BASE + "/process/parts/match-op-types-confirm",
            json={
                "request_key": "bind-explicit-policy-ok-" + uuid.uuid4().hex,
                "write_token": pick_prev["write_context"]["write_token"],
                "input": {"preview_ref": pick_prev["preview_ref"]},
            },
        )
    )
    assert picked["result"] == "committed" and picked["data"]["updated_operation_count"] == 2
    assert [
        (op["op_type_id"], op["source"], op["supplier_id"], op["ext_us"], op["ext_group_id"])
        for op in file_api.rows("PartOperations", "part_no=? AND status='active'", (pick_part,))
    ] == [("OP-CHROME", "external", "PROC-S", _SUPPLIER_CYCLE_US, None)] * 2
    assert file_api.rows("ExternalGroups", "part_no=?", (pick_part,)) == []

    # 6) A4：重新预检空 refs 后，不仅切换 WorkbenchOpTypePolicies，且修改无关批次交期/备注（推进 batches 修订），
    #    空 refs 批量补绑确认仍直接成功（绝不因无关批次耦合报 409 stale_write），四字段原地补齐，不建 ExternalGroups；
    #    但工艺主列表自身读票仍覆盖批次统计，续读原列表票应正确检出 snapshot_stale。
    listed2 = success(file_api.client.get(BASE + "/entities/part", query_string={"column_filters": json.dumps(col_filters)}))
    preview2 = success(
        file_api.client.post(
            BASE + "/process/parts/match-op-types-preview",
            json={"refs": [], "scope": {"column_filters": col_filters}, "snapshot_ref": listed2["meta"]["snapshot_ref"]},
        )
    )["data"]
    assert "columns" not in preview2
    file_api.execute("UPDATE WorkbenchOpTypePolicies SET default_merge_mode='merged' WHERE op_type_id='OP-CHROME'")
    file_api.execute("UPDATE Batches SET due_date='2026-12-25', remark='另一标签页改无关批次' WHERE batch_id='PROC-B'")
    # 工艺主列表自身读票仍绑定批次侧修订
    stale_list = file_api.client.get(
        BASE + "/entities/part",
        query_string={"column_filters": json.dumps(col_filters), "snapshot_ref": listed2["meta"]["snapshot_ref"]},
    )
    rejected(stale_list, "snapshot_stale", 409)
    # 空 refs 批量补绑写票只绑正向模板与工种/供应商目录修订，不受无关批次修改影响
    confirmed = success(
        file_api.client.post(
            BASE + "/process/parts/match-op-types-confirm",
            json={
                "request_key": "bind-ext-ok-" + uuid.uuid4().hex,
                "write_token": preview2["write_context"]["write_token"],
                "input": {"preview_ref": preview2["preview_ref"]},
            },
        )
    )
    assert confirmed["result"] == "committed" and confirmed["data"]["updated_operation_count"] == 2
    ops = {row["seq"]: row for row in file_api.rows("PartOperations", "part_no=? AND status='active'", (_EMPTY_PART,))}
    assert ops[10]["op_type_id"] == "OP-CHROME" and ops[10]["source"] == "external"
    assert ops[10]["supplier_id"] == "PROC-S" and ops[10]["ext_us"] == _SUPPLIER_CYCLE_US and ops[10]["ext_group_id"] is None
    assert ops[20]["op_type_id"] == "OP-CHROME" and ops[20]["source"] == "external"
    assert ops[20]["supplier_id"] == "PROC-S" and ops[20]["ext_us"] == _SUPPLIER_CYCLE_US and ops[20]["ext_group_id"] is None
    assert file_api.rows("ExternalGroups", "part_no=?", (_EMPTY_PART,)) == []

    # 7) 详情补绑票同样不受 WorkbenchOpTypePolicies 切换误伤
    form_prev2 = success(
        file_api.post("route-preview", {"mode": "text", "route_raw": "10镀铬20镀铬"}, form_part)
    )["data"]
    file_api.execute("UPDATE WorkbenchOpTypePolicies SET default_merge_mode='separate' WHERE op_type_id='OP-CHROME'")
    form_ok = success(
        file_api.post(
            "route_confirm",
            {
                "request_key": "bind-form-policy-ok-" + uuid.uuid4().hex,
                "write_token": form_prev2["write_context"]["write_token"],
                "input": {"route": {"mode": "text", "route_raw": "10镀铬20镀铬"}, "discard_group_refs": []},
            },
            form_part,
        )
    )
    assert form_ok["result"] == "committed"
    assert file_api.rows("ExternalGroups", "part_no=?", (form_part,)) == []
