import React from './shared/runtime/react.js';
import C from './FieldContract.js';
import ArrangementExecutor from './ArrangementExecutor.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { Button, State } from './FieldControls.jsx';
import { EmptyState } from './ResourceControls.jsx';

// tasks 是屏上的任务（读取进行中是上一次读回），loading 时表框标忙；能否点开工序由宿主经 disabled 按这次读取是否读回控制。
// 展开的任务行标 data-selected，整行与固定列的选中底色走标准表框的共同规则。
function FieldTable({
  tasks,
  loading,
  loaded,
  filtered,
  onClear,
  error,
  onRetry,
  opened,
  onOpen,
  disabled,
  canCollapseOpened,
}) {
  return (
    <div
      className="field-scroll wb-table-frame"
      data-sticky-head
      data-sticky-actions
      tabIndex="0"
      aria-label="现场任务表格滚动区"
      aria-busy={loading}
    >
      <table className="field-table wb-table" aria-label="现场任务列表">
        <caption className="wb-visually-hidden">当前范围的工序安排、累计实际报工和报工操作</caption>
        <colgroup>
          {['task', 'resource', 'time', 'quantity', 'remaining', 'state', 'actions'].map((key) => (
            <col key={key} className={'field-task-col-' + key} />
          ))}
        </colgroup>
        <thead>
          <tr>
            {[
              '批次 / 工序',
              '计划设备 / 人员',
              '计划开工 / 完工',
              '累计完成 / 计划应做',
              '剩余数量',
              '状态',
              '操作',
            ].map((label, index) => (
              <th
                key={label}
                scope="col"
                className={index === 0 ? 'wb-col-key' : index === 6 ? 'wb-col-actions' : undefined}
              >
                {label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {tasks.map((task) => {
            const expanded = opened === task.task_ref;
            const rowDisabled = disabled && !(canCollapseOpened && expanded);
            const planned = WorkbenchFormat.rangeParts(task.planned_start, task.planned_end);
            return (
              <tr key={task.task_ref} data-field-task={task.task_ref} data-selected={expanded || undefined}>
                <td className="wb-col-key">
                  <button
                    type="button"
                    className="field-link"
                    disabled={rowDisabled}
                    aria-label={task.batch_id + ' · ' + task.operation_label + ' · ' + C.pieceLabel(task)}
                    aria-expanded={expanded}
                    onClick={() => onOpen(task.task_ref)}
                  >
                    {task.batch_id}
                  </button>
                  <small>
                    {task.part_name} · {task.operation_label}
                  </small>
                  <small data-field-piece>{C.pieceLabel(task)}</small>
                </td>
                <td>
                  {ArrangementExecutor.summary(
                    task.source,
                    task.planned_supplier_label,
                    <>
                      {WorkbenchFormat.resourceLabel(task.planned_machine_business_code, task.planned_machine_label)}
                      <small>
                        {WorkbenchFormat.resourceLabel(
                          task.planned_operator_business_code,
                          task.planned_operator_label,
                        )}
                      </small>
                    </>,
                  )}
                </td>
                <td>
                  <span title={planned.startExact}>{planned.startText}</span>
                  <small title={planned.endExact}>{planned.endText}</small>
                </td>
                <td data-field-quantity>
                  {C.display(task.execution.known_completed_quantity)} / {C.quantity(task.quantity)}
                  <small>批次 {C.quantity(task.batch_quantity)} 件</small>
                  {task.execution.unknown_record_count > 0 && (
                    <small>{task.execution.unknown_record_count} 条数量待补</small>
                  )}
                </td>
                <td>{C.display(task.execution.remaining_quantity)}</td>
                <td>
                  <State value={task.execution.execution_state} />
                  {task.execution.data_quality !== 'complete' && (
                    <small>{task.execution.data_quality === 'invalid' ? '需复核' : '资料待补'}</small>
                  )}
                  {task.execution.open_pause && <small data-field-open-pause>暂停中</small>}
                  {!task.execution.open_pause && task.execution.finish_estimate && (
                    <small data-field-finish-estimate>预计完工 {C.date(task.execution.finish_estimate)}</small>
                  )}
                </td>
                <td className="wb-col-actions">
                  <Button
                    data-wb-print-value
                    icon={expanded ? 'chevron-up' : 'chevron-down'}
                    aria-expanded={expanded}
                    aria-label={
                      (expanded ? '收起报工 ' : '查看报工 ') +
                      task.batch_id +
                      ' ' +
                      task.operation_label +
                      ' · ' +
                      C.pieceLabel(task)
                    }
                    disabled={rowDisabled}
                    onClick={() => onOpen(task.task_ref)}
                  >
                    {task.execution.reports.length} 次
                  </Button>
                </td>
              </tr>
            );
          })}
          {!tasks.length && (
            <tr>
              <td colSpan="7">
                <EmptyState
                  kind={loading ? 'loading' : error ? 'error' : filtered ? 'filtered' : 'empty'}
                  title={loading ? '正在读取现场任务…' : loaded ? '当前范围没有任务' : '现场任务尚未读取'}
                  hint={loaded ? '可调整报工状态、批次或计划完工日期后重新查询。' : undefined}
                  action={
                    error ? (
                      <Button onClick={onRetry} disabled={disabled}>
                        刷新现场任务
                      </Button>
                    ) : filtered ? (
                      <Button onClick={onClear} disabled={disabled}>
                        清除筛选
                      </Button>
                    ) : undefined
                  }
                />
              </td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
export { FieldTable };
export default FieldTable;
