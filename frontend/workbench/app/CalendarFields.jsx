import React from './shared/runtime/react.js';
import { Field, Issues } from './ResourceControls.jsx';
import APSCalendarContract from './CalendarContract.js';
import WorkPeriodFields from './WorkPeriodFields.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';

// 表单就地显示错误的输入项：休息时上班安排整块不显示，只有备注；隐藏字段上的错误由弹窗底部的错误区显示。
const fieldPaths = (value) =>
  value.type === 'rest' ? ['fields.note'] : ['fields.eff', 'fields.note', 'fields.periods'];
function Segment({ label, value, options, onChange, disabled }) {
  const labelId = React.useId();
  return (
    <div className="field full">
      <span id={labelId} className="wb-field-label">
        {label}
      </span>
      <div className="seg" role="group" aria-labelledby={labelId} style={{ flexWrap: 'wrap', maxWidth: '100%' }}>
        {options.map(([key, text]) => (
          <button
            type="button"
            key={key}
            className={value === key ? 'on' : ''}
            aria-pressed={value === key}
            disabled={disabled}
            onClick={() => onChange(key)}
          >
            {text}
          </button>
        ))}
      </div>
    </div>
  );
}
// restNote：选休息日时这次保存会怎样，由弹窗按自己的保存规则给出（单日看这一天原来登记的类型，范围一律清除时段）。
function Fields({ value, onChange, disabled, error, noteEnabled = true, restNote }) {
  const work = value.type === 'work';
  // 工作日却没有工作时段或两类许可都不允许：能保存，但排产按 0 工时排不进任何工序，先在表单里说清楚。
  const zeroHours = APSCalendarContract.isZeroSchedulableWorkday(value);
  // 上班 / 休息切换只换 type，草稿里的上班安排原样保留（见 CalendarContract.workPart）；休息时整块不显示，切回工作日再出现。
  const change = (key, next) => onChange({ ...value, [key]: next });
  const id = React.useId();
  return (
    <>
      <Segment
        label="登记类型"
        value={value.type}
        options={[
          ['work', '工作日'],
          ['rest', '休息日'],
        ]}
        onChange={(next) => change('type', next)}
        disabled={disabled}
      />
      {work ? (
        <div className="fgrid cal-work-fields">
          <WorkPeriodFields
            value={value.periods}
            path="fields.periods"
            error={error}
            disabled={disabled}
            onChange={(periods) => onChange({ ...value, periods })}
          />
          <Field label="效率（%）" path="fields.eff" error={error} required>
            <input
              id={id + '-eff'}
              name="eff"
              className="cal-eff"
              type="number"
              min="0"
              max="200"
              step="any"
              data-wb-step="5"
              value={value.eff}
              disabled={disabled}
              onChange={(event) => change('eff', event.target.value)}
            />
          </Field>
          {['allowNormal', 'allowUrgent'].map((key) => (
            <div className="field" key={key}>
              <Segment
                label={key === 'allowNormal' ? '允许普通件排产' : '允许急件排产'}
                value={value[key]}
                options={[
                  ['yes', '是'],
                  ['no', '否'],
                ]}
                onChange={(next) => change(key, next)}
                disabled={disabled}
              />
            </div>
          ))}
        </div>
      ) : (
        <p className="muted">{restNote}</p>
      )}
      <Issues issues={zeroHours ? [APSCalendarContract.zeroHoursNote] : []} />
      <Field label="备注" path="fields.note" error={error} full>
        <input
          id={id + '-note'}
          className="cal-note"
          value={value.note}
          disabled={disabled || !noteEnabled}
          onChange={(event) => change('note', event.target.value)}
        />
      </Field>
    </>
  );
}
// 一天的现状分两层说：第一行是实际结论，能不能排产和可排工时都取后端 effective（有工作时段且普通件、急件至少一类允许才可排产，
// 可排工时与日历文件导出的“可排工时”同一口径，不乘效率）；第二行是登记的安排（没单独设置时是默认安排），许可只说允许与否。
function Policy({ value }) {
  const fields = value.fields,
    effective = value.effective;
  const allow = (flag) => (flag === 'yes' ? '允许' : '不允许');
  return (
    <div style={{ overflowWrap: 'anywhere', lineHeight: 1.65 }}>
      <div>
        <b>{value.explicit ? '单独设置' : '默认规则'}</b> · {effective.is_working ? '可排产' : '不排产'} · 可排工时{' '}
        {WorkbenchFormat.hoursMinutes(effective.is_working ? effective.hours : 0)}
      </div>
      <div className="muted">
        {value.explicit ? '登记的安排' : '默认安排'}：{fields.type === 'work' ? '工作日' : '休息日'} ·{' '}
        {APSCalendarContract.periodsText(fields.periods)} · 效率 {fields.eff}% · 普通件{allow(fields.allowNormal)} ·
        急件{allow(fields.allowUrgent)}
      </div>
      <div className="muted">备注：{fields.note || '未填写'}</div>
    </div>
  );
}
const CalendarFields = { Fields, Segment, Policy, fieldPaths };

export { CalendarFields, Fields, Segment, Policy, fieldPaths };
export default CalendarFields;
