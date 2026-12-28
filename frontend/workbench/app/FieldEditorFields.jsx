import React from './shared/runtime/react.js';
import C from './FieldContract.js';
import { Button } from './FieldControls.jsx';
import ResourceControls from './ResourceControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import { localSecond, normalizeSecondText, parseDecimalText } from './shared/contract/kit.js';

// 精确整数秒差换算小时：0 秒保持 '0'；任意正秒差按 4 位小数向下取整，恒正且恒不大于真实跨度（避免 1–3 秒被截成 0 或超界触发 422）。
function spanToHoursText(diffMs) {
  const diffSeconds = Math.round(diffMs / 1000);
  if (diffSeconds <= 0) return '0';
  const scaled = Math.floor((diffSeconds * 10000) / 3600);
  const whole = Math.floor(scaled / 10000);
  const frac = String(scaled % 10000)
    .padStart(4, '0')
    .replace(/0+$/, '');
  return frac ? whole + '.' + frac : String(whole);
}

function parseStampMs(value) {
  const normalized = normalizeSecondText(value);
  return localSecond(normalized) ? Date.parse(normalized + 'Z') : NaN;
}

function FieldEditorFields({
  task,
  record,
  action,
  draft,
  selectedResources,
  refreshedResources,
  suggestions,
  disabled,
  refreshVersion = 0,
  onChoiceVerificationChange,
  first,
  change,
  error,
  sharedErrorId,
}) {
  const Field = ResourceControls.Field;
  const readonly = (key) => disabled || C.fieldReadonly(task, record, action, key);
  const choices = (key, label, kind) => {
    const fieldReadonly = C.fieldReadonly(task, record, action, key);
    return (
      <ResourceControls.Choice
        field={{ key, label, kind }}
        value={draft[key]}
        originalRefs={record && record[key] ? [record[key]] : []}
        refreshVersion={fieldReadonly ? 0 : refreshVersion}
        disabled={disabled || fieldReadonly}
        error={error}
        sharedErrorId={sharedErrorId}
        selectedMeta={selectedResources[key] || null}
        refreshedMeta={(refreshedResources && refreshedResources[key]) || null}
        onChange={(value, meta) => change(key, value, meta)}
        onVerificationChange={fieldReadonly ? undefined : onChoiceVerificationChange}
      />
    );
  };
  const amount = (value) => parseDecimalText(value);
  const quantity = amount(draft.completed_quantity),
    effectiveHours = amount(draft.effective_processing_hours);
  const previousQuantity = record ? Number(record.completed_quantity) : 0;
  const cumulative =
    quantity === null ||
    !Number.isSafeInteger(quantity) ||
    quantity < 0 ||
    task.execution.known_completed_quantity === null
      ? null
      : task.execution.known_completed_quantity - previousQuantity + quantity;
  const start = parseStampMs(draft.actual_start),
    end = parseStampMs(draft.actual_end);
  const spanMs = Number.isFinite(start) && Number.isFinite(end) && end >= start ? end - start : null;
  const span = spanMs !== null ? spanMs / 3600000 : null;
  const difference = span !== null && effectiveHours !== null ? span - effectiveHours : null;
  // Span and difference are checked against entered hours; keep up to three decimals and preserve tiny non-zero magnitudes.
  const hours = (value) => WorkbenchFormat.hours(value, { digits: 3, trim: true, magnitude: true });
  const timeHints = Object.keys(suggestions).length > 0,
    reasonLabel = action === 'supplement' ? '补齐原因' : '更正原因';
  // 补齐只填原来空着的项，原因选填；更正改的是已有事实，原因必填。
  const reasonRequired = action === 'correct';
  // 外协不占本厂设备和人员、也不填有效工时，不提供实际设备、人员选择和工时核对。
  const external = task.source === 'external';
  const quantityReadonly = readonly('completed_quantity');
  const hoursReadonly = readonly('effective_processing_hours');
  const plannedTargets = external
    ? []
    : [
        ['actual_machine_ref', 'machine'],
        ['actual_operator_ref', 'operator'],
      ].filter(([key, kind]) => !readonly(key) && task['planned_' + kind + '_recordable_now'] === true);
  function applyPlannedResources() {
    plannedTargets.forEach(([key, kind]) => {
      const ref = task['planned_' + kind + '_ref'];
      const businessCode = task['planned_' + kind + '_business_code'];
      const label = task['planned_' + kind + '_label'];
      change(key, ref, { ref, business_code: businessCode, label, status: null, fields: {} });
    });
  }
  return (
    <>
      <div className="field-entry-grid" data-field-columns={external ? 2 : 3}>
        <section>
          <h4>产出数量</h4>
          <Field label="本次完成数量（件）" path="completed_quantity" error={error}>
            <input
              ref={first}
              type="number"
              min="0"
              step="1"
              aria-label="本次完成数量"
              value={draft.completed_quantity}
              disabled={quantityReadonly}
              onChange={(event) => change('completed_quantity', event.target.value)}
            />
          </Field>
          <div className="field-quantity-tools">
            <Button disabled={quantityReadonly} onClick={() => change('completed_quantity', '0')}>
              填 0
            </Button>
            {action === 'create' && (
              <Button
                disabled={quantityReadonly || task.execution.remaining_quantity === null}
                onClick={() => change('completed_quantity', String(task.execution.remaining_quantity))}
              >
                填剩余数
              </Button>
            )}
          </div>
          <p className="field-note">
            已知累计 <output aria-label="已知累计">{cumulative === null ? '未核对' : cumulative}</output> / 计划应做{' '}
            {C.quantity(task.execution.target_quantity)} 件
            {task.execution.unknown_record_count > 0 && (
              <small> · 原记录数量待补 {task.execution.unknown_record_count} 条</small>
            )}
          </p>
        </section>
        <section>
          <h4>实际起止</h4>
          {timeHints && (
            <p className="field-suggestion" role="status">
              请核对预填时间；不确定的时间请清除。
            </p>
          )}
          <div className="field-time-grid">
            {[
              ['actual_start', '实际开工'],
              ['actual_end', '本次完工'],
            ].map(([key, label]) => (
              <div key={key}>
                <Field
                  label={label}
                  path={key}
                  error={error}
                  hint={suggestions[key] ? '建议来源：' + suggestions[key] : undefined}
                >
                  <input
                    type="datetime-local"
                    step="1"
                    aria-label={label}
                    value={draft[key]}
                    disabled={readonly(key)}
                    onChange={(event) => change(key, event.target.value)}
                  />
                </Field>
                <Button
                  disabled={readonly(key) || !draft[key]}
                  aria-label={'清除' + label}
                  onClick={() => change(key, '')}
                >
                  清除
                </Button>
              </div>
            ))}
          </div>
        </section>
        {!external && (
          <section>
            <h4>工时核对</h4>
            <Field label="有效工时（小时）" path="effective_processing_hours" error={error}>
              <input
                type="number"
                min="0"
                step="any"
                data-wb-step="0.1"
                aria-label="有效工时（小时）"
                value={draft.effective_processing_hours}
                disabled={hoursReadonly}
                onChange={(event) => change('effective_processing_hours', event.target.value)}
              />
            </Field>
            <div className="field-hours-tools">
              <Button
                disabled={hoursReadonly || spanMs === null}
                onClick={() => change('effective_processing_hours', spanToHoursText(spanMs))}
              >
                按作业时长填入
              </Button>
              <small className="field-note">跨午休或暂停请按实际扣除。</small>
            </div>
            <p className="field-note">
              作业时长 <output aria-label="作业时长">{hours(span)}</output>
            </p>
            <p className={'field-note' + (difference !== null && difference < 0 ? ' field-hours-warning' : '')}>
              工时差额 <output aria-label="工时差额">{hours(difference)}</output>
            </p>
          </section>
        )}
      </div>
      <details open={!external || action !== 'create'}>
        <summary>
          {external ? '' : '实际设备 / 人员 / '}备注{record ? ' / 原因' : ''}
        </summary>
        <div className="field-extra">
          {external && (
            <p className="field-note" role="note">
              外协工序不填设备、人员和有效工时，跟进人请填经办人。
            </p>
          )}
          {!external && (
            <>
              <div className="field-resource-tools">
                <Button disabled={disabled || !plannedTargets.length} onClick={applyPlannedResources}>
                  带入计划资源
                </Button>
                <small className="field-note">
                  计划参考：
                  {task.planned_machine_business_code || task.planned_machine_label
                    ? WorkbenchFormat.resourceLabel(task.planned_machine_business_code, task.planned_machine_label)
                    : '未指定设备'}{' '}
                  /{' '}
                  {task.planned_operator_business_code || task.planned_operator_label
                    ? WorkbenchFormat.resourceLabel(task.planned_operator_business_code, task.planned_operator_label)
                    : '未指定人员'}
                  ；点击后才填入可写项。
                </small>
              </div>
              {choices('actual_machine_ref', '实际设备', 'machine')}
              {choices('actual_operator_ref', '实际人员', 'operator')}
              {sharedErrorId && (
                <span id={sharedErrorId} className="field-resource-tools wb-field-error">
                  {error.message}
                </span>
              )}
            </>
          )}
          {record && record.temporary_cover && (
            <p className="field-note" role="note">
              这条报工按临时顶班登记。只改时间、数量、工时或备注会沿用临时顶班；换了实际设备或人员，保存时会重新核对授权。
            </p>
          )}
          <Field label="作业备注" path="remark" error={error}>
            <textarea
              aria-label="作业备注"
              value={draft.remark}
              disabled={readonly('remark')}
              onChange={(event) => change('remark', event.target.value)}
            />
          </Field>
          {record && (
            <Field
              label={reasonLabel}
              path="reason"
              error={error}
              required={reasonRequired}
              hint={reasonRequired ? undefined : '补齐只填原来空着的项，可以不写原因。'}
            >
              <textarea
                required={reasonRequired}
                aria-label={reasonLabel}
                value={draft.reason}
                disabled={disabled}
                onChange={(event) => change('reason', event.target.value)}
              />
            </Field>
          )}
          <Field label="经办人" path="declared_operator" error={error}>
            <input
              aria-label="经办人"
              value={draft.declared_operator}
              disabled={disabled}
              onChange={(event) => change('declared_operator', event.target.value)}
            />
          </Field>
        </div>
      </details>
    </>
  );
}
export { FieldEditorFields };
export default FieldEditorFields;
