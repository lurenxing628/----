import React from './shared/runtime/react.js';
import C from './resource-contract.js';
import { periodHours } from './CalendarContract.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import ResourceControls from './ResourceControls.jsx';

function endDayLabel(row) {
  const overnight = Boolean(row.start && row.end && row.end <= row.start);
  if (row.day_offset === 1) return overnight ? '再下一天结束' : '次日结束';
  return overnight ? '次日结束' : '当天结束';
}
// path 是这组时段在请求里的位置（日历 fields.periods / periods，班次档 fields.pattern.<i>.periods）。时段合法性只由后端准入，
// 这里只编辑草稿并实时显示合计工时；后端 422 落在这条路径上时整组认领：每个输入都标红并指向同一条错误，聚焦落在第一项。
// 一段都没有时（删空后被拒）组里唯一能操作的是「新增工作时段」，由它标红并承接聚焦。
function WorkPeriodFields({ value, onChange, disabled, label = '工作时段', path, error }) {
  const { Button, Field } = ResourceControls;
  const errorId = React.useId() + '-error';
  const change = (index, key, next) => onChange(value.map((row, i) => (i === index ? { ...row, [key]: next } : row)));
  const messages = C.fieldMessages(C.fieldErrors(error), path);
  const invalid = messages.length > 0;
  const marks = { 'aria-invalid': invalid || undefined, 'aria-describedby': invalid ? errorId : undefined };
  return (
    <div
      className={'field wb-field full' + (invalid ? ' err' : '')}
      data-field-path={path}
      role="group"
      aria-label={label}
    >
      <b>{label}</b>
      {value.map((row, index) => (
        <div className="fgrid" key={index}>
          <Field label={label + '第 ' + (index + 1) + ' 段开始日期'}>
            <select
              value={row.day_offset}
              disabled={disabled}
              {...marks}
              onChange={(event) => change(index, 'day_offset', Number(event.target.value))}
            >
              <option value={0}>当天</option>
              <option value={1}>次日</option>
            </select>
          </Field>
          <Field label={label + '第 ' + (index + 1) + ' 段开始'}>
            <input
              type="time"
              value={row.start}
              disabled={disabled}
              {...marks}
              onChange={(event) => change(index, 'start', event.target.value)}
            />
          </Field>
          <Field label={label + '第 ' + (index + 1) + ' 段结束'}>
            <input
              type="time"
              value={row.end}
              disabled={disabled}
              {...marks}
              onChange={(event) => change(index, 'end', event.target.value)}
            />
          </Field>
          <div className="field">
            <span className="muted">{endDayLabel(row)}</span>
            <Button disabled={disabled} onClick={() => onChange(value.filter((_, i) => i !== index))}>
              移除第 {index + 1} 段
            </Button>
          </div>
        </div>
      ))}
      <div className="wb-actions">
        <Button
          disabled={disabled}
          {...(value.length ? {} : marks)}
          onClick={() => onChange([...value, { start: '', end: '', day_offset: 0 }])}
        >
          新增工作时段
        </Button>
        <span className="muted">
          {'实际工作 ' + WorkbenchFormat.hoursMinutes(periodHours(value)) + '；时段之间不排产。'}
        </span>
      </div>
      {invalid && (
        <span id={errorId} role="alert" className="wb-field-error">
          {messages.join(' ')}
        </span>
      )}
    </div>
  );
}

export { WorkPeriodFields };
export default WorkPeriodFields;
