import React from './shared/runtime/react.js';
import M from './ResourceCatalogModel.js';
import { Button, Field as SharedField, FieldCell, EmptyState } from './ResourceControls.jsx';
import { periodsText } from './CalendarContract.js';
import WorkPeriodFields from './WorkPeriodFields.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';

// 编号、名称在请求顶层，其余项在 fields 下；逐日规则第 i 天的工作安排是 fields.pattern.<i>，当天时段是 fields.pattern.<i>.periods。
const path = (name) => (['business_code', 'label'].includes(name) ? name : 'fields.' + name);
const dayPath = (index) => 'fields.pattern.' + index;
// 表单上就地标红的全部路径；整表的 fields.pattern（天数与逐日规则对不上）没有单独的输入框，留在总错误框里。
function fieldPaths(value) {
  return ['business_code', 'label', 'status', 'remark', 'anchor_date', 'cycle_days']
    .map(path)
    .concat(...value.pattern.map((_, index) => [dayPath(index), dayPath(index) + '.periods']));
}
function Field({ label, name, required, error, children, full }) {
  return (
    <SharedField label={label} path={path(name)} required={required} error={error} full={full}>
      {React.cloneElement(children, { name, 'aria-label': label })}
    </SharedField>
  );
}
function Pattern({ value, defaultPeriods, onChange, disabled, error, onValidationError }) {
  const [trim, setTrim] = React.useState(null);
  const priorPeriods = React.useRef({});
  function resize(length) {
    Object.keys(priorPeriods.current).forEach((key) => {
      if (Number(key) >= length) delete priorPeriods.current[key];
    });
    onChange('pattern', M.resized(value.pattern, length));
  }
  function generate() {
    onValidationError(null);
    try {
      const length = M.cycle(value.cycle_days);
      if (length < value.pattern.length) {
        setTrim(length);
        return;
      }
      resize(length);
    } catch (failure) {
      onValidationError(failure);
    }
  }
  // 工作日改休息时记下这一天的工作时段草稿，用户明确清空的 [] 也照记，切回工作原样带回；
  // 还没有工作草稿的一天（原本休息或刚生成未选）第一次切工作才带默认时段。工作日空时段由后端 422 指在这一天的时段。
  function rowChange(index, key, next) {
    const rows = value.pattern.slice(),
      row = { ...rows[index] };
    rows[index] = row;
    row[key] = next;
    if (key === 'is_rest' && next === true) {
      if (value.pattern[index].is_rest === false) priorPeriods.current[index] = row.periods;
      row.periods = [];
    }
    if (key === 'is_rest' && next === false) {
      row.periods = index in priorPeriods.current ? priorPeriods.current[index] : defaultPeriods;
    }
    onChange('pattern', rows);
  }
  return (
    <section className="rc-pattern" aria-label="轮换逐日规则">
      <div className="rc-section-head">
        <h3>逐日规则</h3>
        <span className="muted">{value.pattern.length} 天</span>
        <Button icon="calendar-days" disabled={disabled || trim !== null} onClick={generate}>
          {value.pattern.length ? '调整逐日规则' : '生成逐日规则'}
        </Button>
      </div>
      {trim !== null && (
        <div role="alert" className="match-note rc-note">
          <p>
            将移除第 {trim + 1} 至第 {value.pattern.length} 天，共 {value.pattern.length - trim} 天。其余日期保持原值。
          </p>
          <div className="rowact">
            <Button
              disabled={disabled}
              onClick={() => {
                onChange('cycle_days', String(value.pattern.length));
                setTrim(null);
              }}
            >
              保留原周期
            </Button>
            <Button
              icon="minus"
              disabled={disabled}
              onClick={() => {
                resize(trim);
                setTrim(null);
              }}
            >
              确认移除末尾 {value.pattern.length - trim} 天
            </Button>
          </div>
        </div>
      )}
      {!value.pattern.length ? (
        <EmptyState kind="empty" title="尚未登记逐日规则" hint="填写轮换天数后，生成并核对每一天的工作安排。" />
      ) : (
        <div className="wb-table-frame rc-pattern-scroll" data-sticky-head>
          <table className="tbl wb-table rc-pattern-table">
            <caption className="wb-visually-hidden">班次档逐日轮换规则</caption>
            <thead>
              <tr>
                <th scope="col" className="wb-col-key">
                  轮换日
                </th>
                <th scope="col">工作 / 休息</th>
                <th scope="col">开始</th>
                <th scope="col">结束</th>
                <th scope="col">跨夜</th>
              </tr>
            </thead>
            <tbody>
              {value.pattern.map((row, index) => (
                <tr key={index}>
                  <td className="wb-col-key">第 {index + 1} 天</td>
                  <td className="field">
                    <FieldCell path={dayPath(index)} error={error}>
                      <select
                        aria-label={'第 ' + (index + 1) + ' 天工作安排'}
                        value={row.is_rest === null ? '' : row.is_rest ? 'rest' : 'work'}
                        disabled={disabled || trim !== null}
                        onChange={(event) => rowChange(index, 'is_rest', event.target.value === 'rest')}
                      >
                        <option value="" disabled>
                          请选择
                        </option>
                        <option value="work">工作</option>
                        <option value="rest">休息</option>
                      </select>
                    </FieldCell>
                  </td>
                  <td colSpan={3}>
                    <WorkPeriodFields
                      label={'第 ' + (index + 1) + ' 天工作时段'}
                      value={row.periods}
                      path={dayPath(index) + '.periods'}
                      error={error}
                      disabled={disabled || trim !== null || row.is_rest !== false}
                      onChange={(periods) => rowChange(index, 'periods', periods)}
                    />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
function Facts({ kind, entity }) {
  return (
    <section className="rc-facts">
      <div className="rc-section-head">
        <b>
          {entity.business_code} · {entity.label}
        </b>
        <span>{entity.status === 'active' ? '启用' : '停用'}</span>
      </div>
      <p>
        已关联{kind === 'machine_group' ? '设备' : '人员'}：{M.memberCount(kind, entity)}
      </p>
      {kind === 'shift_profile' && (
        <>
          <p>
            周期起始日期：{WorkbenchFormat.date(entity.fields.anchor_date)} · 轮换天数：{entity.fields.cycle_days}
          </p>
          <div className="wb-table-frame rc-pattern-scroll" data-sticky-head>
            <table className="tbl wb-table">
              <caption className="wb-visually-hidden">班次档现有逐日轮换规则</caption>
              <thead>
                <tr>
                  <th scope="col" className="wb-col-key">
                    轮换日
                  </th>
                  <th scope="col">工作 / 休息</th>
                  <th scope="col">开始</th>
                  <th scope="col">结束</th>
                </tr>
              </thead>
              <tbody>
                {entity.fields.pattern.map((row) => (
                  <tr key={row.day_offset}>
                    <td className="wb-col-key">第 {row.day_offset + 1} 天</td>
                    <td>{row.is_rest ? '休息' : '工作'}</td>
                    <td colSpan={2}>{periodsText(row.periods)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
      <p className="rc-wrap">备注：{entity.fields.remark || '未填写'}</p>
    </section>
  );
}
// base：草稿所依据的那条记录（新增时为 null），由目录维护窗按当前读取给出。
function ResourceCatalogEditor({ kind, editor, base, disabled, error, onChange, onValidationError }) {
  const { draft: value, action } = editor;
  // 单条删除只由宿主危险色的「确认删除」按钮确认。
  if (action === 'delete')
    return (
      <>
        <p>确认删除该{M.names[kind]}？系统会再次核对关联关系，已被使用的记录不能删除。</p>
        <Facts kind={kind} entity={base} />
      </>
    );
  const field = (name, label, options = {}) => (
    <Field name={name} label={label} required={options.required} error={error} full={options.full}>
      {options.area ? (
        <textarea value={value[name]} disabled={disabled} onChange={(event) => onChange(name, event.target.value)} />
      ) : (
        <input
          type={options.type || 'text'}
          value={value[name]}
          disabled={disabled}
          readOnly={options.readOnly}
          min={options.type === 'number' ? 1 : undefined}
          max={options.type === 'number' ? 366 : undefined}
          step={options.type === 'number' ? 1 : undefined}
          onChange={(event) => onChange(name, event.target.value)}
        />
      )}
    </Field>
  );
  return (
    <>
      <div className="fgrid">
        {field('business_code', '编号', { required: action === 'create', readOnly: action !== 'create' })}
        {field('label', '名称', { required: true })}
        <Field name="status" label="状态" required error={error}>
          <select value={value.status} disabled={disabled} onChange={(event) => onChange('status', event.target.value)}>
            <option value="" disabled>
              请选择状态
            </option>
            <option value="active">启用</option>
            <option value="inactive">停用</option>
          </select>
        </Field>
        {kind === 'shift_profile' && (
          <>
            {field('anchor_date', '周期起始日期', { required: true, type: 'date' })}
            {field('cycle_days', '轮换天数', { required: true, type: 'number' })}
          </>
        )}
        {field('remark', '备注', { area: true, full: true })}
      </div>
      {kind === 'shift_profile' && (
        <Pattern
          key={editor.baselineVersion}
          value={value}
          defaultPeriods={editor.defaultPeriods}
          onChange={onChange}
          disabled={disabled}
          error={error}
          onValidationError={onValidationError}
        />
      )}
    </>
  );
}
ResourceCatalogEditor.Facts = Facts;
ResourceCatalogEditor.fieldPaths = fieldPaths;

export { ResourceCatalogEditor, Facts, fieldPaths };
export default ResourceCatalogEditor;
