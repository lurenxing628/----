import React from './shared/runtime/react.js';
import B from './BatchContract.js';
import { Issues } from './ResourceControls.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchFormat from './WorkbenchFormat.js';

// 差异同步预检只展示后端规划出的确认后结果（core/services/workbench/batch/template_preview.py）：
// outcome 是判定类别，只用来分组和决定要不要出单选；disposition 是确认后的处置，after 是确认后这道工序的样子，
// 由你选择而还没选（pending）的工序没有单一的 after，并列 candidates 里两种选择各自的样子；设备人员指定的去向看 assignment.handling。
// Maintenance and confirmation values keep the accepted numeric precision.
const ENTERED_HOURS = { exact: true },
  ENTERED_DAYS = { exact: true };
// 分组展示的先后：由你选择的、要删的、要换的排在前面，不变的收起来。
const GROUP_ORDER = ['choose', 'remove', 'replace', 'add', 'keep_batch', 'keep'];
// 摘要按确认后的处置计数（disposition_counts，只计已定的），由你选择的道数与还没选的道数另说（choice_counts）。
const DISPOSITION_ORDER = ['kept', 'replaced', 'added', 'removed'];
// 用料去处下拉里“开工前用料”的取值；预检里开工前的去处键为空（null）。
const START = '__start__';
const position = (sequence, label) => '第 ' + sequence + ' 道（' + label + '）';
function Operation({ row }) {
  const group = row.external_group;
  return (
    <>
      <div>
        {B.opTypeLabel(row)} · {WorkbenchTerms.operation_sources[row.source]}
      </div>
      {row.source === 'internal' ? (
        <div>
          换型 {WorkbenchFormat.hours(row.setup_hours, ENTERED_HOURS)} / 单件{' '}
          {WorkbenchFormat.hours(row.unit_hours, ENTERED_HOURS)}
        </div>
      ) : (
        <>
          <div>
            {group && group.merge_mode === 'merged'
              ? '整组周期 ' + WorkbenchFormat.number(group.total_days, ENTERED_DAYS)
              : '本序周期 ' + WorkbenchFormat.number(row.external_days, ENTERED_DAYS)}{' '}
            天
          </div>
          {group && (
            <div>
              外协组：工序 {group.start_sequence} 至 {group.end_sequence}
            </div>
          )}
          <div>
            供应商：
            {row.resources.supplier
              ? WorkbenchFormat.resourceLabel(row.resources.supplier.business_code, row.resources.supplier.label)
              : '未填写'}
          </div>
        </>
      )}
    </>
  );
}
// 更新后：新增的工序没有当前批次工序；删除写“删除”；还没选的并列两种选择各自的样子；其余画确认后的样子。
function After({ row }) {
  if (row.disposition === 'removed') return WorkbenchTerms.sync_dispositions.removed;
  if (row.disposition === 'pending')
    return (
      <>
        <div>{WorkbenchTerms.sync_dispositions.pending}</div>
        {Object.entries(WorkbenchTerms.sync_choices).map(([key, label]) => (
          <div key={key}>
            <div>选“{label}”：</div>
            <Operation row={row.candidates[key]} />
          </div>
        ))}
      </>
    );
  return <Operation row={row.after} />;
}
const resourceText = (assignment) =>
  [
    assignment.machine &&
      '设备 ' + WorkbenchFormat.resourceLabel(assignment.machine.business_code, assignment.machine.label),
    assignment.operator &&
      '人员 ' + WorkbenchFormat.resourceLabel(assignment.operator.business_code, assignment.operator.label),
  ]
    .filter(Boolean)
    .join('；');
