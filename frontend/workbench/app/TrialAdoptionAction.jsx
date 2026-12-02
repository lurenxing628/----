import React from './shared/runtime/react.js';
import TrialAdoptionControls from './TrialAdoptionControls.jsx';
import TrialAdoptionState from './TrialAdoptionState.js';

// ResourceControls -> TrialAdoptionAPI -> TrialAdoptionState -> TrialAdoptionControls -> this file.
// Main hook: renderAdoption(props); onAdopted receives the verified command receipt, not current-plan evidence.
function Session(props) {
  const U = TrialAdoptionControls, s = TrialAdoptionState.useSession(props);
  const label = '采用方案';
  const reason = props.disabled ? '试调方案正在读取，暂时不能开始采用。' : '';
  return <span className="plana trial-adoption-action" data-trial-adoption-action>
    <U.Button icon="check" reason={reason} busy={s.busy && !s.open} aria-expanded={s.open}
      onClick={s.inspect}>{label}</U.Button>
    {s.open && <U.Dialog session={s} onNavigate={props.onNavigate} name={props.data.name} tasks={props.data.tasks} />}
  </span>;
}
const TrialAdoptionAction = function TrialAdoptionAction(props) { return <Session key={props.data.scenario_ref} {...props} />; };
export { TrialAdoptionAction };
export default TrialAdoptionAction;
