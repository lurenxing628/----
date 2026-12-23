import APSWorkbenchTransport from './shared/network/transport.js';
import C from './resource-contract.js';
import { failure, object, token32, ref48 } from './shared/contract/kit.js';

// 定型对象：transport 校验过的信封——数据在 .data，数据版本在 .meta.snapshot_ref，提示在 .warnings，其余元信息在 .meta。
function create(kind = 'material', label = '物料') {
  const fields = {
    business_code: '物料编号',
    label: '名称',
    spec: '规格',
    unit: '单位',
    stock_qty: '库存数量',
    status: '状态',
    remark: '备注',
    created_at: '创建时间',
  };
  const results = { new: '新增', update: '更新', unchanged: '不变', delete: '删除', rejected: '拒绝' };
  // errors 是这份导入预检的问题清单（GET ?preview_ref=），prune 是剔除报错行后按保留源重新预检（POST { preview_ref }）。
  const paths = {
    import: 'imports/' + kind + '/preview',
    prune: 'imports/' + kind + '/preview-prune',
    errors: 'imports/' + kind + '/import-errors',
    bulk: 'entities/' + kind + '/bulk-preview',
    export: 'exports/' + kind + '/preview',
    download: 'exports/' + kind,
    template: 'templates/' + kind,
  };
  function selection(request) {
    if (
      !Array.isArray(request.refs) ||
      !request.refs.every(ref48) ||
      new Set(request.refs).size !== request.refs.length
    )
      throw failure('缺少明确勾选的' + label + '，请重新勾选。');
    return request.refs;
  }
  function category(request) {
    if (kind !== 'op_type') return undefined;
    const value = request.scope && request.scope.category;
    if (!['internal', 'external'].includes(value)) throw failure('缺少工种类别，请关闭向导，重新打开自制或外协工种。');
    return value;
  }
  function listContext(request) {
    const input = request.scope,
      scope = {};
    ['query', 'status', 'sort', 'direction'].forEach((key) => {
      if (
        C.own(input, key) &&
        input[key] !== undefined &&
        !(key === 'status' && (input[key] === '' || input[key] === null))
      )
        scope[key] = input[key];
    });
    if (C.own(input, 'column_filters')) {
      if (!object(input.column_filters)) throw failure('列筛选范围不完整，请刷新列表。');
      if (Object.keys(input.column_filters).length) scope.column_filters = input.column_filters;
    }
    if (kind === 'op_type') scope.category = category(request);
    const snapshot = request.snapshot_ref;
    const size = input.size;
    if (!token32(snapshot) || !Number.isSafeInteger(size) || size < 1 || size > 200)
      throw failure('翻页位置已失效，请关闭向导后回到第 1 页重新查询。');
    return { scope, snapshot_ref: snapshot, page_size: size };
  }
  function requestBody(mode, request, selected) {
    const body = listContext(request);
    if (mode === 'bulk') {
      const refs = selection(request);
      if (!refs.length) throw failure('未选中' + label + '，请选择后重试。');
      return { ...body, action: 'delete', refs };
    }
    return { ...body, selection: selected, ...(selected === 'selected' ? { refs: selection(request) } : {}) };
  }
  async function validateFile(file, format) {
    if (!file.size) throw failure('文件为空，请重新选择。');
    const bytes = new Uint8Array(await file.slice(0, 4).arrayBuffer());
    if (format === 'xlsx' && (bytes[0] !== 80 || bytes[1] !== 75 || bytes[2] !== 3 || bytes[3] !== 4))
      throw failure('文件内容不是 XLSX 工作簿，请勿只修改扩展名。');
    if (format === 'csv' && (bytes.includes(0) || (bytes[0] === 80 && bytes[1] === 75)))
      throw failure('文件内容不是 CSV 文本，请用 Excel 另存为 CSV 后重新选择。');
  }
  function saveDownload(download, format) {
    if (download.contentType !== APSWorkbenchTransport.types[format])
      throw failure('下载文件与所选格式不一致，没有保存文件。');
    APSWorkbenchTransport.saveBlob(download.filename, download.blob);
    return download.filename;
  }
  const confirmationHint =
    kind === 'material' ? '涉及已有物料需求，需核对修改前后内容。' : '涉及关键项或已有关联，需核对修改前后内容。';
  const acknowledgeHint =
    kind === 'material'
      ? '已核对在用物料的修改前后内容，确认这些更新。'
      : '已核对关键项和关联关系的修改前后内容，确认这些更新。';
  // 逐行预检的“关联数”一列：物料、基础资料与关联文件按行交出真实的关联数量（认不出是哪一条时为空，显示“—”）；日历文件的合同把它关掉。
  return {
    kind,
    label,
    fields,
    results,
    paths,
    category,
    selection,
    requestBody,
    validateFile,
    saveDownload,
    confirmationHint,
    acknowledgeHint,
    referenceColumn: true,
  };
}
const defaultInstance = create();
const APSResourceMaterial = { ...defaultInstance, create };
export { APSResourceMaterial, create };
export default APSResourceMaterial;
