import React from './shared/runtime/react.js';
import TrialAdoptionControls from './TrialAdoptionControls.jsx';
import TrialAdoptionState from './TrialAdoptionState.js';

// ResourceControls -> TrialAdoptionAPI -> TrialAdoptionState -> TrialAdoptionControls -> this file.
// Main hook: renderAdoption(props); onAdopted receives the verified command receipt, not current-plan evidence.
function Session(props) {
  const U = TrialAdoptionControls;
  const s = TrialAdoptionState.useSession({
    data: props.data,
    disabled: props.disabled,
    onAdopted: props.onAdopted,
    beforeOpen: props.beforeOpen,
    onReloadDraft: props.onReloadDraft,
    onSyncParentDraft: props.onSyncParentDraft,
  });
  const isSaveAndAdopt = !props.data.scenario_ref;
  const canStart = !isSaveAndAdopt || props.data.status === 'editing';
  if (!canStart && !s.open) return null;
  const draftBlockers =
    s.open && isSaveAndAdopt ? props.data.validation.issues.filter((item) => item.severity === 'blocker') : null;
  const label = isSaveAndAdopt ? (props.baselineStale ? '查看采用条件' : '保存并正式采用') : '采用方案';
  const reason = props.disabled
    ? isSaveAndAdopt
      ? '试调草稿正在读取，暂时不能保存并采用。'
      : '试调方案正在读取，暂时不能开始采用。'
    : '';
  return (
    <span className="plana trial-adoption-action" data-trial-adoption-action>
      {canStart && (
        <U.Button icon="check" reason={reason} busy={s.busy && !s.open} aria-expanded={s.open} onClick={s.openDialog}>
          {label}
        </U.Button>
      )}
      {s.open && (
        <U.Dialog
          session={s}
          onNavigate={props.onNavigate}
          onOpenScenario={props.onOpenScenario}
          onContinue={props.onContinue}
          baseIdentity={props.data.base_identity}
          name={props.data.name}
          tasks={props.data.tasks}
          unplannedOperations={props.data.unplanned_operations}
          closedOutOperations={props.data.comparison.preparation_common.closed_out_operations}
          draftBlockers={draftBlockers}
        />
      )}
    </span>
  );
}
const TrialAdoptionAction = function TrialAdoptionAction(props) {
  return (
    <Session key={props.data.scenario_ref ? 's:' + props.data.scenario_ref : 'd:' + props.data.draft_ref} {...props} />
  );
};
export { TrialAdoptionAction };
export default TrialAdoptionAction;
