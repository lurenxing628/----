import DashboardContract from './DashboardContract.js';
import { object, ref48, token32 } from './shared/contract/kit.js';

const count = (v) => Number.isSafeInteger(v) && v >= 0;
const isMachineTask = (task) => task.source === 'internal' && Boolean(task.machine_ref);

const sections = ['overview', 'delivery', 'actual', 'downtime', 'material', 'pressure', 'resource_days', 'timeline'];

function scope(value) {
  const C = DashboardContract;
  C.check(
    object(value) &&
      Object.keys(value).every((key) =>
        ['section', 'page', 'size', 'snapshot_ref', 'resource_ref', 'locate_batch_ref'].includes(key),
      ) &&
      sections.includes(value.section) &&
      count(value.page) &&
      value.page >= 1 &&
      value.page <= 100000 &&
      count(value.size) &&
      value.size >= 1 &&
      value.size <= 100 &&
      (value.snapshot_ref === undefined || token32(value.snapshot_ref)) &&
      (value.section === 'resource_days' ? ref48(value.resource_ref) : value.resource_ref === undefined) &&
      (value.locate_batch_ref === undefined || (value.section === 'timeline' && ref48(value.locate_batch_ref))),
    '影响分析的页码或范围无效，请重新选择。',
  );
  return value;
}

async function read(planRef, signal, query) {
  const C = DashboardContract;
  C.check(planRef === null || planRef === undefined || ref48(planRef));
  const q = scope(query),
    args = { ...q, ...(planRef ? { plan_ref: planRef } : {}) };
  return C.read('/api/workbench/v1/dashboard/analysis', args, signal);
}

export { read, isMachineTask };
