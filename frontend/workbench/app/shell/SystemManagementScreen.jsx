import React from '../shared/runtime/react.js';
import { STATES } from '../shared/runtime/environment.js';
import { SMIcon } from '../shared/ui/icons.jsx';

function SMStatus({ state }) {
  const [label, tone] = STATES[state];
  return (
    <span className={'sm-status sm-tone-' + tone} data-state={state}>
      {label}
    </span>
  );
}

function SMUnavailable({ title, children }) {
  return (
    <div className="sm-empty">
      <SMIcon name="folder-open" />
      <h4>{title}</h4>
      <p>{children}</p>
    </div>
  );
}

const SystemManagementScreen = { SMStatus, SMUnavailable };
export { SMStatus, SMUnavailable, SystemManagementScreen };
export default SystemManagementScreen;
