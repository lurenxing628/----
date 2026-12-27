import APSPlanAPI from './PlanAPI.js';
import PlanSelectionModel from './PlanSelectionModel.js';
import { useFormErrorReveal } from './ResourceControls.jsx';
import RunCandidateAPI from './RunCandidateAPI.js';
import RunHistoryAPI from './RunHistoryAPI.js';
import React from './shared/runtime/react.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { useQuery } from './shared/session/query.js';
import { useWriteBasis, useWriteExpiry } from './shared/session/write-basis.js';
import A from './TrialAPI.js';
import U from './TrialControls.jsx';
import S from './TrialSession.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';

const BASE_KIND_MAP = { plan_ref: 'plan_ref', candidate_ref: 'candidate_ref', scenario_ref: 'trial_scenario' };
const NO_SCOPE = {};

function DerivationSummary({ derivation }) {
  if (!derivation) return null;
  const skipped = derivation.skipped;
  const prefix =
    derivation.kind === 'refresh'
      ? '按最新现场刷新'
      : '从试调方案' + (derivation.from_name ? '《' + derivation.from_name + '》' : '') + '另起草稿';
  const title = prefix + '：沿用 ' + derivation.carried + ' 条调整，未沿用 ' + skipped.length + ' 条。';
  return (
    <section className="tt-notice tt-derivation" aria-label="调整沿用说明">
      <p>
        <strong>{title}</strong>
      </p>
      {skipped.length > 0 && (
        <ul className="tt-skipped-list">
          {skipped.map((item) => (
            <li key={item.operation_ref}>
              <strong>{item.label}</strong>：{item.reason}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function DraftScenarios({ id, draftRef, draftName, disabled, onOpen, openReason, onClose, headingRef }) {
  const [query, setQuery] = React.useState({ page: 1, snapshot_ref: null });
  const [reload, refresh] = React.useReducer((n) => n + 1, 0);
  const headingId = id + '-heading';
  const q = {
    draft_ref: draftRef,
    status: 'all',
    page: query.page,
    size: 10,
    ...(query.snapshot_ref ? { snapshot_ref: query.snapshot_ref } : {}),
  };
  // 同一草稿的方案列表翻页与原地重读时表格不卸载、继续显示上一页（read.shown）；打开与翻页只认本次读取结果（read.result）。
  const read = useQuery(
    (signal) => A.read('/trial/scenarios', q, signal),
    [draftRef, query.page, query.snapshot_ref, reload],
    { keep: draftRef },
  );
  const shown = read.shown && read.shown.data,
    data = read.result && read.result.data;
  function reset() {
    setQuery({ page: 1, snapshot_ref: null });
    refresh();
  }
  return (
    <section id={id} className="tt-draft-scenarios" role="region" aria-labelledby={headingId}>
      <div className="tt-heading">
        <h3 id={headingId} ref={headingRef} tabIndex={-1}>
          {draftName} 的已存方案
        </h3>
        <div className="tt-tools">
          <U.Button icon="refresh-cw" aria-label="刷新本草稿方案列表" disabled={read.loading} onClick={reset} />
          <U.Button icon="x" aria-label={'收起 ' + draftName + ' 的已存方案'} onClick={onClose}>
            收起
          </U.Button>
        </div>
      </div>
      <U.ErrorBox error={read.error} />
      {read.loading && <p role="status">正在读取方案…</p>}
      {shown && shown.items.length > 0 && (
        <div className="wb-table-frame" data-sticky-head aria-busy={read.loading}>
          <table className="wb-table" aria-label="本草稿方案列表">
            <thead>
              <tr>
                <th scope="col" style={U.columnMin('name')}>
                  方案名称
                </th>
                <th scope="col" style={U.columnMin('status')}>
                  状态
                </th>
                <th scope="col" style={U.columnMin('qty')}>
                  工序数
                </th>
                <th scope="col" style={U.columnMin('time')}>
                  保存时间
                </th>
                <th scope="col" style={U.columnMin('name')}>
                  记录人
                </th>
                <th scope="col" className="wb-col-actions" style={U.columnMin('actions')}>
                  操作
                </th>
              </tr>
            </thead>
            <tbody>
              {shown.items.map((s) => (
                <tr key={s.detail_target} data-trial-ref={s.open_target.scenario_ref}>
                  <td>{s.display_name}</td>
                  <td>{WorkbenchTerms.trial_scenario_status}</td>
                  <td>{s.task_count}</td>
                  <td>{U.timeLabel(s.updated_at)}</td>
                  <td>{s.local_operator}</td>
                  <td className="wb-col-actions">
                    <U.Button
                      icon="arrow-right"
                      disabled={disabled || !data}
                      reason={openReason(s.open_target)}
                      reasonDisplay="tooltip"
                      onClick={() => onOpen(s.open_target)}
                    >
                      打开
                    </U.Button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {shown && !shown.items.length && <div className="tt-empty">本草稿尚无已保存方案</div>}
      {shown && shown.page.pages > 1 && (
        <U.Pager
          page={shown.page}
          label="本草稿方案"
          busy={read.loading || !data}
          onPage={(page) => setQuery({ page, snapshot_ref: read.result.meta.snapshot_ref })}
        />
      )}
    </section>
  );
}

const catalogDiscardLapseReasons = {
  revoked: '试调列表已更新，请点击「刷新列表」后再提交',
  expired: '当前列表已过期，请点击「刷新列表」后再提交',
};

function CatalogDiscardModal({ target, liveRow, commands, basis, listLoading, onClose, onRefreshList }) {
  const guardId = React.useId();
  const [confirm, setConfirm] = React.useState(false);
  const bodyRef = React.useRef(null),
    feedbackRef = React.useRef(null);
  useFormErrorReveal({ error: commands.error, scopeRef: bodyRef, feedbackRef });
  const liveCtx = liveRow && liveRow.discard_write_context ? liveRow.discard_write_context : null;
  const capable = Boolean(liveCtx && liveCtx.capabilities['trial.discard'] === true && liveCtx.write_token);
  const { expired, checkExpired } = useWriteExpiry(liveCtx ? liveCtx.expires_at : null);
  const revoked = Boolean(capable && !basis.usable(liveCtx.write_token));
  const lapse = commands.unconfirmed ? null : revoked ? 'revoked' : expired ? 'expired' : null;
  const editLocked = commands.busy || Boolean(commands.unconfirmed);
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: commands.busy || Boolean(commands.unconfirmed),
    message: commands.unconfirmed ? '上次放弃草稿结果尚未确认，离开前请先核对试调列表。' : '放弃草稿还在提交，请稍候。',
  });
  React.useEffect(() => {
    setConfirm(false);
  }, [liveRow, lapse]);
  async function close(detail) {
    if (commands.busy) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    if (commands.unconfirmed) commands.abandon();
    else commands.clearRejection();
    onClose();
  }
  const unavailableReason =
    !commands.unconfirmed && !capable
      ? listLoading
        ? '正在刷新列表，请稍候'
        : '该草稿已不可放弃或已不在当前列表中，请刷新列表后重试'
      : '';
  const confirmDisabled = commands.unconfirmed
    ? commands.busy || listLoading
    : !confirm || commands.busy || listLoading || !capable || lapse !== null;
  function submit() {
    if (commands.unconfirmed) return commands.replay();
    if (confirmDisabled || checkExpired()) return;
    return commands.execute(
      { action: 'discard', draft_ref: target.draftRef, input: { confirm: true } },
      liveCtx.write_token,
    );
  }
  const displayName = liveRow ? liveRow.display_name : target.displayName;
  const baseDisplayName = liveRow ? liveRow.base_display_name : target.baseDisplayName;
  const taskCount = liveRow ? liveRow.task_count : target.taskCount;
  return (
    <U.Modal
      title="确认放弃草稿"
      icon="trash-2"
      locked={commands.busy}
      guardOwner={guardOwner}
      onClose={close}
      footer={
        <>
          <U.Button disabled={commands.busy} onClick={close}>
            取消
          </U.Button>
          <U.Button icon="refresh-cw" disabled={commands.busy || listLoading} onClick={onRefreshList}>
            刷新列表
          </U.Button>
          <U.Button
            className={commands.unconfirmed ? 'btn primary' : 'btn danger'}
            icon={commands.unconfirmed ? 'refresh-cw' : 'trash-2'}
            busy={commands.busy}
            reason={unavailableReason || (lapse ? catalogDiscardLapseReasons[lapse] : '')}
            reasonDisplay={unavailableReason ? 'tooltip' : 'inline'}
            disabled={confirmDisabled}
            onClick={submit}
          >
            {commands.unconfirmed ? '重试并核对结果' : '确认放弃'}
          </U.Button>
        </>
      }
    >
      <div ref={bodyRef} className="trial-modal-body">
        <p>放弃后草稿不可继续调整，可查看历史记录。</p>
        <p>
          草稿：{displayName}（来源：{baseDisplayName} · {taskCount} 道工序）
        </p>
        {unavailableReason && (
          <p className="tt-notice" role="status">
            {unavailableReason}
          </p>
        )}
        <label className="tt-check">
          <input
            type="checkbox"
            checked={confirm}
            disabled={!capable || editLocked || listLoading || lapse !== null}
            onChange={(e) => setConfirm(e.target.checked)}
          />
          确认放弃当前草稿
        </label>
        <U.ErrorBox ref={feedbackRef} error={commands.error} />
      </div>
    </U.Modal>
  );
}

function Directory({ revision, onOpen, openReason, filterBase, fixedBase, disabled, onDiscarded }) {
  const [collection, setCollection] = React.useState('drafts'),
    [query, setQuery] = React.useState({ revision, page: 1, size: 20, status: 'all' });
  const [pinnedBase, setPinnedBase] = React.useState(null),
    [expandedDraft, setExpandedDraft] = React.useState(null),
    [discardTarget, setDiscardTarget] = React.useState(null),
    [discardNotice, setDiscardNotice] = React.useState(''),
    [reload, refresh] = React.useReducer((n) => n + 1, 0);
  const scenariosPanelPrefix = React.useId();
  const directoryRef = React.useRef(null),
    panelHeadingRef = React.useRef(null),
    focusIntentRef = React.useRef(null);
  const activeQuery =
    query.revision === revision ? query : { revision, page: 1, size: query.size, status: query.status };
  const { revision: _, ...cleanQuery } = activeQuery;
  const selectedBase = fixedBase || pinnedBase;
  const baseKey = selectedBase ? Object.keys(selectedBase)[0] : null;
  const q = {
    ...cleanQuery,
    ...(selectedBase ? { base_kind: BASE_KIND_MAP[baseKey], base_ref: Object.values(selectedBase)[0] } : {}),
  };
  // 同一张列表（类别、原来源与状态筛选不变）翻页与原地重读时表格不卸载、继续显示上一页（read.shown）；打开、目录放弃、展开方案与翻页只认本次读取结果（read.result），
  // 展开着的本草稿方案在列表重读期间也跟着禁用打开（disabled 交给 DraftScenarios）。
  const read = useQuery(
    (signal) => A.read('/trial/' + collection, q, signal),
    [collection, JSON.stringify(q), revision, reload],
    { keep: JSON.stringify([collection, q.base_kind || null, q.base_ref || null, q.status]) },
  );
  const shown = read.shown && read.shown.data,
    data = read.result && read.result.data;
  const isDrafts = collection === 'drafts';
  const liveRowsByRef = React.useMemo(() => {
    if (!data || !isDrafts) return null;
    return new Map(data.items.map((item) => [item.draft_ref, item]));
  }, [data, isDrafts]);
  function reset(patch = {}) {
    setQuery({ revision, page: 1, size: activeQuery.size, status: activeQuery.status, ...patch });
    refresh();
  }
  const discardCommands = S.useCommands(
    (receipt) => {
      const name = discardTarget ? discardTarget.displayName : '';
      setDiscardTarget(null);
      setDiscardNotice(name ? '已放弃草稿「' + name + '」。' : '草稿已放弃。');
      reset();
      if (onDiscarded) onDiscarded(receipt.data.draft_ref);
    },
    discardTarget ? discardTarget.draftRef : '',
  );
  const discardBasis = useWriteBasis(discardCommands.ledger, read.result);
  const actionsDisabled = disabled || discardCommands.busy;
  const expandedRef = expandedDraft ? expandedDraft.draftRef : null;
  const scenariosPanelId = (draftRef) => scenariosPanelPrefix + '-' + draftRef;
  React.useEffect(() => {
    if (!expandedDraft || !data) return;
    const match = data.items.find((r) => r.open_target.draft_ref === expandedDraft.draftRef);
    if (!match) {
      focusIntentRef.current = null;
      setExpandedDraft(null);
    } else if (match.display_name !== expandedDraft.displayName) {
      setExpandedDraft({ draftRef: expandedDraft.draftRef, displayName: match.display_name });
    }
  }, [data, expandedDraft]);
  React.useEffect(() => {
    const intent = focusIntentRef.current;
    if (!intent) return;
    if (intent.kind === 'open' && expandedRef === intent.draftRef) {
      focusIntentRef.current = null;
      const heading = panelHeadingRef.current;
      if (heading) {
        heading.focus({ preventScroll: true });
        heading.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
    } else if (intent.kind === 'close' && expandedRef === null) {
      focusIntentRef.current = null;
      const root = directoryRef.current;
      if (root) {
        const target =
          root.querySelector('[data-trial-scenarios-toggle="' + intent.draftRef + '"]') ||
          root.querySelector('[aria-selected="true"]');
        if (target) target.focus({ preventScroll: true });
      }
    }
  }, [expandedRef]);
  function toggleScenarios(row) {
    const draftRef = row.open_target.draft_ref;
    if (expandedDraft && expandedDraft.draftRef === draftRef) {
      focusIntentRef.current = { kind: 'close', draftRef };
      setExpandedDraft(null);
    } else {
      focusIntentRef.current = { kind: 'open', draftRef };
      setExpandedDraft({ draftRef, displayName: row.display_name });
    }
  }
  function closeScenarios() {
    if (!expandedDraft) return;
    focusIntentRef.current = { kind: 'close', draftRef: expandedDraft.draftRef };
    setExpandedDraft(null);
  }
  function openDiscard(liveRow) {
    if (!liveRow || !liveRow.discard_write_context) return;
    setDiscardNotice('');
    discardCommands.clearRejection();
    setDiscardTarget({
      draftRef: liveRow.draft_ref,
      displayName: liveRow.display_name,
      baseDisplayName: liveRow.base_display_name,
      taskCount: liveRow.task_count,
    });
  }
  const activeDiscardLiveRow =
    discardTarget && liveRowsByRef ? liveRowsByRef.get(discardTarget.draftRef) || null : null;
  return (
    <section ref={directoryRef} aria-label="试调草稿与试调方案" className="tt-directory">
      <div className="tt-heading">
        <U.Tabs
          value={collection}
          label="试调列表类别"
          disabled={discardCommands.busy}
          options={[
            ['drafts', '试调草稿'],
            ['scenarios', '试调方案'],
          ]}
          onChange={(value) => {
            setCollection(value);
            focusIntentRef.current = null;
            setExpandedDraft(null);
            setDiscardTarget(null);
            setDiscardNotice('');
            reset({ status: 'all' });
          }}
        />
        <div className="tt-tools">
          {isDrafts && (
            <label>
              状态{' '}
              <select
                aria-label="列表状态"
                value={activeQuery.status}
                disabled={discardCommands.busy}
                onChange={(e) => {
                  setDiscardNotice('');
                  reset({ status: e.target.value });
                }}
              >
                <option value="all">全部</option>
                {Object.entries(WorkbenchTerms.trial_draft_statuses).map(([code, label]) => (
                  <option key={code} value={code}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
          )}
          <label>
            每页{' '}
            <select
              aria-label="列表每页数量"
              value={activeQuery.size}
              disabled={discardCommands.busy}
              onChange={(e) => reset({ size: Number(e.target.value) })}
            >
              {[10, 20, 50].map((n) => (
                <option key={n}>{n}</option>
              ))}
            </select>
          </label>
          {(filterBase || selectedBase) && (
            <label className="tt-check">
              <input
                type="checkbox"
                checked={Boolean(selectedBase)}
                disabled={Boolean(fixedBase) || discardCommands.busy}
                onChange={(e) => {
                  setPinnedBase(e.target.checked ? filterBase : null);
                  reset();
                }}
              />
              仅此来源方案
            </label>
          )}
          <U.Button
            icon="refresh-cw"
            aria-label="刷新试调列表"
            disabled={discardCommands.busy || read.loading}
            onClick={() => {
              setDiscardNotice('');
              reset();
            }}
          />
        </div>
      </div>
      {discardNotice && (
        <p className="tt-notice" role="status">
          {discardNotice}
        </p>
      )}
      <U.ErrorBox error={read.error} />
      {read.loading && <p role="status">正在读取列表…</p>}
      <div className="wb-table-frame tt-directory-frame" data-sticky-head aria-busy={read.loading}>
        <table className="wb-table" aria-label="试调列表">
          <caption className="wb-visually-hidden">{'试调列表'}</caption>
          <thead>
            <tr>
              <th scope="col" style={U.columnMin('name')}>
                名称
              </th>
              <th scope="col" style={U.columnMin('name')}>
                来源方案
              </th>
              <th scope="col" style={U.columnMin('status')}>
                状态
              </th>
              <th scope="col" style={U.columnMin('qty')}>
                工序数
              </th>
              {isDrafts && (
                <th scope="col" style={U.columnMin('actions')}>
                  已存方案
                </th>
              )}
              <th scope="col" style={U.columnMin('time')}>
                {isDrafts ? '更新时间' : '保存时间'}
              </th>
              <th scope="col" style={U.columnMin('name')}>
                记录人
              </th>
              <th scope="col" className="wb-col-actions" style={U.columnMin('actions')}>
                操作
              </th>
            </tr>
          </thead>
          <tbody>
            {shown &&
              shown.items.map((r) => {
                const draftRef = r.open_target.draft_ref;
                const expanded = Boolean(isDrafts && draftRef && expandedRef === draftRef);
                const liveRow = liveRowsByRef ? liveRowsByRef.get(draftRef) : null;
                const discardCtx = liveRow && liveRow.discard_write_context ? liveRow.discard_write_context : null;
                const canDiscard = Boolean(
                  discardCtx && discardCtx.capabilities['trial.discard'] === true && discardCtx.write_token,
                );
                return (
                  <tr
                    key={r.detail_target}
                    data-trial-ref={draftRef || r.open_target.scenario_ref}
                    className={expanded ? 'tt-row-expanded' : undefined}
                    data-scenarios-expanded={expanded ? 'true' : undefined}
                  >
                    <td>{r.display_name}</td>
                    <td>{r.base_display_name}</td>
                    <td>
                      {isDrafts ? WorkbenchTerms.trial_draft_status(r.status) : WorkbenchTerms.trial_scenario_status}
                    </td>
                    <td>{r.task_count}</td>
                    {isDrafts && (
                      <td>
                        <span>{r.scenario_count} 份</span>
                        {r.latest_saved_at && <div className="tt-muted">最近 {U.timeLabel(r.latest_saved_at)}</div>}
                        {r.scenario_count > 0 && (
                          <U.Button
                            data-trial-scenarios-toggle={draftRef}
                            icon={expanded ? 'chevron-up' : 'chevron-down'}
                            aria-expanded={expanded}
                            aria-controls={expanded ? scenariosPanelId(draftRef) : undefined}
                            disabled={discardCommands.busy || !data}
                            onClick={() => toggleScenarios(r)}
                          >
                            {expanded ? '收起方案' : '查看方案'}
                          </U.Button>
                        )}
                      </td>
                    )}
                    <td>{U.timeLabel(r.updated_at)}</td>
                    <td>{r.local_operator}</td>
                    <td className="wb-col-actions">
                      <div className="tt-tools">
                        <U.Button
                          icon="arrow-right"
                          disabled={actionsDisabled || !data}
                          reason={openReason(r.open_target)}
                          reasonDisplay="tooltip"
                          onClick={() => onOpen(r.open_target)}
                        >
                          打开
                        </U.Button>
                        {isDrafts && r.status === 'editing' && (
                          <U.Button
                            icon="trash-2"
                            className="btn danger"
                            data-trial-discard={draftRef}
                            disabled={actionsDisabled || read.loading || !canDiscard}
                            onClick={() => openDiscard(liveRow)}
                          >
                            放弃
                          </U.Button>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
          </tbody>
        </table>
        {shown && !shown.items.length && <div className="tt-empty">此范围暂无{isDrafts ? '试调草稿' : '试调方案'}</div>}
      </div>
      <U.Pager
        page={shown ? shown.page : { number: activeQuery.page, size: activeQuery.size }}
        label="列表"
        busy={read.loading || discardCommands.busy || !read.result}
        onPage={(page) => setQuery({ ...activeQuery, page, snapshot_ref: read.result.meta.snapshot_ref })}
      />
      {expandedDraft && (
        <DraftScenarios
          key={expandedDraft.draftRef + ':' + revision}
          id={scenariosPanelId(expandedDraft.draftRef)}
          draftRef={expandedDraft.draftRef}
          draftName={expandedDraft.displayName}
          disabled={actionsDisabled || !data}
          onOpen={onOpen}
          openReason={openReason}
          onClose={closeScenarios}
          headingRef={panelHeadingRef}
        />
      )}
      {discardTarget && (
        <CatalogDiscardModal
          target={discardTarget}
          liveRow={activeDiscardLiveRow}
          commands={discardCommands}
          basis={discardBasis}
          listLoading={read.loading}
          onClose={() => setDiscardTarget(null)}
          onRefreshList={() => {
            discardCommands.clearRejection();
            reset();
          }}
        />
      )}
    </section>
  );
}
function SourceCatalog({ onSelect, selected, disabled = false }) {
  const [kind, setKind] = React.useState(selected && selected.candidate_ref ? 'candidate' : 'plan'),
    [run, setRun] = React.useState(null),
    [q, setQ] = React.useState({}),
    [epoch, refresh] = React.useReducer((n) => n + 1, 0);
  // 三类来源各走自己的列表读取（计划、排产记录、某次排产的候选），翻页、数据版本与身份都在各自的 API 里核对。
  // 同一份列表（同一来源类型、同一次排产的候选）翻页与刷新期间继续展示上一页（shown，标 aria-busy）；选择、进入候选与翻页只认当前读通的这一页（result）。
  const query = kind === 'plan' ? { size: 10, ...q } : { page: 1, size: 10, ...q };
  const read = useQuery(
    (signal) =>
      kind === 'plan'
        ? APSPlanAPI.catalog(query, signal)
        : run
          ? RunCandidateAPI.catalog(run.run_ref, query, signal)
          : RunHistoryAPI.catalog(RunHistoryAPI.scope(query), signal),
    [kind, run && run.run_ref, JSON.stringify(query), epoch],
    { keep: kind + ':' + (run ? run.run_ref : '') },
  );
  const live = !read.loading && !!read.result,
    d = read.result && read.result.data;
  const shown = read.shown && read.shown.data,
    rows = shown ? (kind === 'plan' ? shown.plans : run ? shown.candidates : shown.runs) : [];
  return (
    <>
      <U.Tabs
        label="来源类型"
        value={kind}
        disabled={disabled}
        options={[
          ['plan', '正式计划'],
          ['candidate', '候选方案'],
        ]}
        onChange={(value) => {
          setKind(value);
          setRun(null);
          setQ({});
        }}
      />
      <div className="tt-heading">
        <span>
          {run ? '候选来源：' + U.timeLabel(run.accepted_at) : kind === 'plan' ? '正式计划列表' : '排产记录列表'}
        </span>
        <div className="tt-tools">
          {run && (
            <U.Button
              icon="chevron-left"
              disabled={disabled}
              onClick={() => {
                setRun(null);
                setQ({});
              }}
            >
              排产记录列表
            </U.Button>
          )}
          <U.Button
            icon="refresh-cw"
            aria-label="刷新来源列表"
            disabled={disabled || read.loading}
            onClick={() => {
              setQ({});
              refresh();
            }}
          />
        </div>
      </div>
      <U.ErrorBox error={read.error} />
      {read.loading && <p role="status">正在读取来源列表…</p>}
      {shown && (
        <div className="tt-source-list" aria-busy={read.loading}>
          {rows.map((r) => {
            const key = kind === 'plan' ? 'plan_ref' : run ? 'candidate_ref' : 'run_ref',
              id = r[key];
            const title =
              kind === 'plan'
                ? WorkbenchTerms.trial_source_label(r)
                : run
                  ? r.label
                  : U.timeLabel(r.accepted_at) + ' · ' + WorkbenchTerms.run_status(r.state);
            const rowDisabled = disabled || !live || (kind !== 'plan' && (run ? !r.task_count : !r.candidate_count));
            return (
              <div key={id || title} className="tt-source-row">
                {key === 'run_ref' ? (
                  <U.Button
                    icon="arrow-right"
                    disabled={rowDisabled}
                    onClick={() => {
                      setRun(r);
                      setQ({});
                    }}
                  >
                    {title}
                  </U.Button>
                ) : (
                  <label>
                    <input
                      type="radio"
                      name="trial-base"
                      disabled={rowDisabled}
                      checked={!!selected && selected[key] === id}
                      onChange={() => onSelect({ [key]: id }, title)}
                    />
                    {title}
                  </label>
                )}
                <span className="tt-muted">
                  {kind === 'plan'
                    ? r.is_current_official
                      ? WorkbenchTerms.current_official
                      : WorkbenchTerms.historical_official
                    : r.task_count + ' 道工序'}
                  {run && ' · ' + WorkbenchTerms.candidate_status(r.status)}
                </span>
              </div>
            );
          })}
          {!rows.length && <p className="tt-empty">本页没有可选来源</p>}
        </div>
      )}
      {kind === 'plan' ? (
        <div className="tt-tools">
          <U.Button icon="chevron-left" disabled={disabled || !live || !q.cursor} onClick={() => setQ({})}>
            第一页
          </U.Button>
          <U.Button
            icon="chevron-right"
            disabled={disabled || !live || !d.page.has_more}
            onClick={() => setQ({ cursor: d.page.next_cursor, snapshot_ref: read.result.meta.snapshot_ref })}
          >
            下一页
          </U.Button>
        </div>
      ) : (
        <U.Pager
          label="来源"
          page={shown ? shown.page : { number: query.page, size: query.size }}
          busy={disabled || !live}
          onPage={(page) => setQ({ ...q, page, snapshot_ref: read.result.meta.snapshot_ref })}
        />
      )}
    </>
  );
}
// initialScope 是来源页随 initialBase 带入的显示范围，没有范围时是 {}；它只属于带入的那份来源，换成别的来源后按 {} 新增。
// 预检、预检归属与确认提交都用同一对 base / scope。
function Create({ initialBase, initialLabel = '', initialScope, commands, onClose, fixedBase, onExisting }) {
  const [base, setBase] = React.useState(initialBase || null),
    [label, setLabel] = React.useState(initialLabel);
  const [draftName, setDraftName] = React.useState('');
  const [choosing, setChoosing] = React.useState(!initialBase);
  const baselineKey = React.useMemo(() => JSON.stringify(initialBase || null), []);
  const baseKey = JSON.stringify(base);
  const scope = baseKey === baselineKey ? initialScope : NO_SCOPE;
  const subjectKey = base ? JSON.stringify([base, scope]) : null;
  const [autoCheckKey, setAutoCheckKey] = React.useState(() => (initialBase ? subjectKey : null));
  const guardId = React.useId();
  const bodyRef = React.useRef(null),
    previewErrorRef = React.useRef(null),
    commandErrorRef = React.useRef(null);
  // 新增预检归本窗，经发布门发布：重检被服务端明确否决或判旧由发布门撤下；新增命令被明确拒绝时，试调命令会话交出的 rejection
  // 让发布门按票撤下拒绝前读到的那份预检，只能重新核对原来源；新预检发布即结束上一笔新增失败（commands.clearRejection）。
  const preview = usePublishedPreview({
    intent: commands,
    guardOwner: guardId,
    getSubject: () => subjectKey,
    tokenOf: (value) => value.data.write_context.write_token,
  });
  useFormErrorReveal({ error: preview.error, scopeRef: bodyRef, feedbackRef: previewErrorRef });
  useFormErrorReveal({ error: commands.error, scopeRef: bodyRef, feedbackRef: commandErrorRef });
  const d = !choosing && preview.value ? preview.value.data : null;
  const { expired, checkExpired } = useWriteExpiry(d ? d.write_context.expires_at : null);
  // 离开守卫只算在途新增、结果未决与用户自己改过的来源和名称；开窗自动预检不算未保存内容。
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: baseKey !== baselineKey || Boolean(draftName.trim()) || commands.busy || !!commands.unconfirmed,
    message: commands.unconfirmed
      ? '上次新增试调结果尚未确认，离开前请先核对试调列表。'
      : '新增试调的来源选择或名称还没提交。',
  });
  // 带入来源或从目录选定来源并提交渲染后，由 autoCheckKey 驱动单一副作用自动发起预检，避免旧 subjectKey 被判 superseded 或与手动核对双发。
  React.useEffect(() => {
    if (!autoCheckKey || choosing || !base || commands.isUnconfirmed()) return;
    preview.run((signal) => A.preview(base, scope, signal));
  }, [autoCheckKey]);
  const actionBusy = commands.busy || preview.loading || Boolean(commands.refreshing);
  const editLocked = actionBusy || Boolean(commands.unconfirmed);
  async function close(detail) {
    if (commands.busy) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    preview.cancel();
    if (commands.unconfirmed) {
      commands.abandon();
      preview.clear();
    }
    onClose();
  }
  function select(value, title) {
    const nextScope = JSON.stringify(value) === baselineKey ? initialScope : NO_SCOPE;
    commands.clearRejection();
    preview.clear();
    setBase(value);
    setLabel(title);
    setChoosing(false);
    setAutoCheckKey(JSON.stringify([value, nextScope]));
  }
  async function recheckSource() {
    if (!base || actionBusy) return;
    await preview.run((signal) => {
      setChoosing(false);
      return A.preview(base, scope, signal);
    });
  }
  async function changeSource() {
    if (commands.busy) return;
    if (commands.unconfirmed) {
      if (!(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))) return;
      commands.abandon();
    } else commands.clearRejection();
    preview.clear();
    setAutoCheckKey(null);
    setChoosing(true);
  }
  async function openExisting() {
    if (commands.busy || !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))) return;
    preview.cancel();
    if (commands.unconfirmed) {
      commands.abandon();
      preview.clear();
    }
    onExisting();
  }
  const isScenarioBase = Boolean(base && base.scenario_ref);
  const sourceType = isScenarioBase ? '试调方案' : base && base.candidate_ref ? '候选方案' : '正式计划';
  const sourceName = d
    ? isScenarioBase
      ? '试调方案' +
        (label || (d.derivation && d.derivation.from_name) ? '《' + (label || d.derivation.from_name) + '》' : '') +
        '（对比基准：' +
        WorkbenchTerms.trial_source_label(d.base_identity) +
        '）'
      : WorkbenchTerms.trial_source_label(d.base_identity)
    : label || (base ? '已带入' + sourceType + '，请核对来源' : '尚未选择');
  function replayCreate() {
    preview.clearError();
    return commands.replay();
  }
  function confirmCreate() {
    if (commands.unconfirmed) return replayCreate();
    if (checkExpired()) return;
    preview.clearError();
    return commands.execute(
      { action: 'create', input: A.createInput(base, scope, draftName) },
      d.write_context.write_token,
    );
  }
  return (
    <U.Modal
      title={isScenarioBase ? '从试调方案另起草稿' : '新增试调草稿'}
      icon="square-pen"
      onClose={close}
      guardOwner={guardOwner}
      locked={commands.busy}
      footer={
        <>
          <U.Button disabled={commands.busy} onClick={close}>
            取消
          </U.Button>
          {onExisting && (
            <U.Button icon="folder-open" disabled={commands.busy} onClick={openExisting}>
              打开已有草稿
            </U.Button>
          )}
          <U.Button icon="refresh-cw" disabled={!base || actionBusy} onClick={recheckSource}>
            核对来源
          </U.Button>
          <U.Button
            icon={commands.unconfirmed ? 'refresh-cw' : 'plus'}
            className="btn primary"
            busy={commands.busy}
            reason={
              commands.unconfirmed
                ? ''
                : choosing
                  ? '请先选择并核对试调来源'
                  : !d
                    ? '请先核对来源'
                    : expired
                      ? '当前预检已过期，请重新核对来源'
                      : ''
            }
            disabled={actionBusy || (!commands.unconfirmed && (choosing || !d || expired))}
            onClick={confirmCreate}
          >
            {commands.unconfirmed ? '重试并核对结果' : '确认新增草稿'}
          </U.Button>
        </>
      }
    >
      <div ref={bodyRef} className="trial-modal-body">
        {!fixedBase && choosing && <SourceCatalog selected={base} onSelect={select} disabled={editLocked} />}
        <section aria-label="已选择的试调来源">
          <div className="tt-heading">
            <strong>{base ? '来源类型：' + sourceType : '请选择试调来源'}</strong>
            {!fixedBase && base && !choosing && (
              <U.Button icon="refresh-cw" disabled={commands.busy} onClick={changeSource}>
                更换来源
              </U.Button>
            )}
          </div>
          <p>已选择：{sourceName}</p>
          {base && <WorkbenchReference value={Object.values(base)[0]} />}
        </section>
        <label className="tt-naming">
          试调草稿名称（选填）
          <input
            aria-label="试调草稿名称"
            placeholder="留空则按来源自动命名"
            maxLength={120}
            value={draftName}
            disabled={editLocked}
            onChange={(e) => {
              commands.clearRejection();
              setDraftName(e.target.value);
            }}
            autoComplete="off"
          />
        </label>
        <U.ErrorBox ref={previewErrorRef} error={preview.error} />
        <U.ErrorBox ref={commandErrorRef} error={commands.error} />
        {preview.loading && <p role="status">正在核对来源数据…</p>}
        {d && (
          <>
            <p>
              {isScenarioBase
                ? '将基于对比基准另起草稿并沿用方案中的有效调整，共 ' + d.task_count + ' 道工序。'
                : '将复制来源方案的 ' + d.task_count + ' 道工序。'}
              新增的是独立草稿，正式计划保持不变。
            </p>
            {expired && !commands.unconfirmed && (
              <p className="tt-notice" role="status">
                当前预检已过期，请重新点击「核对来源」。
              </p>
            )}
            <DerivationSummary derivation={d.derivation} />
            <U.Issues rows={d.validation.issues} subjects={d.issue_subjects} layout="static" />
          </>
        )}
      </div>
    </U.Modal>
  );
}

function Refresh({ data, commands, onClose }) {
  const guardId = React.useId();
  const draftRef = data.draft_ref;
  const bodyRef = React.useRef(null),
    previewErrorRef = React.useRef(null),
    commandErrorRef = React.useRef(null);
  const preview = usePublishedPreview({
    intent: commands,
    guardOwner: guardId,
    getSubject: () => draftRef,
    tokenOf: (value) => value.data.write_context.write_token,
  });
  useFormErrorReveal({ error: preview.error, scopeRef: bodyRef, feedbackRef: previewErrorRef });
  useFormErrorReveal({ error: commands.error, scopeRef: bodyRef, feedbackRef: commandErrorRef });
  const d = preview.value ? preview.value.data : null;
  const { expired, checkExpired } = useWriteExpiry(d ? d.write_context.expires_at : null);
  // 本窗没有用户可编辑的内容（开窗自动预检不算）：离开守卫只算在途刷新与结果未决。
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: commands.busy || !!commands.unconfirmed,
    message: commands.unconfirmed
      ? '上次按现场刷新结果尚未确认，离开前请先核对试调列表。'
      : '按最新现场刷新草稿还在提交，请稍候。',
  });
  React.useEffect(() => {
    if (!commands.isUnconfirmed()) {
      preview.run((signal) => A.refreshPreview(draftRef, signal));
    }
  }, []);
  const actionBusy = commands.busy || preview.loading || Boolean(commands.refreshing);
  async function close(detail) {
    if (commands.busy) return;
    if (
      !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    preview.cancel();
    if (commands.unconfirmed) {
      commands.abandon();
      preview.clear();
    }
    onClose();
  }
  async function recheck() {
    if (actionBusy) return;
    await preview.run((signal) => A.refreshPreview(draftRef, signal));
  }
  function replayRefresh() {
    preview.clearError();
    return commands.replay();
  }
  function confirmRefresh() {
    if (commands.unconfirmed) return replayRefresh();
    if (checkExpired()) return;
    preview.clearError();
    return commands.execute({ action: 'refresh', draft_ref: draftRef, input: {} }, d.write_context.write_token);
  }
  return (
    <U.Modal
      title="按最新现场刷新草稿"
      icon="refresh-cw"
      onClose={close}
      guardOwner={guardOwner}
      locked={commands.busy}
      footer={
        <>
          <U.Button disabled={commands.busy} onClick={close}>
            取消
          </U.Button>
          <U.Button icon="refresh-cw" disabled={actionBusy} onClick={recheck}>
            重新核对现场
          </U.Button>
          <U.Button
            icon={commands.unconfirmed ? 'refresh-cw' : 'check'}
            className="btn primary"
            busy={commands.busy}
            reason={
              commands.unconfirmed ? '' : !d ? '请先核对最新现场' : expired ? '当前预检已过期，请重新核对现场' : ''
            }
            disabled={actionBusy || (!commands.unconfirmed && (!d || expired))}
            onClick={confirmRefresh}
          >
            {commands.unconfirmed ? '重试并核对结果' : '确认生成新草稿'}
          </U.Button>
        </>
      }
    >
      <div ref={bodyRef} className="trial-modal-body">
        <p>将以当前最新正式计划和现场报工另起草稿，并尽量沿用本草稿的手工调整；原草稿仍会保留。</p>
        <U.ErrorBox ref={previewErrorRef} error={preview.error} />
        <U.ErrorBox ref={commandErrorRef} error={commands.error} />
        {preview.loading && <p role="status">正在核对最新正式计划与现场报工…</p>}
        {d && (
          <>
            <p>
              新草稿来源：{WorkbenchTerms.trial_source_label(d.base_identity)}，共 {d.task_count} 道工序。
            </p>
            {expired && !commands.unconfirmed && (
              <p className="tt-notice" role="status">
                当前预检已过期，请重新点击「重新核对现场」。
              </p>
            )}
            <DerivationSummary derivation={d.derivation} />
            <U.Issues rows={d.validation.issues} subjects={d.issue_subjects} layout="static" />
          </>
        )}
      </div>
    </U.Modal>
  );
}

async function latestOfficialPlanRef(signal) {
  const response = await APSPlanAPI.catalog({ collection: 'history', size: 1 }, signal);
  const current = PlanSelectionModel.defaultPlan(response.data.plans);
  return current ? current.plan_ref : null;
}

const TrialCatalog = { Directory, Create, Refresh, DerivationSummary, latestOfficialPlanRef };
export { TrialCatalog, Directory, Create, Refresh, DerivationSummary };
export default TrialCatalog;
