import React from './shared/runtime/react.js';
import { Button, Icon } from './ReportControls.jsx';
import WorkbenchFormat, { currentReportValue } from './WorkbenchFormat.js';
import { MetricStrip, Metric } from './shared/ui/Metric.jsx';
import { noFeedback, actualValue } from './ReportEvidence.jsx';
import { EmptyState } from './ResourceControls.jsx';

const text = (value) => (value == null ? '未知' : String(value));
// 实际时间缺失写「未确认」，计划时间缺失写「未排」；由调用处按列传缺值说明。
const time = (value, missing = '未确认') => (value ? WorkbenchFormat.dateTime(value) : missing);
// 单据/明细表与指标卡保留精确十进制（表头已写明单位的列只放数字，写在句子里的工时带「小时」，缺值只写「未知」）；
// 资源工时汇总表按 hoursWithTitle 与图表同口径（浏览态最多 3 位小数，悬停 title 保留精确原值）。
const amount = (value) => (value == null ? '未知' : WorkbenchFormat.number(value, { exact: true }));
const hoursText = (value) => (value == null ? '未知' : WorkbenchFormat.hours(value, { exact: true }));
const minutes = (value) =>
  value == null ? '未知' : WorkbenchFormat.number(value, { digits: 2, trim: true }) + ' 分钟';
const signedMinutes = (value) => (value > 0 ? '+' : '') + minutes(value);
const hoursColumns = new Set(['effective_processing_hours', 'known_effective_processing_hours']);
const numericColumns = new Set([
  'operations',
  'batches',
  'production_reports',
  'effective_processing_hours',
  'known_effective_processing_hours',
  'unknown_hour_events',
]);
const defaultEmpty = { title: '当前筛选没有结果', hint: '调整计划完工日期、批次或搜索条件后重新查询。' };
// 报表行的键：工序、资源或批次身份，加逐次记录的投影序号（没有序号的行取行序）。
const reportRowKey = (row, index) =>
  (row.operation_ref || row.resource_ref || row.batch_ref || 'row') +
  ':' +
  (row.projection_index == null ? index : row.projection_index);

// 报表的表格都画成标准单层表格框 .wb-table-frame > table.wb-table：框是唯一的滚动容器，表头靠 data-sticky-head 吸顶；
// 有行动作列（action）时首列与动作列分别是 wb-col-key / wb-col-actions，框上挂 data-sticky-actions 固定这两列，放进详情抽屉后由抽屉规则退回普通列。
// 列宽：数据列的 min 指向 00-tokens 的常用列最小可读宽（--wb-col-<min>-min），只放一个图标按钮的动作列取一个控件宽；
// 表格最小宽 --wb-table-min 按列累加，框比它窄时整表横滚，框更宽时余量按列宽比例分给各列。
// 拖数据列表头右缘改列宽：第一次拖动先把各列量成实际像素，之后整表按像素定宽，拖动的列不窄于它的最小可读宽。
// busy：读取进行中或还没有当前结果，行动作由调用方禁用，表框标 aria-busy。
// rowKey(row, index) 给出每行的 React 键：行数据原样交给列渲染，不为挂键另抄一份行。
const ACTION_WIDTH = 'calc(var(--wb-control-height) + 2 * var(--wb-table-cell-px))';
const minWidth = (column) => (column.action ? ACTION_WIDTH : 'var(--wb-col-' + column.min + '-min)');

