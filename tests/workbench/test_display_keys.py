"""Display identities preserve exact values, file positions and saved read state."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.models.workbench_calibration import normalize_calibration_filters
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_master_overview import MasterOverviewScope
from core.models.workbench_process_table_query import ProcessTablePageRequest, normalize_process_column_filters
from core.models.workbench_resource_table_query import normalize_column_filters
from core.services.system import runtime_log_reader
from core.services.workbench.calibration.method import CalibrationSuggestion
from core.services.workbench.calibration.table import facet_data
from core.services.workbench.facts import table_index
from core.services.workbench.facts.system_reads import _runtime_rows, backup_records
from core.services.workbench.facts.table_cells import number_cell, relation_cell, text_cell
from core.services.workbench.facts.table_index import ResourceTableIndex
from core.services.workbench.master.overview import MasterOverviewReadScope
from core.services.workbench.master.overview_graph import MasterOverviewGraph
from core.services.workbench.process.table import ProcessTable, process_table_cells
from core.services.workbench.system.maintenance_records import _event
from core.shared.strict_json import canonical_json
from tests._support.node_runtime_support import run_node

ROOT = Path(__file__).resolve().parents[2]


def browser(data, program):
    bootstrap = r"""
const assert=require('node:assert/strict'), fs=require('node:fs'), path=require('node:path'), vm=require('node:vm');
const {compile}=require('./scripts/workbench/compile.cjs');
const {createHookHost}=require('./tests/_support/hook_host.cjs');
const data=JSON.parse(fs.readFileSync(0,'utf8')), window={__wbStubs:{'ResourceControls.jsx':{},'MasterOverviewTable.jsx':{}}}, React={};
const context=vm.createContext({window,React});
const plain=value=>JSON.parse(JSON.stringify(value)), app='frontend/workbench/app/';
const files=['shared/network/transport.js','resource-contract.js','ResourceTableFilterModel.js','ProcessContract.js','ProcessReadView.js',
  'CalibrationAPI.js','MasterOverviewContract.js','SystemMaintenanceAPI.js','ResourceWorkspace.jsx','MasterOverviewWorkspace.jsx'];
    for(const file of compile({sources:files.map(name=>({path:name,code:fs.readFileSync(app+name,'utf8')}))}).outputs)
      vm.runInContext(file.code,context,{filename:file.path});
"""
    run_node(["-e", bootstrap + "{\n" + program + "\n}"], input=json.dumps(data), cwd=ROOT)


def test_exact_issue_and_cell_keys_filter_and_restore_the_same_business_values():
    ref, operation = "b" * 48, "c" * 48
    graph = MasterOverviewGraph(SimpleNamespace(ref=lambda *_: ref))
    entity = graph.add("part", "P1", "P1", "Part")
    issue = graph.issue(entity, "hours.missing", "缺工时", "没有工时", operation_ref=operation)
    assert graph.issue(entity, "hours.missing", "同一项", "补充说明", operation_ref=operation) is issue
    graph.issue(entity, "hours.missing", "相关项", "关联不同", operation_ref=operation, related_ref="d" * 48)
    assert json.loads(issue["issue_ref"]) == [entity["key"], "hours.missing", operation, None, None]
    assert len(graph._issue_index) == 2 and all(isinstance(key, tuple) for key in graph._issue_index)
    scope_view = MasterOverviewReadScope.from_graph(SimpleNamespace(), graph)
    master = scope_view.page(MasterOverviewScope(), 1)

    cell = text_cell("  e\u0301 \t A  ")
    assert cell.key == text_cell("é A").key == canonical_json({"type": "text", "value": "é A"})
    assert number_cell(7.0, " 小时 ").key == number_cell(7, "小时").key
    assert number_cell(7, "小时").key != number_cell(7, "件").key
    assert relation_cell([" B ", "A"]).key == relation_cell(["A", "B"]).key
    assert text_cell(None).key != text_cell("").key != number_cell(None).key
    cells = {"first": {"label": cell}, "second": {"label": text_cell("other")}}
    index = ResourceTableIndex({key: {"code": key} for key in cells}, cells)
    condition = {"label": {"mode": "include", "values": [cell.key]}}
    filters = normalize_column_filters(condition, "machine")
    query = SimpleNamespace(kind="machine", category=None, column_filters=filters, sort="label", direction="asc")
    assert index.matching_keys(query) == ["first"]
    query.column_filters = normalize_process_column_filters({"label": {"mode": "exclude", "values": [cell.key]}})
    assert index.matching_keys(query) == ["second"]
    assert normalize_calibration_filters({"part_no": condition["label"]})["part_no"]["values"] == [cell.key]
    browser({"master": master, "key": cell.key, "ref": ref}, r"""
