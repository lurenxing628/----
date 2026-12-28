import {
  failure,
  hasSurroundingPySpace,
  isBlankPySpace,
  parseDecimalText,
  reconcileDraft,
  reconcileNotice,
  sameNumText,
  sameRefSet,
  sameTrimText,
} from './shared/contract/kit.js';
import {
  DEFAULT_SHIFT_PROFILE_LABEL,
  EMPTY_FIELD_LABEL,
  EMPTY_RELATION_LABEL,
  INACTIVE_REASON_LABELS,
} from './shared/generated/workbench-terms.generated.js';
import WorkbenchTerms from './WorkbenchTerms.js';

const nodes = {
  process: { kind: 'part', label: '工艺', icon: 'database', chain: 'input', unit: '项' },
  material: { kind: 'material', label: '物料', icon: 'box', chain: 'input', unit: '条' },
  op_int: { kind: 'op_type', label: '自制工种', icon: 'wrench', category: 'internal', chain: 'internal', unit: '个' },
  machine: { kind: 'machine', label: '设备', icon: 'machine', chain: 'internal', unit: '台' },
  operator: { kind: 'operator', label: '人员', icon: 'users', chain: 'internal', unit: '人' },
  op_ext: { kind: 'op_type', label: '外协工种', icon: 'wrench', category: 'external', chain: 'external', unit: '个' },
  supplier: { kind: 'supplier', label: '供应商', icon: 'truck', chain: 'external', unit: '家' },
  calendar: { kind: 'calendar', label: '工作日历', icon: 'calendar-days', chain: 'global', unit: '项' },
};
const statuses = {
  material: [
    ['active', '启用'],
    ['inactive', '停用'],
  ],
  machine: [
    ['active', '可用'],
    ['maintain', '停机'],
    ['inactive', '停用'],
  ],
  operator: [
    ['active', '在岗'],
    ['leave', '请假'],
    ['inactive', '停用'],
  ],
  supplier: [
    ['active', '启用'],
    ['pending_review', '待复核'],
    ['inactive', '停用'],
  ],
};
const textFields = {
  material: ['spec', 'unit', 'remark'],
  op_type: ['category', 'default_merge_mode', 'remark'],
  machine: ['remark'],
  operator: ['remark'],
  supplier: ['remark'],
};
function sameIntText(a, b) {
  const ta = a == null ? '' : String(a).trim();
  const tb = b == null ? '' : String(b).trim();
  if (/^\d+$/.test(ta) && /^\d+$/.test(tb)) return Number(ta) === Number(tb);
  return ta === tb;
}
function parseConcurrentMachines(value) {
  const trimmed = value.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const num = Number(trimmed);
  return num >= 1 && num <= 16 ? num : null;
}
// 各类资料的数值项统一收口：新建默认值、空白处理、等价比对与解析规则共用一张表。
const numericFields = {
  material: {
    key: 'stock_qty',
    createDefault: '',
    empty: (create) => (create ? null : '库存不能清除；原值未知时可以不改。'),
    same: sameNumText,
    parse: parseDecimalText,
    invalid: '请填写有效的库存数量。',
  },
  operator: {
    key: 'max_concurrent_machines',
    createDefault: '1',
    empty: () => '请填写同时看机上限（1 到 16 之间的整数）。',
    same: sameIntText,
    parse: parseConcurrentMachines,
    invalid: '同时看机上限必须是 1 到 16 之间的整数。',
  },
  supplier: {
    key: 'default_days',
    createDefault: '',
    empty: () => '请填写默认周期。',
    same: sameNumText,
    parse: parseDecimalText,
    invalid: '请填写有效的周期天数。',
  },
};
const numericByKey = new Map(Object.values(numericFields).map((spec) => [spec.key, spec]));
// 每种可编辑资料都登记关系表；空表表示这类资料没有关系字段。
const relations = {
  material: [],
  op_type: [],
  machine: [
    { key: 'op_type_refs', label: '可做工种', kind: 'op_type', category: 'internal', multiple: true },
    { key: 'group_ref', label: '设备组', kind: 'machine_group', catalog: true },
  ],
  operator: [
    { key: 'skill_refs', label: '技能工种', kind: 'op_type', category: 'internal', multiple: true },
    { key: 'shift_profile_ref', label: '班次', kind: 'shift_profile', catalog: true },
  ],
  supplier: [{ key: 'op_type_refs', label: '可做外协工种', kind: 'op_type', category: 'external', multiple: true }],
};
const own = (value, key) => Object.prototype.hasOwnProperty.call(value, key);
// 统一错误对象只有一种形状，由 shared/contract/kit.js 的 failure 构造。
// 服务端说这次操作依据的资料已过期：需要用户刷新，不能静默复位后照旧重提。
const staleCodes = [
  'stale_write',
  'snapshot_stale',
  'context_stale',
  'calibration_source_changed',
  'entity_not_found',
  'downtime_cancelled',
];
// stale / fieldErrors 的调用方在还没有错误时会传 null；字段行的形状已在 transport.envelopeFailure 校验。
const stale = (error) => !!error && staleCodes.includes(error.code);
// 字段错误的唯一读取口径：后端 fields 与本地校验用同一套路径（从请求 input 算起、点号连接，不加 input. 前缀），
// 一个路径对应页面上的一个输入框；rows 是统一错误对象的 fields 或本地拼好的同形行，同一文案只读一次。
const fieldErrors = (error) => (error && Array.isArray(error.fields) ? error.fields : []);
const fieldMessages = (rows, path) =>
  Array.from(new Set(rows.filter((row) => row.path === path).map((row) => row.message)));
