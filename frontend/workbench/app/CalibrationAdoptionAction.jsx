import React from './shared/runtime/react.js';
import CalibrationAdoptionControls from './CalibrationAdoptionControls.jsx';
import CalibrationAdoptionState from './CalibrationAdoptionState.js';

// onStageRefresh：宿主按当前筛选重读列表与所选模板的暂存读取，采用确收后也按该次回执调用它，读到并落到页面才关窗。
function CalibrationAdoptionAction({ selected, detail, loading, stale, onStageRefresh }) {
  const U = CalibrationAdoptionControls;
  const s = CalibrationAdoptionState.useSession({ selected, detail, loading, stale, onStageRefresh });
  const label = '预检采用';
  return (
    <div className="plana calibration-adoption" data-calibration-adoption="true">
      <U.Button
        icon="check"
        aria-label={label}
        reasonDisplay="tooltip"
        reason={s.openReason}
        onClick={s.openDialog}
        aria-expanded={s.open}
      >
        {label}
      </U.Button>
      {s.notice && (
        <U.Notice
          value={s.notice.receipt}
          leftScope={s.notice.leftScope}
          memoryNotice={s.memoryNotice}
          onDismiss={s.dismissNotice}
        />
      )}
      {s.open && <U.Dialog session={s} detail={detail} loading={loading} stale={stale} />}
    </div>
  );
}

export { CalibrationAdoptionAction };
export default CalibrationAdoptionAction;