function SyncPreview({ preview, draft, active, stale, expired, loading, disabled, onSelect }) {
  const choose = (row, choice) => onSelect({ ...draft, choices: { ...draft.choices, [row.operation_ref]: choice } });
  const target = (row, value) =>
    onSelect({ ...draft, materials: { ...draft.materials, [row.row_key]: value === START ? null : value } });
  const note = (row) => (
    <>
      {row.message && (active || row.outcome !== 'choose') && <div>{row.message}</div>}
      {row.outcome === 'choose' && (
        <div
          role="radiogroup"
          aria-label={position(row.sequence, row.before.label) + '的选择'}
          className="batch-value-list"
        >
          {Object.entries(WorkbenchTerms.sync_choices).map(([key, label]) => (
            <label key={key}>
              <input
                type="radio"
                name={'sync-choice-' + row.operation_ref}
                checked={draft.choices[row.operation_ref] === key}
                disabled={disabled}
                onChange={() => choose(row, key)}
              />
              {label}
            </label>
          ))}
        </div>
      )}
      {row.assignment !== null && row.assignment.handling === 'keep' && row.disposition === 'replaced' && (
        <div>原指定的{resourceText(row.assignment)}带到新工序。</div>
      )}
    </>
  );
  const table = (rows) => (
    <div className="batch-preview wb-table-frame" data-sticky-head>
      <table className="tbl wb-table batch-sync-table">
        <caption className="wb-visually-hidden">工序更新前后对照</caption>
        <thead>
          <tr>
            <th scope="col" style={{ width: 70 }}>
              工序
            </th>
            <th scope="col">当前批次工序</th>
            <th scope="col">更新后</th>
            <th scope="col">说明</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.operation_ref || row.template_operation_ref}>
              <td>{row.sequence}</td>
              <td>{row.before === null ? '—' : <Operation row={row.before} />}</td>
              <td>
                <After row={row} />
              </td>
              <td>{note(row)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
  const byOutcome = new Map(GROUP_ORDER.map((outcome) => [outcome, []]));
  const clearing = [],
    deciding = [];
  for (const row of preview.changes) {
    byOutcome.get(row.outcome).push(row);
    if (row.assignment !== null) {
      if (row.assignment.handling === 'clear') clearing.push(row);
      else if (row.assignment.handling === 'pending') deciding.push(row);
    }
  }
  const groups = GROUP_ORDER.map((outcome) => [outcome, byOutcome.get(outcome)]).filter(([, rows]) => rows.length > 0);
  const segments = preview.external_groups,
    segmentList = (rows) =>
      rows.length ? (
        <ul>
          {rows.map((row) => (
            <li key={row.start_sequence + '-' + row.end_sequence}>
              {[
                '工序 ' + row.start_sequence + ' 至 ' + row.end_sequence,
                row.member_sequences.length > 0 && '成员：' + row.member_sequences.join('、'),
                row.pending_sequences.length > 0 &&
                  WorkbenchTerms.sync_dispositions.pending + '：第 ' + row.pending_sequences.join('、') + ' 道',
                row.merge_mode === 'merged'
                  ? '整组只计算一次 ' + WorkbenchFormat.number(row.total_days, ENTERED_DAYS) + ' 天'
                  : '按各工序周期分别计算',
              ]
                .filter(Boolean)
                .join('；')}
            </li>
          ))}
        </ul>
      ) : (
        '无外协组'
      );
  // 设备人员指定按后端给的去向分两类列出：确认后清除的，与要看这道选哪种才定的；两类都没有才说没有要清除的。
  const assignmentList = (title, rows) =>
    rows.length > 0 && (
      <section aria-label={title}>
        <h4>
          {title} · {rows.length} 道
        </h4>
        <ul>
          {rows.map((row) => (
            <li key={row.operation_ref}>
              {position(row.sequence, row.before.label)}：{resourceText(row.assignment)}。{row.assignment.message}
            </li>
          ))}
        </ul>
      </section>
    );
  const choices = preview.choice_counts;
  return (
    <>
      <div className="batch-sync-summary">
        {DISPOSITION_ORDER.map((key) => (
          <span key={key}>
            {WorkbenchTerms.sync_dispositions[key]} <b>{preview.disposition_counts[key]}</b> 道
          </span>
        ))}
        {choices.total > 0 && (
          <span>
            {WorkbenchTerms.sync_outcomes.choose} <b>{choices.total}</b> 道
            {choices.pending > 0
              ? '，还有 ' + choices.pending + ' 道' + WorkbenchTerms.sync_dispositions.pending
              : '，已全部选择'}
          </span>
        )}
      </div>
      {active && stale && (
        <p role="status">
          当前显示的是上次预检结果，
          {loading ? '正在按当前选择重新预检…' : '尚未按当前选择完成预检，请点「重新预检」重新核对。'}
        </p>
      )}
      {active && !stale && expired && <p role="status">当前预检已过期，请点「重新预检」重新核对。</p>}
      <p>
        内容不变和保留批次修改的工序沿用原来的工序编号、设备人员指定和用料绑定
        {active ? '；由你选择的工序请逐道选择用新工艺还是保留批次现状，每次选择都会重新预检。' : '。'}
      </p>
      {groups.map(([outcome, rows]) =>
        outcome === 'keep' ? (
          <details key={outcome}>
            <summary>
              {WorkbenchTerms.sync_outcomes[outcome]}的工序 · {rows.length} 道
            </summary>
            {table(rows)}
          </details>
        ) : (
          <section key={outcome} aria-label={WorkbenchTerms.sync_outcomes[outcome] + '的工序'}>
            <h3>
              {WorkbenchTerms.sync_outcomes[outcome]} · {rows.length} 道
            </h3>
            {table(rows)}
          </section>
        ),
      )}
      {preview.materials.length > 0 && (
        <section aria-label="受影响的用料">
          <h3>受影响的用料</h3>
          <div className="wb-table-frame">
            <table className="tbl wb-table">
              <caption className="wb-visually-hidden">受影响的用料</caption>
              <thead>
                <tr>
                  <th scope="col">物料</th>
                  <th scope="col">原来用在</th>
                  <th scope="col">更新后用在</th>
                </tr>
              </thead>
              <tbody>
                {preview.materials.map((row) => (
                  <tr key={row.row_key}>
                    <td>
                      {row.business_code} · {row.label}
                    </td>
                    <td>第 {row.sequence} 道</td>
                    <td>
                      {row.handling === 'follow' ? (
                        '跟着第 ' + row.sequence + ' 道换到新工艺的同一道工序'
                      ) : (
                        <select
                          aria-label={row.business_code + '更新后用在'}
                          value={
                            !Object.prototype.hasOwnProperty.call(draft.materials, row.row_key)
                              ? ''
                              : draft.materials[row.row_key] === null
                                ? START
                                : draft.materials[row.row_key]
                          }
                          disabled={disabled}
                          onChange={(event) => target(row, event.target.value)}
                        >
                          <option value="" disabled>
                            请选择用在哪道工序
                          </option>
                          <option value={START}>开工前用料</option>
                          {preview.material_targets.map((item) => (
                            <option key={item.target_key} value={item.target_key}>
                              {position(item.sequence, item.label)}
                            </option>
                          ))}
                        </select>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}
      {(segments.before.length > 0 || segments.after.length > 0) && (
        <section aria-label="外协组更新前后对照">
          <h3>外协组更新前后对照</h3>
          <div className="wb-table-frame">
            <table className="tbl wb-table">
              <caption className="wb-visually-hidden">外协组更新前后对照</caption>
              <thead>
                <tr>
                  <th scope="col">当前批次外协组</th>
                  <th scope="col">更新后外协组</th>
                </tr>
              </thead>
              <tbody>
                <tr>
                  <td>{segmentList(segments.before)}</td>
                  <td>{segmentList(segments.after)}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>
      )}
      <div className="batch-sync-resources">
        <h3>设备和人员指定</h3>
        {clearing.length || deciding.length ? (
          <>
            {assignmentList('更新时清除', clearing)}
            {assignmentList('看选择而定', deciding)}
          </>
        ) : (
          <p>没有需要清除的设备或人员指定。</p>
        )}
      </div>
      {active && <Issues issues={preview.problems} />}
      {active && !stale && !expired && preview.can_confirm && (
        <p>确认后按上表更新：替换和新增的工序按新工艺生成，删除的工序连同它的指定一起去掉。</p>
      )}
    </>
  );
}

export { SyncPreview };
export default SyncPreview;
