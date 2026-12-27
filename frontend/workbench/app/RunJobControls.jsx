import { Reasons } from './PreflightControls.jsx';
import { Button, CommandAction, Modal, Pager, useFormErrorReveal } from './ResourceControls.jsx';
import RunGenerationContract from './RunGenerationContract.js';
import A from './RunJobAPI.js';
import RunPresentation from './RunPresentation.js';
import React from './shared/runtime/react.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { WorkbenchError } from './WorkbenchReferences.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';

function Progress({ run }) {
  const [now, setNow] = React.useState(Date.now);
  React.useEffect(() => {
    if (run.finished_at) return undefined;
    const timer = setInterval(() => {
      if (!document.hidden) setNow(Date.now());
    }, 1000);
    return () => clearInterval(timer);
  }, [run.run_ref, run.finished_at]);
  // 计算中收到求解进度（只在 running 时带）且本次有排法计算上限时按已完成次数显示进度，否则显示不确定进度条。
  const computing = !A.terminal(run),
    progress = run.progress,
    total = progress ? progress.total_budget_decodes : 0;
  return (
    <div className="rj-progress" data-run-progress>
      <p>
        <strong>{RunPresentation.stage(run)}</strong>
        <span>
          {run.started_at ? '处理用时' : run.finished_at ? '提交后用时' : '已等待'} {RunPresentation.elapsed(run, now)}
        </span>
      </p>
      {computing &&
        (total > 0 ? (
          <div
            className="rj-bar"
            role="progressbar"
            aria-label="排产计算进度"
            aria-valuemin={0}
            aria-valuemax={total}
            aria-valuenow={progress.completed_decodes}
            aria-valuetext={'已完成 ' + progress.completed_decodes + ' / ' + total + ' 次排法计算'}
          >
            <i className="rj-bar-fill" style={{ width: (progress.completed_decodes * 100) / total + '%' }} />
          </div>
        ) : (
          <div
            className="rj-bar rj-bar-indeterminate"
            role="progressbar"
            aria-label="排产计算进度"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuetext="正在计算，进度未知"
          >
            <i className="rj-bar-fill" />
          </div>
        ))}
    </div>
  );
}
function Status({ run }) {
  return (
    <span
      className={'pill ' + (['failed', 'interrupted'].includes(run.state) ? 'warn' : 'off')}
      data-run-state={run.state}
    >
      <span className="dot" />
      {WorkbenchTerms.run_status(run.state)}
    </span>
  );
}
// 不重排时段：本次没填时按交付设置，有同一次排产检查的结果就把推算出的时段一并写出来。
function holdText(value, effective) {
  const T = WorkbenchTerms;
  if (value.hold_window === undefined && effective && effective.hold_window_source === 'default')
    return '按交付设置：' + T.hold_window(effective.hold_window);
  return T.hold_window(value.hold_window);
}
function RunOptions({ value }) {
  const G = RunGenerationContract;
  return (
    <>
      <div>
        <dt>主目标</dt>
        <dd>{G.objectiveLabel(value.primary_objective)}</dd>
      </div>
      <div>
        <dt>同时探索</dt>
        <dd>{value.target_objectives.map(G.objectiveLabel).join(' · ')}</dd>
      </div>
      <div>
        <dt>搜索深度</dt>
        <dd>{G.depthTierLabel(value.search_depth_tier)}</dd>
      </div>
      <div>
        <dt>生成方式</dt>
        <dd>{WorkbenchTerms.condition_value('algo_mode', value.algo_mode)}</dd>
      </div>
    </>
  );
}
function Scope({ preview, effective, operationCount }) {
  const value = preview.normalized_input;
  const hasTriplet = Array.isArray(preview.chassis_batch_refs) && Array.isArray(preview.selected_batch_refs);
  return (
    <dl className="rj-scope">
      <div>
        <dt>本次范围</dt>
        <dd>
          {value.batch_refs.length} 批{operationCount !== undefined && ' · ' + operationCount + ' 道工序'}
          {hasTriplet &&
            '（在用计划自动带入 ' +
              preview.chassis_batch_refs.length +
              ' 批 · 新增手选 ' +
              preview.selected_batch_refs.length +
              ' 批）'}
        </dd>
      </div>
      <div>
        <dt>排产日期</dt>
        <dd>
          {value.start_date} 至 {value.end_date}
        </dd>
      </div>
      <div>
        <dt>物料齐套规则</dt>
        <dd>{WorkbenchTerms.material_strategy(value.material_strategy, value.ready_check)}</dd>
      </div>
      <div>
        <dt>齐套检查</dt>
        <dd>{value.ready_check ? '开启' : '关闭'}</dd>
      </div>
      <div>
        <dt>缺资源工序</dt>
        <dd>{WorkbenchTerms.missing_resource_policies[value.missing_resource_policy]}</dd>
      </div>
      <div>
        <dt>不重排时段</dt>
        <dd data-hold-window>{holdText(value, effective)}</dd>
      </div>
      <div>
        <dt>已有报工</dt>
        <dd>{WorkbenchTerms.completed_policies[value.completed_policy]}</dd>
      </div>
      {preview.run_options && <RunOptions value={preview.run_options} />}
    </dl>
  );
}
function BatchNames({ rows }) {
  const [page, setPage] = React.useState(1),
    pages = Math.max(1, Math.ceil(rows.length / 20));
  return (
    <div className="rj-batch-names">
      <ol start={(page - 1) * 20 + 1}>
        {rows.slice((page - 1) * 20, page * 20).map((row) => (
          <li key={row.batch_ref}>
            <strong>{row.batch_id}</strong>
            <span>
              {row.part_no} · {row.part_label}
            </span>
          </li>
        ))}
      </ol>
      {rows.length > 20 && (
        <Pager page={page} pages={pages} total={rows.length} size={20} unit="批" label="批次" onPage={setPage} />
      )}
    </div>
  );
}
function BusinessScope({ value }) {
  return (
    <dl className="rj-business-scope">
      <div>
        <dt>本次范围</dt>
        <dd>
          {value.batch_count} 批 · {value.operation_count} 道工序
        </dd>
      </div>
      <div>
        <dt>排产日期</dt>
        <dd>
          {WorkbenchFormat.date(value.start_date)} 至 {WorkbenchFormat.date(value.end_date)}
        </dd>
      </div>
      <RunOptions value={value.run_options} />
    </dl>
  );
}
// 搜索深度只有三档：选中即按新档位重新检查；选回已核对的档位时撤下在途的重新检查，保留原核对结果可直接提交。
function DepthTier({ value, disabled, hasPreview, unconfirmed, onChange, onCancelRecheck }) {
  const [shown, setShown] = React.useState(value),
    intentSeq = React.useRef(0),
    mounted = React.useRef(true);
  React.useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      intentSeq.current++;
    };
  }, []);
  React.useEffect(() => {
    setShown(value);
  }, [value]);
  async function choose(next) {
    const seq = ++intentSeq.current;
    setShown(next);
    if ((hasPreview || unconfirmed) && next === value) {
      onCancelRecheck();
      return;
    }
    const accepted = await onChange(next);
    if (mounted.current && intentSeq.current === seq && accepted === false) setShown(value);
  }
  return (
    <div className="rj-tools">
      <label>
        搜索深度
        <select
          aria-label="搜索深度"
          value={shown}
          disabled={disabled}
          onChange={(event) => choose(event.target.value)}
        >
          {Object.entries(RunGenerationContract.depthTiers).map(([tier, label]) => (
            <option key={tier} value={tier}>
              {label}
            </option>
          ))}
        </select>
      </label>
    </div>
  );
}
function Confirmation({
  preview,
  preflight,
  effective,
  batches,
  operationCount,
  onTierChange,
  onCancelRecheck,
  guardOwner,
  busy,
  submitting,
  unconfirmed,
  error,
  onConfirm,
  onReplay,
  onClose,
  onRetry,
}) {
  const [page, setPage] = React.useState(1),
    values = preflight.effective_batch_refs,
    pages = Math.max(1, Math.ceil(values.length / 20));
  const currentPage = Math.min(page, pages);
  const labels = new Map(batches.map((row) => [row.batch_ref, row])),
    warnings = preview ? preview.warnings : preflight.warnings;
  const bodyRef = React.useRef(null),
    feedbackRef = React.useRef(null);
  useFormErrorReveal({ error, scopeRef: bodyRef, feedbackRef });
  return (
    <Modal
      title="确认本次候选排产"
      icon="play"
      onClose={onClose}
      guardOwner={guardOwner}
      locked={submitting}
      footer={
        <>
          <Button onClick={() => onClose()} disabled={submitting}>
            取消
          </Button>
          {(!preview || unconfirmed) && !busy && (
            <Button icon="refresh-cw" onClick={onRetry}>
              重新核对
            </Button>
          )}
          <CommandAction pending={unconfirmed} busy={submitting} locked={busy} onReplay={onReplay}>
            <Button
              icon="play"
              className="btn primary"
              busy={submitting}
              disabled={busy || !preview}
              onClick={onConfirm}
            >
              确认开始排产
            </Button>
          </CommandAction>
        </>
      }
    >
      <div ref={bodyRef} className="modal-body run-job-panel rj-confirm">
        <Scope preview={preflight} effective={effective} operationCount={operationCount} />
        <DepthTier
          value={preflight.run_options.search_depth_tier}
          hasPreview={Boolean(preview) && !unconfirmed}
          unconfirmed={unconfirmed}
          disabled={submitting || (unconfirmed && busy)}
          onChange={onTierChange}
          onCancelRecheck={onCancelRecheck}
        />
        <p className="rj-muted">
          搜索深度用于一次共同优化，结果有 1—3
          份：没有在用正式计划时按各优化方向给出代表方案，几个方向的代表方案实际相同就合并成一份；有在用正式计划时按
          A、B、C 三种方案分别列出可用方案，沿用同一排法的也分别列出。
          {preflight.run_options.algo_mode === 'greedy' && '快速计算可能得到一份方案。'}
        </p>
        {busy && !submitting && <p role="status">正在按本次搜索深度重新检查并核对排产条件。</p>}
        <WorkbenchError ref={feedbackRef} error={error} />
        <p className="rj-muted">计算完成后可比较候选方案，再选择是否采用为正式计划。</p>
        <h3>本次排产批次</h3>
        <ol className="rj-confirm-batches" start={(currentPage - 1) * 20 + 1}>
          {values.slice((currentPage - 1) * 20, currentPage * 20).map((value) => (
            <li key={value}>{labels.get(value).batch_id}</li>
          ))}
        </ol>
        {values.length > 20 && (
          <Pager
            page={currentPage}
            pages={pages}
            total={values.length}
            size={20}
            unit="批"
            label="批次"
            onPage={setPage}
          />
        )}
        {!!warnings.length && (
          <Reasons
            key={'confirm-reasons-' + (preview ? preview.input_ref : preflight.input_ref)}
            rows={warnings}
            data={preflight}
            className="rj-notice"
          />
        )}
      </div>
    </Modal>
  );
}
function Record({ run, retryPaused, checking, verified, actions, navigation, onNavigate }) {
  const queryLabel = checking ? '正在读取排产记录' : '暂未读到这次排产记录';
  const terminal = A.terminal(run);
  const runRange =
    run && (run.started_at || run.finished_at) ? WorkbenchFormat.rangeParts(run.started_at, run.finished_at) : null;
  return (
    <section aria-label="本次排产记录" className="rj-record">
      <div className="rj-heading rj-business-heading">
        <h2>本次排产</h2>
        {run ? (
          <Status run={run} />
        ) : (
          <span role="status" data-query-state={checking ? 'querying' : 'idle'}>
            {queryLabel}
          </span>
        )}
        <div className="rj-business-actions">
          {navigation}
          {actions}
        </div>
      </div>
      {run && !verified && <p className="rj-muted">下面是上次读到的结果，这次刷新还没完成。</p>}
      {run && (
        <>
          <BusinessScope value={run.scope_summary} />
          <Progress run={run} />
          {run.error && (
            <div className="rj-notice" role="alert">
              {run.error.message}
            </div>
          )}
          <div className="rj-tools">
            {terminal && (
              <Button icon="arrow-left" onClick={() => onNavigate('run', {})}>
                返回排产检查
              </Button>
            )}
          </div>
          <details className="rj-record-details">
            <summary>排产记录详情</summary>
            <dl className="rj-scope">
              {run.accepted_at && (
                <div>
                  <dt>提交时间</dt>
                  <dd>{WorkbenchFormat.dateTime(run.accepted_at, { seconds: true })}</dd>
                </div>
              )}
              {run.started_at && (
                <div>
                  <dt>开始处理</dt>
                  <dd>
                    <time title={runRange.startExact}>{runRange.startText}</time>
                  </dd>
                </div>
              )}
              {run.finished_at && (
                <div>
                  <dt>结束时间</dt>
                  <dd>
                    <time title={runRange.endExact}>{runRange.endText}</time>
                  </dd>
                </div>
              )}
              <div>
                <dt>保存的目标</dt>
                <dd>{run.scope_summary.objective_label}</dd>
              </div>
            </dl>
            <BatchNames rows={run.scope_summary.batches} />
          </details>
        </>
      )}
      {retryPaused && (
        <p className="rj-muted rj-query-summary" role="status">
          <span>已暂停自动查询。请点「刷新本次排产」再次核对。</span>
        </p>
      )}
    </section>
  );
}
const RunJobControls = { Button, Confirmation, Scope, Record };
export { RunJobControls, Button, Confirmation, Scope, Record };
export default RunJobControls;
