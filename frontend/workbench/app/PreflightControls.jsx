import React from './shared/runtime/react.js';
import { Pager, Button, ErrorBox } from './ResourceControls.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import RunPresentation from './RunPresentation.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';

function Segment({ label, value, choices, onChange, disabled }) {
  const id = React.useId();
  return (
    <div className="pf-segment" role="radiogroup" aria-label={label}>
      {choices.map(([key, text, unavailable]) => (
        <label key={String(key)} className={value === key ? 'selected' : ''}>
          <input
            type="radio"
            name={id}
            checked={value === key}
            disabled={disabled || unavailable}
            onChange={() => onChange(key)}
          />
          <span>{text}</span>
        </label>
      ))}
    </div>
  );
}
function MaterialRules({ value, onChange, disabled }) {
  const id = React.useId(),
    T = WorkbenchTerms,
    unavailable = disabled || !value.ready_check;
  return (
    <fieldset className="pf-material-rules" disabled={unavailable}>
      <legend>物料齐套规则</legend>
      <div className="pf-material-choices">
        {['strict', 'stage'].map((strategy) => (
          <label
            key={strategy}
            className={'pf-material-choice' + (value.material_strategy === strategy ? ' selected' : '')}
          >
            <input
              type="radio"
              name={id}
              checked={value.material_strategy === strategy}
              disabled={unavailable}
              aria-describedby={id + '-' + strategy}
              onChange={() => onChange({ material_strategy: strategy })}
            />
            <span>
              <strong>{T.material_strategies[strategy]}</strong>
              <small id={id + '-' + strategy}>{T.material_descriptions[strategy]}</small>
            </span>
          </label>
        ))}
      </div>
    </fieldset>
  );
}
// 不重排时段：没动过时不带这一项（按交付设置），检查后用本次生效的时段填显示值；改任一端就按本次单独填的发送，点「不设」发送 null。
function HoldWindow({ value, bounds, effective, holdProblem, onChange, disabled }) {
  const explicit = value.hold_window !== undefined;
  const shown = explicit ? value.hold_window : effective ? effective.hold_window : null;
  const min = bounds !== null ? bounds.min : undefined,
    max = bounds !== null ? bounds.max : undefined;
  const status = explicit
    ? value.hold_window === null
      ? '本次不设'
      : '本次单独填写'
    : effective
      ? effective.hold_window
        ? '（按交付设置）'
        : '（按交付设置：不设）'
      : '未填时按交付设置，检查后显示本次生效的时段';
  function edit(key, text) {
    // 按交付设置推算的时段可能超出这次的排产日期：只改一端时，带过来的另一端先截到日期范围内，免得没动过的一端报错。
    const base = { ...(shown || { start: '', end: '' }) };
    if (!explicit && shown) {
      if (min && base.start < min) base.start = min;
      if (max && base.end > max) base.end = max;
    }
    onChange({ hold_window: { ...base, [key]: text } });
  }
  return (
    <>
      <div className="pf-rule pf-hold" role="group" aria-label="不重排时段">
        <div className="pf-hold-head">
          <strong>不重排时段</strong>
          <span className="pf-muted" data-hold-source={explicit ? 'explicit' : effective ? 'default' : 'unchecked'}>
            {status}
          </span>
        </div>
        <div className="pf-hold-fields">
          {[
            ['start', '开始'],
            ['end', '结束'],
          ].map(([key, label]) => {
            const limit = key === 'start' ? min : max;
            return (
              <label key={key}>
                {label}
                <input
                  type="text"
                  data-picker-type="factory-local"
                  spellCheck={false}
                  placeholder={limit ? limit.replace('T', ' ') : ''}
                  aria-label={'不重排时段' + label}
                  min={min}
                  max={max}
                  value={shown ? shown[key] : ''}
                  disabled={disabled}
                  aria-invalid={!!holdProblem || undefined}
                  onChange={(event) => edit(key, event.target.value)}
                />
              </label>
            );
          })}
          <Button
            icon="x"
            disabled={disabled || (explicit && value.hold_window === null)}
            onClick={() => onChange({ hold_window: null })}
          >
            不设
          </Button>
          {explicit && (
            <Button icon="rotate-ccw" disabled={disabled} onClick={() => onChange({ hold_window: undefined })}>
              按交付设置
            </Button>
          )}
        </div>
      </div>
      <div className="pf-rule pf-note">
        甘特图上落在这段时间里的工序保持原安排不动，同批次排在前面的工序也一起不动；其余照常重排。
      </div>
      {holdProblem && (
        <div className="pf-rule pf-note pf-hold-error" role="alert">
          {holdProblem}
        </div>
      )}
    </>
  );
}
const heldTimeText = (value) => WorkbenchFormat.dateTime(value, { seconds: true, fractions: true });
function HeldRows({ rows, label }) {
  const [page, setPage] = React.useState(1),
    pages = Math.max(1, Math.ceil(rows.length / 100));
  return (
    <div className="pf-held-group">
      <strong>
        {label} · {rows.length} 道
      </strong>
      <ul>
        {rows.slice((page - 1) * 100, page * 100).map((row) => (
          <li key={row.operation_code} data-held-basis={row.held.basis}>
            {row.batch_id} · {row.sequence} {row.label}
            {row.piece_id ? ' · ' + row.piece_id : ''} · 原安排 {heldTimeText(row.held.start)} 至{' '}
            {heldTimeText(row.held.end)}
          </li>
        ))}
      </ul>
      {pages > 1 && (
        <Pager page={page} pages={pages} total={rows.length} size={100} unit="道" label={label} onPage={setPage} />
      )}
    </div>
  );
}
// 检查结果里的“本次不重排”与“批次钉死保留”一行；明细分别列出因不重排时段和批次钉死保持原安排的工序。
function HoldSummary({ data }) {
  const span = data.effective_config.hold_window;
  const holdRows = data.tasks.filter((row) => row.held && row.held.basis === 'hold_window');
  const pinnedRows = data.tasks.filter((row) => row.held && row.held.basis === 'batch_pinned');
  const text = span
    ? '本次不重排：' + WorkbenchTerms.hold_window(span) + '，共 ' + data.counts.hold_window_tasks + ' 道工序保持原安排'
    : '本次不设不重排时段';
  const source = data.effective_config.hold_window_source === 'default' ? '（按交付设置）' : '';
  const pinnedText = pinnedRows.length ? ' · 批次钉死保持原安排 ' + pinnedRows.length + ' 道' : '';
  if (!holdRows.length && !pinnedRows.length)
    return (
      <p className="pf-hold-summary" data-hold-summary role="status">
        {text}
        {source}
      </p>
    );
  return (
    <details className="pf-detail pf-hold-summary" data-hold-summary>
      <summary>
        {text}
        {source}
        {pinnedText} · 查看明细
      </summary>
      {holdRows.length > 0 && <HeldRows rows={holdRows} label="不重排时段内保持原安排" />}
      {pinnedRows.length > 0 && <HeldRows rows={pinnedRows} label="批次钉死保持原安排" />}
    </details>
  );
}
function Rules({
  value,
  bounds,
  effective,
  holdProblem,
  onChange,
  disabled,
  onInspectMaterials,
  splitExpanded,
  materialPanel,
}) {
  return (
    <section aria-labelledby="pf-rules-title">
      <h3 id="pf-rules-title">本次排产规则</h3>
      <div className="pf-rows">
        <div className="pf-rule">
          <strong>齐套检查</strong>
          <Segment
            label="齐套检查"
            value={value.ready_check}
            choices={[
              [true, '开启'],
              [false, '关闭'],
            ]}
            disabled={disabled}
            onChange={(ready_check) =>
              onChange({ ready_check, ...(ready_check ? {} : { material_strategy: 'strict' }) })
            }
          />
        </div>
        <MaterialRules value={value} onChange={onChange} disabled={disabled} />
        {!value.ready_check && (
          <div className="pf-alert" role="alert" data-pf-ready-check-warning>
            <strong>已关闭齐套检查：</strong>本次排产跳过物料到料与齐套限制；能否排入仍取决于工艺、资源等其他排产条件。
          </div>
        )}
        <div className="pf-split-action">
          <div>
            <strong>物料只够做一部分？</strong>
            <p>先检查可开工数量，确认后拆成两批。</p>
          </div>
          <Button
            icon={splitExpanded ? 'chevron-up' : 'search'}
            disabled={disabled || !value.ready_check}
            aria-expanded={!!splitExpanded}
            aria-controls={splitExpanded ? 'pf-material-split' : undefined}
            onClick={onInspectMaterials}
          >
            {splitExpanded ? '收起数量检查' : '检查物料可开工数量'}
          </Button>
        </div>
        {materialPanel}
        <div className="pf-rule">
          <strong>缺资源工序</strong>
          <Segment
            label="缺资源工序"
            value={value.missing_resource_policy}
            choices={Object.entries(WorkbenchTerms.missing_resource_policies)}
            disabled={disabled}
            onChange={(missing_resource_policy) => onChange({ missing_resource_policy })}
          />
        </div>
        <HoldWindow
          value={value}
          bounds={bounds}
          effective={effective}
          holdProblem={holdProblem}
          onChange={onChange}
          disabled={disabled}
        />
        <div className="pf-rule">
          <span className="pf-fixed">已开工工序：保留记录（不可修改）</span>
        </div>
        <div className="pf-rule pf-note">排产检查会记住本次选批与规则；确认窗的搜索深度仅用于当次运行。</div>
      </div>
    </section>
  );
}
function Metrics({ counts }) {
  const items = [
    ['selected_tasks', '范围内工序'],
    ['ready_tasks', '资料有效'],
    ['auto_assign_required', '自动分配待补'],
    ['skipped_tasks', '本次跳过'],
    ['blocked_tasks', '已阻断工序'],
    ['no_route_batches', '未生成工艺批次'],
    ['actual_fact_tasks', '已开工工序'],
  ];
  return (
    <dl className="pf-metrics">
      {items.map(([key, label]) => (
        <div key={key}>
          <dt>{label}</dt>
          <dd>{counts ? counts[key] : '未检查'}</dd>
        </div>
      ))}
    </dl>
  );
}
const FIELD_ACTION_LABELS = {
  wip_eta_expired: '去现场填预计完工 / 登记暂停',
  paused_remaining_quantity_unknown: '去现场补齐报工数量',
  execution_review_required: '去现场核对报工',
};
const MAINTENANCE_ACTION_LABELS = {
  machine: '去基础资料 → 设备维护',
  operator: '去基础资料 → 人员维护',
};
const DEFAULT_FIELD_ACTION_LABEL = '去现场记录处理';
function Reasons({ rows, data, onOpenField, onOpenMaintenance, className = 'pf-alert' }) {
  const { groups, detailCount } = React.useMemo(() => {
    const groups = RunPresentation.groupReasons(rows || data.run_blocked_reasons.concat(data.warnings));
    let detailCount = 0;
    for (const group of groups) detailCount += group.detailItems.length;
    return { groups, detailCount };
  }, [rows, data]);
  const [detailsOpen, setDetailsOpen] = React.useState(false);
  const detailIndex = React.useMemo(() => {
    if (!detailsOpen || detailCount === 0) return null;
    const tasksByCode = new Map(),
      tasksByRef = new Map(),
      batches = new Map();
    for (const row of data.tasks) {
      tasksByCode.set(row.operation_code, row);
      if (row.operation_ref) tasksByRef.set(row.operation_ref, row);
    }
    for (const list of [data.included_batches, data.excluded_batches]) {
      for (const row of list) batches.set(row.batch_ref, row.batch_id);
    }
    return { tasksByCode, tasksByRef, batches };
  }, [detailsOpen, detailCount, data]);
  function objectLabel(item) {
    const task =
      (item.operation_code && detailIndex.tasksByCode.get(item.operation_code)) ||
      (item.operation_ref && detailIndex.tasksByRef.get(item.operation_ref));
    if (task)
      return task.batch_id + ' · ' + task.sequence + ' ' + task.label + (task.piece_id ? ' · ' + task.piece_id : '');
    if (item.batch_id && item.operation_code) return item.batch_id + ' · ' + item.operation_code;
    return item.batch_id || detailIndex.batches.get(item.batch_ref) || item.operation_code || '';
  }
  function itemFieldLabel(item, target) {
    if (FIELD_ACTION_LABELS[item.code]) return FIELD_ACTION_LABELS[item.code];
    if (target.operation_ref !== item.operation_ref) {
      const targetName = objectLabel(target);
      if (targetName) return DEFAULT_FIELD_ACTION_LABEL + '（' + targetName + '）';
    }
    return DEFAULT_FIELD_ACTION_LABEL;
  }
  function maintenanceLabel(target) {
    return MAINTENANCE_ACTION_LABELS[target.kind] || '去基础资料维护';
  }
  return (
    <div className={className}>
      <div role="status">
        {groups.map(({ key, code, heading, firstTarget, firstMaintenanceTarget }) => {
          const fieldLabel = FIELD_ACTION_LABELS[code] || DEFAULT_FIELD_ACTION_LABEL;
          return (
            <div key={key} data-reason-group={code}>
              <span>{heading}</span>
              {onOpenField && firstTarget && (
                <Button
                  icon="clipboard"
                  className="mini"
                  data-pf-field-action={code}
                  onClick={() => onOpenField(firstTarget)}
                >
                  {fieldLabel}
                </Button>
              )}
              {onOpenMaintenance && firstMaintenanceTarget && (
                <Button
                  icon="settings"
                  className="mini"
                  data-pf-maintenance-action={code}
                  onClick={() => onOpenMaintenance(firstMaintenanceTarget)}
                >
                  {maintenanceLabel(firstMaintenanceTarget)}
                </Button>
              )}
            </div>
          );
        })}
      </div>
      {detailCount > 0 && (
        <details className="pf-reasons" open={detailsOpen} onToggle={(e) => setDetailsOpen(e.currentTarget.open)}>
          <summary>原因明细 · {detailCount} 项</summary>
          {detailsOpen && (
            <div className="pf-reason-list">
              {groups.map(
                ({ key, detailItems }) =>
                  detailItems.length > 0 && (
                    <div key={key}>
                      {detailItems.map((item, index) => {
                        const subject = objectLabel(item);
                        const target = onOpenField ? item.disposition_target || null : null;
                        const mTarget = onOpenMaintenance ? item.maintenance_target || null : null;
                        const refEntries = {
                          工序编码: item.operation_code,
                          工序编号: item.operation_ref,
                          批次编号: item.batch_ref,
                          ...(item.disposition_target && item.disposition_target.operation_ref !== item.operation_ref
                            ? {
                                现场处置工序编码: item.disposition_target.operation_code,
                                现场处置工序编号: item.disposition_target.operation_ref,
                                现场处置批次编号: item.disposition_target.batch_ref,
                              }
                            : {}),
                        };
                        return (
                          <div
                            className="pf-reason-item"
                            key={index}
                            data-reason-code={item.code}
                            data-operation-ref={item.operation_ref}
                            data-operation-code={item.operation_code}
                            data-batch-ref={item.batch_ref}
                          >
                            {subject && <strong>{subject}： </strong>}
                            {item.message}
                            {target && (
                              <Button
                                icon="clipboard"
                                className="mini"
                                data-pf-field-item-action={item.code}
                                onClick={() => onOpenField(target)}
                              >
                                {itemFieldLabel(item, target)}
                              </Button>
                            )}
                            {mTarget && (
                              <Button
                                icon="settings"
                                className="mini"
                                data-pf-maintenance-item-action={item.code}
                                onClick={() => onOpenMaintenance(mTarget)}
                              >
                                {maintenanceLabel(mTarget)}
                              </Button>
                            )}
                            <WorkbenchReference entries={refEntries} />
                          </div>
                        );
                      })}
                    </div>
                  ),
              )}
            </div>
          )}
        </details>
      )}
    </div>
  );
}
const PreflightControls = { Button, ErrorBox, Rules, Metrics, Reasons, HoldSummary };
export { PreflightControls, Button, ErrorBox, Rules, Metrics, Reasons, HoldSummary };
export default PreflightControls;
