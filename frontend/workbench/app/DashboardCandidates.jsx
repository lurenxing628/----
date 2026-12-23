import React from './shared/runtime/react.js';
import A from './RunCandidateAPI.js';
import Q from './DashboardCandidateComparisonAPI.js';
import P from './DashboardCandidatePanels.jsx';
import { Button, ErrorBox, Issues, EmptyState } from './ResourceControls.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchDatePickerModel from './WorkbenchDatePickerModel.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import { useQuery } from './shared/session/query.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';

// Q.context 保证 range_start / range_end 成对出现；未设置范围时输入框显示为空。
const rangeDraft = (value) =>
  value.range_start === undefined ? { start: '', end: '' } : { start: value.range_start, end: value.range_end };

// 后续页钉在第一页的数据版本上；数据版本绑定这次排产和它的状态，排产结束后候选清单不再变，各页拼起来就是完整目录。
async function allCandidates(runRef, signal) {
  const first = await A.catalog(runRef, { size: 50 }, signal);
  let rows = first.data.candidates,
    page = 1,
    next = first;
  while (next.data.page.has_more) {
    if (rows === first.data.candidates) rows = rows.slice();
    next = await A.catalog(runRef, { page: ++page, size: 50, snapshot_ref: first.meta.snapshot_ref }, signal);
    rows.push(...next.data.candidates);
  }
  return rows;
}

