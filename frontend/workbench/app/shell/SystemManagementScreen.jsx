import React from '../shared/runtime/react.js';
import { SMIcon } from '../shared/ui/icons.jsx';

function SMUnavailable({ title, children }) {
  return (
    <div className="sm-empty">
      <SMIcon name="folder-open" />
      <h4>{title}</h4>
      <p>{children}</p>
    </div>
  );
}

export { SMUnavailable };
