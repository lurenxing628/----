import React from './shared/runtime/react.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import { Button } from './ResourceControls.jsx';

// 统一四列导出表头与超期核对分区词表：与后端 core/models/workbench_terms.py 逐字锁死。
const DELAY_DIAGNOSIS_EXPORT_HEADERS = Object.freeze(['超期概况', '已确认情况与可能线索', '资料缺项', '建议先核对']);

const DELAY_DIAGNOSIS_SECTION_LABELS = Object.freeze({
  title: '超期核对',
  summary: '超期概况',
  confirmed: '已确认情况',
  clues: '可能线索',
  ledger: '时间明细',
  gaps: '资料缺项',
  suggestion: '建议先核对',
  overlap_note: '同一时段可能有多种情况，各项时长不能相加。',
});

function referenceEntries(references) {
  if (!references || !references.length) return null;
  const entries = {},
    counts = new Map();
  for (const ref of references) {
    const base = ref.label || '编号';
    const seen = counts.get(base) || 0;
    counts.set(base, seen + 1);
    entries[seen === 0 ? base : base + ' ' + (seen + 1)] = ref.value;
  }
  return entries;
}

function DiagnosisItemList({ items, kind }) {
  return (
    <ul className="wb-delay-diag-list" data-diagnosis-items={kind}>
      {items.map((item, index) => {
        const duration = item.duration_text || null;
        const entries = referenceEntries(item.references);
        return (
          <li key={item.code + ':' + index} className="wb-delay-diag-item" data-item-code={item.code}>
            <div className="wb-delay-diag-item-head">
              <strong>{item.label}</strong>
              {duration !== null && <span className="wb-delay-diag-duration">{duration}</span>}
            </div>
            {item.detail && <p className="wb-delay-diag-detail">{item.detail}</p>}
            {entries && <WorkbenchReference label="关联记录" entries={entries} />}
          </li>
        );
      })}
    </ul>
  );
}

// 表格行内紧凑摘要：无诊断结果时返回 empty（默认 null）；有资料缺项时附紧凑徽章。
function DelayDiagnosisSummary({ diagnosis, empty = null }) {
  if (!diagnosis) return empty;
  const gapCount = diagnosis.data_gaps.length;
  return (
    <div className="wb-delay-diag-summary" data-delay-diagnosis-summary data-diagnosis-kind={diagnosis.kind}>
      <span className="wb-delay-diag-summary-text">{diagnosis.summary}</span>
      {gapCount > 0 && (
        <span className="rd-badge wb-delay-diag-gap-badge" data-delay-diagnosis-gaps={gapCount}>
          {'资料缺项 ' + gapCount + ' 项'}
        </span>
      )}
    </div>
  );
}

// 抽屉 / 折叠详情面板：完整展示后端交付的结构化超期核对结果，所有永久编号统一折叠进 WorkbenchReference。
function DelayDiagnosisPanel({
  diagnosis,
  onNavigateTarget,
  disabled = false,
  title = DELAY_DIAGNOSIS_SECTION_LABELS.title,
}) {
  if (!diagnosis) return null;
  const L = DELAY_DIAGNOSIS_SECTION_LABELS;
  const hasTargets = typeof onNavigateTarget === 'function' && diagnosis.check_targets.length > 0;
  return (
    <section
      className="wb-delay-diag-panel"
      aria-label={title}
      data-delay-diagnosis-panel
      data-diagnosis-kind={diagnosis.kind}
      data-diagnosis-basis={diagnosis.basis}
    >
      <h4 className="wb-delay-diag-title">{title}</h4>
      <div className="wb-delay-diag-block" data-diagnosis-section="summary">
        <h5>{L.summary}</h5>
        <p className="wb-delay-diag-summary-body">{diagnosis.summary}</p>
      </div>
      {diagnosis.confirmed_items.length > 0 && (
        <div className="wb-delay-diag-block" data-diagnosis-section="confirmed">
          <h5>{L.confirmed}</h5>
          <DiagnosisItemList items={diagnosis.confirmed_items} kind="confirmed" />
        </div>
      )}
      {diagnosis.possible_clues.length > 0 && (
        <div className="wb-delay-diag-block" data-diagnosis-section="clues">
          <h5>{L.clues}</h5>
          <DiagnosisItemList items={diagnosis.possible_clues} kind="clues" />
        </div>
      )}
      {diagnosis.ledger_items.length > 0 && (
        <div className="wb-delay-diag-block" data-diagnosis-section="ledger">
          <h5>{L.ledger}</h5>
          <dl className="wb-delay-diag-ledger">
            {diagnosis.ledger_items.map((item, index) => (
              <div key={item.phase + ':' + index} data-ledger-phase={item.phase}>
                <dt>{item.label}</dt>
                <dd>{item.duration_text || null}</dd>
              </div>
            ))}
          </dl>
          <p className="wb-delay-diag-note">{L.overlap_note}</p>
        </div>
      )}
      {diagnosis.data_gaps.length > 0 && (
        <div className="wb-delay-diag-block" data-diagnosis-section="gaps">
          <h5>{L.gaps}</h5>
          <ul className="wb-delay-diag-gaps">
            {diagnosis.data_gaps.map((gap, index) => (
              <li key={gap.code + ':' + index} data-gap-code={gap.code}>
                {gap.message}
              </li>
            ))}
          </ul>
        </div>
      )}
      {(diagnosis.suggestion || hasTargets) && (
        <div className="wb-delay-diag-block" data-diagnosis-section="suggestion">
          <h5>{L.suggestion}</h5>
          {diagnosis.suggestion && <p className="wb-delay-diag-suggestion">{diagnosis.suggestion}</p>}
          {hasTargets && (
            <div className="wb-delay-diag-targets">
              {diagnosis.check_targets.map((target, index) => (
                <Button
                  key={target.view + ':' + index}
                  icon="arrow-right"
                  className="mini"
                  disabled={Boolean(disabled || (!target.enabled && !target.reason))}
                  reasonDisplay="tooltip"
                  reason={!target.enabled ? target.reason || '' : ''}
                  onClick={() => onNavigateTarget(target)}
                >
                  {target.label}
                </Button>
              ))}
            </div>
          )}
        </div>
      )}
    </section>
  );
}

export { DELAY_DIAGNOSIS_EXPORT_HEADERS, DELAY_DIAGNOSIS_SECTION_LABELS, DelayDiagnosisSummary, DelayDiagnosisPanel };