// catalog 是值班台列表屏上的候选目录，disabled 是值班台列表正在重读：这期间换排产记录禁用。
// 同一候选、同一问题批次刷新的比较读取进行中屏上接着显示上一次读回的比较（shown，标 aria-busy）；换候选或换问题批次是另一份比较，旧结果立即收起。
// 逐批定位与查看方案摘要只认这次读取的结果，读回前禁用。
// 选择（排产、候选、比较范围）随 onState 进值班台的侧栏记忆：用户换排产、换候选、应用改动后的范围时同步解开本条目的侧栏锁，
// 应用没改动的范围与读回后回填范围不解锁。initialContext 与 onState 都只是这份选择；比较批次（issueBatchRef）归值班台持有，
// 由值班台在写页面快照时拼进方案对比条件，本面板只用它读取、提示与高亮。
function Candidates({ catalog, initialContext, onState, selectedBatch, onSelectBatch, issueBatchRef, disabled }) {
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const [chosen, setChoice] = React.useState(initialContext),
    [revision, refresh] = React.useReducer((n) => n + 1, 0);
  const [range, setRange] = React.useState(() => rangeDraft(chosen)),
    [rangeError, setRangeError] = React.useState(null);
  // 方案摘要跟着打开它时的那份比较结果：重新读取后自动收起。
  const [summaryOf, setSummaryOf] = React.useState(null),
    [rangeOpen, setRangeOpen] = React.useState(false);
  const list = useQuery((signal) => allCandidates(chosen.run_ref, signal), [chosen.run_ref, revision], {
    enabled: Boolean(chosen.run_ref),
  });
  // 比较范围不进读取身份：选择里没写范围时，后端按这次排产的范围读，读回后在下面把这段范围回填进选择——读的还是同一份结果，不重读；
  // 之后换候选、换问题批次和刷新都按回填的范围读。用户改范围时由 applyRange 重读。
  const comparison = useQuery(
    (signal) => Q.read(issueBatchRef ? { ...chosen, batch_ref: issueBatchRef } : chosen, signal),
    [chosen.run_ref, chosen.candidate_ref, issueBatchRef, revision],
    { enabled: Boolean(chosen.candidate_ref), keep: JSON.stringify([chosen.candidate_ref, issueBatchRef]) },
  );
  const result = comparison.result,
    data = result && result.data,
    shown = comparison.shown && comparison.shown.data;
  const comparisonBusy = comparison.loading || !result;
  const filled =
    data && chosen.range_start === undefined
      ? { ...chosen, range_start: data.time_scope.range_start, range_end: data.time_scope.range_end }
      : null;
  if (filled) setChoice(filled);
  const choice = filled || chosen,
    signature = JSON.stringify(choice),
    options = list.result;
  React.useEffect(() => {
    setRange(rangeDraft(choice));
  }, [choice.range_start, choice.range_end]);
  const caption = data
    ? {
        reference: data.candidate.candidate_ref,
        label: '比较方案',
        name: data.candidate.label,
        status: data.baseline.available
          ? '已保存候选方案 · 与排产时的正式计划对照'
          : '已保存候选方案 · 排产时没有正式计划',
      }
    : null;
  const captionKey = JSON.stringify(caption);
  React.useLayoutEffect(() => {
    onState({ context: choice, caption });
  }, [onState, signature, captionKey]);
  function changeRun(ref) {
    unlockSidebar();
    setRangeError(null);
    if (chosen.run_ref && ref !== chosen.run_ref) onSelectBatch(null);
    if (!ref) {
      setChoice({});
      return;
    }
    const run = catalog.runs.find((row) => row.run_ref === ref);
    let bounds = {};
    if (run && run.scope_summary && run.scope_summary.start_date && run.scope_summary.end_date) {
      try {
        bounds = Q.rangeFor(run.scope_summary);
      } catch (error) {
        setRangeError(error);
      }
    }
    setChoice({ run_ref: ref, ...bounds });
  }
  function applyRange(event) {
    event.preventDefault();
    try {
      const normalize = WorkbenchDatePickerModel.factoryTime;
      const next = Q.context({
        ...choice,
        range_start: range.start === choice.range_start ? choice.range_start : normalize(range.start),
        range_end: range.end === choice.range_end ? choice.range_end : normalize(range.end),
      });
      setRangeError(null);
      setChoice(next);
      setRangeOpen(false);
      if (next.range_start !== choice.range_start || next.range_end !== choice.range_end) {
        unlockSidebar();
        comparison.reload();
      }
    } catch (error) {
      setRangeError(error);
    }
  }
  return (
    <section
      aria-label="已保存候选方案同范围比较"
      data-dashboard-candidates
      data-comparison-ready={!!data}
      aria-busy={comparison.loading}
    >
      <div className="dy-heading">
        <h3>与排产时的正式计划比较</h3>
        <div className="dy-tools">
          {choice.run_ref && (
            <Button
              data-wb-print-value
              reasonDisplay="inline"
              icon="calendar-days"
              aria-expanded={rangeOpen}
              aria-controls="dashboard-comparison-range"
              title={
                choice.range_start && choice.range_end
                  ? '开始（包含）' +
                    WorkbenchFormat.dateTime(choice.range_start, { seconds: true, fractions: true }) +
                    '；结束（不含）' +
                    WorkbenchFormat.dateTime(choice.range_end, { seconds: true, fractions: true })
                  : '编辑比较时间范围'
              }
              aria-label="编辑候选比较时间范围"
              onClick={() => {
                if (!rangeOpen) setRange(rangeDraft(choice));
                setRangeOpen(!rangeOpen);
              }}
            >
              {choice.range_start && choice.range_end
                ? WorkbenchFormat.compactRange(choice.range_start, choice.range_end)
                : '时间范围'}
            </Button>
          )}
          <Button reasonDisplay="inline" icon="refresh-cw" aria-label="刷新候选方案比较" onClick={refresh} />
        </div>
      </div>
      <label className="dy-run-picker">
        排产记录
        <select
          aria-label="选择排产记录"
          value={choice.run_ref === undefined ? '' : choice.run_ref}
          disabled={disabled}
          onChange={(event) => changeRun(event.target.value)}
        >
          <option value="">请选择排产记录</option>
          {choice.run_ref && !catalog.runs.some((row) => row.run_ref === choice.run_ref) && (
            <option value={choice.run_ref}>原来选中的排产记录</option>
          )}
          {catalog.runs.map((run) => (
            <option key={run.run_ref} value={run.run_ref}>
              {WorkbenchFormat.compactDateTime(run.accepted_at)} · {run.candidate_count} 份候选
            </option>
          ))}
        </select>
      </label>
      <Issues issues={catalog.issues} />
      <ErrorBox error={list.error} />
      <ErrorBox error={rangeError || comparison.error} />
      {issueBatchRef && (
        <div className="dy-context">
          仅比较原问题批次。
          <WorkbenchReference entries={{ 原问题批次编号: issueBatchRef }} />
          <Button reasonDisplay="inline" className="mini" icon="x" onClick={() => onSelectBatch(null)}>
            清除批次筛选
          </Button>
        </div>
      )}
      {list.loading && <p role="status">正在读取这次排产已保存的候选方案列表。</p>}
      {options && (
        <fieldset className="dy-candidate-options">
          <legend>候选方案</legend>
          {options.map((row) => (
            <label
              key={row.candidate_ref}
              data-candidate-choice={row.candidate_ref}
              data-selected={choice.candidate_ref === row.candidate_ref}
            >
              <input
                type="radio"
                name="dashboard-candidate"
                value={row.candidate_ref}
                checked={choice.candidate_ref === row.candidate_ref}
                onChange={() => {
                  unlockSidebar();
                  setChoice({ ...choice, candidate_ref: row.candidate_ref });
                }}
              />
              <span>
                <b>{row.label}</b>
                <small>
                  {WorkbenchTerms.candidate_status(row.status)} · {row.task_count} 道安排
                </small>
              </span>
            </label>
          ))}
          {!options.length && <EmptyState kind="empty" title="这次排产还没有保存候选方案。" />}
        </fieldset>
      )}
      {choice.run_ref && rangeOpen && (
        <form id="dashboard-comparison-range" className="dy-compare-range" onSubmit={applyRange}>
          <label>
            开始（包含）
            <input
              type="text"
              data-picker-type="factory-local"
              spellCheck={false}
              aria-label="候选比较共同开始"
              value={range.start}
              onChange={(event) => setRange({ ...range, start: event.target.value })}
            />
          </label>
          <label>
            结束（不含）
            <input
              type="text"
              data-picker-type="factory-local"
              spellCheck={false}
              aria-label="候选比较共同结束"
              value={range.end}
              onChange={(event) => setRange({ ...range, end: event.target.value })}
            />
          </label>
          <Button reasonDisplay="inline" icon="check" type="submit">
            应用范围
          </Button>
        </form>
      )}
      {comparison.loading && <p role="status">正在核对所选候选方案、排产时的正式计划和共同范围。</p>}
      {shown && (
        <>
          <P.Metrics data={shown} />
          <P.Batches
            data={shown}
            selected={selectedBatch || issueBatchRef || null}
            disabled={comparisonBusy}
            onSelect={onSelectBatch}
          />
          <div className="dy-tools">
            <Button
              reasonDisplay="inline"
              icon="chart-gantt"
              disabled={comparisonBusy}
              onClick={() => setSummaryOf(result)}
            >
              查看方案摘要
            </Button>
          </div>
          <details className="dy-evidence">
            <summary>排产时的范围与规则</summary>
            <dl className="dy-facts">
              <div>
                <dt>比较批次</dt>
                <dd>{shown.batch_refs.length} 批；预计完工按全部工序安排计算</dd>
              </div>
              <div>
                <dt>齐套检查</dt>
                <dd>{shown.generation.input.ready_check ? '开启' : '关闭'}</dd>
              </div>
              <div>
                <dt>物料齐套规则</dt>
                <dd>
                  {WorkbenchTerms.material_strategy(
                    shown.generation.input.material_strategy,
                    shown.generation.input.ready_check,
                  )}
                </dd>
              </div>
              <div>
                <dt>缺设备人员时的规则</dt>
                <dd>{WorkbenchTerms.missing_resource_policies[shown.generation.input.missing_resource_policy]}</dd>
              </div>
              <div>
                <dt>不重排时段</dt>
                <dd>{WorkbenchTerms.hold_window(shown.generation.input.hold_window)}</dd>
              </div>
              <div>
                <dt>已开工工序的规则</dt>
                <dd>保留已登记的实际数据和受保护的安排</dd>
              </div>
            </dl>
            <WorkbenchReference entries={{ 排产编号: shown.generation.run_ref }} />
          </details>
          {summaryOf === result && <P.Summary data={data} onClose={() => setSummaryOf(null)} />}
        </>
      )}
    </section>
  );
}

const DashboardCandidates = Candidates;

export { DashboardCandidates, Candidates };
export default DashboardCandidates;