const C=context.__wbRuntime.getModule('MasterOverviewContract.js'), M=context.__wbRuntime.getModule('ResourceTableFilterModel.js'),
  ResourceWorkspace=context.__wbRuntime.getModule('ResourceWorkspace.jsx'), CalibrationAPI=context.__wbRuntime.getModule('CalibrationAPI.js'),
  ref=data.ref, fresh=data.key;
const filters={spec:{mode:'exclude',values:[fresh]}}, label={mode:'include',values:[fresh]};
assert.deepEqual(plain(M.rules({spec:{mode:'exclude',values:[fresh,fresh]},label})),{label,spec:filters.spec});
assert.throws(()=>M.rule({mode:'include',values:['']}));
const resourceView={scope:{query:'保留范围',status:'active',page:3,size:20,sort:'business_code',direction:'asc',column_filters:filters},
  selected_refs:[ref],sort_active:true,detail:null};
const resource=ResourceWorkspace.navigation({source:'production',kind:'material',read_view:resourceView});
assert(!resource.error); assert.equal(resource.context.read_view.scope.page,3);
assert.deepEqual(plain(resource.context.read_view.scope.column_filters),filters);
assert.deepEqual(plain(resource.context.read_view.selected_refs),[ref]); assert.equal(resource.context.read_view.scope.query,'保留范围');
const processView={scope:{query:'保留工艺',page:5,size:20,sort:[],stage:'route',column_filters:{label}},selected_refs:[ref],entity_ref:ref};
const process=ResourceWorkspace.navigation({source:'production',kind:'part',read_view:processView});
assert(!process.error); assert.equal(process.context.read_view.scope.page,5);
assert.deepEqual(plain(process.context.read_view.selected_refs),[ref]); assert.equal(process.context.read_view.entity_ref,ref);
const calibration=CalibrationAPI.initial({scope:{query:'保留校准',part_ref:ref,column_filters:{part_no:label}},
  table:{page:4,size:20,sort:'part_no',direction:'asc'},selected:ref});
assert.equal(calibration.page,4); assert.equal(calibration.part_ref,ref);
assert.deepEqual(plain(calibration.column_filters),{part_no:label});
const saved={scope:plain(C.scope({view:'issues',domain:'part',query:'保留资料'})),page:6,detail_page:3,section:'relations',
  selected:{domain:'part',entity_ref:ref,issue_ref:'e'.repeat(48)}};
