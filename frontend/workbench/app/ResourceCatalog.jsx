import Editor from './ResourceCatalogEditor.jsx';
import M from './ResourceCatalogModel.js';
import {
  Button,
  CommandAction,
  EmptyState,
  ErrorBox,
  Issues,
  Modal,
  Pager,
  useFormErrorReveal,
} from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import APSResourceAPI from './resource-api.js';
import C from './resource-contract.js';
import { failure } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import S from './shared/session/command-session.js';
import { useGuardedRun } from './shared/session/preview-session.js';
import { useQuery } from './shared/session/query.js';
import { isEntityNotFound, useSubjectLifecycle } from './shared/session/subject-lifecycle.js';
import { useWriteBasis } from './shared/session/write-basis.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import WorkbenchTerms from './WorkbenchTerms.js';

const initialScope = () => ({ query: '', status: '', page: 1, size: 20, sort: 'business_code', direction: 'asc' });
function CatalogList({ kind, list, scope, setScope, onOpen, disabled }) {
  const [search, setSearch] = React.useState(''),
    data = list.result && list.result.data;
  function filter(patch) {
    setScope((current) => ({ ...current, ...patch, page: 1, snapshot_ref: undefined }));
  }
  return (
    <>
      <form
        className="toolbar rc-toolbar"
        onSubmit={(event) => {
          event.preventDefault();
          filter({ query: search });
        }}
      >
        <label className="search">
          <input
            type="search"
            aria-label="搜索编号或名称"
            value={search}
            disabled={disabled}
            onChange={(event) => setSearch(event.target.value)}
          />
        </label>
        <Button icon="search" type="submit" aria-label="搜索" disabled={disabled} />
        <div className="field">
          <select
            aria-label="状态筛选"
            value={scope.status}
            disabled={disabled}
            onChange={(event) => filter({ status: event.target.value })}
          >
            <option value="">全部状态</option>
            <option value="active">启用</option>
            <option value="inactive">停用</option>
          </select>
        </div>
        <Button
          icon="refresh-cw"
          aria-label="刷新列表"
          disabled={disabled}
          busy={list.loading}
          onClick={() => {
            if (scope.page === 1 && scope.snapshot_ref === undefined) list.reload();
            else filter({});
          }}
        />
        <span className="tb-spacer" />
        <Button
          icon="plus"
          className="btn primary"
          disabled={disabled}
          reason={C.missingContext(data && data.create_context)}
          onClick={() => onOpen('create')}
        >
          新增{M.names[kind]}
        </Button>
      </form>
      <ErrorBox error={list.error} />
      {list.loading && <EmptyState kind="loading" title="正在读取列表" />}
      {data && (
        <>
          <Issues issues={list.result.warnings} />
          <div className="wb-table-frame rc-list-scroll" data-sticky-head data-sticky-actions>
            <table className="tbl wb-table rc-list">
              <caption className="wb-visually-hidden">{M.names[kind]}列表</caption>
              <thead>
                <tr>
                  <th scope="col" className="wb-col-key">
                    编号 / 名称
                  </th>
                  <th scope="col">状态</th>
                  <th scope="col">{kind === 'machine_group' ? '关联设备' : '关联人员'}</th>
                  {kind === 'shift_profile' && <th scope="col">轮换天数</th>}
                  <th scope="col" className="wb-col-actions">
                    操作
                  </th>
                </tr>
              </thead>
              <tbody>
                {data.entities.map((entity) => (
                  <tr key={entity.ref}>
                    <td className="rc-wrap wb-col-key">
                      <b>{entity.business_code}</b>
                      <div>{entity.label}</div>
                    </td>
                    <td>
                      <span className={'pill ' + (entity.status === 'active' ? 'ok' : 'off')}>
                        <span className="dot" />
                        {entity.status === 'active' ? '启用' : '停用'}
                      </span>
                    </td>
                    <td>{M.memberCount(kind, entity)}</td>
                    {kind === 'shift_profile' && <td>{entity.fields.cycle_days}</td>}
                    <td className="wb-col-actions">
                      <div className="rowact">
                        <Button
                          className="mini rc-icon-button"
                          icon="square-pen"
                          aria-label={'编辑 ' + entity.business_code}
                          disabled={disabled}
                          onClick={() => onOpen('update', entity.ref)}
                        />
                        <Button
                          className="mini danger"
                          icon="trash-2"
                          aria-label={'删除 ' + entity.business_code}
                          disabled={disabled}
                          reasonDisplay="tooltip"
                          reason={C.listBlocked(entity.write_context, kind, 'delete')}
                          onClick={() => onOpen('delete', entity.ref)}
                        >
                          删除
                        </Button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {!data.entities.length && (
            <EmptyState
              kind={scope.query || scope.status ? 'filtered' : 'empty'}
              title="当前范围没有记录"
              hint="可清除搜索和状态筛选后查看全部记录。"
              action={
                scope.query || scope.status ? (
                  <Button
                    disabled={disabled}
                    onClick={() => {
                      setSearch('');
                      filter({ query: '', status: '' });
                    }}
                  >
                    清除筛选
                  </Button>
                ) : undefined
              }
            />
          )}
          <Pager
            page={data.page}
            sizes={[20]}
            unit="条"
            label="列表"
            disabled={disabled || list.loading}
            onPage={(page) => setScope({ ...scope, page, snapshot_ref: list.result.meta.snapshot_ref })}
          />
        </>
      )}
    </>
  );
}
// 目录维护开新增窗直接消费宿主已读列表的 create_context，编辑/删除读该记录详情；写入依据的持有者留在窗内：
// editor.read 是草稿所依据的那次读取，窗内“刷新最新资料”读到的新资料发布给持有者，用户采用后成为新的 editor.read。
function ResourceCatalog({ kind, onClose, onCommitted }) {
  const api = APSResourceAPI.forNamespace('catalog');
  const [scope, setScope] = React.useState(initialScope),
    [editor, setEditor] = React.useState(null);
  const [busy, setBusy] = React.useState(false),
    [error, setError] = React.useState(null);
  const [lastReceipt, setLastReceipt] = React.useState(null);
  const lifecycle = useSubjectLifecycle(editor && editor.ref);
  const command = S.useCommand(api),
    generation = React.useRef(0),
    alive = React.useRef(true),
    root = React.useRef(null),
    errorRef = React.useRef(null),
    feedbackRef = React.useRef(null),
    formId = React.useId();
  const changesRef = React.useRef(new Map());
  const basis = useWriteBasis(command.ledger, editor && editor.read);
  const guardId = 'resource-catalog-' + formId;
  const reread = useGuardedRun({ intent: command, guardOwner: guardId, getSubject: () => editor && editor.ref });
  React.useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      generation.current++;
    };
  }, []);
  const done = command.phase === 'done';
  const locked = command.busy || command.refreshing || busy || reread.loading,
    editLocked = locked || command.unconfirmed || lifecycle.inactive,
    showList = !editor && !command.busy && !done;
  const base = editor && editor.ref ? editor.read.data : null;
  const context = editor && (editor.ref ? base.write_context : editor.read.data.create_context);
  const review = editor && !reread.loading && !basis.loadFailed && basis.current !== editor.read ? basis.current : null;
  const draftDirty = Boolean(editor && editor.action !== 'delete' && M.isDirty(kind, editor.draft, editor.baseline));
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty:
      Boolean(editor) &&
      lifecycle.guardDirty(draftDirty, { done, busy: command.busy, unconfirmed: command.unconfirmed }),
    message: M.names[kind] + '有尚未保存的填写内容或待核对提交。',
  });
  useFormErrorReveal({ error, scopeRef: root, feedbackRef: errorRef });
  useFormErrorReveal({ error: command.error, scopeRef: root, feedbackRef });
  const list = useQuery((signal) => api.list(kind, scope, signal), [kind, scope], { enabled: showList });
  React.useEffect(() => {
    const selector = done
      ? '.modal-f button:not(:disabled)'
      : 'input:not(:disabled):not([readonly]),select:not(:disabled)';
    const target = root.current && root.current.querySelector(selector);
    if (target) target.focus();
  }, [editor && editor.action, editor && editor.ref, done, showList]);
  // 成功回执总带记录编号和业务编号（新增时由同一事务的身份触发器登记），提交时冻结的 meta 带名称、状态与备注。
  React.useEffect(() => {
    if (!done) return;
    setLastReceipt(command.result);
    const { entity_ref: entityRef, business_code: businessCode } = command.result.data,
      meta = command.meta;
    changesRef.current.set(
      entityRef,
      meta.action === 'delete'
        ? { ref: entityRef, deleted: true }
        : {
            ref: entityRef,
            deleted: false,
            business_code: businessCode,
            label: meta.label,
            status: meta.status,
            fields: meta.fields,
          },
    );
  }, [command.phase, command.result]);
  async function open(action, ref = null) {
    if (locked || (!ref && !list.result)) return;
    const ticket = ++generation.current;
    setBusy(true);
    setError(null);
    try {
      const result = ref ? await api.detail(kind, ref) : list.result;
      const defaults = kind === 'shift_profile' && action !== 'delete' ? await api.calendarDefaults() : null;
      if (!alive.current || ticket !== generation.current) return;
      const draft = M.draft(ref ? result.data : null);
      setEditor({
        action,
        ref,
        read: result,
        defaultPeriods: defaults && defaults.data.periods,
        draft,
        baseline: draft,
        baselineVersion: 0,
      });
    } catch (problem) {
      if (alive.current && ticket === generation.current) setError(problem);
    } finally {
      if (alive.current && ticket === generation.current) setBusy(false);
    }
  }
  function finish() {
    const receipt = done ? command.result : lastReceipt;
    if (receipt) onCommitted(receipt, Array.from(changesRef.current.values()));
    else onClose();
  }
  function back(target) {
    if (locked) return;
    if (command.unconfirmed) command.abandon();
    else if (!command.reset()) return;
    setEditor(null);
    setError(null);
    if (target === 'close') finish();
    else setScope((current) => ({ ...current, page: 1, snapshot_ref: undefined }));
  }
  async function requestClose(target = 'close', options = {}) {
    if (locked) return;
    if (
      !(options.guardConfirmed && options.guardOwner === guardOwner) &&
      !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))
    )
      return;
    back(target);
  }
  function change(key, value) {
    setEditor((current) => ({ ...current, draft: { ...current.draft, [key]: value } }));
    setError(null);
    command.clearRejection();
  }
  async function reloadReview() {
    if (locked || lifecycle.retired) return;
    const ref = editor.ref;
    await reread.run(
      (signal) => {
        setError(null);
        return ref
          ? api.detail(kind, ref, signal)
          : api.list(kind, { ...scope, page: 1, snapshot_ref: undefined }, signal);
      },
      {
        onCommit: (read) => basis.publish(read),
        onError: (problem) => {
          if (ref && isEntityNotFound(problem)) lifecycle.retire();
          else basis.fail();
          setError(problem);
        },
      },
    );
  }
  function acceptReview() {
    if (!review || locked || lifecycle.inactive || !command.reset()) return;
    let notice = '';
    if (editor.ref) {
      const fresh = review.data;
      let nextDraft, freshDraft;
      if (editor.action === 'update') {
        const merged = M.reconcile(kind, editor.draft, editor.baseline, fresh);
        nextDraft = merged.draft;
        freshDraft = merged.baseline;
        notice = merged.notice;
      } else {
        freshDraft = M.draft(fresh);
        nextDraft = freshDraft;
      }
      setEditor((current) => ({
        ...current,
        read: review,
        draft: nextDraft,
        baseline: freshDraft,
        baselineVersion: current.baselineVersion + 1,
      }));
    } else {
      setEditor((current) => ({ ...current, read: review }));
    }
    setError(notice ? failure(notice) : null);
  }
  // 打开编辑器读到的详情或新增列表必带写入上下文和写票；能否发起新保存只看持有者：最近一次刷新失败、或这张票已被明确判过期都要先刷新。
  const tokenUnavailable = Boolean(editor && !basis.usable(context.write_token));
  const showRefresh =
    Boolean(editor) &&
    !done &&
    !command.busy &&
    !lifecycle.retired &&
    (reread.loading ||
      basis.loadFailed ||
      tokenUnavailable ||
      command.stale ||
      Boolean(command.error && !C.fieldErrors(command.error).length));
  const reason = editor
    ? lifecycle.retired
      ? '当前资料已删除或不存在，请关闭弹窗。'
      : review
        ? '请先核对最新资料。'
        : reread.loading || basis.loadFailed
          ? '最新资料尚未刷新成功，请再次刷新或取消关闭。'
          : tokenUnavailable
            ? WorkbenchTerms.outcomes.stale
            : editor.action === 'delete'
              ? C.blocked(context, kind, 'delete')
              : ''
    : '';
  async function submit(event) {
    event.preventDefault();
    if (command.unconfirmed || locked || done || !editor || lifecycle.inactive || reason) return;
    try {
      const input = editor.action === 'delete' ? {} : M.input(kind, editor.draft, base);
      const changeMeta =
        editor.action === 'delete'
          ? { action: 'delete' }
          : {
              action: editor.action,
              label: editor.draft.label.trim(),
              status: editor.draft.status,
              fields: { remark: editor.draft.remark.trim() || null },
            };
      setError(null);
      await command.submit(kind, editor.action, editor.ref, context, input, undefined, changeMeta);
    } catch (failure) {
      setError(failure);
    }
  }
  const title =
    (editor && !done ? { create: '新增', update: '编辑', delete: '删除' }[editor.action] : '维护') + M.names[kind];
  const markedPaths = editor && !done && editor.action !== 'delete' ? Editor.fieldPaths(editor.draft) : [];
  return (
    <div className="plana resource-catalog" data-resource-catalog={kind} ref={root}>
      <Modal
        title={title}
        icon={editor && editor.action === 'delete' ? 'trash-2' : kind === 'shift_profile' ? 'clock-3' : 'folder-open'}
        locked={locked}
        guardOwner={guardOwner}
        onClose={(options) => requestClose('close', options)}
        footer={
          <>
            <Button
              onClick={() => requestClose()}
              reason={locked ? '正在处理中，请稍候。' : ''}
              reasonDisplay="tooltip"
            >
              {lastReceipt || done ? '完成并返回' : '关闭'}
            </Button>
            {editor && !done && (
              <>
                <Button onClick={() => requestClose('list')} disabled={locked}>
                  返回列表
                </Button>
                <CommandAction
                  pending={command.unconfirmed}
                  busy={command.busy}
                  locked={locked}
                  onReplay={() => {
                    setError(null);
                    command.replay();
                  }}
                >
                  <Button
                    busy={command.busy}
                    type="submit"
                    form={formId}
                    className={'btn ' + (editor.action === 'delete' ? 'danger' : 'primary')}
                    icon={editor.action === 'delete' ? 'trash-2' : 'check'}
                    reason={reason}
                    reasonDisplay={reason === WorkbenchTerms.outcomes.stale ? 'tooltip' : 'inline'}
                    disabled={locked || lifecycle.inactive}
                  >
                    {editor.action === 'delete' ? '确认删除' : '保存'}
                  </Button>
                </CommandAction>
              </>
            )}
            {done && (
              <Button icon="folder-open" onClick={() => back('list')}>
                继续维护
              </Button>
            )}
          </>
        }
      >
        <div className="modal-b form scroll">
          {(busy || reread.loading) && <p role="status">正在读取资料…</p>}
          {showList && (
            <CatalogList kind={kind} list={list} scope={scope} setScope={setScope} onOpen={open} disabled={locked} />
          )}
          {editor && !done && (
            <form id={formId} onSubmit={submit} noValidate>
              <Editor
                kind={kind}
                editor={editor}
                base={base}
                error={error || command.error}
                disabled={editLocked}
                onChange={change}
                onValidationError={setError}
              />
            </form>
          )}
          <ErrorBox ref={errorRef} error={error} excludePaths={markedPaths} />
          <div ref={feedbackRef}>
            <Feedback command={command} excludePaths={markedPaths} />
          </div>
          {editor && !done && !command.busy && (showRefresh || (review && !lifecycle.retired)) && (
            <div className="rc-pattern">
              {showRefresh && (
                <Button icon="refresh-cw" disabled={locked || lifecycle.retired} onClick={reloadReview}>
                  {WorkbenchTerms.refresh_latest}
                </Button>
              )}
              {review && !lifecycle.retired && (
                <div className="match-note rc-note">
                  <p>最新资料已读取，已填写的内容保持不变。请核对后继续编辑。</p>
                  {editor.ref ? (
                    <Editor.Facts kind={kind} entity={review.data} />
                  ) : (
                    <p>当前共有 {review.data.page.total} 条记录。</p>
                  )}
                  <Button icon="check" disabled={locked || lifecycle.inactive} onClick={acceptReview}>
                    {WorkbenchTerms.accept_latest}
                  </Button>
                </div>
              )}
            </div>
          )}
        </div>
      </Modal>
    </div>
  );
}

export { ResourceCatalog };
export default ResourceCatalog;
