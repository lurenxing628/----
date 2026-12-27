import { Button, Modal, useFormErrorReveal } from './ResourceControls.jsx';
import APSWorkbenchTransport from './shared/network/transport.js';
import React from './shared/runtime/react.js';
import C from './TrialContract.js';
import TrialExport from './TrialExport.js';
import WorkbenchControls from './WorkbenchControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import { WorkbenchError } from './WorkbenchReferences.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';

const timeLabel = (v) => (v ? WorkbenchFormat.compactDateTime(v) : '未记录');
const number = (v) =>
  v === null || v === undefined
    ? '暂无数据'
    : typeof v === 'number'
      ? WorkbenchFormat.number(v, { digits: Number.isInteger(v) ? 0 : 2 })
      : String(v);
const percent = (v) => (v === null || v === undefined ? '暂无数据' : WorkbenchFormat.percent(v, 2));
const hours = (v) => (v === null || v === undefined ? '暂无数据' : WorkbenchFormat.hours(v, { digits: 2, trim: true }));
const ErrorBox = React.forwardRef(function ErrorBox({ error }, ref) {
  return error ? <WorkbenchError ref={ref} error={error} fields={error.fields} /> : null;
});
function RefreshFeedback({ read, loadingText = '正在刷新，请稍候。' }) {
  const ref = React.useRef(null);
  useFormErrorReveal({ error: read.error, scopeRef: ref, feedbackRef: ref });
  if (read.loading) return <p role="status">{loadingText}</p>;
  return <ErrorBox ref={ref} error={read.error} />;
}
function Pager({ page, onPage, busy, label }) {
  return (
    <WorkbenchControls.Pager
      page={page}
      label={label}
      unit="项"
      onPage={onPage}
      busy={busy}
      showPageJump
      jumpLabel={label + '页码'}
      jumpActionLabel={'跳转' + label + '页'}
    />
  );
}
function Tabs({ value, options, onChange, label, idPrefix, panelId, disabled = false }) {
  return (
    <div role="tablist" aria-label={label} className="tt-tabs wb-tabs">
      {options.map(([key, text]) => (
        <button
          type="button"
          key={key}
          role="tab"
          tabIndex={value === key ? 0 : -1}
          id={idPrefix ? idPrefix + key : undefined}
          aria-controls={panelId}
          aria-selected={value === key}
          disabled={disabled}
          onClick={() => {
            if (!disabled && key !== value) onChange(key);
          }}
          onKeyDown={(event) => {
            if (disabled) return;
            const index = options.findIndex((o) => o[0] === value),
              offset = event.key === 'ArrowRight' ? 1 : event.key === 'ArrowLeft' ? -1 : 0;
            if (!offset && !['Home', 'End'].includes(event.key)) return;
            event.preventDefault();
            const next =
              event.key === 'Home'
                ? 0
                : event.key === 'End'
                  ? options.length - 1
                  : (index + offset + options.length) % options.length;
            const nextKey = options[next][0];
            if (nextKey !== value) onChange(nextKey);
            event.currentTarget.parentElement.children[next].focus();
          }}
        >
          {text}
        </button>
      ))}
    </div>
  );
}
// 试调页的表格一律是标准表框 .wb-table-frame > table.wb-table（表头吸顶）。每列 [表头, 取值, 列宽档]：列宽档取 00-tokens.css 的列最小可读宽
// （code 批次 / 工序等编号、name 名称与说明、time 时间、qty 数量与工时、status 状态与级别、actions 查看与操作），区域放不下时整表在框内横滚，
// 不再把列压成一字一行；键列里的编号按钮由调用方加 .wb-code-btn 整串单行。
const columnMin = (width) => ({ minWidth: 'var(--wb-col-' + width + '-min)' });
function Table({ rows, columns, label, rowKey, size = 20 }) {
  const [number, set] = React.useState(1),
    pages = Math.max(1, Math.ceil(rows.length / size)),
    page = Math.min(number, pages);
  const offset = (page - 1) * size;
  return (
    <>
      <div className="wb-table-frame" data-sticky-head>
        <table className="wb-table" aria-label={label}>
          <caption className="wb-visually-hidden">{label}</caption>
          <thead>
            <tr>
              {columns.map((c) => (
                <th scope="col" key={c[0]} style={columnMin(c[2])}>
                  {c[0]}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.slice(offset, page * size).map((row) => (
              <tr key={rowKey(row)}>
                {columns.map((c) => (
                  <td key={c[0]}>{c[1](row)}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
        {!rows.length && <div className="tt-empty">暂无记录</div>}
      </div>
      {rows.length > size && (
        <Pager page={{ number: page, size, total: rows.length, pages }} onPage={set} label={label} />
      )}
    </>
  );
}
const severity = (r) => (
  <span
    className={r.severity === 'warning' ? 'tt-severity-warning' : 'tt-severity-blocker'}
    data-issue-severity={r.severity === 'warning' ? 'warning' : 'blocker'}
  >
    {r.severity === 'warning' ? '提示' : '冲突'}
  </span>
);
// 问题按业务身份取键，某条消失时其余各行的键不变：认码、任务、关联任务、工序、批次、字段与文案。
const issueKey = (r) =>
  JSON.stringify([r.code, r.task_ref, r.related_task_ref, r.operation_ref, r.batch_id, r.field, r.message]);
function IssueCards({ entries, renderItem, size = 10 }) {
  const [number, set] = React.useState(1),
    pages = Math.max(1, Math.ceil(entries.length / size)),
    page = Math.min(number, pages);
  const offset = (page - 1) * size;
  return (
    <>
      <ul className="tt-issue-list" aria-label="约束问题">
        {entries.slice(offset, page * size).map((entry) => (
          <li key={issueKey(entry.r)} className="tt-issue-card">
            {renderItem(entry)}
          </li>
        ))}
      </ul>
      {entries.length > size && (
        <Pager page={{ number: page, size, total: entries.length, pages }} onPage={set} label="约束问题" />
      )}
    </>
  );
}
// 约束问题统一渲染：底部页签（table）、右侧窄详情栏（compact）与预检/采用弹窗（static）共用同一对象索引与标签口径。
// subjects 接受 TrialContract.taskIndexes 产出的权威 Map 索引或预检接口返回的紧凑 issue_subjects 字典。
// 单工序抽屉传入 currentTaskRef 时，对称二元冲突以当前选中工序为第一端、解析展示另一端，绝不出现“关联：自己”。
function Issues({ rows, subjects, layout = 'table', currentTaskRef, onLocate }) {
  if (!rows.length) return null;
  const byTask = subjects.byRef || subjects.by_task_ref;
  const byOp = subjects.byOpRef || subjects.by_operation_ref;
  const lookup = (index, key) => (index instanceof Map ? index.get(key) : index[key]);
  const entries = rows.map((r) => {
    const flipped = Boolean(currentTaskRef && r.related_task_ref === currentTaskRef && r.task_ref !== currentTaskRef);
    const primaryTaskRef = flipped ? r.related_task_ref : r.task_ref || null;
    const relatedTaskRef = flipped
      ? r.task_ref || null
      : currentTaskRef && r.related_task_ref === currentTaskRef
        ? null
        : r.related_task_ref || null;
    const primarySubject = primaryTaskRef
      ? lookup(byTask, primaryTaskRef)
      : r.operation_ref
        ? lookup(byOp, r.operation_ref)
        : null;
    const relatedSubject = relatedTaskRef ? lookup(byTask, relatedTaskRef) : null;
    return {
      r,
      primaryTaskRef,
      relatedTaskRef,
      primaryLabel: primarySubject ? C.taskLabel(primarySubject) : null,
      relatedLabel: relatedSubject ? C.taskLabel(relatedSubject) : null,
      scope: r.batch_id ? '批次 ' + r.batch_id : '整体',
    };
  });
  if (layout === 'compact') {
    return (
      <IssueCards
        entries={entries}
        renderItem={({ r, relatedTaskRef, relatedLabel }) => (
          <>
            <div className="tt-issue-head">
              {severity(r)}
              <span className="tt-issue-message">{r.message}</span>
            </div>
            {relatedTaskRef && relatedLabel && onLocate && (
              <div className="tt-issue-actions">
                <Button
                  data-wb-print-value
                  icon="arrow-right"
                  className="btn tt-relation-button"
                  aria-label={'定位关联工序 ' + relatedLabel}
                  onClick={() => onLocate(relatedTaskRef)}
                >
                  <span className="tt-relation-label">关联：{relatedLabel}</span>
                </Button>
              </div>
            )}
          </>
        )}
      />
    );
  }
  if (layout === 'static') {
    return (
      <IssueCards
        entries={entries}
        renderItem={({ r, primaryLabel, relatedLabel, scope }) => (
          <>
            <div className="tt-issue-head">
              {severity(r)}
              <strong className="tt-issue-subject">{primaryLabel || scope}</strong>
              {relatedLabel && <span className="tt-issue-related">关联：{relatedLabel}</span>}
            </div>
            <div className="tt-issue-message">{r.message}</div>
          </>
        )}
      />
    );
  }
  return (
    <Table
      rows={entries}
      rowKey={({ r }) => issueKey(r)}
      size={10}
      label="约束问题"
      columns={[
        ['级别', ({ r }) => severity(r), 'status'],
        ['问题', ({ r }) => r.message, 'name'],
        [
          '涉及工序',
          ({ primaryTaskRef, relatedTaskRef, primaryLabel, relatedLabel, scope }) => (
            <span className="tt-tools">
              {primaryTaskRef && primaryLabel && onLocate ? (
                <Button
                  data-wb-print-value
                  icon="arrow-right"
                  className="btn tt-relation-button"
                  aria-label={'定位问题工序 ' + primaryLabel}
                  onClick={() => onLocate(primaryTaskRef)}
                >
                  <span className="tt-relation-label">{primaryLabel}</span>
                </Button>
              ) : (
                <span className="tt-issue-subject">{primaryLabel || scope}</span>
              )}
              {relatedTaskRef &&
                relatedLabel &&
                (onLocate ? (
                  <Button
                    data-wb-print-value
                    icon="arrow-right"
                    className="btn tt-relation-button"
                    aria-label={'定位关联工序 ' + relatedLabel}
                    onClick={() => onLocate(relatedTaskRef)}
                  >
                    <span className="tt-relation-label">关联：{relatedLabel}</span>
                  </Button>
                ) : (
                  <span className="tt-issue-related">关联：{relatedLabel}</span>
                ))}
            </span>
          ),
          'name',
        ],
      ]}
    />
  );
}
// 设备重叠一对一行，键认设备与两端的工序、安排和起止（段号会随作废早段重排，不进身份）。两端各按所属安排定位
// （arrangements 是这一侧的安排索引，见 TrialContract.sideArrangements）：有安排的写任务标签并可定位，
// 没有安排的背景实绩写统一的背景端说明（TrialContract.backgroundEndpointLabel）、不给定位；后接这一端精确到秒的起止，交界差几秒的重叠也看得出来。
const overlapKey = (r) =>
  JSON.stringify([
    r.machine_ref,
    r.previous_operation_ref,
    r.previous_row_ref,
    r.previous_start,
    r.previous_end,
    r.next_operation_ref,
    r.next_row_ref,
    r.next_start,
    r.next_end,
  ]);
function Overlaps({ rows, onSelect, arrangements }) {
  if (!rows.length) return null;
  // 每对重叠的两端各定位一次，问题与关联两列共用。
  const pairs = rows.map((r) => ({
    r,
    ends: ['previous', 'next'].map((prefix) => ({
      prefix,
      ...C.resolveTrialChangeoverEndpoint(r, prefix, arrangements),
    })),
  }));
  const text = (r, end) =>
    (end.task ? C.taskLabel(end.task) : C.backgroundEndpointLabel(end.operationLabel)) +
    ' ' +
    WorkbenchFormat.rangeParts(r[end.prefix + '_start'], r[end.prefix + '_end']).title;
  const link = (end) =>
    end.task ? (
      <Button
        data-wb-print-value
        icon="arrow-right"
        aria-label={'定位问题工序 ' + C.taskLabel(end.task)}
        onClick={() => onSelect(end.task.task_ref)}
      >
        {C.taskLabel(end.task)}
      </Button>
    ) : (
      <span className="tt-muted">{C.backgroundEndpointLabel(end.operationLabel)}</span>
    );
  return (
    <Table
      rows={pairs}
      rowKey={(pair) => overlapKey(pair.r)}
      size={10}
      label="约束问题"
      columns={[
        ['级别', (pair) => severity(pair.r), 'status'],
        [
          '问题',
          ({ r, ends: [previous, next] }) => (
            <>
              {r.message}（设备：{C.changeoverMachine(r)}；前序：
              {text(r, previous)}；后序：{text(r, next)}）
            </>
          ),
          'name',
        ],
        [
          '关联',
          ({ ends: [previous, next] }) => (
            <span className="tt-tools">
              {link(previous)}
              {link(next)}
            </span>
          ),
          'name',
        ],
      ]}
    />
  );
}
const downloads = [
  [TrialExport.csv, '方案对比', '逐批次对比交付情况。', 'CSV'],
  [TrialExport.preparation, '准备需求', '逐工序列出原需求、执行目标及准备和加工标准工时。', 'CSV'],
  [TrialExport.changeovers, '工种切换', '汇总工种切换情况，列出前后工序事件。', 'CSV'],
  [TrialExport.raw, '原始数据', '包含任务、资源、班表、报工和调整记录。', 'JSON'],
];

function Download({ data }) {
  const [error, setError] = React.useState(null),
    [open, setOpen] = React.useState(false),
    [notice, setNotice] = React.useState('');
  const bodyRef = React.useRef(null),
    feedbackRef = React.useRef(null);
  useFormErrorReveal({ error, scopeRef: bodyRef, feedbackRef, active: open });
  const waiting = data ? '' : '试调内容还没有重新读到，读到后才能导出。';
  function save(generate) {
    try {
      const output = generate(data);
      APSWorkbenchTransport.saveBlob(output.filename, new Blob([output.text], { type: output.mime }));
      setError(null);
      setNotice(WorkbenchTerms.download_started(output.filename));
      setOpen(false);
    } catch (e) {
      setError(e);
    }
  }
  return (
    <>
      <span className="tt-tools">
        <Button
          transfer="export"
          reason={waiting}
          reasonDisplay="tooltip"
          onClick={() => {
            setError(null);
            setNotice('');
            setOpen(true);
          }}
        >
          导出
        </Button>
        {notice && (
          <span role="status" className="tt-muted">
            {notice}
          </span>
        )}
      </span>
      {open && (
        <Modal
          title="导出试调方案"
          icon="file-output"
          onClose={() => setOpen(false)}
          footer={<Button onClick={() => setOpen(false)}>关闭</Button>}
        >
          <div ref={bodyRef} className="modal-b trial-modal-body">
            <p>导出当前读取的完整试调方案。空白表示该项无数据；提前量为负数表示延后。</p>
            {downloads.map(([generate, label, description, format]) => (
              <div className="tt-download" key={label}>
                <div>
                  <strong>{label}</strong>
                  <div className="tt-muted">{description}</div>
                </div>
                <Button
                  transfer="export"
                  aria-label={'下载 ' + format + '（' + label + '）'}
                  disabled={!data}
                  onClick={() => save(generate)}
                >
                  下载 {format}
                </Button>
              </div>
            ))}
            {waiting && (
              <p role="status" className="tt-muted">
                {waiting}
              </p>
            )}
            <ErrorBox ref={feedbackRef} error={error} />
          </div>
        </Modal>
      )}
    </>
  );
}
const TrialControls = {
  Button,
  Modal,
  ErrorBox,
  RefreshFeedback,
  Pager,
  Tabs,
  Table,
  columnMin,
  Issues,
  Overlaps,
  Download,
  timeLabel,
  number,
  percent,
  hours,
};
export {
  TrialControls,
  Button,
  Modal,
  ErrorBox,
  RefreshFeedback,
  Pager,
  Tabs,
  Table,
  columnMin,
  Issues,
  Overlaps,
  Download,
  timeLabel,
  number,
  percent,
  hours,
};
export default TrialControls;
