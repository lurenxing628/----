import FieldContract from './FieldContract.js';
import { Button, CommandAction, ErrorBox, Issues, Modal } from './ResourceControls.jsx';
import React from './shared/runtime/react.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';

function State({ value }) {
  return <span className={'field-state ' + value}>{FieldContract.states[value] || '未读取'}</span>;
}
function Conflicts({ rows = [] }) {
  const C = FieldContract;
  return rows.length > 0 ? (
    <section className="field-note" aria-label="报工影响明细">
      <ul>
        {rows.map((item, index) => (
          <li key={index} data-field-conflict={item.operation_ref}>
            <strong>
              {[item.batch_id, item.operation_label, item.piece_id ? '分件 ' + item.piece_id : '']
                .filter(Boolean)
                .join(' · ')}
            </strong>
            ：{item.message}
            {item.plan && (
              <div>
                正式计划第 {item.plan.version} 版安排：{C.date(item.plan.start)} 至 {C.date(item.plan.end)}
              </div>
            )}
            <WorkbenchReference
              label="关联记录编号"
              entries={{
                工序编号: item.operation_ref,
                工序代码: item.operation_code,
                正式计划编号: item.plan && item.plan.plan_ref,
                安排编号: item.plan && item.plan.task_ref,
                定额采用编号: item.adoption_ref,
                模板工序编号: item.template_operation_ref,
                约束编号: item.code,
              }}
            />
          </li>
        ))}
      </ul>
    </section>
  ) : null;
}
// 一笔现场命令的在途与失败反馈（纯提示）：错误与冲突明细。未决重放由各入口操作区的 CommandAction 独占。
// 确收后由宿主收口（内嵌报工、撤销由 FieldWorkspace 收起编辑器并重读，文件导入由 FieldFiles 的写后读结算关窗）。
const Feedback = React.forwardRef(function Feedback({ command, excludePaths = [] }, ref) {
  return (
    <div ref={ref} aria-live="polite">
      <ErrorBox error={command.error} excludePaths={excludePaths} />
      <Conflicts rows={command.error ? command.error.conflicts : undefined} />
      {command.busy && <div className="field-note">正在保存，请稍候…</div>}
    </div>
  );
});
const FieldControls = { Button, CommandAction, ErrorBox, Modal, Issues, State, Feedback, Conflicts };
export { FieldControls, Button, CommandAction, ErrorBox, Modal, Issues, State, Feedback, Conflicts };
export default FieldControls;
