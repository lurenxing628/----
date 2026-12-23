import React from './shared/runtime/react.js';
import { Button } from './FieldControls.jsx';
import FieldContract from './FieldContract.js';
import WorkbenchFormat from './WorkbenchFormat.js';

const formatHours = (value) => WorkbenchFormat.hours(value, { digits: 3, trim: true, magnitude: true });

function hoursSummary(summary) {
  if (summary.processing_hours_applicable === null) return { text: '无匹配工序', note: null };
  if (summary.processing_hours_applicable === false) return { text: '不适用', note: null };
  if (summary.effective_processing_hours !== null)
    return { text: formatHours(summary.effective_processing_hours), note: null };
  if (summary.unknown_hour_reports > 0) {
    if (summary.known_effective_processing_hours !== null) {
      return {
        text: '已知小计 ' + formatHours(summary.known_effective_processing_hours),
        note: summary.unknown_hour_reports + ' 条待补',
      };
    }
    return { text: '待补齐', note: summary.unknown_hour_reports + ' 条待补' };
  }
  return { text: '暂无实报工时', note: null };
}

function FieldFilters({ scope, onChange, disabled, summary }) {
  const [draft, setDraft] = React.useState(scope);
  const counts = summary && summary.state_counts;
  const hours = summary && hoursSummary(summary);
  React.useEffect(() => setDraft(scope), [scope]);
  return (
    <>
      <form
        className="field-filters"
        onSubmit={(event) => {
          event.preventDefault();
          if (!disabled) onChange(draft);
        }}
      >
        <label>
          搜索批次或工序
          <input
            type="search"
            aria-label="搜索批次或工序"
            value={draft.query || ''}
            disabled={disabled}
            onChange={(event) => setDraft({ ...draft, query: event.target.value })}
          />
        </label>
        <label>
          计划完工起日
          <input
            type="date"
            aria-label="计划完工起日"
            value={draft.plan_finish_date_from || ''}
            disabled={disabled}
            onChange={(event) => setDraft({ ...draft, plan_finish_date_from: event.target.value })}
          />
        </label>
        <label>
          计划完工止日
          <input
            type="date"
            aria-label="计划完工止日"
            value={draft.plan_finish_date_to || ''}
            disabled={disabled}
            onChange={(event) => setDraft({ ...draft, plan_finish_date_to: event.target.value })}
          />
        </label>
        <Button type="submit" icon="search" aria-label="查询现场记录" disabled={disabled} />
        <Button
          icon="x"
          aria-label="清除现场筛选"
          disabled={disabled}
          onClick={() => onChange({ plan_ref: scope.plan_ref })}
        />
        <div className="field-states" role="group" aria-label="报工状态">
          {[['all', '全部'], ...Object.entries(FieldContract.states)].map(([state, label]) => (
            <button
              key={state}
              type="button"
              aria-label={label}
              disabled={disabled}
              aria-pressed={(scope.state || 'all') === state}
              onClick={() => onChange({ ...scope, state })}
            >
              {label}
              {counts && (
                <span data-field-state-count={state}>
                  {' '}
                  {state === 'all' ? summary.state_scope_tasks : counts[state]}
                </span>
              )}
            </button>
          ))}
        </div>
      </form>
      {(scope.range_start || scope.batch_ids || scope.resource_ref) && (
        <div className="field-filters field-note">
          {scope.range_start && (
            <span>
              计划重叠范围：{FieldContract.date(scope.range_start)} 至 {FieldContract.date(scope.range_end)}
            </span>
          )}
          {scope.batch_ids && <span>指定批次：{scope.batch_ids.length} 个</span>}
          {scope.resource_ref && <span>已限定{scope.resource_type === 'machine' ? '设备' : '人员'}关联工序</span>}
        </div>
      )}
      {hours && (
        <div className="field-metrics">
          <span>
            累计实报工时<b>{hours.text}</b>
            {hours.note && <small>{hours.note}</small>}
          </span>
        </div>
      )}
    </>
  );
}
export { FieldFilters };
export default FieldFilters;
