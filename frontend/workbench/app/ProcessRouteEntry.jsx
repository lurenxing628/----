import React from './shared/runtime/react.js';
import P from './ProcessContract.js';
import APSProcessAPI from './ProcessAPI.js';
import APSResourceAPI from './resource-api.js';
import { useQuery } from './shared/session/query.js';
import { rejectSent } from './shared/session/command-session.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import E from './ProcessStageEditor.jsx';
import D from './ProcessRouteDraft.js';
import { Button, Modal, ErrorBox, Issues } from './ResourceControls.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { Feedback } from './ResourceForms.jsx';
import { failure, isBlankPySpace } from './shared/contract/kit.js';

// The op_type page caps at 200 rows (core/models/workbench_resource_query.py), so a single read is the whole candidate list it can offer.
const OP_TYPE_PAGE_SIZE = 200;
function Preview({ result }) {
  const d = result.data, paging = E.usePage(d.operations);
  return <section data-process-preview>
    <h3>路线预检</h3><Issues issues={result.warnings} />
    <p role="status">{d.can_confirm_route ? '输入有效，尚未保存。' : '输入存在待处理问题，尚未保存。'} 工序 {d.counts.operations} · 已识别 {d.counts.recognized} · 未识别 {d.counts.unknown}</p>
    {d.diagnostics.length > 0 && <div className="match-note is-block" role="alert">{d.diagnostics.map((row, index) => <div key={index}>{row.severity === 'error' ? '错误' : '警告'}{row.sequence !== undefined ? ' · 工序 ' + row.sequence : ''}：{row.message}</div>)}</div>}
    <dl className="process-fields"><dt>整理后的路线</dt><dd>{d.normalized_input}</dd></dl>
    <p>原模板：工序 {d.baseline.operation_count} · 外协组 {d.baseline.external_group_count} · {d.baseline.has_published_template ? '已有发布模板' : '无发布模板'}</p>
    <dl className="process-fields">{[['added', '新增序号'], ['removed', '移除序号'], ['retained', '保留序号'], ['same_sequence_changed', '同序号内容变化']].map(([key, label]) =>
      <React.Fragment key={key}><dt>{label}</dt><dd>{d.changes[key].length ? d.changes[key].join('、') : '无'}</dd></React.Fragment>)}</dl>
    <div className="wb-table-frame wb-table-shell" data-sticky-head><table className="tbl wb-table" aria-label="路线预检工序" style={{ minWidth: 900, tableLayout: 'fixed' }}><caption className="wb-visually-hidden">{'路线预检工序'}</caption>
      <thead><tr><th scope="col" style={{ width: 90 }}>工序号</th><th scope="col" style={{ width: 160 }}>工种</th><th scope="col" style={{ width: 110 }}>建议归属</th><th scope="col" style={{ width: 150 }}>供应商</th><th scope="col" style={{ width: 130 }}>周期（天）</th><th scope="col">依据 / 问题</th></tr></thead>
      <tbody>{paging.rows.map((row, index) => <tr key={index}><td>{row.sequence}</td><td>{row.op_type_name}<div className="muted">{row.op_type_ref === null ? '未识别' : '已识别'}</div></td>
        <td>{P.sourceLabel(row.source_suggestion)}</td><td>{row.supplier_label === null ? '未选' : row.supplier_label}</td><td>{P.valueText(row.external_days)}</td>
        <td>{row.basis}<Issues issues={row.issues} /></td></tr>)}</tbody>
    </table></div><E.Pager paging={paging} />
  </section>;
}
// Opening the editor and taking an unedited latest route follow one rule:
// a route without operations shows its saved route text and one blank row.
const openingText = (data, rows) => rows.length ? D.serialize(rows) : data.fields.route_raw === null ? '' : data.fields.route_raw;
const openingRows = rows => rows.length ? rows : [{ seq: '', op_type_name: '' }];
// context 是路线草稿依据的那次详情读取；basis 是 ProcessDetail 持有的这道零件的权威详情读取，现值与 context 不同、且到达时决定留待核对，就是待核对。
// 路线预检与解析消费读快照票，确认消费预检签出的票。
function ProcessRouteEntry({ basis, command, guardOwner, onClose, onDirty, onReloadPart, reloadingPart, refreshState, onRefresh, active, disabled, subjectRetired }) {
  const [context, setContext] = React.useState(basis.current);
  const current = basis.current, loadFailed = basis.loadFailed;
  const retired = Boolean(subjectRetired);
  const entity = context.data, sequence = React.useRef(0), request = React.useRef(null);
  const initialRows = React.useRef(null);
  if (initialRows.current === null) initialRows.current = D.fromEntity(entity);
  const [mode, setMode] = React.useState('text'), [routeRaw, setRouteRaw] = React.useState(() => openingText(entity, initialRows.current));
  const [rows, setRows] = React.useState(() => openingRows(initialRows.current).map(row => ({ ...row, key: ++sequence.current })));
  const draftText = mode === 'text' ? routeRaw : D.serialize(rows), baselineDraft = React.useRef(openingText(entity, initialRows.current));
  React.useLayoutEffect(() => { onDirty('route', !retired && draftText !== baselineDraft.current); }, [draftText, context, retired, onDirty]);
  // 确认保存送出的是路线预检签出的写票；确认被拒或重检被服务端明确拒绝即撤下（规则见 preview-session.js）。
  const preview = usePublishedPreview({
    intent: command,
    guardOwner,
    getSubject: () => (active ? entity.ref : null),
    tokenOf: value => value.response.data.write_context.write_token
  });
  const [localBusy, setLocalBusy] = React.useState(false);
  const [localError, setLocalError] = React.useState(null);
  const [parseResult, setParseResult] = React.useState(null);
  const [refreshed, setRefreshed] = React.useState(false);
  const [discarded, setDiscarded] = React.useState([]);
  // 宿主发布的新读取只在到达时决定一次（见下方 effect），checked 记下决定留待核对的那份；自动接纳的读取不挂核对、不算差异。
  const [checked, setChecked] = React.useState(null);
  const review = current !== context && current === checked ? current : null;
  const [mergeReview, setMergeReview] = React.useState(null), [mergeChoices, setMergeChoices] = React.useState({});
  const published = preview.value;
  const previewResult = (published && published.response) || parseResult;
  const shownError = localError || preview.error;
  const paging = E.usePage(rows), done = command.phase === 'done';
  const busy = preview.loading || localBusy || Boolean(reloadingPart) || Boolean(refreshState.loading) || Boolean(command.refreshing);
  const closeLocked = command.busy || busy;
  const blocked = disabled || command.busy || done, editLocked = blocked || retired || Boolean(command.unconfirmed);
  const stale = !command.ledger.usable(context, context.meta.snapshot_ref);
  // Read the op_type catalog once on entry so the row inputs can suggest real names. Free text stays allowed and
  // the server route preflight remains the only authority on what is recognized.
  const opTypeListId = React.useId();
  const opTypes = useQuery(signal => APSResourceAPI.forNamespace('resources').list('op_type', { query: '', page: 1, size: OP_TYPE_PAGE_SIZE }, signal),
    [], { enabled: mode === 'rows' });
  const opTypeNames = React.useMemo(() => opTypes.result ? Array.from(new Set(opTypes.result.data.entities.map(item => item.label).filter(Boolean))) : [],
    [opTypes.result]);
  function abort() { if (request.current) request.current.abort(); request.current = null; }
  React.useEffect(() => () => abort(), []);
  React.useEffect(() => { if (!command.unconfirmed) invalidate(); }, [disabled, active]);
  // 别处发布的新读取到达：窗口收起、草稿未动、没有预检/解析/错误、依据未被判过期时直接接纳；
  // 否则记成待核对，撤下建在旧读取上的预检与合并，等用户核对。本窗刷新来的读取随发布就记成待核对（reloadDetail），不经这里。
  React.useLayoutEffect(() => {
    if (current === context || current === checked) return;
    if (!active && !command.unconfirmed && !stale && draftText === baselineDraft.current && !published && !parseResult && !shownError) { acceptFresh(current); return; }
    setChecked(current);
    if (!command.unconfirmed) invalidate();
    setMergeReview(null); setMergeChoices({});
  }, [current]);
  function invalidate() {
    abort();
    preview.clear();
    setLocalBusy(false);
    setLocalError(null);
    setParseResult(null);
    setRefreshed(false);
    setDiscarded([]);
  }
  function edited() { invalidate(); setMergeReview(null); setMergeChoices({}); }
  function recordError(error) {
    setLocalBusy(false);
    setParseResult(null);
    setLocalError(error);
  }
  async function close() {
    if (closeLocked) return;
    if (done) {
      abort();
      preview.cancel();
      command.reset();
      onClose({ resetDone: true });
      return;
    }
    if (command.unconfirmed) {
      if (!await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
      command.abandon();
    }
    abort();
    preview.cancel();
    onClose();
  }
  function changeRow(key, patch) { edited(); setRows(current => current.map(row => row.key === key ? { ...row, ...patch } : row)); }
  async function parsedDraft(snapshot) {
    const controller = new AbortController(); request.current = controller;
    try {
      const body = P.previewBody(mode, routeRaw, rows, snapshot);
      const response = await APSProcessAPI.routePreview(entity.ref, body, controller.signal);
      if (controller.signal.aborted || request.current !== controller) return null;
      const syntaxInvalid = !response.data.operations.length || response.data.diagnostics.some(row => row.severity === 'error');
      if (syntaxInvalid) {
        setLocalBusy(false);
        setParseResult(response);
        setLocalError(failure('当前输入还不能准确识别，已保留原输入。请按路线预检提示修正后再继续。'));
        return null;
      }
      return response.data.operations.map(row => ({ seq: String(row.sequence), op_type_name: row.op_type_name }));
    } catch (error) {
      if (controller.signal.aborted) return null;
      rejectSent(command.ledger, snapshot, error);
      throw error;
    }
    finally { if (request.current === controller) request.current = null; }
  }
  async function switchMode(next) {
    if (next === mode || editLocked || review || loadFailed || stale || busy) return;
    if (isBlankPySpace(draftText)) {
      invalidate(); setRows([{ key: ++sequence.current, seq: '', op_type_name: '' }]); setRouteRaw(''); setMode(next); return;
    }
    invalidate(); setLocalBusy(true);
    try {
      const parsed = await parsedDraft(context.meta.snapshot_ref);
      if (!parsed) return;
      setRows(parsed.map(row => ({ ...row, key: ++sequence.current }))); setRouteRaw(D.serialize(parsed)); setMode(next);
      setLocalBusy(false); setLocalError(null); setParseResult(null);
    } catch (error) { recordError(error); }
  }
  function acceptMerged(mergedRows) {
    const target = review;
    const nextRows = mergedRows.map(row => ({ ...row, key: ++sequence.current })), text = D.serialize(mergedRows);
    const latest = D.fromEntity(target.data);
    const advanced = E.advancedDetail(context, target) || stale;
    initialRows.current = latest;
    baselineDraft.current = openingText(target.data, latest);
    setRows(nextRows); setRouteRaw(text); setContext(target); setMergeReview(null); setMergeChoices({}); invalidate();
    const nextDraftText = mode === 'text' ? text : D.serialize(nextRows);
    onDirty('route', !retired && nextDraftText !== baselineDraft.current);
    if (advanced) command.clearRejection({ includeStale: true });
  }
  function acceptFresh(target = review) {
    const latest = D.fromEntity(target.data), text = openingText(target.data, latest), nextRows = openingRows(latest);
    const advanced = E.advancedDetail(context, target) || stale;
    initialRows.current = latest;
    baselineDraft.current = text;
    setRows(nextRows.map(row => ({ ...row, key: ++sequence.current }))); setRouteRaw(text); setContext(target); setMergeReview(null); setMergeChoices({}); invalidate();
    const nextDraftText = mode === 'text' ? text : D.serialize(nextRows);
    onDirty('route', !retired && nextDraftText !== baselineDraft.current);
    if (advanced) command.clearRejection({ includeStale: true });
  }
  async function acceptLatest() {
    if (blocked || retired || loadFailed || busy) return;
    if (mergeReview) { try { acceptMerged(D.resolve(mergeReview, mergeChoices)); } catch (error) { recordError(error); } return; }
    // Nothing was typed or changed locally: there is no draft to merge, so take the latest route as is.
    if (draftText === baselineDraft.current || isBlankPySpace(draftText) && !initialRows.current.length) { acceptFresh(); return; }
    abort(); preview.clear(); setLocalBusy(true); setLocalError(null); setParseResult(null);
    try {
      const parsed = await parsedDraft(review.meta.snapshot_ref);
      if (!parsed) return;
      const merged = D.merge(initialRows.current, parsed, D.fromEntity(review.data));
      if (merged.conflicts.length) { setMergeReview(merged); setMergeChoices({}); setLocalBusy(false); setLocalError(null); setParseResult(null); }
      else acceptMerged(merged.rows);
    } catch (error) { recordError(error); }
  }
  async function preflight() {
    if (blocked || retired || review || loadFailed || stale || busy) return;
    const sent = context.meta.snapshot_ref;
    await preview.run(
      async signal => {
        abort();
        // 本页的解析结果与错误归这次读取；上一笔确认的反馈留到新预检发布时才结束。
        setLocalError(null);
        setParseResult(null);
        const body = P.previewBody(mode, routeRaw, rows, sent);
        const response = await APSProcessAPI.routePreview(entity.ref, body, signal);
        const { snapshot_ref, ...route } = body;
        return { response, route };
      },
      {
        onCommit: () => {
          setRefreshed(false);
          setDiscarded([]);
        },
        onError: err => rejectSent(command.ledger, sent, err)
      }
    );
  }
  async function reloadDetail() {
    if (blocked || retired || busy) return;
    let staged = null;
    await preview.run(
      async signal => {
        abort();
        staged = await onReloadPart(signal);
        if (!staged) return undefined;
        return null;
      },
      {
        canCommit: () => staged.commit(),
        onCommit: () => {
          setChecked(staged.fresh);
          setMergeReview(null);
          setMergeChoices({});
          setLocalError(null);
          setParseResult(null);
          setDiscarded([]);
          setRefreshed(true);
        }
      }
    );
  }
  const affected = published ? published.response.data.affected_groups : [];
  const retiredReason = retired ? '当前零件已删除或不存在，请关闭窗口。' : '';
  const preflightReason = retiredReason || (busy ? '正在读取最新资料。' : loadFailed ? '最新资料尚未刷新成功，请先再次刷新。' : review ? '请先核对最新资料。' : stale ? '零件资料已更新，请先点「刷新最新资料」并核对后再预检。' : '');
  const saveReason = retiredReason || (busy ? '正在读取最新资料。' : loadFailed ? '最新资料尚未刷新成功，请先再次刷新。' : review ? '请先核对最新资料。' : stale ? '零件资料已更新，请先刷新最新资料并重新预检。' : !published || !published.response.data.can_confirm_route ? '请先完成当前路线预检。' :
    !affected.every(row => discarded.includes(row.ref)) ? '请明确勾选解除所有受影响的外协组。' : '');
  async function replayRoute() {
    if (blocked || busy || !command.unconfirmed) return;
    setLocalError(null);
    preview.clearError();
    await command.replay();
  }
  async function save() {
    if (command.unconfirmed && !blocked && !busy) { await replayRoute(); return; }
    if (blocked || retired || busy || saveReason) return;
    setLocalError(null);
    preview.clearError();
    await command.submit('process', 'route_confirm', entity.ref, published.response.data.write_context, { route: published.route, discard_group_refs: discarded });
  }
  return <div className="process-route-entry"><Modal title={'录入工艺路线 · ' + entity.business_code} icon="chart-gantt" onClose={() => { if (!closeLocked) close(); }} locked={closeLocked} suspended={!active}
    footer={<><Button onClick={close} disabled={closeLocked}>{done || retired ? '关闭' : '取消'}</Button><Button icon="search" busy={busy} disabled={blocked || retired || !!review || loadFailed || stale} reason={preflightReason} reasonDisplay="tooltip" onClick={preflight}>预检路线</Button>
      <Button icon="check" className="btn primary" disabled={blocked || busy || (!command.unconfirmed && retired)} reason={command.unconfirmed ? '' : saveReason} onClick={save}>确认保存路线</Button></>}>
    <div className="modal-b scroll">
      <div className="seg re-mode" role="group" aria-label="路线录入模式" style={{ marginBottom: 16 }}>
        {[['text', '整条录入'], ['rows', '逐行表格']].map(([value, label]) => <Button key={value} aria-pressed={mode === value} className={mode === value ? 'on' : ''} disabled={editLocked || !!review || loadFailed || stale || busy} onClick={() => switchMode(value)}>{label}</Button>)}
      </div>
      <p className="muted">整条和逐行维护的是同一条路线。可直接填写“10: 车削；20: 热处理；30: 精磨”；原来的“10车削20热处理”也能识别。名称含数字或空格时，保留工序号后的冒号即可。</p>
      {mode === 'text' ? <label className="field full">路线文字<textarea aria-label="路线文字" className="re-text" rows={5} value={routeRaw} disabled={editLocked} onChange={event => { edited(); setRouteRaw(event.target.value); }} style={{ width: '100%', resize: 'vertical' }} /></label> : <>
        {opTypeNames.length > 0 && <datalist id={opTypeListId}>{opTypeNames.map(name => <option key={name} value={name} />)}</datalist>}
        {opTypeNames.length > 0 && <p className="muted">工种输入会提示已登记的工种{opTypes.result.data.page.total > opTypeNames.length ? '，现有工种较多，只提示前 ' + opTypeNames.length + ' 个' : ''}；未登记的工种也可以直接输入。</p>}
        <div className="wb-table-frame wb-table-shell" data-sticky-head><table className="tbl wb-table wb-table--editable" aria-label="逐行路线录入" style={{ minWidth: 620, tableLayout: 'fixed' }}><caption className="wb-visually-hidden">{'逐行路线录入'}</caption>
          <thead><tr><th scope="col" style={{ width: 125 }}>工序号</th><th scope="col">工种</th><th scope="col" style={{ width: 140 }}>归属</th><th scope="col" style={{ width: 100 }}>操作</th></tr></thead><tbody>
            {paging.rows.map((row, index) => <tr key={row.key}><td><input type="text" inputMode="numeric" aria-label={'第 ' + ((paging.page.number - 1) * paging.page.size + index + 1) + ' 行工序号'} value={row.seq} disabled={editLocked} className="wt-in" style={{ width: '100%' }} onChange={event => changeRow(row.key, { seq: event.target.value })} /></td>
              <td><input type="text" list={opTypeNames.length ? opTypeListId : undefined} aria-label={'第 ' + ((paging.page.number - 1) * paging.page.size + index + 1) + ' 行工种'} value={row.op_type_name} disabled={editLocked} className="wt-in" style={{ width: '100%' }} onChange={event => changeRow(row.key, { op_type_name: event.target.value })} /></td>
              <td className="muted">待预检</td><td><Button className="mini danger" icon="trash-2" aria-label={'删除第 ' + ((paging.page.number - 1) * paging.page.size + index + 1) + ' 行'} disabled={editLocked} onClick={() => { edited(); setRows(current => current.filter(item => item.key !== row.key)); }}>删除</Button></td></tr>)}
          </tbody></table></div>
        <E.Pager paging={paging} disabled={blocked} /><Button icon="plus" disabled={editLocked} onClick={() => { edited(); setRows(current => current.concat({ key: ++sequence.current, seq: '', op_type_name: '' })); paging.setNumber(Math.ceil((rows.length + 1) / paging.page.size)); }}>新增工序</Button>
      </>}
      {busy && <p role="status">{reloadingPart ? '正在刷新详情…' : '正在预检路线…'}</p>}<ErrorBox error={shownError} />{mode === 'rows' && <ErrorBox error={opTypes.error} />}
      {refreshed && <p role="status">已刷新详情，录入内容保留；请核对后重新预检。</p>}
      {shownError && !stale && !loadFailed && !retired && <Button icon="refresh-cw" disabled={blocked || !!review || busy} onClick={preflight}>重试预检</Button>}
      <Button icon="refresh-cw" disabled={blocked || retired || busy} onClick={reloadDetail}>{WorkbenchTerms.refresh_latest}</Button>
      {review && !retired && <E.Review before={context.data} after={review.data} disabled={blocked || busy || !basis.usable(review.meta.snapshot_ref)} onAccept={acceptLatest} />}
      {mergeReview && <section className="match-note is-block" role="alert"><p>以下工序同时被本次草稿和最新资料修改，请逐项选择后，再点“已核对，继续编辑”。其余工序会保留本地修改并采用最新资料。</p>
        {mergeReview.conflicts.map(row => <fieldset key={row.seq}><legend>工序 {row.seq}</legend>{[['local', '保留我的修改'], ['latest', '采用最新资料']].map(([choice, label]) => <label key={choice} style={{ display: 'block' }}><input type="radio" name={'route-conflict-' + row.seq} checked={mergeChoices[row.seq] === choice} disabled={editLocked} onChange={() => setMergeChoices(current => ({ ...current, [row.seq]: choice }))} />{label}：{row[choice] ? row[choice].op_type_name : '移除这道工序'}</label>)}</fieldset>)}</section>}
      {previewResult && <Preview result={previewResult} />}
      {published && <E.Groups title="受影响外协组" empty="本次预检未发现受影响外协组。" rows={affected} affected={affected.map(row => row.ref)} discarded={discarded} onDiscard={setDiscarded} disabled={editLocked || busy} />}
      <Feedback command={command} onReplay={replayRoute} />
      {done && <p role="status">{refreshState.loading ? '保存已确认，正在刷新工艺详情…' : refreshState.done ? '保存已确认，工艺详情已刷新。' : refreshState.error ? '保存已确认，但刷新工艺详情失败。请重试或关闭此窗口。' : '保存已确认，等待刷新工艺详情。'}</p>}
      <ErrorBox error={refreshState.error} />{refreshState.error && <Button icon="refresh-cw" disabled={closeLocked} onClick={onRefresh}>刷新详情</Button>}
    </div>
  </Modal></div>;
}

export { ProcessRouteEntry };
export default ProcessRouteEntry;
