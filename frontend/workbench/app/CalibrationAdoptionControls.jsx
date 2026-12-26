import { amount, text, unitHours } from './CalibrationControls.jsx';
import { Button, CommandAction, ErrorBox, Field, Modal, useFormErrorReveal } from './ResourceControls.jsx';
import RunAdoptionAPI from './RunAdoptionAPI.js';
import React from './shared/runtime/react.js';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';

const time = (value) => (value ? WorkbenchFormat.dateTime(value, { seconds: true }) : '未知');
const scope =
  '采用后更新模板当前定额，并保留本次采用记录；新定额用于以后新增的批次，已有批次和历史计划保留原值。以后可以继续人工修改、导入或重新采用建议。';
const doneText = (d) =>
  WorkbenchTerms.outcomes.done('采用', '新定额 ' + unitHours(d.new_unit_hours) + '，以后仍可继续修改');

function Facts({ row }) {
  return (
    <dl className="cad-facts">
      <div>
        <dt>模板工序</dt>
        <dd>
          {row.part_no} · {row.sequence} {row.operation_label}
        </dd>
      </div>
      <div>
        <dt>模板版本</dt>
        <dd>第 {row.template_revision} 版</dd>
      </div>
      <div>
        <dt>原定额</dt>
        <dd>{unitHours(row.old_unit_hours)}</dd>
      </div>
      <div>
        <dt>建议定额</dt>
        <dd>{unitHours(row.suggested_unit_hours, '暂无建议')}</dd>
      </div>
      <div>
        <dt>可用记录数</dt>
        <dd>{row.sample_count} 条</dd>
      </div>
      <div>
        <dt>未采用记录数</dt>
        <dd>{row.excluded_count} 条</dd>
      </div>
    </dl>
  );
}

function Samples({ preview, detail }) {
  const rows = preview.samples;
  const excludedTotal = preview.suggestion.excluded_count;
  const exclusionReasons = preview.suggestion.exclusion_reasons;
  const excludedPageRows = detail ? detail.samples.filter((row) => !row.selected) : [];
  return (
    <section className="cad-samples" aria-label="采用预检的完工记录">
      <h4>本次采用的可用完工记录（{rows.length} 条）</h4>
      <table className="ca-table">
        <caption className="wb-visually-hidden">本次采用的可用完工记录，按批次列出数量、加工工时与单件工时</caption>
        <thead>
          <tr>
            <th scope="col">批次 / 工序</th>
            <th scope="col">数量</th>
            <th scope="col">加工工时（小时）</th>
            <th scope="col">单件（小时）</th>
            <th scope="col">来源与版本</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.sample_ref} data-adoption-sample={row.sample_ref}>
              <td>
                {row.batch_code}
                <small>{row.operation_code}</small>
              </td>
              <td>{text(row.completed_quantity)}</td>
              <td>{amount(row.effective_processing_hours)}</td>
              <td>{amount(row.unit_hours)}</td>
              <td>
                <details>
                  <summary>模板第 {row.template_revision} 版</summary>
                  <WorkbenchReference
                    entries={{
                      完工记录编号: row.sample_ref,
                      来源记录编号: row.lineage_evidence_ref,
                      记录版本: row.sample_revision,
                    }}
                  />
                </details>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {(detail || excludedTotal > 0) && (
        <details className="cad-records">
          <summary>排除与未关联的记录（{excludedTotal} 条）</summary>
          {exclusionReasons.length > 0 && (
            <ul>
              {exclusionReasons.map((item, index) => (
                <li key={item.code + ':' + index}>
                  {item.message}（{item.count} 条记录）
                </li>
              ))}
            </ul>
          )}
          {excludedPageRows.map((row) => (
            <div key={row.sample_ref}>
              {row.batch_code} · {row.template_operation_ref === null ? '未关联' : '已排除'}：
              {row.exclusion_reasons.map((item) => item.message).join('；')}
            </div>
          ))}
          {excludedTotal > excludedPageRows.length && (
            <p className="ca-muted">
              当前列出详情当页 {excludedPageRows.length} 条，全部 {excludedTotal} 条可在校准详情中分页核对。
            </p>
          )}
        </details>
      )}
    </section>
  );
}