// 后端每份操作权限对象都带 capabilities 和 blocked_reasons（policy_capabilities）；不带 action 的原因对所有动作生效。
function actionReason(context, kind, action) {
  const name = kind + '.' + action;
  if (context.capabilities[name] !== true) {
    const reason = context.blocked_reasons.find((row) => !row.action || row.action === name);
    return reason ? reason.message : '当前记录不允许此操作。';
  }
  return '';
}
function listBlocked(context, kind, action) {
  return actionReason(context, kind, action);
}
function missingContext(context) {
  return !context ? '还没读到可以保存的资料，请点「刷新最新资料」后重试。' : '';
}
function blocked(context, kind, action) {
  return missingContext(context) || actionReason(context, kind, action);
}
// 月历网格周一开头：后端按日期给出整月 days，每天带 weekday（0 = 周一）；首日前补空格，末尾补满一周。
function monthGrid(days) {
  const cells = Array(days[0].weekday).fill(null).concat(days);
  return cells.concat(Array((7 - (cells.length % 7)) % 7).fill(null));
}
// 后端只产出各类资料自己的固定状态（core/models/workbench_resource_status.py，其余值直接报存储损坏）。
function statusLabel(kind, status) {
  return statuses[kind].find((row) => row[0] === status)[1];
}
function resourceName(kind, category) {
  const opNames = { internal: '自制工种', external: '外协工种' };
  return kind === 'op_type'
    ? own(opNames, category)
      ? opNames[category]
      : '工种'
    : { material: '物料', machine: '设备', operator: '人员', supplier: '供应商' }[kind] || '资源';
}
function codeLabel(kind) {
  return { material: '物料编号', op_type: '工种编号', machine: '设备编号', operator: '工号' }[kind] || '编号';
}
function nameLabel(kind) {
  return kind === 'operator' ? '姓名' : kind === 'supplier' ? '供应商' : '名称';
}
function fieldLabels(kind, category) {
  const labels = {
    spec: '规格',
    unit: '单位',
    stock_qty: '库存数量',
    remark: '备注',
    category: '归属',
    status: '原状态',
    inactive_reason: '停用原因',
    default_days: '默认周期（天）',
    max_concurrent_machines: '同时看机上限（台）',
  };
  if (kind === 'op_type' && category === 'internal') labels.remark = '产能备注';
  if (kind === 'op_type' && ['external', 'both'].includes(category)) labels.default_merge_mode = '默认周期规则';
  if (kind === 'machine') labels.category = '设备分类（只读）';
  return labels;
}
// 词表里的三项取值受库表 CHECK 约束（OpTypes.category、WorkbenchOpTypePolicies.default_merge_mode、人员与供应商资料的
// inactive_reason），导入预览的提议值也先过同一套资料准入，词表外的码进不来；其余项是数字或自由文本，照原值显示。
function fieldValue(kind, key, value) {
  if (value == null || value === '') return EMPTY_FIELD_LABEL;
  const values = {
    category: WorkbenchTerms.op_type_categories,
    default_merge_mode: WorkbenchTerms.merge_modes,
    inactive_reason: INACTIVE_REASON_LABELS,
  };
  if (key === 'status') return statusLabel(kind, value);
  if (key === 'category' && kind !== 'op_type') return String(value);
  return own(values, key) ? values[key][value] : String(value);
}
// 新建工种时 category 来自所在的自制或外协列表；从工艺里新建工种不带归属，留空让用户明确选择。
function draft(kind, current, category = '') {
  const fields = current ? current.fields : {};
  const result = {
    business_code: current ? current.business_code : '',
    label: current ? current.label : '',
    fields: {},
    relationships: {},
  };
  textFields[kind].forEach((key) => {
    result.fields[key] = fields[key] == null ? '' : fields[key];
  });
  if (kind === 'op_type' && !current) result.fields.category = category;
  if (statuses[kind]) result.fields.status = current ? current.status : '';
  const numField = numericFields[kind];
  if (numField)
    result.fields[numField.key] = current
      ? fields[numField.key] == null
        ? ''
        : String(fields[numField.key])
      : numField.createDefault;
  // 已有记录的多选关系恒为编号数组、单选关系为编号或 null（core/services/workbench/resource/projection.py）。
  relations[kind].forEach((item) => {
    const value = current ? current.relationships[item.key] : null;
    result.relationships[item.key] = value === null ? (item.multiple ? [] : '') : value;
  });
  // 人员技能区分“未登记”（skills_declared=false 且空数组）与“明确空集合”（skills_declared=true 且空数组）。
  // 草稿的 skillsDeclared 只管技能选空时算不算已登记：已登记的人一直算，未登记的人只有明确勾选“登记为没有技能”才算；勾选技能不改它。
  if (kind === 'operator') {
    result.skillsDeclared = current ? Boolean(current.relationships.skills_declared) : false;
  }
  return result;
}
function relationSemantic(kind, value, item) {
  const raw = value.relationships[item.key];
  if (kind === 'operator' && item.key === 'skill_refs') {
    return !value.skillsDeclared && raw.length === 0 ? null : raw;
  }
  return raw;
}
function sameFieldKey(key, a, b) {
  const numSpec = numericByKey.get(key);
  if (numSpec) return numSpec.same(a, b);
  if (key === 'status' || key === 'category' || key === 'default_merge_mode') return a === b;
  return sameTrimText(a, b);
}
function sameRelation(kind, a, b, item) {
  const va = relationSemantic(kind, a, item),
    vb = relationSemantic(kind, b, item);
  return item.multiple ? sameRefSet(va, vb) : va === vb;
}
function sameDraft(kind, a, b) {
  if (a === b) return true;
  if (!a || !b) return false;
  if (a.business_code !== b.business_code || !sameTrimText(a.label, b.label)) return false;
  const fieldKeys = Object.keys(b.fields).filter(
    (key) =>
      !(
        kind === 'op_type' &&
        key === 'default_merge_mode' &&
        a.fields.category === 'internal' &&
        b.fields.category === 'internal'
      ),
  );
  if (fieldKeys.some((key) => !sameFieldKey(key, a.fields[key], b.fields[key]))) return false;
  return relations[kind].every((item) => sameRelation(kind, a, b, item));
}
function rebaseDraft(kind, value, original, after, category) {
  const fresh = draft(kind, after, category);
  const labels = fieldLabels(kind, fresh.fields.category || category);
  const flat = (d) => {
    const out = { business_code: d.business_code, label: d.label };
    Object.keys(d.fields).forEach((k) => {
      out['f:' + k] = d.fields[k];
    });
    if (kind === 'op_type' && d.fields.category === 'internal') out['f:default_merge_mode'] = '';
    relations[kind].forEach((item) => {
      out['r:' + item.key] = relationSemantic(kind, d, item);
    });
    return out;
  };
  const groupedFieldKeys =
    kind === 'material'
      ? new Set(['unit', 'stock_qty'])
      : kind === 'op_type'
        ? new Set(['category', 'default_merge_mode'])
        : new Set();
  const extraSpecs = [];
  if (kind === 'material') {
    const stockSame = numericByKey.get('stock_qty').same;
    extraSpecs.push({
      keys: ['f:unit', 'f:stock_qty'],
      label: '计量单位与当前库存',
      same: (a, b) => sameTrimText(a['f:unit'], b['f:unit']) && stockSame(a['f:stock_qty'], b['f:stock_qty']),
    });
  } else if (kind === 'op_type') {
    if (fresh.fields.category === 'internal' && value.fields.category === original.fields.category) {
      extraSpecs.push(
        { key: 'f:category', label: '归属', kind: 'exact' },
        { key: 'f:default_merge_mode', label: '默认周期规则', kind: 'exact', writable: false },
      );
    } else {
      extraSpecs.push({
        keys: ['f:category', 'f:default_merge_mode'],
        label: '工种归属与默认周期规则',
        same: (a, b) => a['f:category'] === b['f:category'] && a['f:default_merge_mode'] === b['f:default_merge_mode'],
      });
    }
  }
  const specs = [
    { key: 'business_code', label: codeLabel(kind), kind: 'exact', writable: !after },
    { key: 'label', label: nameLabel(kind), kind: 'trim' },
    ...Object.keys(fresh.fields)
      .filter((k) => !groupedFieldKeys.has(k))
      .map((k) => {
        const numSpec = numericByKey.get(k);
        return {
          key: 'f:' + k,
          label: labels[k] || (k === 'status' ? '状态' : k),
          ...(numSpec ? { same: numSpec.same } : { kind: k === 'status' ? 'exact' : 'trim' }),
        };
      }),
    ...extraSpecs,
    ...relations[kind].map((item) => ({
      key: 'r:' + item.key,
      label: item.label,
      kind: item.multiple ? 'refSet' : 'exact',
    })),
  ];
  const merged = reconcileDraft(flat(value), flat(original), flat(fresh), specs);
  const next = {
    business_code: merged.draft.business_code,
    label: merged.draft.label,
    fields: { ...fresh.fields },
    relationships: { ...fresh.relationships },
  };
  Object.keys(fresh.fields).forEach((k) => {
    next.fields[k] = merged.draft['f:' + k];
  });
  // 自制工种用不上默认周期规则，合并按空值比较；本地也选着自制时，隐藏期间的原选择照样留在草稿里，选回外协还是它。
  if (kind === 'op_type' && next.fields.category === 'internal') {
    next.fields.default_merge_mode = value.fields.category === 'internal' ? value.fields.default_merge_mode : '';
  }
  relations[kind].forEach((item) => {
    const val = merged.draft['r:' + item.key];
    next.relationships[item.key] = val === null ? (item.multiple ? [] : '') : val;
  });
  // 合并后是未登记就不算登记；登记了空集合就算；有技能时，选空算不算登记沿用新基线或本地已有的登记。
  if (kind === 'operator') {
    const skills = merged.draft['r:skill_refs'];
    next.skillsDeclared = skills !== null && (!skills.length || fresh.skillsDeclared || value.skillsDeclared);
  }
  return {
    draft: next,
    baseline: fresh,
    conflicts: merged.conflicts,
    locked: merged.locked,
    notice: reconcileNotice(merged),
  };
}
function input(kind, value, original, category) {
  if (!own(textFields, kind)) throw failure('不支持这类资料的表单。');
  const base = draft(kind, original, category),
    create = !original,
    errors = [];
  const result = {},
    fields = {},
    relationships = {};
  function bad(path, msg) {
    errors.push({ path, message: msg });
  }
  if (create) {
    result.business_code = value.business_code;
    if (isBlankPySpace(value.business_code)) bad('business_code', '请填写编号。');
    else if (hasSurroundingPySpace(value.business_code)) bad('business_code', '编号不能有首尾空格，请重新输入。');
  }
  if (create || !sameTrimText(value.label, base.label)) {
    result.label = value.label.trim();
    if (!result.label) bad('label', '请填写名称。');
  }
  const numField = numericFields[kind];
  const writable = textFields[kind].concat(statuses[kind] ? ['status'] : [], numField ? [numField.key] : []);
  writable
    .filter(
      (key) =>
        own(value.fields, key) &&
        (key !== 'default_merge_mode' || ['external', 'both'].includes(value.fields.category)),
    )
    .forEach((key) => {
      const v = value.fields[key];
      if (!create && sameFieldKey(key, v, base.fields[key])) return;
      if (numField && key === numField.key) {
        if (v == null || (typeof v === 'string' && v.trim() === '')) {
          const emptyMessage = numField.empty(create);
          if (emptyMessage) bad('fields.' + key, emptyMessage);
          return;
        }
        const n = numField.parse(v);
        if (n === null) bad('fields.' + key, numField.invalid);
        else fields[key] = n;
      } else if (key === 'status') {
        if (v === '') bad('fields.status', '请明确选择状态。');
        else fields.status = v;
      } else if (key === 'category') {
        if (v === '') bad('fields.category', '请明确选择自制或外协。');
        else fields.category = v;
      } else if (key === 'default_merge_mode') {
        fields[key] = v === '' ? null : v;
      } else {
        const normalized = v.trim();
        if (!create || normalized) fields[key] = normalized === '' ? null : normalized;
      }
    });
  relations[kind].forEach((item) => {
    const v = value.relationships[item.key];
    if (!create && sameRelation(kind, value, base, item)) return;
    if (item.multiple) {
      if (create && kind === 'operator' && item.key === 'skill_refs' && !value.skillsDeclared && v.length === 0) return;
      relationships[item.key] = v;
    } else if (!create || v) relationships[item.key] = v === '' ? null : v;
  });
  if (Object.keys(fields).length) result.fields = fields;
  if (kind !== 'material' && Object.keys(relationships).length) result.relationships = relationships;
  if (errors.length) throw failure('请核对标红的项。', { fields: errors });
  return result;
}
// 批量删除回执带 deleted_count 与逐条 rows；其他回执没有删除记录，给空数组。只在命令完成后调用。
function removedRefs(result) {
  return own(result.data, 'deleted_count') ? result.data.rows.map((row) => row.entity_ref) : [];
}
// 人员未设班次时默认跟随全局工作日历（个人日历优先），不显示易误导的“未选”。
function emptyRelationLabel(field) {
  return field === 'shift_profile_ref' ? DEFAULT_SHIFT_PROFILE_LABEL : EMPTY_RELATION_LABEL;
}
// 仅当选项启停状态或工种归属明确已知不可选时标示停用/归属不符；已删除项归独立 deleted 状态，未加载状态（status === null）不谎报。
function isChoiceUnavailable(field, item) {
  if (!item || item.deleted) return false;
  if (field.kind !== 'op_type' && item.status !== null && item.status !== 'active') return true;
  const category = item.fields && item.fields.category;
  return Boolean(field.category && category != null && ![field.category, 'both'].includes(category));
}
function sameShallow(a, b) {
  if (a === b) return true;
  if (!a || !b) return false;
  const keys = Object.keys(a);
  return keys.length === Object.keys(b).length && keys.every((key) => a[key] === b[key]);
}
function mergeChoiceFallbackMeta(previous, fallback) {
  const prevFields = previous && previous.fields ? previous.fields : {};
  const nextFields = fallback.fields && Object.keys(fallback.fields).length ? fallback.fields : prevFields;
  return {
    ref: fallback.ref,
    business_code:
      fallback.business_code !== undefined ? fallback.business_code : previous ? previous.business_code : undefined,
    label: fallback.label || (previous && previous.label) || '原关联（未在当前选项中）',
    status: fallback.status != null ? fallback.status : previous ? previous.status : null,
    fields: nextFields,
    deleted: Boolean(fallback.deleted),
  };
}
// 仅同步展示资料，绝不授予或提升核实代次（无前序核实记录一律记为 -1）。
function updateChoiceKnownDisplay(current, items, selectedSet, seq) {
  let result = null;
  for (const item of items) {
    if (!selectedSet.has(item.ref)) continue;
    const prevEntry = current[item.ref];
    const existing = prevEntry ? prevEntry.item : null;
    const merged = {
      ...mergeChoiceFallbackMeta(existing, item),
      deleted: Boolean(prevEntry && prevEntry.deleted),
    };
    if (
      !existing ||
      existing.business_code !== merged.business_code ||
      existing.label !== merged.label ||
      existing.status !== merged.status ||
      !sameShallow(existing.fields, merged.fields)
    ) {
      if (!result) result = { ...current };
      result[item.ref] = {
        item: merged,
        seq,
        deleted: Boolean(prevEntry && prevEntry.deleted),
        verifiedGen: prevEntry ? prevEntry.verifiedGen : -1,
      };
    }
  }
  return result || current;
}
// 内联目录维护仅在主动删除当前选中项时清空选值；改备注、改名称或停用保留原永久 ref，由核实态决定可否保存。
function resolveChoiceCatalogValue(changes, value) {
  if (!value) return value;
  const chosen = changes.find((item) => item.ref === value);
  return chosen && chosen.deleted ? '' : value;
}
// 将本窗内联目录回执写入 catalogOverlay 与已选项 known，并绑定当前 refreshVersion 代次（不跨后续外层刷新无条件放行）。
function applyChoiceCatalogChanges({
  currentKnown,
  currentOverlay,
  changes,
  selectedRefs,
  seq,
  overlayGen,
  refreshVersion,
}) {
  const nextKnown = { ...currentKnown };
  const nextOverlay = { ...currentOverlay };
  for (const item of changes) {
    nextOverlay[item.ref] = { ...item, overlayGen, verifiedGen: refreshVersion };
    if (item.deleted) delete nextKnown[item.ref];
    else if (selectedRefs.includes(item.ref)) {
      nextKnown[item.ref] = {
        item: { ...(nextKnown[item.ref] ? nextKnown[item.ref].item : {}), ...item, deleted: false },
        seq,
        deleted: false,
        verifiedGen: refreshVersion,
      };
    }
  }
  return { known: nextKnown, catalogOverlay: nextOverlay };
}
// 记录用户点选的选项元数据与核实代次：未在当前页/目录回执证实且无前序记录时一律记为 -1。
function rememberChoiceSelection({ currentKnown, currentOverlay, found, inCurrentPayload, payloadRefreshGen, seq }) {
  const overlay = currentOverlay[found.ref];
  const prev = currentKnown[found.ref];
  const verifiedGen =
    overlay && !overlay.deleted
      ? overlay.verifiedGen
      : inCurrentPayload
        ? Math.max(payloadRefreshGen, prev ? prev.verifiedGen : -1)
        : prev
          ? prev.verifiedGen
          : -1;
  return {
    ...currentKnown,
    [found.ref]: {
      item: { ...found, deleted: Boolean(found.deleted) },
      seq,
      deleted: Boolean(found.deleted),
      verifiedGen,
    },
  };
}
// 响应成功且未越界夹页时核对本次实际请求的 selected_refs：
// 1) known 仅保留当前仍被选中的条目（彻底消除翻页无界累积）；
// 2) requestedSelectedRefs 中未在 response.selected/items 出现且无更新目录回执的 ref 标记 deleted: true，绝不按编号偷换新身份；
// 3) 请求发出后才新选入或有更新目录回执的项保留原条目，绝不被旧响应误标删除。
function reconcileChoiceResponse({
  currentKnown,
  currentOverlay,
  responseData,
  requestedSelectedRefs,
  requestOverlayGen,
  requestRefreshGen,
  currentSelectedRefs,
  seq,
}) {
  const selectedByRef = new Map(responseData.selected.map((item) => [item.ref, item]));
  const itemsByRef = new Map(responseData.items.map((item) => [item.ref, item]));
  const requestedSet = new Set(requestedSelectedRefs);
  const nextOverlay = {};
  for (const [ref, entry] of Object.entries(currentOverlay)) {
    if (entry.overlayGen > requestOverlayGen) nextOverlay[ref] = entry;
  }
  const nextKnown = {};
  for (const ref of currentSelectedRefs) {
    const existing = currentKnown[ref];
    const overlay = nextOverlay[ref];
    if (overlay) {
      const merged = existing ? { ...existing.item, ...overlay } : { ...overlay };
      const isDeleted = Boolean(overlay.deleted);
      nextKnown[ref] = {
        item: { ...merged, deleted: isDeleted },
        seq,
        deleted: isDeleted,
        verifiedGen: Math.max(requestRefreshGen, overlay.verifiedGen, existing ? existing.verifiedGen : -1),
      };
      continue;
    }
    const fresh = selectedByRef.get(ref) || itemsByRef.get(ref);
    if (fresh) {
      nextKnown[ref] = {
        item: { ...fresh, deleted: false },
        seq,
        deleted: false,
        verifiedGen: Math.max(requestRefreshGen, existing ? existing.verifiedGen : -1),
      };
      continue;
    }
    if (requestedSet.has(ref)) {
      if (existing && existing.verifiedGen > requestRefreshGen) {
        nextKnown[ref] = existing;
      } else {
        const prevItem = existing ? existing.item : null;
        nextKnown[ref] = {
          item: prevItem ? { ...prevItem, deleted: true } : { ref, deleted: true, status: null, fields: {} },
          seq,
          deleted: true,
          verifiedGen: requestRefreshGen,
        };
      }
      continue;
    }
    if (existing) nextKnown[ref] = existing;
  }
  return { known: nextKnown, catalogOverlay: nextOverlay };
}
// 统一计算单个关联选择字段的核实状态：deleted > unavailable > pending/failed > valid。
function evaluateChoiceVerification({
  field,
  selectedRefs,
  known,
  catalogOverlay,
  responseItems,
  responseSelected,
  responseRefreshGen,
  refreshVersion,
  loading,
  hasError,
  originalRefs,
  fallbackItems,
  allowOriginalUnavailable = true,
  hasPendingPayload = false,
}) {
  if (!selectedRefs.length) return 'valid';
  const originalSet = new Set(originalRefs || []);
  const itemsByRef = new Map((responseItems || []).map((item) => [item.ref, item]));
  const selectedByRef = new Map((responseSelected || []).map((item) => [item.ref, item]));
  const fallbackByRef = new Map((fallbackItems || []).map((item) => [item.ref, item]));
  let hasDeleted = false;
  let hasUnavailable = false;
  let hasUnverified = false;
  for (const ref of selectedRefs) {
    const overlay = catalogOverlay[ref];
    const entry = known[ref];
    const isDeleted = Boolean((overlay && overlay.deleted) || (!overlay && entry && entry.deleted));
    if (isDeleted) {
      hasDeleted = true;
      continue;
    }
    const item =
      overlay ||
      selectedByRef.get(ref) ||
      itemsByRef.get(ref) ||
      (entry && entry.item) ||
      fallbackByRef.get(ref) ||
      null;
    if (item && isChoiceUnavailable(field, item) && !(allowOriginalUnavailable && originalSet.has(ref))) {
      hasUnavailable = true;
    }
    const verified =
      Boolean(overlay && overlay.verifiedGen >= refreshVersion) ||
      Boolean(entry && entry.verifiedGen >= refreshVersion) ||
      (responseRefreshGen >= refreshVersion && (selectedByRef.has(ref) || itemsByRef.has(ref)));
    if (!verified) hasUnverified = true;
  }
  if (hasDeleted) return 'deleted';
  if (hasUnavailable) return 'unavailable';
  if (hasUnverified) {
    if (loading || hasPendingPayload) return 'pending';
    if (hasError) return 'failed';
    return 'pending';
  }
  return 'valid';
}
function choiceVerificationMessage(status) {
  if (status === 'deleted') return '所选关联项已删除，请重新选择后再保存。';
  if (status === 'unavailable') return '所选关联项已停用或归属不符，请重新选择后再保存。';
  if (status === 'failed') return '所选关联项未能确认，请点「刷新选项」重试后再保存。';
  return '';
}
function choiceVerificationReason(statesByKey, fields) {
  const levels = [
    ['deleted', '所选关联项已删除，请重新选择后再保存。'],
    ['unavailable', '所选关联项已停用或归属不符，请重新选择后再保存。'],
    ['failed', '所选关联项未能确认，请先刷新选项后再保存。'],
    ['pending', '正在确认所选关联项，请稍候再保存。'],
  ];
  for (const [level, message] of levels) {
    const hit = fields.filter((field) => statesByKey[field.key] === level);
    if (hit.length) {
      if (level === 'pending') return message;
      return hit.map((field) => field.label).join('、') + '：' + message;
    }
  }
  return '';
}
const APSResourceContract = {
  nodes,
  statuses,
  relations,
  own,
  missingContext,
  blocked,
  listBlocked,
  monthGrid,
  stale,
  fieldErrors,
  fieldMessages,
  statusLabel,
  resourceName,
  codeLabel,
  nameLabel,
  fieldLabels,
  fieldValue,
  emptyRelationLabel,
  isChoiceUnavailable,
  mergeChoiceFallbackMeta,
  updateChoiceKnownDisplay,
  resolveChoiceCatalogValue,
  applyChoiceCatalogChanges,
  rememberChoiceSelection,
  reconcileChoiceResponse,
  evaluateChoiceVerification,
  choiceVerificationMessage,
  choiceVerificationReason,
  draft,
  sameDraft,
  rebaseDraft,
  input,
  removedRefs,
};
export {
  APSResourceContract,
  nodes,
  statuses,
  relations,
  own,
  missingContext,
  blocked,
  listBlocked,
  monthGrid,
  stale,
  fieldErrors,
  fieldMessages,
  statusLabel,
  resourceName,
  codeLabel,
  nameLabel,
  fieldLabels,
  fieldValue,
  emptyRelationLabel,
  isChoiceUnavailable,
  mergeChoiceFallbackMeta,
  updateChoiceKnownDisplay,
  resolveChoiceCatalogValue,
  applyChoiceCatalogChanges,
  rememberChoiceSelection,
  reconcileChoiceResponse,
  evaluateChoiceVerification,
  choiceVerificationMessage,
  choiceVerificationReason,
  draft,
  sameDraft,
  rebaseDraft,
  input,
  removedRefs,
};
export default APSResourceContract;
