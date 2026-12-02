import React from './shared/runtime/react.js';
import CalibrationAdoptionControls from './CalibrationAdoptionControls.jsx';
import CalibrationAdoptionState from './CalibrationAdoptionState.js';

function CalibrationAdoptionAction({ selected, detail, loading, detailError, stale, onStageRefresh, onCommitted }) {
  const U = CalibrationAdoptionControls;
  const s = CalibrationAdoptionState.useSession({ selected, detail, loading, detailError, stale, onStageRefresh, onCommitted });
  const label = '预检采用';
  const reason = !detail || loading || stale ? '请先读取有效的所选模板和完工记录。' : '';
  return <div className="plana calibration-adoption" data-calibration-adoption="true">
    <U.Button icon="check" aria-label={label} reasonDisplay="tooltip" reason={reason}
      onClick={s.openDialog} aria-expanded={s.open}>{label}</U.Button>
    {s.open && <U.Dialog session={s} detail={detail} loading={loading} stale={stale} />}
  </div>;
}

export { CalibrationAdoptionAction };
export default CalibrationAdoptionAction;
