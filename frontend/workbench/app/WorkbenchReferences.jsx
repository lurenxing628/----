import React from './shared/runtime/react.js';
import { errorPresentation } from './WorkbenchErrorCopy.js';

const present = (value) => value !== null && value !== undefined && value !== '';
const text = (value) =>
  typeof value === 'string' ? value : typeof value === 'object' ? JSON.stringify(value, null, 2) : String(value);

const WorkbenchReference = React.forwardRef(function WorkbenchReference({ value, entries, label = '编号' }, ref) {
  const rows = Object.entries(entries || {}).filter(([, item]) => present(item));
  if (present(value)) rows.unshift(['编号', value]);
  if (!rows.length) return null;
  return (
    <details ref={ref} className="wb-ref">
      <summary>{label}</summary>
      <dl>
        {rows.map(([name, item], index) => (
          <div key={index}>
            <dt>{name}</dt>
            <dd>
              <code>{text(item)}</code>
            </dd>
          </div>
        ))}
      </dl>
    </details>
  );
});

// fields 是 kit 错误的字段行，调用方（ErrorBox）已滤掉页面上就地标红的项。
const WorkbenchError = React.forwardRef(function WorkbenchError(
  { error, fallback, fields = [], hideMessage = false },
  ref,
) {
  if (!error) return null;
  const { messages, entries } = errorPresentation(error, { fallback, fields, hideMessage });
  if (!messages.length) return <WorkbenchReference ref={ref} entries={entries} label="查看技术详情" />;
  return (
    <div ref={ref} className="wb-error" role="alert">
      {messages.map((message, index) => (
        <div key={index}>{message}</div>
      ))}
      <WorkbenchReference entries={entries} />
    </div>
  );
});

export { WorkbenchReference, WorkbenchError };
