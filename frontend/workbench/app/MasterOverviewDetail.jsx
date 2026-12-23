import React from './shared/runtime/react.js';
import C from './MasterOverviewContract.js';
import { Button, ErrorBox, EmptyState } from './ResourceControls.jsx';
import { Tabs, Pager } from './MasterOverviewTable.jsx';
import WorkbenchDetailPanel from './WorkbenchDetailPanel.jsx';
import { WorkbenchReference } from './WorkbenchReferences.jsx';

function MasterOverviewDetail({
  result,
  selected,
  section,
  page,
  onSection,
  onPage,
  onLocate,
  onMaintain,
  onBack,
  loading,
  error,
  triggerRef,
  autoFocus,
}) {
  const data = result && result.data,
    entity = data && data.entity;
  if (!selected) return null;
  return (
    <WorkbenchDetailPanel
      title="资料详情"
      subtitle={entity ? entity.business_code + ' · ' + (entity.label || '名称未填写') : '正在核对所选记录'}
      detailKey={selected.key}
      onClose={onBack}
      triggerRef={triggerRef}
      autoFocus={autoFocus}
    >
      <div className="mo-detail">
        <Button className="mo-link" icon="chevron-left" onClick={onBack}>
          返回清单
        </Button>
        <ErrorBox error={error} />
        {loading && <EmptyState kind="loading" title="正在核对资料详情…" />}
        {entity ? (
          <>
            <div className="mo-detail-head">
              <div>
                <p className="mo-muted">
                  {C.cell(entity, 'domain')} · {entity.business_code}
                </p>
                <h3>{entity.label || '名称未填写'}</h3>
              </div>
              <Button
                className="btn mo-icon"
                icon="arrow-right"
                aria-label="定位当前资料"
                reason={entity.target.unavailable_reason}
                onClick={() => onMaintain(entity.target)}
              />
            </div>
            <p className="mo-muted">
              <span className="mo-status" data-status={entity.status}>
                {C.statuses[entity.status]}
              </span>{' '}
              · 已填 {entity.filled_fields} / {entity.checked_fields} 个检查项
            </p>
            {!entity.checks_complete && <p className="mo-muted">部分检查尚未完成，请查看待维护项和资料项。</p>}
          </>
        ) : (
          !loading && !error && <p className="mo-muted">暂无可查看的资料。</p>
        )}
        <Tabs
          label="资料明细类型"
          value={section}
          onChange={onSection}
          values={[
            ['issues', '待维护项', data ? data.counts.issues : '未读取'],
            ['relations', '相关项', data ? data.counts.relations : '未读取'],
            ['fields', '资料项', data ? data.counts.fields : '未读取'],
          ]}
        />
        <div
          role="tabpanel"
          aria-label={section === 'fields' ? '资料项' : section === 'relations' ? '资料相关项' : '资料待维护项'}
        >
          {entity && (
            <>
              {!data.rows.length && (
                <p className="mo-muted">
                  {section === 'relations'
                    ? '暂无关联项。'
                    : entity.checks_complete
                      ? '暂无待维护项。'
                      : '检查尚未完成，请核对资料项。'}
                </p>
              )}
              {section === 'fields' ? (
                data.rows.map((field, index) => (
                  <dl className="mo-field" key={index}>
                    <dt>{field.label}</dt>
                    <dd>
                      {field.state === 'unknown' ? '未知' : field.state === 'missing' ? '未填写' : C.value(field.value)}
                      {field.state === 'invalid' ? '（原值待核对）' : ''}
                    </dd>
                    <dd>
                      <WorkbenchReference label="数据来源" entries={{ 数据来源: field.source }} />
                    </dd>
                  </dl>
                ))
              ) : (
                <ul className="mo-detail-list">
                  {data.rows.map((item, index) => (
                    <li key={(item.issue_ref || item.key) + ':' + index}>
                      {section === 'relations' ? (
                        <>
                          <p className="mo-muted">{item.relation}</p>
                          <button
                            type="button"
                            className="mo-link"
                            onClick={() =>
                              item.domain === 'batch'
                                ? onMaintain(item.target)
                                : onLocate({ domain: item.domain, entity_ref: item.ref })
                            }
                            disabled={item.domain !== 'batch' && !onLocate}
                          >
                            <strong>
                              {item.business_code} · {item.label}
                            </strong>
                          </button>
                          <WorkbenchReference label="数据来源" entries={{ 数据来源: item.source }} />
                        </>
                      ) : (
                        <>
                          <strong>{item.title}</strong>
                          <p>{item.evidence}</p>
                          <WorkbenchReference label="检查规则" entries={{ 检查规则: item.rule }} />
                          <Button
                            className="mo-link"
                            icon="arrow-right"
                            reasonDisplay="inline"
                            reason={item.target.unavailable_reason}
                            onClick={() => onMaintain(item.target)}
                          >
                            {item.action}
                          </Button>
                        </>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </>
          )}
        </div>
        <Pager
          detail
          page={data ? data.page : { number: page, size: 10 }}
          disabled={loading || !data}
          onPage={onPage}
        />
      </div>
    </WorkbenchDetailPanel>
  );
}

export { MasterOverviewDetail };
export default MasterOverviewDetail;