function Receipt({ value }) {
  const d = value.data;
  return (
    <section aria-label="采用结果">
      <p className="cad-success" role="status">
        {doneText(d)}
      </p>
      <dl className="cad-facts">
        {[
          ['原定额', unitHours(d.old_unit_hours)],
          ['新定额', unitHours(d.new_unit_hours)],
          ['版本变化', '第 ' + d.template_revision_before + ' 版 → 第 ' + d.template_revision_after + ' 版'],
          ['采用时间', time(d.adopted_at)],
          ['经办人', d.declared_operator],
          ['记录人', d.application_operator],
          ['采用原因', d.reason],
        ].map(([label, value]) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
      <div className="cad-records">
        <WorkbenchReference
          entries={{
            结果编号: value.receipt_ref,
            采用记录编号: d.adoption_ref,
            模板工序编号: d.template_operation_ref,
          }}
        />
      </div>
    </section>
  );
}

// 采用成功并按回执读回、落到页面后窗口已关，操作区留下这条可关闭的成功提示；模板已离开当前筛选（leftScope）时说明详情为何收起。
function Notice({ value, leftScope, onDismiss }) {
  return (
    <p className="cad-success" role="status">
      {doneText(value.data)}
      {leftScope && ' 这道模板工序已不在当前筛选结果里，详情已收起。'}
      <Button icon="x" aria-label="关闭采用提示" onClick={onDismiss} />
    </p>
  );
}

function Dialog({ session: s, detail, loading, stale }) {
  const { preview, result } = s;
  const row = detail && detail.suggestion;
  const isLoading = Boolean(loading);
  const inactive = Boolean(s.inactive);
  // 预检、确认与填写只看会话给出的同一份资格（openReason）；未确收时确认按钮改走同键重放，不受它限制。
  const blocked = Boolean(s.openReason);
  const editLocked = s.busy || Boolean(s.unconfirmed) || blocked;
  const bodyRef = React.useRef(null);
  const feedbackRef = React.useRef(null);
  useFormErrorReveal({ error: s.error, scopeRef: bodyRef, feedbackRef });
  return (
    <Modal
      title={result ? '模板采用结果' : '预检并采用模板定额'}
      icon="check"
      locked={s.busy}
      guardOwner={s.guardOwner}
      onClose={s.close}
      footer={
        <>
          <Button disabled={s.busy} onClick={() => s.close()}>
            关闭
          </Button>
          {!result && (
            <>
              <Button icon="refresh-cw" disabled={s.busy || isLoading} onClick={s.refresh}>
                刷新所选模板
              </Button>
              <Button icon="search" busy={s.busy} disabled={blocked} onClick={s.inspect}>
                检查是否可采用
              </Button>
              <CommandAction pending={s.unconfirmed} busy={s.busy} onReplay={s.replay}>
                <Button
                  icon="check"
                  className="btn primary"
                  busy={s.busy}
                  disabled={blocked || !preview || !preview.validation.can_adopt}
                  onClick={s.submit}
                >
                  确认采用
                </Button>
              </CommandAction>
            </>
          )}
        </>
      }
    >
      <div ref={bodyRef} className="modal-body cad-body">
        <ErrorBox ref={feedbackRef} error={s.error} excludePaths={RunAdoptionAPI.INPUT_FIELDS} />
        {stale && !result && <p className="cad-notice">{WorkbenchTerms.outcomes.stale}</p>}
        {!stale && inactive && !result && (
          <p className="cad-notice" role="status">
            当前所选工序模板不在筛选范围或已停用，已暂停编辑；可点「刷新所选模板」重新核对，或直接关闭。
          </p>
        )}
        {!result && <p className="ca-muted">{scope}</p>}
        {!result && row && <Facts row={row} />}
        {result ? (
          <>
            <Receipt value={result} />
            <SavedResult settlement={s.settlement} subject="校准列表和所选模板" />
          </>
        ) : (
          <>
            <div className="cad-fields">
              <Field label="采用原因（选填）" path="reason" error={s.error}>
                <textarea
                  aria-label="采用原因"
                  rows={2}
                  value={s.draft.reason}
                  disabled={editLocked}
                  onChange={(e) => s.change({ ...s.draft, reason: e.target.value })}
                />
              </Field>
              <Field label="经办人" path="declared_operator" error={s.error}>
                <input
                  aria-label="经办人"
                  type="text"
                  value={s.draft.declared_operator}
                  disabled={editLocked}
                  onChange={(e) => s.change({ ...s.draft, declared_operator: e.target.value })}
                />
              </Field>
            </div>
            {preview && (
              <>
                <p className={preview.validation.can_adopt ? 'cad-success' : 'cad-notice'} role="status">
                  {preview.validation.can_adopt ? '检查通过，可以采用。' : '当前不能采用。'}
                </p>
                {preview.validation.issues.map((item) => (
                  <p className="cad-notice" key={item.code}>
                    {item.message}
                  </p>
                ))}
                {preview.latest_adoption && (
                  <p className="ca-muted">
                    上次采用 {unitHours(preview.latest_adoption.new_unit_hours)} ·{' '}
                    {time(preview.latest_adoption.adopted_at)}
                    {preview.validation.can_adopt ? '；本次仍可按当前模板版本采用。' : '。'}
                  </p>
                )}
                <Samples preview={preview} detail={detail} />
                <p className="ca-muted">
                  预检时间：{time(preview.generated_at)}
                  {preview.write_context.expires_at && ' · 有效至 ' + time(preview.write_context.expires_at)}
                </p>
              </>
            )}
          </>
        )}
        {!result && row && (
          <div className="cad-records">
            <WorkbenchReference
              entries={{ 模板工序编号: row.template_operation_ref, 模板数据版本: row.template_snapshot }}
            />
          </div>
        )}
      </div>
    </Modal>
  );
}

const CalibrationAdoptionControls = { Button, Dialog, Notice };

export { CalibrationAdoptionControls, Button, Dialog, Notice };
export default CalibrationAdoptionControls;
