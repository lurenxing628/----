import React from './shared/runtime/react.js';
import B from './BatchContract.js';
import { Field } from './ResourceControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import { isDate } from './shared/contract/kit.js';

function rawDateEntry(key, raw) {
  if (
    (key !== 'due_date' && key !== 'ready_date') ||
    raw === null ||
    raw === undefined ||
    raw === '' ||
    (key === 'due_date' && raw === '9999-12-31') ||
    isDate(raw)
  )
    return null;
  return { [key === 'due_date' ? '原交期' : '原齐套日期']: raw };
}
function rawDateEntries(fields) {
  const due = rawDateEntry('due_date', fields.due_date);
  const ready = rawDateEntry('ready_date', fields.ready_date);
  return due || ready ? { ...due, ...ready } : null;
}

function display(key, value) {
  if (key === 'quantity') return WorkbenchFormat.number(value, { digits: 0 });
  if (key === 'due_date') return WorkbenchTerms.due_date(value);
  if (key === 'ready_date') return WorkbenchTerms.ready_date(value);
  return B.label(key, value);
}
function BaseFields({ value, setValue, disabled, entity, choices, error }) {
  const set = (key, next) => setValue((current) => ({ ...current, [key]: next }));
  const path = (key) => (key === 'business_code' || key === 'plan_code' ? key : 'fields.' + key);
  const input = (key, label, type = 'text', hint) => {
    const rawEntry = entity ? rawDateEntry(key, entity.fields[key]) : null;
    const field = (
      <Field key={key} label={label} path={path(key)} error={error} hint={hint} required={key === 'quantity'}>
        <input
          type={type}
          value={value[key]}
          disabled={disabled}
          min={type === 'number' ? 1 : undefined}
          step={type === 'number' ? 1 : undefined}
          onChange={(event) => set(key, event.target.value)}
        />
      </Field>
    );
    return rawEntry ? (
      <div key={key}>
        {field}
        <WorkbenchReference label="原值" entries={rawEntry} />
      </div>
    ) : (
      field
    );
  };
  const select = (key, label, options) => (
    <Field label={label} path={path(key)} error={error}>
      <select value={value[key]} disabled={disabled} onChange={(event) => set(key, event.target.value)}>
        {options.map(([key, label]) => (
          <option key={key} value={key}>
            {label}
          </option>
        ))}
      </select>
    </Field>
  );
  return (
    <div className="fgrid batch-fields">
      {/* 计划号只在新增时填写，建好后不能修改。 */}
      {entity ? (
        <>
          <Field label="批次号">
            <input readOnly value={entity.business_code} />
          </Field>
          <Field label="计划号">
            <input readOnly value={B.label('plan_code', entity.plan_code)} />
          </Field>
          <Field label="图号">
            <input readOnly value={entity.relationships.part_no + ' · ' + entity.label} />
          </Field>
        </>
      ) : (
        <>
          {input('business_code', '批次号', 'text', '留空将按“计划号-图号”生成')}
          {input('plan_code', '计划号')}
          <Field label="图号" path="part_ref" error={error} required>
            <select
              value={value.part_ref}
              disabled={disabled || !choices}
              onChange={(event) => set('part_ref', event.target.value)}
            >
              <option value="">请选择图号</option>
              {choices &&
                choices.parts.map((row) => (
                  <option key={row.ref} value={row.ref}>
                    {row.business_code} · {row.label}
                  </option>
                ))}
            </select>
          </Field>
        </>
      )}
      {input('quantity', '数量', 'number')}
      {input('due_date', '交期', 'date')}
      {select('priority', '优先级', B.priority)}
      {entity && entity.relationships.material_requirement_count > 0 ? (
        <Field
          label="当前有效齐套"
          hint={
            '原维护标记：' +
            B.label('ready_status', value.ready_status) +
            '。请在物料需求中核对；修改数量后需要重新确认齐套。'
          }
        >
          <input readOnly value={B.readyLabel(entity.display_ready_status)} />
        </Field>
      ) : (
        select('ready_status', '齐套显示', B.ready)
      )}
      {input('ready_date', '齐套日期', 'date')}
      {input('remark', '备注')}
    </div>
  );
}

export { BaseFields, display, rawDateEntry, rawDateEntries };
