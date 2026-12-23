import React from './shared/runtime/react.js';
import { Button, Modal, ErrorBox, Field } from './ResourceControls.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import RunAdoptionAPI from './RunAdoptionAPI.js';
import { SAVE_AND_ADOPT_FIELDS } from './TrialAdoptionAPI.js';
import C from './TrialContract.js';
import { Issues } from './TrialControls.jsx';
import { ImpactSummaryStrip } from './WorkbenchPlanImpact.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';

function Scope({ value, label, baseIdentity, name, saveAndAdopt, draftTaskCount, impactSummary }) {
  const impactSource = impactSummary
    ? baseIdentity.kind === 'candidate'
      ? '排产候选《' + WorkbenchTerms.trial_source_label(baseIdentity) + '》'
      : WorkbenchTerms.trial_source_label(baseIdentity)
    : null;
  return (
    <>
      <dl className="ta-scope">
        <div>
          <dt>{label}</dt>
          <dd>{value.baseline.version === null ? '尚无正式计划' : '第 ' + value.baseline.version + ' 版'}</dd>
        </div>
        <div>
          <dt>采用完整范围</dt>
          <dd>
            {value.scenario_task_count && value.scenario_task_count !== value.task_count
              ? `完整试调方案共 ${value.scenario_task_count} 道工序，写入新正式计划 ${value.task_count} 道工序`
              : saveAndAdopt && draftTaskCount && draftTaskCount !== value.task_count
                ? `完整试调草稿共 ${draftTaskCount} 道工序，写入新正式计划 ${value.task_count} 道工序`
                : saveAndAdopt
                  ? `完整试调草稿，共 ${value.task_count} 道工序`
                  : `完整试调方案，共 ${value.task_count} 道工序`}
          </dd>
        </div>
        {!saveAndAdopt && (
          <div>
            <dt>试调方案</dt>
            <dd>{name || '未命名试调方案'}</dd>
          </div>
        )}
        {impactSource && (
          <div>
            <dt>批次影响对比来源</dt>
            <dd>{impactSource}</dd>
          </div>
        )}
      </dl>
      {impactSummary && <ImpactSummaryStrip summary={impactSummary} ariaLabel="本次采用批次影响汇总" />}
    </>
  );
}
function Fields({ session: s }) {
  return (
    <div className="ta-fields">
      {s.saveAndAdopt && (
        <Field label="试调方案名称" path="name" error={s.error}>
          <input
            aria-label="试调方案名称"
            value={s.draft.name}
            disabled={s.editLocked}
            autoComplete="off"
            onChange={(e) => s.change({ ...s.draft, name: e.target.value })}
          />
        </Field>
      )}
      <Field label="采用原因（选填）" path="reason" error={s.error}>
        <textarea
          rows={3}
          value={s.draft.reason}
          disabled={s.editLocked}
          onChange={(e) => s.change({ ...s.draft, reason: e.target.value })}
        />
      </Field>
      <Field label={WorkbenchTerms.handler} path="declared_operator" error={s.error} hint={s.handlerHint}>
        <input
          value={s.draft.declared_operator}
          disabled={s.editLocked}
          onChange={(e) => s.change({ ...s.draft, declared_operator: e.target.value })}
        />
      </Field>
    </div>
  );
}
function Records({ value, result }) {
  const scenarioRef = value.scenario_ref || (result && result.data.scenario_ref);
  return (
    <details className="ta-records wb-ref">
      <summary>编号与保存记录</summary>
      {scenarioRef && <div>试调方案编号：{scenarioRef}</div>}
      {value.draft_ref && <div>试调草稿编号：{value.draft_ref}</div>}
      {value.baseline && value.baseline.plan_ref && <div>建草稿时的正式计划编号：{value.baseline.plan_ref}</div>}
      {result && (
        <>
          <div>结果编号：{result.receipt_ref}</div>
          <div>新正式计划编号：{result.data.official_plan.plan_ref}</div>
        </>
      )}
    </details>
  );
}
function Dialog({
  session: s,
  onNavigate,
  onOpenScenario,
  onContinue,
  baseIdentity,
  name,
  tasks,
  unplannedOperations,
  closedOutOperations,
  draftBlockers,
}) {
  const isSaveAndAdopt = Boolean(s.saveAndAdopt);
  const valid = Boolean(s.preview && s.preview.validation.can_adopt);
  const previewIssues = s.preview ? s.preview.validation.issues : [];
  const baselineChanged = Boolean(!valid && previewIssues.some((item) => item.code === 'trial_baseline_changed'));
  const displayPreviewIssues =
    isSaveAndAdopt && baselineChanged && draftBlockers && draftBlockers.length > 0
      ? [...previewIssues, ...draftBlockers]
      : previewIssues;
  const warnings = valid ? previewIssues : [];
  const issueRows = s.preview
    ? displayPreviewIssues.length > 0
      ? displayPreviewIssues
      : null
    : s.error && s.error.conflicts && s.error.conflicts.length > 0
      ? s.error.conflicts
      : null;
  const subjects = issueRows ? C.taskIndexes(tasks, unplannedOperations, closedOutOperations) : null;
  const activePreview = s.result ? s.committedPreview : valid ? s.preview : null;
  const value = activePreview || s.original;
  const expired = Boolean(s.expired);
  const canConfirm = valid && !s.disabled && !s.draftClosed && !expired;
  const excludePaths = isSaveAndAdopt ? SAVE_AND_ADOPT_FIELDS : RunAdoptionAPI.INPUT_FIELDS;
  const canContinue = Boolean(
    isSaveAndAdopt && onContinue && baseIdentity && (s.result || (!s.draftClosed && baselineChanged)),
  );
  const continueLabel =
    baseIdentity && baseIdentity.kind === 'official' ? '按最新现场刷新' : '基于当前正式计划新建试调';
  const continueIcon = baseIdentity && baseIdentity.kind === 'official' ? 'refresh-cw' : 'plus';
  async function handleContinue() {
    if (s.busy) return;
    if (!s.result && !(await WorkbenchGuards.confirmLeave({ owner: s.guardOwner }))) return;
    const officialPlanRef = s.result ? s.result.data.official_plan.plan_ref : null;
    await s.close({ guardConfirmed: true, guardOwner: s.guardOwner });
    onContinue({ officialPlanRef });
  }
  return (
    <Modal
      title={
        s.result
          ? isSaveAndAdopt
            ? '保存并采用结果'
            : '试调方案采用结果'
          : isSaveAndAdopt
            ? '保存并正式采用试调方案'
            : '确认正式采用试调方案'
      }
      icon="check"
      locked={s.busy}
      guardOwner={s.guardOwner}
      onClose={s.close}
      footer={
        <>
          <Button disabled={s.busy} onClick={() => s.close()}>
            {s.result ? '完成' : '取消'}
          </Button>
          {s.result ? (
            <>
              {isSaveAndAdopt && (
                <Button icon="folder-open" onClick={() => onOpenScenario(s.result.data.scenario_ref)}>
                  查看已保存方案
                </Button>
              )}
              {canContinue && (
                <Button icon={continueIcon} onClick={handleContinue}>
                  {continueLabel}
                </Button>
              )}
              <Button
                icon="arrow-right"
                className="btn primary"
                onClick={() => onNavigate('analysis', { follow_latest: true })}
              >
                进入正式计划
              </Button>
            </>
          ) : (
            <>
              {canContinue && (
                <Button icon={continueIcon} disabled={s.busy} onClick={handleContinue}>
                  {continueLabel}
                </Button>
              )}
              <Button icon="refresh-cw" busy={s.busy} disabled={s.disabled && !s.needsParentReload} onClick={s.inspect}>
                重新预检
              </Button>
              <Button
                icon={s.unconfirmed ? 'refresh-cw' : 'check'}
                className="btn primary"
                busy={s.busy}
                reason={s.unconfirmed ? '' : expired ? '当前预检已过期，请重新预检后再确认采用' : ''}
                disabled={s.unconfirmed ? s.busy : !canConfirm}
                onClick={s.unconfirmed ? s.replay : s.submit}
              >
                {s.unconfirmed ? '重试核对上次结果' : isSaveAndAdopt ? '确认保存并采用' : '确认正式采用'}
              </Button>
            </>
          )}
        </>
      }
    >
      <div className="modal-body ta-body">
        {/* 方案名称、采用原因与经办人就地认领后端 422 的字段错误，总错误框不再重复这些项。 */}
        <ErrorBox error={s.error} excludePaths={excludePaths} />
        {!s.result && s.disabled && !s.draftClosed && (
          <div className="ta-notice" role="status">
            {isSaveAndAdopt ? '试调草稿正在读取，暂时不能保存并采用。' : '试调方案正在读取，暂时不能开始采用。'}
          </div>
        )}
        {s.result && (
          <div className="ta-result" role="status">
            {isSaveAndAdopt
              ? `已保存方案《${s.result.data.scenario_name}》并正式采用：生成正式计划第 ${s.result.data.official_plan.version} 版，共 ${s.result.data.row_count} 道工序。`
              : `已确认：这次生成正式计划第 ${s.result.data.official_plan.version} 版，共 ${s.result.data.row_count} 道工序。`}
            <p>当前正式计划可在计划列表查看。</p>
          </div>
        )}
        {!s.result && (
          <p className="ta-note" role="status" aria-label="当前采用预检">
            {s.submitting
              ? isSaveAndAdopt
                ? '正在提交保存并采用请求。'
                : '正在提交正式采用请求。'
              : s.replaying
                ? '正在核对上次采用请求结果。'
                : s.inspecting
                  ? '正在核对当前采用条件。'
                  : s.unconfirmed
                    ? '上次采用请求结果尚未确认，请点击「重试核对上次结果」按原请求继续核对。'
                    : s.preview
                      ? valid
                        ? expired
                          ? '本次采用预检已过期，请点击「重新预检」后再确认采用。'
                          : warnings.length > 0
                            ? '本次采用预检已通过，但包含不重排时段调整提示，核对后即可确认采用。'
                            : '本次采用预检已通过，核对经办人后即可确认采用。'
                        : '本次采用预检未通过，请按提示处理后重新预检。'
                      : '当前采用条件尚未完成预检。'}
          </p>
        )}
        <Scope
          value={value}
          baseIdentity={baseIdentity}
          name={name}
          saveAndAdopt={isSaveAndAdopt}
          draftTaskCount={isSaveAndAdopt ? s.original.task_count : null}
          impactSummary={activePreview && activePreview.impact_summary}
          label={activePreview ? '这次预检核对的正式计划' : '建草稿时的正式计划'}
        />
        {!s.result && !s.unconfirmed && !(isSaveAndAdopt && s.draftClosed) && (
          <p className="ta-note">
            {isSaveAndAdopt
              ? '将在一次确认中保存为独立试调方案并发布为新一版正式计划；当前试调草稿保留供另存对比，不能再次直接采用。'
              : '将完整试调方案采用为新一版正式计划，保留历史版本。恢复旧安排需重新排产并采用。'}
          </p>
        )}
        {issueRows && <Issues rows={issueRows} subjects={subjects} layout="static" />}
        {!s.result ? (
          <Fields session={s} />
        ) : (
          <dl className="ta-scope">
            {isSaveAndAdopt && s.committedInput.name && (
              <div>
                <dt>试调方案名称</dt>
                <dd>{s.committedInput.name}</dd>
              </div>
            )}
            <div>
              <dt>采用原因</dt>
              <dd>{RunAdoptionAPI.reasonText(s.committedInput)}</dd>
            </div>
            <div>
              <dt>经办人</dt>
              <dd>{s.committedInput.declared_operator}</dd>
            </div>
          </dl>
        )}
        {s.result && s.memoryNotice && (
          <p className="ta-note" role="status">
            {s.memoryNotice}
          </p>
        )}
        <Records value={value} result={s.result} />
      </div>
    </Modal>
  );
}
const TrialAdoptionControls = { Button, Dialog };
export { TrialAdoptionControls, Button, Dialog };
export default TrialAdoptionControls;
