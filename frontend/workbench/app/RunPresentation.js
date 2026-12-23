import WorkbenchDatePickerModel from './WorkbenchDatePickerModel.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';

function step(input, checked, chassisCount) {
  return checked ? 3 : !input || (!input.batch_refs.length && !chassisCount) ? 1 : 2;
}
function elapsed(run, now = Date.now()) {
  const start = run.started_at || run.accepted_at,
    finish = run.finished_at;
  function local(value) {
    if (typeof value !== 'string' || !value) return null;
    const normalized = WorkbenchDatePickerModel.factoryTime(value),
      [main, paddedFraction = ''] = normalized.split('.');
    const fields = main.split(/[-T:]/).map(Number);
    // UTC supplies an ordinal for naive factory fields, without applying the browser's timezone or DST.
    return {
      whole: Date.UTC(fields[0], fields[1] - 1, fields[2], fields[3], fields[4], fields[5]),
      fraction: Number(paddedFraction) / 1000000,
      precision: (value.split('.')[1] || '').length,
    };
  }
  const begin = local(start);
  const end = finish
    ? local(finish)
    : Number.isFinite(now)
      ? { whole: Math.floor(now / 1000) * 1000 + 28800000, fraction: (now % 1000) / 1000, precision: 3 }
      : null;
  if (!begin || !end || !Number.isFinite(begin.whole) || !Number.isFinite(end.whole)) return '未记录';
  const elapsed = (end.whole - begin.whole) / 1000 + end.fraction - begin.fraction;
  if (elapsed < 0) return '时间记录待核对';
  const precision = Math.min(begin.precision, end.precision, 2);
  if (elapsed < 1 && !precision)
    return finish
      ? begin.whole === end.whole
        ? '起止记录在同一秒（记录精确到秒）'
        : '起止记录相差不足 1 秒（记录精确到秒）'
      : '不到 1 秒（起始记录精确到秒）';
  if (elapsed > 0 && precision && Number(elapsed.toFixed(2)) === 0) return '< 0.01 秒';
  const seconds = precision ? Number(elapsed.toFixed(precision)) : Math.floor(elapsed);
  const hours = Math.floor(seconds / 3600),
    minutes = Math.floor((seconds % 3600) / 60);
  return (
    (hours ? hours + ' 小时 ' : '') +
    (minutes || hours ? minutes + ' 分钟 ' : '') +
    WorkbenchFormat.number(seconds - hours * 3600 - minutes * 60, { digits: precision, trim: true }) +
    ' 秒'
  );
}
// 排产任务只有共同优化一种生成方式，计算中直接按共同优化表述；收到求解进度后带上当前阶段与已完成的排法计算次数。
function stage(run) {
  if (run.state === 'queued') return '等待计算';
  if (run.state !== 'running') return '排产已结束';
  const progress = run.progress;
  return progress
    ? '正在共同优化方案 · ' +
        WorkbenchTerms.search_stage(progress.stage) +
        '（' +
        progress.completed_decodes +
        ' / ' +
        progress.total_budget_decodes +
        '）'
    : '正在共同优化方案';
}
function groupReasons(rows) {
  const byKey = new Map();
  for (const item of rows) {
    const subjectKind = item.subject_kind;
    const key = item.code + '\n' + subjectKind;
    let bucket = byKey.get(key);
    if (!bucket) {
      bucket = {
        key,
        code: item.code,
        subjectKind,
        title: item.summary_title,
        subjects: new Set(),
        firstTarget: null,
        firstMaintenanceTarget: null,
        detailItems: [],
      };
      byKey.set(key, bucket);
    }
    if (subjectKind === 'operation') {
      bucket.subjects.add(item.operation_ref || item.operation_code);
      bucket.detailItems.push(item);
    } else if (subjectKind === 'batch') {
      bucket.subjects.add(item.batch_ref || item.batch_id);
      bucket.detailItems.push(item);
    }
    if (!bucket.firstTarget && item.disposition_target) {
      bucket.firstTarget = item.disposition_target;
    }
    if (!bucket.firstMaintenanceTarget && item.maintenance_target) {
      bucket.firstMaintenanceTarget = item.maintenance_target;
    }
  }
  return Array.from(byKey.values(), (bucket) => ({
    key: bucket.key,
    code: bucket.code,
    heading:
      bucket.subjectKind === 'operation'
        ? bucket.subjects.size + ' 道工序：' + bucket.title
        : bucket.subjectKind === 'batch'
          ? bucket.subjects.size + ' 批：' + bucket.title
          : bucket.title,
    firstTarget: bucket.firstTarget,
    firstMaintenanceTarget: bucket.firstMaintenanceTarget,
    detailItems: bucket.detailItems,
  }));
}
const RunPresentation = { step, stage, elapsed, groupReasons };
export { RunPresentation, step, stage, elapsed, groupReasons };
export default RunPresentation;
