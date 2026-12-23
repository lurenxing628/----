import C from './resource-contract.js';
import M from './ResourceMaterialContract.js';
import { failure, dateRange } from './shared/contract/kit.js';

// 日历文件的导出范围都以日期区间为准，不是列表筛选。个人日历在日期之外还能只导某几个人。
const labels = { work_calendar: '工作日历', operator_calendar: '个人日历' };
// 个人日历在日期之外多一维人员范围；全局日历没有这一维。
const PEOPLE_KIND = 'operator_calendar';
// 上传页不另写列规则：各列怎么填、留空怎样处理只在后端列目录（workbench_calendar_file.py）写一次，
// 这里只说这个页面自己的事，并按规则原文的开头指到 Excel 模板「填写说明」里的那几条。
const hints = {
  work_calendar: {
    scopeLabel: '日期范围',
    confirmationHint: '这一天的安排和日历页上看到的不完全一样，请核对修改前后内容。',
    acknowledgeHint: '已核对这些日期的修改前后内容，确认这些更新。',
    importHint:
      '按日期增量更新：只处理文件里列出的日期，没列出的日期完全不动。' +
      '各列能填什么、留空怎样处理，都以 Excel 模板「填写说明」为准；改工作时段之前，先看其中「工作时段整套保存」那一条。' +
      '要把某一天恢复成默认规则，请在日历页用批量维护里的清除。',
  },
  operator_calendar: {
    scopeLabel: '人员和日期范围',
    confirmationHint: '这一天这个人会整天按文件里的安排排产，请核对修改前后内容。',
    acknowledgeHint: '已核对这些人员这些日期的修改前后内容，确认这些更新。',
    importHint:
      '按「工号 + 日期」增量更新：只处理文件里每一行写的那个人那一天，其他人和其他日期完全不动。' +
      '各列能填什么、留空怎样处理，都以 Excel 模板「填写说明」为准；改工作时段之前，先看其中「工作时段整套保存」那一条，' +
      '把上班的日子改成假期之前，先看「按假期保存的日子」那一条。' +
      '要取消某几天的特殊安排，请在人员详情的「编辑个人日历」里按日期范围清除。',
  },
};
// 导出请求体在这里统一构造并校验日期与人员范围；一次能导出多少天由后端校验，路径与后端 400 同一口径挂在 range 下。
function exportBody(kind, shared, request, selected) {
  const range = dateRange(selected, 'range.'),
    body = { range };
  if (kind === PEOPLE_KIND) {
    if (!['all', 'selected'].includes(selected.people)) throw failure('请先选好要导出哪些人员，没有开始下载。');
    if (selected.people === 'selected') {
      const refs = shared.selection(request);
      if (!refs.length) throw failure('还没有勾选人员，没有开始下载。请先在人员列表里勾选，或者改成导出全部人员。');
      body.scope = { operator_refs: refs };
    }
  } else if (C.own(selected, 'people')) {
    throw failure('这类日历没有人员范围，没有开始下载。');
  }
  return body;
}
function create(kind) {
  if (!C.own(labels, kind)) throw failure('不支持这类日历的文件操作。');
  const label = labels[kind];
  const shared = M.create(kind, label);
  return {
    ...shared,
    ...hints[kind],
    // 日历行的“关联数”只表示这一天已有设置，“修改前”已经写明，逐行预检不显示这一列。
    referenceColumn: false,
    paths: {
      import: 'calendar-files/' + kind + '/preview',
      prune: 'calendar-files/' + kind + '/preview-prune',
      errors: 'calendar-files/' + kind + '/import-errors',
      export: 'calendar-files/' + kind + '/export-preview',
      download: 'calendar-files/' + kind + '/export',
      template: 'calendar-files/' + kind + '/template',
    },
    templateHint: '空白表头模板，只有列名，没有示例数据。',
    requestBody(mode, request, selected) {
      if (mode !== 'export') throw failure('日历文件只支持导入和按日期范围导出。');
      return exportBody(kind, shared, request, selected);
    },
  };
}
const APSCalendarFile = { create, labels, peopleKind: PEOPLE_KIND };
export { APSCalendarFile, create, labels, PEOPLE_KIND as peopleKind };
export default APSCalendarFile;
