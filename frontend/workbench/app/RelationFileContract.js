import C from './resource-contract.js';
import M from './ResourceMaterialContract.js';
import { failure } from './shared/contract/kit.js';
import WorkbenchTerms from './WorkbenchTerms.js';

// 关联资料的文件契约：走 relation-files 路由，“操作”留空新增或更新，填“删除”解除该行关系。
const labels = { operator_machine: '可操作设备' };
function displayValue(key, value) {
  if (key === 'skill_level') return WorkbenchTerms.skill_levels[value];
  if (key === 'is_primary') return WorkbenchTerms.primary_machine[value];
  return undefined;
}
function create(kind) {
  if (!C.own(labels, kind)) throw failure('不支持这类关联资料的文件操作。');
  const label = labels[kind];
  const shared = M.create(kind, label);
  return {
    ...shared,
    supportsDelete: true,
    displayValue,
    paths: {
      import: 'relation-files/' + kind + '/preview',
      retained: 'relation-files/' + kind + '/preview-retained',
      errors: 'relation-files/' + kind + '/import-errors',
      export: 'relation-files/' + kind + '/export-preview',
      download: 'relation-files/' + kind + '/export',
      template: 'relation-files/' + kind + '/template',
    },
    scopeLabel: '人员',
    templateHint: '空白表头模板，只有列名，没有示例数据。',
    importHint:
      '按「工号 + 设备编号」更新或删除：「操作」留空时已有的更新、没有的新增，填「删除」则解除这条关系，' +
      '文件里没写的关系不会删除。空格子保持原值；技能等级填初级 / 普通 / 熟练，主操设备填是 / 否。' +
      '一个人可以有多台主操设备，每一行只改这一台设备。只读列仅供参考，不导入。',
  };
}
const APSRelationFile = { create, labels };
export { APSRelationFile, create, labels };
export default APSRelationFile;
