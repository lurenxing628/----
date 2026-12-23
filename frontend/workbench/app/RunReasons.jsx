import React from './shared/runtime/react.js';
import { Pager } from './ResourceControls.jsx';
import { WorkbenchReference } from './WorkbenchReferences.jsx';

function Reasons({ rows }) {
  const groups = new Map();
  rows.forEach((r) => {
    const key = [r.field, r.code, r.message].join('\n');
    if (!groups.has(key)) groups.set(key, { ...r, count: 0 });
    groups.get(key).count++;
  });
  const [page, setPage] = React.useState(1),
    values = Array.from(groups.values()),
    pages = Math.max(1, Math.ceil(values.length / 20)),
    current = Math.min(page, pages);
  if (!values.length) return null;
  return (
    <details className="rc-reasons">
      <summary>原因与数据缺项 · {rows.length} 项</summary>
      {values.slice((current - 1) * 20, current * 20).map((r, i) => (
        <div key={i}>
          {r.message}
          {r.count > 1 && '（' + r.count + ' 项）'}
          {r.field && <WorkbenchReference entries={{ 数据项: r.field, 原因码: r.code }} />}
        </div>
      ))}
      {pages > 1 && <Pager page={current} pages={pages} onPage={setPage} label="原因" />}
    </details>
  );
}

export { Reasons };
