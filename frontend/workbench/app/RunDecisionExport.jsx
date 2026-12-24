import React from './shared/runtime/react.js';
import D from './RunDecisionAPI.js';
import APSWorkbenchTransport from './shared/network/transport.js';
import { useAsyncAction } from './shared/session/async-action.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { Button, Modal, ErrorBox } from './ResourceControls.jsx';

// result 只收当前读取结果：刷新期间是 null，导出按钮保留但不可点；调用方按快照 key 重建本组件，打开的对话框随之收起。
function Export({ result, initialSection, filterQuery, onRefresh }) {
  const [format, setFormat] = React.useState(null),
    [section, setSection] = React.useState(initialSection);
  const exported = useAsyncAction(),
    data = result && result.data;
  const stale = Boolean(exported.error && exported.error.code === 'snapshot_stale');
  const labels = {
    overview: '方案总览',
    recommendation: '推荐说明与未安排工序',
    batches: '批次对照',
    operations: '工序变化',
    resources: '资源影响',
    'resource-days': '资源逐日明细',
    preparation: '准备需求',
    changeovers: '工种切换',
    process: '优化过程',
  };
  const description = !data
    ? ''
    : section === 'all'
      ? '导出整份方案对照与本轮全部优化目标的过程记录，保留当前候选来源定位。'
      : initialSection === 'process'
        ? '导出本轮共同优化的摘要、当前方向曲线、阶段与评价范围，保留候选来源定位。'
        : section === 'recommendation'
          ? '导出推荐原因、相对对比基准的差值、批次工序安排和未安排工时。'
          : initialSection === 'overview'
            ? '导出本次全部 ' + data.candidates.length + ' 个候选和 ' + data.metric_definitions.length + ' 项指标。'
            : '导出当前筛选的全部明细。';
  function cancel() {
    exported.cancel();
    setFormat(null);
  }
  function save() {
    if (exported.busy || !format || stale || !result) return;
    const runRef = data.run_ref || data.run.run_ref;
    const query = {
      ...filterQuery,
      comparison_mode: data.scope.comparison_mode,
      resource_view: data.scope.resource_view,
      selected_candidate_ref: data.scope.selected_candidate_ref,
      ...(data.scope.comparison_mode === 'candidates'
        ? { reference_candidate_ref: data.scope.reference.candidate_ref }
        : {}),
      range_start: data.scope.range_start,
      range_end: data.scope.range_end,
      ...(initialSection !== 'overview' ? { filter_section: initialSection } : {}),
    };
    return exported.run(async (signal, isCurrent) => {
      const file = await D.decisionExport(runRef, query, result.meta.snapshot_ref, format, signal, section);
      if (!isCurrent()) return;
      APSWorkbenchTransport.saveBlob(file.filename, file.blob);
      setFormat(null);
      return WorkbenchTerms.download_started(file.filename) + ' · ' + file.row_count + ' 条记录';
    });
  }
  return (
    <>
      <Button
        icon="download"
        busy={exported.busy}
        disabled={!result}
        onClick={() => {
          setFormat('xlsx');
          setSection(initialSection);
          if (!stale) exported.clear();
        }}
      >
        {initialSection === 'overview' ? '导出方案对比' : '导出' + labels[initialSection]}
      </Button>
      {exported.notice && <small role="status">{exported.notice}</small>}
      {format && (
        <Modal
          title={'导出' + labels[initialSection]}
          icon="download"
          onClose={cancel}
          footer={
            <>
              <Button onClick={cancel}>{exported.busy ? '取消导出' : '取消'}</Button>
              {stale && (
                <Button
                  icon="refresh-cw"
                  onClick={() => {
                    cancel();
                    onRefresh();
                  }}
                >
                  刷新后重新核对
                </Button>
              )}
              <Button
                transfer="export"
                className="btn primary"
                busy={exported.busy}
                disabled={stale}
                reason={stale ? '方案对比数据已更新，请先刷新后重新核对导出条数。' : ''}
                onClick={save}
              >
                下载 {format.toUpperCase()}
              </Button>
            </>
          }
        >
          <div className="modal-b">
            <p>{description}</p>
            <div className="rc-tools" role="radiogroup" aria-label="方案对比导出格式">
              {['xlsx', 'csv'].map((value) => (
                <label key={value}>
                  <input
                    type="radio"
                    name="decision-export-format"
                    checked={format === value}
                    disabled={exported.busy || stale}
                    onChange={() => {
                      setFormat(value);
                      if (value === 'csv' && section === 'all') setSection(initialSection);
                    }}
                  />
                  {value.toUpperCase()}
                </label>
              ))}
            </div>
            <label className="rd-export-section">
              导出内容
              <select
                aria-label="方案对比导出内容"
                value={section}
                disabled={exported.busy || stale}
                onChange={(event) => setSection(event.target.value)}
              >
                <option value={initialSection}>{labels[initialSection]}</option>
                {initialSection === 'overview' && <option value="recommendation">{labels.recommendation}</option>}
                {format === 'xlsx' && data.scope.selected_candidate_ref && (
                  <option value="all">整份对照：推荐与全部方案明细</option>
                )}
              </select>
            </label>
            {section === 'all' && initialSection !== 'overview' && (
              <p className="rc-muted">
                {initialSection === 'process'
                  ? '整份导出包含本轮全部优化目标，保留当前候选来源和对比基准。优化方向筛选只用于单张过程导出。'
                  : ['preparation', 'changeovers'].includes(initialSection)
                    ? '当前明细保留筛选；另一张表按当前设备导出。'
                    : ['resources', 'resource-days'].includes(initialSection)
                      ? '资源明细保留当前粒度、关注线与时段筛选。'
                      : '当前明细保留筛选，批次条件同时应用于批次和工序明细。'}
              </p>
            )}
            <ErrorBox error={exported.error} />
          </div>
        </Modal>
      )}
    </>
  );
}

export { Export };
