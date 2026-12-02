import React from './shared/runtime/react.js';
import A from './TrialAPI.js';
import U from './TrialControls.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import APSPlanAPI from './PlanAPI.js';
import RunHistoryAPI from './RunHistoryAPI.js';
import RunCandidateAPI from './RunCandidateAPI.js';
import { useQuery } from './shared/session/query.js';
import { usePublishedPreview } from './shared/session/preview-session.js';

function Directory({ revision, onOpen, filterBase, fixedBase, disabled = false }) {
  const [collection, setCollection] = React.useState('drafts'), [query, setQuery] = React.useState({ revision, page: 1, size: 20, status: 'all' });
  const [pinnedBase, setPinnedBase] = React.useState(null), [reload, refresh] = React.useReducer(n => n + 1, 0);
  const activeQuery = query.revision === revision ? query : { revision, page: 1, size: query.size, status: query.status };
  const { revision: _, ...cleanQuery } = activeQuery;
  const selectedBase = fixedBase || pinnedBase;
  const q = { ...cleanQuery, ...(selectedBase ? { base_kind: Object.keys(selectedBase)[0], base_ref: Object.values(selectedBase)[0] } : {}) };
  const read = useQuery(signal => A.read('/trial/' + collection, q, signal), [collection, JSON.stringify(q), revision, reload]);
  const data = read.result && read.result.data;
  function reset(patch = {}) { setQuery({ revision, page: 1, size: activeQuery.size, status: activeQuery.status, ...patch }); refresh(); }
  return <section aria-label="试调草稿与试调方案" className="tt-directory"><div className="tt-heading"><U.Tabs value={collection} label="试调列表类别"
    options={[["drafts", '试调草稿'], ['scenarios', '试调方案']]} onChange={value => { setCollection(value); reset({ status: 'all' }); }} />
    <div className="tt-tools"><label>状态 <select aria-label="列表状态" value={activeQuery.status} onChange={e => reset({ status: e.target.value })}>
      {['all', ...(collection === 'drafts' ? Object.keys(WorkbenchTerms.trial_draft_statuses) : ['saved'])].map(s => <option key={s} value={s}>{s === 'all' ? '全部' : WorkbenchTerms.trial_draft_statuses[s]}</option>)}</select></label>
      <label>每页 <select aria-label="列表每页数量" value={activeQuery.size} onChange={e => reset({ size: Number(e.target.value) })}>{[10, 20, 50].map(n => <option key={n}>{n}</option>)}</select></label>
      {(filterBase || selectedBase) && <label className="tt-check"><input type="checkbox" checked={Boolean(selectedBase)} disabled={Boolean(fixedBase)} onChange={e => { setPinnedBase(e.target.checked ? filterBase : null); reset(); }} />仅此原来源</label>}
      <U.Button icon="refresh-cw" aria-label="刷新试调列表" busy={read.loading} onClick={() => reset()} /></div></div>
    <U.ErrorBox error={read.error} />{read.loading && <p role="status">正在读取列表…</p>}
    <div className="tt-directory-scroll"><table className="tt-table" aria-label="试调列表"><caption className="wb-visually-hidden">{"试调列表"}</caption><thead><tr><th scope="col">名称</th><th scope="col">原来源</th><th scope="col">状态</th><th scope="col">安排</th><th scope="col">更新时间</th><th scope="col">记录人</th><th scope="col">操作</th></tr></thead>
      <tbody>{data && data.items.map(r => <tr key={r.detail_target} data-trial-ref={r.open_target.draft_ref || r.open_target.scenario_ref}><td>{r.display_name}</td><td>{r.base_display_name}</td><td>{WorkbenchTerms.trial_draft_status(r.status)}</td>
        <td>{r.task_count}</td><td>{U.timeLabel(r.updated_at)}</td><td>{r.local_operator}</td><td><U.Button icon="arrow-right" disabled={disabled} onClick={() => onOpen(r.open_target)}>打开</U.Button></td></tr>)}</tbody></table>
      {data && !data.items.length && <div className="tt-empty">此范围暂无{collection === 'drafts' ? '试调草稿' : '试调方案'}</div>}</div>
    <U.Pager page={data ? data.page : { number: activeQuery.page, size: activeQuery.size }} label="列表" busy={read.loading || !read.result} onPage={page => setQuery({ ...activeQuery, page, snapshot_ref: read.result.meta.snapshot_ref })} />
  </section>;
}
function SourceCatalog({ onSelect, selected, disabled = false }) {
  const [kind, setKind] = React.useState(selected && selected.candidate_ref ? 'candidate' : 'plan'), [run, setRun] = React.useState(null), [q, setQ] = React.useState({}), [epoch, refresh] = React.useReducer(n => n + 1, 0);
  // 三类来源各走自己的列表读取（计划、排产记录、某次排产的候选），翻页、数据版本与身份都在各自的 API 里核对。
  const query = kind === 'plan' ? { size: 10, ...q } : { page: 1, size: 10, ...q };
  const read = useQuery(signal => kind === 'plan' ? APSPlanAPI.catalog(query, signal)
    : run ? RunCandidateAPI.catalog(run.run_ref, query, signal) : RunHistoryAPI.catalog(RunHistoryAPI.scope(query), signal),
  [kind, run && run.run_ref, JSON.stringify(query), epoch]);
  const d = read.result && read.result.data, rows = d ? kind === 'plan' ? d.plans : run ? d.candidates : d.runs : [];
  return <><U.Tabs label="原来源类型" value={kind} disabled={disabled} options={[["plan", '原正式计划'], ['candidate', '排产候选']]}
    onChange={value => { setKind(value); setRun(null); setQ({}); }} />
    <div className="tt-heading"><span>{run ? '候选来源：' + U.timeLabel(run.accepted_at) : kind === 'plan' ? '正式计划列表' : '排产记录列表'}</span>
      <div className="tt-tools">{run && <U.Button icon="chevron-left" disabled={disabled} onClick={() => { setRun(null); setQ({}); }}>排产记录列表</U.Button>}
        <U.Button icon="refresh-cw" aria-label="刷新原来源列表" disabled={disabled} busy={read.loading} onClick={() => { setQ({}); refresh(); }} /></div></div>
    <U.ErrorBox error={read.error} />{read.loading && <p role="status">正在读取原来源…</p>}
    {d && <div className="tt-source-list">{rows.map(r => {
      const key = kind === 'plan' ? 'plan_ref' : run ? 'candidate_ref' : 'run_ref', id = r[key];
      const title = kind === 'plan' ? WorkbenchTerms.trial_source_label(r) : run ? r.label : U.timeLabel(r.accepted_at) + ' · ' + WorkbenchTerms.run_status(r.state);
      const rowDisabled = disabled || (kind !== 'plan' && (run ? !r.task_count : !r.candidate_count));
      return <div key={id || title} className="tt-source-row">{key === 'run_ref' ? <U.Button icon="arrow-right" disabled={rowDisabled} onClick={() => { setRun(r); setQ({}); }}>{title}</U.Button> :
        <label><input type="radio" name="trial-base" disabled={rowDisabled} checked={!!selected && selected[key] === id} onChange={() => onSelect({ [key]: id }, title)} />{title}</label>}
        <span className="tt-muted">{kind === 'plan' ? r.is_current_official ? WorkbenchTerms.current_official : WorkbenchTerms.historical_official : (r.task_count + ' 道安排')}{run && ' · ' + WorkbenchTerms.candidate_status(r.status)}</span></div>;
    })}{!rows.length && <p className="tt-empty">本页没有可选来源</p>}</div>}
    {kind === 'plan' ? <div className="tt-tools"><U.Button icon="chevron-left" disabled={disabled || read.loading || !q.cursor} onClick={() => setQ({})}>第一页</U.Button>
      <U.Button icon="chevron-right" disabled={disabled || read.loading || !d || !d.page.has_more} onClick={() => setQ({ cursor: d.page.next_cursor, snapshot_ref: read.result.meta.snapshot_ref })}>下一页</U.Button></div> :
      <U.Pager label="来源" page={d ? d.page : { number: query.page, size: query.size }} busy={disabled || read.loading || !d} onPage={page => setQ({ ...q, page, snapshot_ref: read.result.meta.snapshot_ref })} />}
  </>;
}
// initialScope 是试调导航带入的显示范围，没有范围时是 {}。
function Create({ initialBase, initialScope, commands, onClose, fixedBase, onExisting }) {
  const [base, setBase] = React.useState(initialBase || null), [label, setLabel] = React.useState('');
  const [choosing, setChoosing] = React.useState(!initialBase), [agreedFor, setAgreedFor] = React.useState(null);
  const baselineKey = React.useMemo(() => JSON.stringify(initialBase || null), []);
  const baseKey = JSON.stringify(base);
  const subjectKey = base ? JSON.stringify([base, initialScope]) : null;
  const guardId = React.useId();
  // 新增预检归本窗，经发布门发布：重检被服务端明确否决或判旧由发布门撤下；新增命令被明确拒绝时，试调命令会话交出的 rejection
  // 让发布门按票撤下拒绝前读到的那份预检，只能重新核对原来源；新预检发布即结束上一笔新增失败（commands.clearRejection）。
  const preview = usePublishedPreview({
    intent: commands,
    guardOwner: guardId,
    getSubject: () => subjectKey,
    tokenOf: value => value.data.write_context.write_token,
  });
  const d = !choosing && preview.value ? preview.value.data : null;
  // 勾选只属于勾选时那份已发布预检：预检换新或被撤下，勾选随之失效。
  const agreed = d !== null && agreedFor === preview.value;
  const guardOwner = WorkbenchGuards.useDirtyGuard({ owner: guardId, dirty: baseKey !== baselineKey || agreed || commands.busy || !!commands.unconfirmed,
    message: commands.unconfirmed ? '上次新增试调结果尚未确认，离开前请先核对试调列表。' : '新增试调的来源选择或确认还没提交。' });
  // A source carried in from the plan or candidate page is checked at once so its name and version show instead of a placeholder.
  React.useEffect(() => {
    if (initialBase && !commands.isUnconfirmed()) {
      preview.run(signal => A.preview(initialBase, initialScope, signal));
    }
  }, []);
  const actionBusy = commands.busy || preview.loading || Boolean(commands.refreshing);
  const editLocked = actionBusy || Boolean(commands.unconfirmed);
  async function close(detail) {
    if (commands.busy) return;
    if (!(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) && !await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
    preview.cancel();
    if (commands.unconfirmed) { commands.abandon(); preview.clear(); }
    onClose();
  }
  function select(value, title) {
    commands.clearRejection();
    preview.clear();
    setBase(value); setLabel(title); setChoosing(false);
  }
  async function recheckSource() {
    if (!base || actionBusy) return;
    await preview.run(signal => {
      setChoosing(false);
      return A.preview(base, initialScope, signal);
    });
  }
  async function changeSource() {
    if (commands.busy) return;
    if (commands.unconfirmed) {
      if (!await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
      commands.abandon();
    } else commands.clearRejection();
    preview.clear(); setChoosing(true);
  }
  async function openExisting() {
    if (commands.busy || !await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
    preview.cancel();
    if (commands.unconfirmed) { commands.abandon(); preview.clear(); }
    onExisting();
  }
  const sourceType = base && base.candidate_ref ? '排产候选' : '正式计划';
  const sourceName = d ? WorkbenchTerms.trial_source_label(d.base_identity) : label || (base ? '已带入' + sourceType + '，请核对来源' : '尚未选择');
  function replayCreate() {
    preview.clearError();
    return commands.replay();
  }
  function confirmCreate() {
    if (commands.unconfirmed) return replayCreate();
    preview.clearError();
    return commands.execute({ action: 'create', input: A.createInput(base, initialScope) }, d.write_context.write_token);
  }
  return <U.Modal title="从原来源新增试调" icon="square-pen" onClose={close} guardOwner={guardOwner} locked={commands.busy}
    footer={<><U.Button icon="x" disabled={commands.busy} onClick={close}>取消</U.Button>
      {onExisting && <U.Button icon="folder-open" disabled={commands.busy} onClick={openExisting}>打开已有草稿</U.Button>}
      <U.Button icon="refresh-cw" disabled={!base || actionBusy} onClick={recheckSource}>核对原来源</U.Button>
      <U.Button icon="plus" className="btn primary" reason={commands.unconfirmed ? '' : choosing ? '请先完成来源选择并核对原来源' : !d ? '请先核对原来源' : !agreed ? '请先勾选确认' : ''}
        disabled={actionBusy || (!commands.unconfirmed && (choosing || !d || !agreed))}
        onClick={confirmCreate}>确认新增草稿</U.Button></>}>
    <div className="trial-modal-body">{!fixedBase && choosing && <SourceCatalog selected={base} onSelect={select} disabled={editLocked} />}
      <section aria-label="已选择的试调来源"><div className="tt-heading"><strong>{base ? '来源类型：' + sourceType : '请选择试调来源'}</strong>
        {!fixedBase && base && !choosing && <U.Button icon="refresh-cw" disabled={commands.busy} onClick={changeSource}>更换来源</U.Button>}</div>
        <p>已选择：{sourceName}</p>{base && <WorkbenchReference value={Object.values(base)[0]} />}</section>
      <U.ErrorBox error={preview.error} /><U.ErrorBox error={commands.error} />
      {commands.unconfirmed && !commands.busy && <U.Button icon="refresh-cw" className="btn primary" disabled={preview.loading || Boolean(commands.refreshing)} onClick={replayCreate}>重试核对上次结果</U.Button>}
      {preview.loading && <p role="status">正在核对完整原来源…</p>}{d && <><p>将完整复制原方案的 {d.task_count} 道安排。</p>
        <U.Issues rows={d.validation.issues} /><label className="tt-check"><input type="checkbox" checked={agreed} disabled={editLocked} onChange={e => setAgreedFor(e.target.checked ? preview.value : null)} />确认基于此来源新增独立草稿，正式计划保持不变</label></>}
    </div></U.Modal>;
}
const TrialCatalog = { Directory, Create };
export { TrialCatalog, Directory, Create };
export default TrialCatalog;