function Grid({ columns, rows, rowKey, selectedRow, caption, label, primary = false, busy = false }) {
  const [widths, setWidths] = React.useState(null);
  const table = React.useRef(null),
    stopDrag = React.useRef(null);
  React.useEffect(
    () => () => {
      if (stopDrag.current) stopDrag.current();
    },
    [],
  );
  const sticky = columns.some((column) => column.action);
  function startResize(event, column) {
    if (stopDrag.current) stopDrag.current();
    event.preventDefault();
    event.stopPropagation();
    const handle = event.currentTarget,
      cells = table.current.querySelectorAll('thead th');
    const measured = Object.fromEntries(
      columns.map((item, index) => [item.key, cells[index].getBoundingClientRect().width]),
    );
    const floor = parseFloat(getComputedStyle(handle).getPropertyValue('--wb-col-' + column.min + '-min'));
    const startX = event.clientX,
      startWidth = measured[column.key];
    const move = (next) =>
      setWidths({ ...measured, [column.key]: Math.max(floor, Math.round(startWidth + next.clientX - startX)) });
    const up = () => {
      stopDrag.current = null;
      document.removeEventListener('mousemove', move);
      document.removeEventListener('mouseup', up);
      handle.classList.remove('dragging');
      document.body.style.cursor = '';
      document.body.style.userSelect = '';
    };
    stopDrag.current = up;
    handle.classList.add('dragging');
    document.addEventListener('mousemove', move);
    document.addEventListener('mouseup', up);
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
  }
  const width = (column) => (widths ? widths[column.key] + 'px' : minWidth(column));
  const total = widths
    ? columns.reduce((sum, column) => sum + widths[column.key], 0) + 'px'
    : 'calc(' + columns.map(minWidth).join(' + ') + ')';
  const fixed = (column, index) =>
    !sticky ? undefined : index === 0 ? 'wb-col-key' : column.action ? 'wb-col-actions' : undefined;
  const align = (column) => (column.align ? { textAlign: column.align } : undefined);
  return (
    <div
      className={'rw-table-scroll wb-table-frame' + (primary ? ' rw-primary-table' : '')}
      data-sticky-head
      data-sticky-actions={sticky || undefined}
      data-wb-scroll-key={primary ? 'report-primary-table' : undefined}
      aria-busy={busy || undefined}
      tabIndex={0}
      role="region"
      aria-label={label}
    >
      <table
        ref={table}
        className="wb-table rw-table"
        aria-label={caption}
        style={{ '--wb-table-min': total, width: widths ? total : undefined }}
      >
        <caption className="wb-visually-hidden">{caption}</caption>
        <thead>
          <tr>
            {columns.map((column, index) => (
              <th
                key={column.key}
                scope="col"
                className={'aps-th' + (fixed(column, index) ? ' ' + fixed(column, index) : '')}
                style={{ ...align(column), width: width(column) }}
              >
                <span className="aps-th-label">{column.title}</span>
                {!column.action && (
                  <span className="aps-th-resize" onMouseDown={(event) => startResize(event, column)} />
                )}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, rowIndex) => (
            <tr key={rowKey(row, rowIndex)} data-selected={row === selectedRow || undefined}>
              {columns.map((column, index) => (
                <td key={column.key} className={fixed(column, index)} style={align(column)}>
                  {column.render ? column.render(row) : row[column.key]}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function CellText({ value, label }) {
  if (typeof value !== 'string' || value.length <= 80) return value;
  return (
    <details className="rw-cell-text">
      <summary aria-label={'展开' + label} title={'展开或收起' + label}>
        <span className="rw-cell-preview">{value}</span>
        <Icon name="chevron-down" />
      </summary>
    </details>
  );
}

const stack = (first, second) => (
  <div className="rw-stack">
    <div>
      <CellText value={first} label="主信息" />
    </div>
    <div className="rw-muted">
      <CellText value={second} label="工序信息" />
    </div>
  </div>
);
function status(row) {
  return (
    <span
      className={
        row.finish_late ? 'rw-danger' : row.late_open ? 'rw-warning' : row.complete ? 'rw-success' : 'rw-muted'
      }
    >
      {row.execution_label}
    </span>
  );
}

function Table({
  data,
  title,
  selectedRow,
  onDetail,
  onLocate,
  busy = false,
  primary = false,
  empty: emptyState = defaultEmpty,
}) {
  const empty = noFeedback(data.summary);
  const actual = (value) => actualValue(value, empty);
  const actualTime = (value) => (value == null && empty ? actual(value) : time(value));
  const actualAmount = (value) => (value == null ? actual(value) : amount(value));
  let columns;
  const detail = (row) => (
    <Button
      className="rw-icon-button"
      icon="search"
      aria-label={'查看工序 ' + row.operation_label}
      aria-expanded={row === selectedRow}
      disabled={busy || !row.operation_ref}
      onClick={() => onDetail(row.operation_ref, row.report_ref)}
    />
  );
  if (data.topic === 'delivery')
    columns = [
      {
        key: 'batch_label',
        title: '批次 / 工序',
        min: 'name',
        render: (row) => stack(row.batch_label, row.operation_label),
      },
      {
        key: 'planned_end',
        title: '计划开工 / 完工',
        min: 'time',
        render: (row) => stack(time(row.planned_start, '未排'), time(row.planned_end, '未排')),
      },
      {
        key: 'confirmed_finish',
        title: '实际开工 / 整道完工',
        min: 'time',
        render: (row) => stack(actualTime(row.actual_start), actualTime(row.confirmed_finish)),
      },
      {
        key: 'execution_label',
        title: '执行情况 / 到期',
        min: 'name',
        render: (row) =>
          stack(status(row), row.unclosed ? '到期未确认完成' : row.due ? '到期已确认完成' : '计划尚未到期'),
      },
      {
        key: 'finish_deviation_minutes',
        title: '整道完工偏差',
        min: 'qty',
        render: (row) =>
          row.finish_deviation_minutes == null ? (
            empty ? (
              actual(null)
            ) : (
              '尚不可比较'
            )
          ) : (
            <span className={row.finish_late ? 'rw-danger' : ''}>{signedMinutes(row.finish_deviation_minutes)}</span>
          ),
      },
      {
        key: 'known_completed_quantity',
        title: '已知累计数量',
        min: 'qty',
        render: (row) =>
          stack(
            actual(row.known_completed_quantity),
            row.unknown_record_count > 0 ? '数量未知 ' + row.unknown_record_count + ' 条' : null,
          ),
      },
      // 完整工时（含合法 0 小时且无未知缺项）只显示清爽单值；仅当确有缺工时记录时才展示已知小计；钻取且整道另有其他资源报工时附注整道工时。
      {
        key: 'effective_processing_hours',
        title: '有效工时（小时）',
        min: 'qty',
        render: (row) => {
          if (row.processing_hours_applicable === false) return '不适用';
          const primaryValue = actualAmount(row.effective_processing_hours);
          const notes = [];
          if (row.unknown_hour_events > 0)
            notes.push(
              '已知小计 ' +
                amount(row.known_effective_processing_hours) +
                '（待补 ' +
                row.unknown_hour_events +
                ' 条）',
            );
          if (row.operation_hours_context) {
            const ctx = row.operation_hours_context;
            notes.push(
              ctx.unknown_hour_events > 0
                ? '整道已知 ' +
                    amount(ctx.known_effective_processing_hours) +
                    '（待补 ' +
                    ctx.unknown_hour_events +
                    ' 条）'
                : '整道共 ' + amount(ctx.effective_processing_hours),
            );
          }
          return notes.length ? stack(primaryValue, notes.join(' · ')) : primaryValue;
        },
      },
      { key: 'action', title: '详情', action: true, render: detail },
    ];
  // 外协工序不占本厂设备和人员：实际设备、人员两格的“不适用”由后端记录投影（review_records 的 NOT_APPLICABLE_RESOURCE）写进名称，这里照画。
  else if (data.topic === 'records')
    columns = [
      {
        key: 'batch_label',
        title: '批次 / 工序',
        min: 'name',
        render: (row) => stack(row.batch_label, row.operation_label),
      },
      {
        key: 'record_kind_label',
        title: '记录类型 / 单号',
        min: 'name',
        render: (row) => stack(row.record_kind_label, row.report_no),
      },
      {
        key: 'event_time',
        title: '实际开工 / 本次实际结束',
        min: 'time',
        render: (row) =>
          stack(
            currentReportValue(row.actual_start, WorkbenchFormat.dateTime),
            currentReportValue(row.actual_end, WorkbenchFormat.dateTime),
          ),
      },
      {
        key: 'completed_quantity',
        title: '本次完成数量',
        min: 'qty',
        render: (row) => currentReportValue(row.completed_quantity),
      },
      {
        key: 'effective_processing_hours',
        title: '有效工时（小时）',
        min: 'qty',
        render: (row) =>
          row.processing_hours_applicable === false
            ? '不适用'
            : currentReportValue(row.effective_processing_hours, amount),
      },
      {
        key: 'machine_label',
        title: '实际设备 / 人员',
        min: 'name',
        render: (row) => stack(row.machine_label, row.operator_label),
      },
      {
        key: 'remark',
        title: '备注',
        min: 'name',
        render: (row) => <CellText value={currentReportValue(row.remark)} label="备注" />,
      },
      { key: 'action', title: '工序', action: true, render: detail },
    ];
  else if (data.topic === 'quality')
    columns = [
      {
        key: 'batch_label',
        title: '批次 / 工序',
        min: 'name',
        render: (row) => stack(row.batch_label, row.operation_label),
      },
      { key: 'execution_label', title: '执行情况', min: 'status', render: status },
      { key: 'production_report_count', title: '逐次报工数', min: 'qty' },
      {
        key: 'data_gaps_text',
        title: '数据缺口',
        min: 'name',
        render: (row) => <span className="rw-warning">{row.data_gaps_text}</span>,
      },
      { key: 'action', title: '详情', action: true, render: detail },
    ];
  else
    columns = data.columns
      .filter((column) => !column.key.endsWith('_ref'))
      .map((column) => ({
        key: column.key,
        title: column.label,
        min: numericColumns.has(column.key) ? 'qty' : 'name',
        render: (row) => {
          if (!hoursColumns.has(column.key)) return <CellText value={text(row[column.key])} label={column.label} />;
          const hours = WorkbenchFormat.hoursWithTitle(row[column.key], { unit: false });
          return <span title={hours.title}>{hours.text}</span>;
        },
        align: numericColumns.has(column.key) ? 'right' : undefined,
      }));
  if (data.topic === 'records' && typeof onLocate === 'function')
    columns.push({
      key: 'locate',
      title: '定位',
      action: true,
      render: (row) => (
        <Button
          className="rw-icon-button"
          icon="chart-gantt"
          aria-label={'定位实际甘特 ' + row.report_no}
          disabled={busy}
          onClick={() => onLocate(row)}
        />
      ),
    });
  const visible = columns.filter((column) => column.key !== 'action' || typeof onDetail === 'function');
  // 主表滚动由壳层按 data-wb-scroll-key 记录与恢复（F5、前进后退、侧栏回到普通态）。
  return data.rows.length ? (
    <Grid
      columns={visible}
      caption={title}
      label={primary ? '报表结果表格' : '报表明细表格'}
      primary={primary}
      busy={busy}
      rows={data.rows}
      rowKey={reportRowKey}
      selectedRow={selectedRow}
    />
  ) : (
    <EmptyState kind="empty" title={emptyState.title} hint={emptyState.hint} />
  );
}

function Metrics({ summary: s, topic }) {
  const empty = noFeedback(s),
    actual = (value) => actualValue(value, empty),
    hoursNotApplicable = s.processing_hours_applicable === false;
  const pct = (value) => (value == null ? actual(value) : WorkbenchFormat.percent(value));
  const values =
    topic === 'delivery'
      ? [
          ['到期工序完成率', pct(s.completion_rate), s.confirmed_due + ' 已确认 / ' + s.due + ' 已到期'],
          ['到期工序按时完成率', pct(s.on_time_rate), s.due_on_time + ' 按时 / ' + s.due + ' 已到期'],
          ['超时未确认完成', s.late_open, '超过计划完工时间 10 分钟', s.late_open ? 'warning' : undefined, '道'],
          [
            '完工偏差中位数',
            s.median_finish_minutes == null
              ? actual(null)
              : WorkbenchFormat.number(s.median_finish_minutes, { digits: 2, trim: true }),
            s.finish_sample
              ? '完工记录 ' + s.finish_sample + ' 道；90% 的记录完工偏差不超过 ' + minutes(s.p90_finish_minutes)
              : '暂无已确认完工记录',
            undefined,
            s.median_finish_minutes == null ? undefined : '分钟',
          ],
        ]
      : [
          ['范围内工序', s.operations, s.reported_operations + ' 道有反馈；' + s.unreported + ' 道暂无反馈'],
          ['逐次报工', s.production_reports, '当前范围逐次报工'],
          [
            '已知工时小计',
            hoursNotApplicable
              ? '不适用'
              : s.known_effective_processing_hours == null
                ? actual(null)
                : amount(s.known_effective_processing_hours),
            hoursNotApplicable
              ? '外协工序不计有效工时'
              : empty
                ? '暂无已登记工时'
                : s.unknown_hour_events > 0
                  ? '工时待补 ' + s.unknown_hour_events + ' 条'
                  : '无工时待补记录',
            undefined,
            hoursNotApplicable || s.known_effective_processing_hours == null ? undefined : '小时',
          ],
          [
            '有效加工工时',
            hoursNotApplicable
              ? '不适用'
              : s.effective_processing_hours == null
                ? actual(null)
                : amount(s.effective_processing_hours),
            hoursNotApplicable
              ? '外协工序不计有效工时'
              : empty
                ? '暂无现场工时记录'
                : s.unknown_hour_events > 0
                  ? '已知小计 ' +
                    hoursText(s.known_effective_processing_hours) +
                    '；待补 ' +
                    s.unknown_hour_events +
                    ' 条'
                  : '全部报工工时完整',
            undefined,
            hoursNotApplicable || s.effective_processing_hours == null ? undefined : '小时',
          ],
        ];
  return (
    <MetricStrip columns={4} className="rw-metrics">
      {values.map(([label, value, helper, tone, unit]) => (
        <Metric key={label} label={label} value={value} unit={unit} helper={helper} tone={tone} />
      ))}
    </MetricStrip>
  );
}

const ReportTable = { Table, Grid, Metrics, text, time, hoursText };

export { ReportTable, Table, Grid, Metrics, text, time, hoursText };
export default ReportTable;
