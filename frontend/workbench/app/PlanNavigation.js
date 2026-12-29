import C from './resource-contract.js';
import { failure, ref48 } from './shared/contract/kit.js';

// 正式计划定位的取值检查：实际甘特、值班台、计划页自己的快照和深链打开正式计划都经这里。
// 键集、依附（实占段序号跟着所选工序、plan_pinned 跟着 plan_ref、资源类别与资源成对等）、互斥、搜索词与 return_to 已由 WorkbenchNavigation.admit
// 按受控导航声明准入；这里核对取值：follow_latest 与 plan_pinned（用户在计划目录里主动点选了这一版）只能是 true。范围只由 PlanContract.workspaceScope 在读取时校验。
function accept(context) {
  if (
    (C.own(context, 'follow_latest') && context.follow_latest !== true) ||
    (C.own(context, 'plan_pinned') && context.plan_pinned !== true) ||
    (C.own(context, 'selected_task_ref') && !ref48(context.selected_task_ref)) ||
    (C.own(context, 'selected_batch_ref') && !ref48(context.selected_batch_ref)) ||
    (C.own(context, 'selected_task_side') && !['current', 'before'].includes(context.selected_task_side)) ||
    (C.own(context, 'selected_segment_index') &&
      !(Number.isSafeInteger(context.selected_segment_index) && context.selected_segment_index >= 0)) ||
    (C.own(context, 'gantt_mode') && !['machine', 'operator', 'batch'].includes(context.gantt_mode)) ||
    (C.own(context, 'resource_kind') && !['machine', 'operator'].includes(context.resource_kind)) ||
    (C.own(context, 'resource_ref') && !ref48(context.resource_ref)) ||
    (C.own(context, 'details_open') && typeof context.details_open !== 'boolean')
  )
    throw failure('打开计划的定位信息无效，请从来源页面重新打开。');
  return context;
}
const APSPlanNavigation = { accept };
export { APSPlanNavigation, accept };
export default APSPlanNavigation;