const masterMod=context.__wbRuntime.getModule('MasterOverviewWorkspace.jsx');
assert.equal(masterMod.readContext,undefined,'MasterOverviewWorkspace 不再导出仅供测试的 readContext');
assert.equal(masterMod.Statistics,undefined,'MasterOverviewWorkspace 不再导出仅供测试的 Statistics');
assert.equal(masterMod.ListTabs,undefined,'MasterOverviewWorkspace 不再导出仅供测试的 ListTabs');
async function mountMaster(readView, rows){
  const host=createHookHost(), mounted=host.scope(), listCalls=[], detailProps=[];
  let currentResult=null;
  const react={createElement:(type,props,...children)=>({type,props:{...props,children}}),Fragment:'fragment',...host.hooks};
  const win={addEventListener(){},removeEventListener(){},__wbStubs:{
    'ResourceControls.jsx':{Button:'button',ErrorBox:'error',MetricValue:'metric'},
    'MasterOverviewTable.jsx':{Table:'table',Tabs:'tabs',Pager:'pager'},
    'MasterOverviewAPI.js':{
      list:async (scope,page)=>{listCalls.push({scope:plain(scope),page});return {data:{scope,rows,overview:{stats:{entities:1,issues:1,affected:1,relations:0},domains:C.domains.map(([id])=>({id,count:0,attention:0,unknown:0}))},default_op_type_category:'internal',selected_detail:null,page:{number:page,size:scope.size,total:rows.length,pages:1}},meta:{snapshot_ref:'s'.repeat(32),as_of:'2026-10-01T08:00:00'}};},
      detail:async ()=>({data:{entity:{domain:'part',ref},counts:{issues:1,relations:0,fields:0},rows:[],page:{number:1,pages:1,total:0,size:10}}}),
    },
    'shared/network/transport.js':{saveBlob(){}},
    'WorkbenchPageContext.jsx':{useSnapshot(){}},
    'WorkbenchTerms.js':{data_as_of:String,download_started:String},
    'WorkbenchFormat.js':{dateTime:String},
    'MasterOverviewDetail.jsx':props=>{detailProps.push(props);return null;},
    'shared/session/query.js':{useQuery:(loader,_deps,opts)=>{
      if(opts&&opts.enabled===false)return {loading:false,error:null,result:null,shown:null,reload(){}};
      if(!currentResult){loader({aborted:false}).then(res=>{currentResult=res;});}
      return {loading:!currentResult,error:null,result:currentResult,shown:currentResult,reload(){}};
    }},
  }};
  const ctx=vm.createContext({window:win,React:react});
  for(const file of compile({sources:['shared/contract/kit.js','MasterOverviewContract.js','MasterOverviewWorkspace.jsx'].map(name=>({path:name,code:fs.readFileSync(app+name,'utf8')})),check_combined:false}).outputs)
    vm.runInContext(file.code,ctx,{filename:file.path});
  const {MasterOverviewWorkspace}=ctx.__wbRuntime.getModule('MasterOverviewWorkspace.jsx');
  const walk=node=>{if(!node||typeof node!=='object')return;if(typeof node.type==='function')return walk(node.type(node.props));for(const child of [].concat((node.props&&node.props.children)||[]).flat(Infinity))walk(child);};
  walk(mounted.render('root',()=>MasterOverviewWorkspace({onNavigate(){},initialContext:{read_view:readView}})));
  await Promise.resolve(); await Promise.resolve();
  walk(mounted.render('root',()=>MasterOverviewWorkspace({onNavigate(){},initialContext:{read_view:readView}})));
  mounted.unmount();
  return {listCall:listCalls[0],detail:detailProps.at(-1)};
}
(async ()=>{
  const r1=await mountMaster(saved,[{domain:'part',ref,issue_ref:'e'.repeat(48)}]);
  assert.deepEqual(r1.listCall,{scope:saved.scope,page:6});
  assert.equal(r1.detail.selected.entity_ref,ref); assert.equal(r1.detail.selected.issue_ref,'e'.repeat(48));
  assert.equal(r1.detail.section,'relations'); assert.equal(r1.detail.page,3);
  const realIssueRef=data.master.rows[0].issue_ref;
  const r2=await mountMaster({...saved,selected:{...saved.selected,issue_ref:realIssueRef}},[{domain:'part',ref,issue_ref:realIssueRef}]);
  assert.equal(r2.detail.selected.entity_ref,ref); assert.equal(r2.detail.selected.issue_ref,realIssueRef);
  const r3=await mountMaster({...saved,selected:null},[{domain:'part',ref,issue_ref:realIssueRef}]);
  assert.equal(r3.detail.selected,null);
})().catch(error=>{console.error(error);process.exitCode=1;});
""")


def _part(ref, label, stage):
    return {"ref": ref, "business_code": ref.upper(), "label": label, "fields": {"route_raw": None},
            "workflow": {"stage": stage}, "relationships": {"operation_count": 1}}


def test_process_and_calibration_facets_count_rows_passing_every_other_column_filter(monkeypatch):
    entities = [_part("p1", "甲", "route"), _part("p2", "甲", "ready"), _part("p3", "乙", "route")]
    cells = {entity["ref"]: process_table_cells(entity) for entity in entities}
    query = ProcessTablePageRequest(column_filters={"label": {"mode": "include", "values": [cells["p1"]["label"].key]},
                                                    "stage": {"mode": "include", "values": [cells["p1"]["stage"].key]}})
    table = ProcessTable(entities)
    # 本列的筛选不算：数“名称”时只套“阶段”筛选（p1、p3），数“阶段”时只套“名称”筛选（p1、p2）。
    labels = table.facet_index(query, "label").facets("label", "", 1, 100)
    assert labels["row_count"] == 2 and [(row["label"], row["count"]) for row in labels["options"]] == [("乙", 1), ("甲", 1)]
    stages = table.facet_index(query, "stage").facets("stage", "", 1, 100)
    assert stages["row_count"] == 2 and [row["count"] for row in stages["options"]] == [1, 1]
    assert table.facet_index(query, "label").facet_selection("label", "")["keys"] == [cells["p3"]["label"].key, cells["p1"]["label"].key]
    # 四张表共用一份筛选值信封：翻过头、全选超上限，文案和状态都一样。
    with pytest.raises(WorkbenchCommandRejected) as stale:
        table.facet_index(query, "label").facets("label", "", 2, 100)
    assert (stale.value.code, str(stale.value)) == ("snapshot_stale", "翻页位置已失效，请回到第 1 页重新查询。")
    monkeypatch.setattr(table_index, "MAX_FACET_KEYS", 1)
    # 全选超上限在排序命中值之前就拒绝。
    monkeypatch.setattr(table_index, "_ordered", lambda _options: pytest.fail("全选超上限要在排序之前拒绝"))
    rows = [
        CalibrationSuggestion(
            template_operation_ref=ref,
            template_revision=1,
            part_ref="p" * 48,
            part_no="P",
            part_name=name,
            sequence=1,
            operation_label="车",
            source="unknown",
            old_unit_us=None,
            sample_count=0,
            eligible_sample_count=0,
            candidate_count=0,
            excluded_count=0,
            sample_refs=(),
            suggested_unit_us=None,
            exclusion_reasons=(),
            missing_sample_count=None,
            sample_gap_message=None,
            status="insufficient_data",
            deviation_percent=None,
            absolute_deviation_percent=None,
            deviation_basis="insufficient_data",
            over_20_percent=False,
            blocked_reasons=(),
        )
        for ref, name in (("s1", "甲"), ("s2", "乙"))
    ]
    for selection in (
        lambda: table.facet_index(query, "label").facet_selection("label", ""),
        lambda: facet_data(rows, "part_no", "", 1, 100, selection=True),
    ):
        with pytest.raises(WorkbenchCommandRejected) as capped:
            selection()
        assert (capped.value.code, capped.value.status) == ("capacity_exceeded", 413)


def test_runtime_file_origins_distinguish_duplicates_and_survive_append_and_truncation(tmp_path, monkeypatch):
    path = tmp_path / "aps.log"
    prefix = "前言\n".encode()
    entry = "2026-10-13 08:00:00 [INFO] 同一行\n正文\n".encode()
    path.write_bytes(prefix + entry + entry)
    public = runtime_log_reader.read_log_entries_tail(str(path))
    assert all(set(row) == {"head", "body", "level"} for row in public)
    origins = runtime_log_reader.read_log_entries_tail(str(path), include_origin=True)
    assert [row["_origin"]["offset"] for row in origins] == [len(prefix) + len(entry), len(prefix), 0]
    before, _ = _runtime_rows(str(tmp_path), path.name)
    assert len({row["key"] for row in before}) == 3
    with path.open("ab") as stream:
        stream.write(entry)
    after, _ = _runtime_rows(str(tmp_path), path.name)
    assert [row["key"] for row in after[1:]] == [row["key"] for row in before]
    assert all("_origin" not in row and "offset" not in row for row in after)
    assert json.loads(after[0]["key"])[2]["offset"] == len(prefix) + 2 * len(entry)
    monkeypatch.setattr(runtime_log_reader, "TAIL_BLOCK_SIZE", 64)
    monkeypatch.setattr(runtime_log_reader, "MAX_ENTRY_BYTES", 128)
    long_entry = entry + ("长正文" * 200).encode("utf-8") + b"\n"
    path.write_bytes(prefix + long_entry + entry)
    truncated = runtime_log_reader.read_log_entries_tail(str(path), include_origin=True)
    assert truncated[0]["_origin"]["offset"] == len(prefix) + len(long_entry)
    assert truncated[1]["_origin"]["offset"] == len(prefix)
    assert runtime_log_reader.TRUNCATION_MARKER in truncated[1]["body"]
    assert truncated[-1]["_origin"]["offset"] == 0
    monkeypatch.setattr(runtime_log_reader, "ENTRY_HUNT_BUDGET_BYTES", 256)
    path.write_bytes(b"x" * 1000)
    unanchored = runtime_log_reader.read_log_entries_tail(str(path), include_origin=True)
    assert unanchored[0]["head"] == runtime_log_reader.NO_ANCHOR_HEAD
    assert unanchored[0]["_origin"]["offset"] == 1000 - 128 // 2


def test_system_display_keys_use_file_metadata_and_event_identity_and_restore_saved_selection(tmp_path):
    path = tmp_path / "aps_backup_manual.db"
    path.write_bytes(b"metadata-only")
    before, issues = backup_records(str(tmp_path))
    assert not issues and len(before) == 1
    key = json.loads(before[0]["key"])
    assert key == ["backup_file", path.name, before[0]["_signature"]]
    assert backup_records(str(tmp_path))[0][0]["key"] == before[0]["key"]
    path.write_bytes(b"metadata-changed")
    assert backup_records(str(tmp_path))[0][0]["key"] != before[0]["key"]
    event = _event("cleanup", "operation_audit", 7, "2026-10-13T08:00:00", "succeeded", "清理", {"count": 1})
    changed = _event("cleanup", "operation_audit", 7, "2026-10-13T09:00:00", "failed", "清理", {"error": "changed"})
    assert event["key"] == changed["key"] == canonical_json(["operation_audit", "7"])
    assert _event("cleanup", "latest_job_state_only", 7, None, "unknown", "最近状态", {})["key"] != event["key"]
    file = {name: value for name, value in before[0].items() if not name.startswith("_")}
    file.update(record_kind="backup_file", backup_ref="fixture-backup", write_context={"write_token": "fixture-write"})
    browser({"file": file}, r"""
const A=context.__wbRuntime.getModule('SystemMaintenanceAPI.js'), filters={query:'保留',file:'aps.log'};
assert.strictEqual('collection' in A, false);
for(const kind of ['logs','backups']) {
  const saved={filters,page:3,selection:{key:data.file.key,...(kind==='backups'?{record_kind:'backup_file'}:{})}};
  const result=A.pageContext({tab:kind,records:{[kind]:saved}}).records[kind];
  assert.deepEqual(plain(result.selection),saved.selection); assert.equal(result.page,3);
  assert.equal(result.filters.query,'保留'); assert.equal(result.filters.file,'aps.log');
}
// The only writer (SystemMaintenanceRecords) saves { key, record_kind }; a selection carrying anything else is refused.
assert.strictEqual('recordContext' in A, false);
assert.throws(()=>A.pageContext({records:{backups:{filters,page:3,selection:{key:data.file.key,record_kind:'backup_file',backup_ref:'old-token'}}}}),/失效/);
const selected=A.pageContext({records:{backups:{filters,page:3,selection:{key:data.file.key,record_kind:'backup_file'}}}}).records.backups;
assert.equal(selected.selection.key,data.file.key);
""")
