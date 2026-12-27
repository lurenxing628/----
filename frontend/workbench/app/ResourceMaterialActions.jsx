import { Button, CommandAction, ErrorBox, Icon, Issues, Modal } from './ResourceControls.jsx';
import { Feedback } from './ResourceForms.jsx';
import APSResourceMaterial from './ResourceMaterialContract.js';
import Preview from './ResourceMaterialPreview.jsx';
import APSResourceAPI from './resource-api.js';
import { failure } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import { useAsyncAction } from './shared/session/async-action.js';
import S from './shared/session/command-session.js';
import { useIssueSheet, useOneStepExport, usePublishedPreview } from './shared/session/preview-session.js';
import { useSnapshotTicket } from './shared/session/query.js';
import { useImportFlow } from './shared/session/useImportFlow.js';
import { ImportFilePicker, ImportFormatToggle, ImportTemplateRow } from './shared/ui/ImportDialogShell.jsx';
import { SavedResult } from './shared/ui/SavedResult.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';

const SNAPSHOT_KINDS = new Set(['material', 'op_type', 'machine', 'operator', 'supplier']);
const rejectedRows = (rows) => rows.filter((row) => row.errors.length > 0).map((row) => row.row);
const endsRetainedSource = (problem) => problem.status === 422 || problem.status === 409;
const rewordFailure = (problem, message) =>
  failure(message, {
    code: problem.code,
    status: problem.status,
    requestRef: problem.requestRef,
    fields: [],
  });
function mapPreviewError(problem, { mode, unconfirmed, source, sourceEnded, canPreflight, canReplaceFile }) {
  if (unconfirmed) {
    const expired409 = sourceEnded && problem.status === 409;
    return rewordFailure(problem, expired409 ? '本次预检已过期。' : '本次重新预检未完成。');
  }
  if (mode !== 'import') return problem;
  const unanswered = problem.status === null && problem.code === null;
  if (sourceEnded) {
    if (problem.status === 409) {
      return rewordFailure(
        problem,
        '预检结果已过期，数据没有改动。' + (canReplaceFile ? '请点「更换文件」重新选择文件后预检。' : ''),
      );
    }
    if (problem.status === 422) {
      return rewordFailure(
        problem,
        '去掉报错的行后没有可导入的有效行。' + (canReplaceFile ? '请改好文件后点「更换文件」重新选择。' : ''),
      );
    }
    if (unanswered) {
      return rewordFailure(
        problem,
        '本次重新预检未收到结果，上次剔除后的预检已过期。' +
          (canReplaceFile ? '请点「更换文件」重新选择文件后预检。' : ''),
      );
    }
    return canReplaceFile ? problem : rewordFailure(problem, '本次文件预检没有得到可用结果。');
  }
  if (source && source.kind === 'local' && problem.status === 409) {
    return rewordFailure(
      problem,
      '预检结果已过期，报错行未剔除。原文件仍在，' + (canPreflight ? '请点「重新预检」重新核对。' : ''),
    );
  }
  if (source && source.kind === 'retained' && unanswered) {
    return rewordFailure(
      problem,
      '重新预检没有收到结果，旧的预检结果已作废。' +
        (canPreflight ? '请确认软件仍在运行后点「重新预检」重试，或点「更换文件」重新选择。' : ''),
    );
  }
  if (!canPreflight) {
    return rewordFailure(problem, '本次文件预检没有得到可用结果。');
  }
  return problem;
}
const rowList = (rows) => rows.slice(0, 10).join('、') + (rows.length > 10 ? ' 等' : ' ') + '行';
// 剔过报错行以后写明剔掉了原文件的哪几行：行号最多列 10 个，其余只计数。
function prunedRows(removed) {
  return '已剔除第 ' + rowList(removed) + '，共 ' + WorkbenchFormat.number(removed.length, { digits: 0 }) + ' 行';
}
function ExportOptions({ selection, setSelection, refs, disabled, kind, scopeLabel }) {
  return (
    <fieldset style={{ border: 0, margin: 0, padding: 0 }} disabled={disabled}>
      <legend className="seclabel">导出范围</legend>
      {[
        ['filtered', '当前筛选结果', '当前搜索与状态筛选下的全部记录，不限当前页'],
        [
          'all',
          '全部' + scopeLabel,
          '忽略搜索与状态筛选，导出全部' + scopeLabel + (kind === 'op_type' ? '，保留当前工种类别' : ''),
        ],
        ['selected', '已选' + scopeLabel, refs.length + ' 条，含非当前页和当前筛选外的勾选记录'],
      ].map(([key, title, detail]) => (
        <label key={key} className="iorow">
          <input
            type="radio"
            name={kind + '-export-scope'}
            value={key}
            checked={selection === key}
            onChange={() => setSelection(key)}
          />
          <div>
            <div className="iotitle">{title}</div>
            <div className="iosub">{detail}</div>
          </div>
        </label>
      ))}
    </fieldset>
  );
}
// settlement：宿主（ResourceLive）对导入回执的写后读结算：确收后窗口留着，打开它的页面重读完才由宿主关窗；
// 重读进行中锁住全部关闭入口，读不到时窗内给「刷新保存结果」。导出与批量删除不经它。
function ResourceFileActionFlow({ mode, request, settlement, onClose, onCommitted, contract: M }) {
  const api = APSResourceAPI.forNamespace(M.kind + '_files');
  // 导出范围默认：有勾选就是已选，否则当前筛选；给了 ExportScope 的契约自己决定初值（日历用的是日期区间）。
  const [selection, setSelection] = React.useState(() =>
    M.exportScopeInitial === undefined ? (request.refs.length ? 'selected' : 'filtered') : M.exportScopeInitial,
  );
  const [error, setError] = React.useState(null),
    [acknowledged, setAcknowledged] = React.useState(false);
  // 导入来源单一生命周期（未选文件 + local / retained / ended 三态）：
  // - null：未选文件，没有可上传内容；
  // - { kind: 'local', file, format, name, size }：本机原件，普通重新预检整份上传，剔错失败仍留本机原件；
  // - { kind: 'retained', format, name, size, ref, expiresAt, removed }：服务端保留源（首次剔错成功后进入）；
  //   普通「重新预检」发 action='refresh' 原样重检剩余行（绝不自动删新报错行），点「剔除报错行后重新预检」才发 action='prune'。
  // - { kind: 'ended', name, size }：保留源剩零行（422）、409 过期或本地到期结束，只留「更换文件」。
  const [source, setSourceState] = React.useState(null);
  const sourceRef = React.useRef(null);
  function setSource(next) {
    sourceRef.current = next;
    setSourceState(next);
  }
  const [staleLocal, setStaleLocal] = React.useState(false);
  const command = S.useCommand(api),
    alive = React.useRef(true);
  const template = useAsyncAction();
  const guardId = 'resource-file-' + React.useId();
  // 导入与批量删除的确认送这份预检签出的确认票；确认被拒或重检被服务端明确否决时由预检会话撤下预检（规则见 preview-session.js），
  // 导入是文件型预检，重检任何失败都撤下旧预检。导出不经预检会话：一次点击走 useOneStepExport。
  const preview = usePublishedPreview({
    intent: command,
    guardOwner: guardId,
    getSubject: () => request,
    tokenOf: (value) => value.data.write_context.write_token,
    withdrawOnAnyFailure: mode === 'import',
  });
  const exporter = useOneStepExport();
  const sheet = useIssueSheet({
    onStale: (previewRef) => {
      const withdrew = preview.withdraw((value) => value.data.preview_ref === previewRef);
      const currentSource = sourceRef.current;
      const endedRetained = Boolean(
        currentSource && currentSource.kind === 'retained' && currentSource.ref === previewRef,
      );
      if (withdrew || endedRetained) setAcknowledged(false);
      if (endedRetained) {
        setError(null);
        preview.clearError();
        template.reset();
        command.clearRejection({ includeStale: true });
        setSource({ kind: 'ended', name: currentSource.name, size: currentSource.size });
      }
    },
  });
  const label = M.resourceLabel ? M.resourceLabel(request.scope.category) : M.label;
  const isExport = mode === 'export',
    done = command.phase === 'done';
  // 只有导入回执经宿主写后读结算（导出与批量删除不经它）：结算落定前完成状态只由 SavedResult 说；读回成功宿主当即关窗，
  // 把回执交回打开它的页面给提示，窗内不另出完成行。批量删除确收后回执窗留着，由窗内完成行说删了几条。
  const importSettlement = mode === 'import' ? settlement : null;
  const listKind = M.kind === 'operator_machine' ? 'operator' : SNAPSHOT_KINDS.has(M.kind) ? M.kind : null;
  const refreshSnapshot = React.useCallback(
    async (signal) => {
      const value = await api.list(listKind, { ...request.scope, page: 1, snapshot_ref: undefined }, signal);
      return value.meta.snapshot_ref;
    },
    [api, listKind, request],
  );
  const ticket = useSnapshotTicket(request.snapshot_ref, refreshSnapshot);
  const result = preview.value,
    data = result && result.data;
  const activeRead = preview.loading;
  const sourceEnded = mode === 'import' && Boolean(source && source.kind === 'ended');
  const retainedExpiresAt = mode === 'import' && source && source.kind === 'retained' ? source.expiresAt : null;
  const deadline = data ? data.expires_at : retainedExpiresAt;
  const controlsDisabled = command.busy || done || activeRead || template.busy || exporter.busy,
    editLocked = controlsDisabled || command.unconfirmed;
  // 清理当前预检会话与旧反馈（更换合规新文件、换导出范围共用）；未决命令原键由 clearRejection 保留。
  function clearSession() {
    preview.clear();
    sheet.reset();
    exporter.clearError();
    setAcknowledged(false);
    setStaleLocal(false);
    setError(null);
    template.reset();
    command.clearRejection({ includeStale: true });
  }
  const flow = useImportFlow({
    formats: ['xlsx', 'csv'],
    command,
    preview,
    expiresAt: deadline,
    dirty: mode === 'import' && Boolean(source && source.kind !== 'ended'),
    guardId,
    guardMessage:
      label +
      (isExport ? '导出' : mode === 'bulk' ? '删除' : '导入') +
      '还没有完成，离开会放弃已选文件、预检结果或未确认的提交。',
    unconfirmedMessage:
      '上次' + label + (mode === 'bulk' ? '删除' : '导入') + '尚未收到结果，可能已生效；离开后请先刷新列表核对。',
    extraErrors: [error, template.error, exporter.error, sheet.error],
    onCommitted,
    onClose,
    onCleanup: () => {
      exporter.cancel();
      sheet.reset();
      template.cancel();
    },
  });
  const { templateFormat, setTemplateFormat, replayExpired, guardOwner } = flow;
  async function runPreflight(targetJob, signal) {
    if (mode === 'import') {
      if (targetJob.retained) {
        return api.preview(
          M.paths.retained,
          { preview_ref: targetJob.retained.ref, action: targetJob.retained.action },
          signal,
        );
      }
      await M.validateFile(targetJob.file, targetJob.format);
      const body = new FormData();
      body.append('file', targetJob.file);
      body.append('format', targetJob.format);
      body.append('mode', 'upsert');
      if (M.kind === 'op_type') body.append('category', targetJob.category);
      return api.preview(M.paths[mode], body, signal);
    }
    return ticket.withFresh(
      (snap) =>
        api.preview(
          M.paths[mode],
          M.requestBody(mode, { ...request, snapshot_ref: snap }, targetJob.selection),
          signal,
        ),
      { isAlive: () => alive.current && !signal.aborted, signal },
    );
  }
  const expired = Boolean(data && flow.expired);
  const retainedExpired = Boolean(retainedExpiresAt && flow.expired);
  function endRetainedSource(cur) {
    preview.withdraw(() => true);
    preview.clearError();
    sheet.reset();
    setAcknowledged(false);
    template.reset();
    setSource({ kind: 'ended', name: cur.name, size: cur.size });
  }
  function endExpiredRetainedSource(cur) {
    command.clearRejection({ includeStale: true });
    endRetainedSource(cur);
    setError(failure('预检结果已过期，请点「更换文件」重新选择文件后预检。'));
  }
  function rejectExpiredRetained(cur) {
    flow.checkExpired();
    if (cur.kind === 'retained') {
      if (command.isUnconfirmed()) {
        preview.clearError();
        setError(failure('当前预检已过期。'));
      } else {
        endExpiredRetainedSource(cur);
      }
      return;
    }
    preview.withdraw(() => true);
    setAcknowledged(false);
    setStaleLocal(true);
    setError(failure('预检结果已过期，未剔除报错行。原文件仍在，请点「重新预检」重新核对。'));
  }
  React.useEffect(
    () => () => {
      alive.current = false;
    },
    [],
  );
  // 保留源按自身服务端 expiresAt 独立到期（即使 data 已被断连或确认 409 stale_write 撤下）：
  // 在途请求（activeRead）由请求代次裁定，结果未知的未决确认（command.unconfirmed）继续保留原键重放；
  // 若与到期同时结算的是刚到达的明确终拒（freshTerminal），结束来源但保留该次服务端终拒及其诊断。
  const seenCommandError = React.useRef(null);
  React.useEffect(() => {
    const terminalError = !command.unconfirmed ? command.error : null;
    const freshTerminal = terminalError !== null && seenCommandError.current !== terminalError;
    seenCommandError.current = terminalError;
    if (activeRead || command.unconfirmed || command.busy || done) return;
    const currentSource = sourceRef.current;
    if (!currentSource || currentSource.kind !== 'retained') return;
    const nowMs = Date.now();
    if (nowMs < Date.parse(currentSource.expiresAt)) return;
    if (freshTerminal) {
      endRetainedSource(currentSource);
    } else {
      endExpiredRetainedSource(currentSource);
    }
  }, [
    retainedExpired,
    activeRead,
    command.unconfirmed,
    command.busy,
    command.error,
    done,
    preview.withdraw,
    preview.clearError,
    sheet.reset,
  ]);
  // 确认被判过期：列表快照票多半也旧了，下一次预检先续读列表快照票。
  React.useEffect(() => {
    if (command.stale && listKind) ticket.markStale();
  }, [command.stale, listKind, ticket]);
  function close(detail) {
    return flow.requestClose(detail, { locked: settlement.loading });
  }
  function chooseFile(files) {
    const picked = flow.acceptFiles(files);
    if (!picked.accepted) {
      if (picked.error) setError(picked.error);
      return;
    }
    clearSession();
    setSource({
      kind: 'local',
      file: picked.file,
      format: picked.uploadFormat,
      name: picked.file.name,
      size: picked.file.size,
    });
  }
  // 发布一份新预检：local 剔错仅在成功回包后转为 retained（失败仍留 local 完整文件）；
  // retained 下普通重检发 action='refresh' 原样重检剩余行，剔错发 action='prune' 并累计已剔行号。
  async function publish(nextJob) {
    await preview.run(
      async (signal) => {
        setError(null);
        template.clear();
        setStaleLocal(false);
        sheet.reset();
        if (nextJob.retained) {
          const cur = sourceRef.current;
          if (Date.now() >= Date.parse(nextJob.retained.expiresAt)) {
            rejectExpiredRetained(cur);
            return undefined;
          }
        }
        return runPreflight(nextJob, signal);
      },
      {
        onCommit: (value) => {
          setError(null);
          setAcknowledged(false);
          template.reset();
          if (nextJob.retained) {
            const cur = sourceRef.current;
            const prevRemoved = cur.kind === 'retained' ? cur.removed : [];
            setSource({
              kind: 'retained',
              format: cur.format,
              name: cur.name,
              size: cur.size,
              ref: value.data.preview_ref,
              expiresAt: value.data.expires_at,
              removed:
                nextJob.retained.action === 'prune'
                  ? [...prevRemoved, ...nextJob.retained.removing].sort((a, b) => a - b)
                  : prevRemoved,
            });
          }
        },
        onError: (problem) => {
          setAcknowledged(false);
          if (nextJob.retained) {
            const cur = sourceRef.current;
            if (cur.kind !== 'retained') return;
            const pastDeadline = Date.now() >= Date.parse(cur.expiresAt);
            if (pastDeadline) flow.checkExpired();
            if (endsRetainedSource(problem) || (pastDeadline && !command.isUnconfirmed())) {
              setError(null);
              template.reset();
              command.clearRejection({ includeStale: true });
              setSource({ kind: 'ended', name: cur.name, size: cur.size });
            }
          }
        },
      },
    );
  }
  async function preflight() {
    if (!canPreflight) return;
    if (mode === 'import') {
      const currentSource = sourceRef.current;
      if (currentSource.kind === 'retained') {
        if (Date.now() >= Date.parse(currentSource.expiresAt)) {
          rejectExpiredRetained(currentSource);
          return;
        }
        await publish({
          retained: { ref: currentSource.ref, expiresAt: currentSource.expiresAt, action: 'refresh' },
        });
        return;
      }
      let category;
      if (M.category) {
        try {
          category = M.category(request);
        } catch (problem) {
          setError(problem);
          return;
        }
      }
      await publish({ file: currentSource.file, format: currentSource.format, category, retained: null });
      return;
    }
    await publish({ selection, retained: null });
  }
  function prune() {
    if (editLocked || !data || sourceEnded) return;
    return publish({
      retained: {
        ref: data.preview_ref,
        expiresAt: data.expires_at,
        action: 'prune',
        removing: rejectedRows(data.rows),
      },
    });
  }
  function exportFile() {
    if (controlsDisabled) return;
    // 点击时冻结范围与格式：在途改选不影响这一次导出。
    const job = { selection, format: templateFormat };
    setError(null);
    template.clear();
    return exporter.start({
      ticket: listKind === null ? null : ticket,
      attempt: async (snap, signal) => {
        const body = M.requestBody(
          'export',
          snap === null ? request : { ...request, snapshot_ref: snap },
          job.selection,
        );
        const approved = await api.preview(M.paths.export, body, signal);
        const file = await api.download(
          M.paths.download,
          { export_ref: approved.data.export_ref, format: job.format },
          signal,
        );
        return { download: file, count: approved.data.row_count };
      },
      save: (file) => M.saveDownload(file, job.format),
      onDone: onClose,
    });
  }
  // 整批不能提交时不出核对勾选：它只对将要写入的内容有意义。
  const needsAcknowledgement =
    data && data.can_confirm && (mode === 'bulk' || data.rows.some((row) => row.requires_confirmation));
  const canPreflight =
    !controlsDisabled &&
    (mode === 'bulk' || (mode === 'import' && Boolean(source) && !sourceEnded && !retainedExpired));
  const canReplaceFile = mode === 'import' && !editLocked;
  const canReplay = Boolean(command.unconfirmed) && !command.refreshing && !controlsDisabled;
  const staleReason =
    !expired || controlsDisabled ? '' : canPreflight ? '预检结果已过期，请重新预检。' : '预检结果已过期。';
  const confirmReason =
    command.unconfirmed || controlsDisabled || !data
      ? ''
      : !data.can_confirm
        ? canPreflight
          ? '存在未通过检查的行，请修正后重新预检。'
          : '存在未通过检查的行。'
        : expired
          ? staleReason
          : needsAcknowledgement && !acknowledged
            ? '请先核对并勾选确认项。'
            : '';
  function replayConfirm() {
    if (controlsDisabled || !command.unconfirmed) return;
    setError(null);
    template.clear();
    preview.clearError();
    return command.replay();
  }
  function confirm() {
    if (controlsDisabled || command.unconfirmed) return;
    if (confirmReason || !data || flow.checkExpired()) return;
    setError(null);
    template.clear();
    preview.clearError();
    command.submit(
      M.kind + (mode === 'import' ? '_import' : '_bulk'),
      'confirm',
      data.preview_ref,
      data.write_context,
      { preview_ref: data.preview_ref },
    );
  }
  function downloadTemplate() {
    if (editLocked) return;
    setError(null);
    return template.run(async (signal, isCurrent) => {
      const scope = { format: templateFormat };
      if (M.kind === 'op_type') scope.category = M.category(request);
      const response = await api.download(M.paths.template, scope, signal);
      if (!isCurrent()) return;
      return WorkbenchTerms.download_started(M.saveDownload(response, templateFormat));
    });
  }
  // 问题清单与剔错重检只对导入预检：有任何行不能提交（预检汇总 summary.rejected）才给下载；还剩能提交的行才给剔除。
  const rejectedCount = mode === 'import' && data ? data.summary.rejected : 0;
  const issues = rejectedCount > 0;
  const prunable = issues && rejectedCount < data.rows.length;
  const canDownloadSheet = issues && !sheet.busy && !controlsDisabled && !expired;
  const canPrune = prunable && !editLocked && !expired;
  const title = ({ import: '批量导入', export: '批量导出', bulk: '批量删除' }[mode] || '操作') + ' · ' + label;
  const scopePaths = isExport && M.ExportScope ? M.exportFieldPaths : [];
  const shownPreviewError = preview.error
    ? mapPreviewError(preview.error, {
        mode,
        unconfirmed: Boolean(command.unconfirmed),
        source,
        sourceEnded,
        canPreflight,
        canReplaceFile,
      })
    : null;
  const feedbackCommand =
    command.unconfirmed && command.error && !replayExpired && (!canReplay || !data)
      ? {
          ...command,
          error: rewordFailure(
            command.error,
            !canReplay
              ? '上次操作尚未收到结果，正在重新预检；请勿刷新页面，可点「取消」放弃，或等预检结束后重试并核对结果。'
              : '上次操作尚未收到结果，请点「重试并核对结果」（不会重复执行）；如仍无法连接，请确认软件仍在运行后再试。',
          ),
        }
      : !command.unconfirmed && sourceEnded && command.error && command.error.status === 409
        ? {
            ...command,
            error: rewordFailure(
              command.error,
              canReplaceFile ? '预检结果已过期。请点「更换文件」重新选择文件后预检。' : '预检结果已过期。',
            ),
          }
        : !command.unconfirmed && command.error && !canPreflight
          ? { ...command, error: rewordFailure(command.error, '本次确认未提交。') }
          : command;
  const deleted = done && mode === 'bulk';
  return (
    <div className={'plana rm-actions' + (data ? ' rm-wide' : '')}>
      <Modal
        title={title}
        icon={mode === 'bulk' ? 'trash-2' : isExport ? 'file-output' : 'file-input'}
        onClose={close}
        guardOwner={guardOwner}
        locked={command.busy || settlement.loading}
        footer={
          <>
            {deleted && <p role="status">{'已删除 ' + command.result.data.deleted_count + ' 条。'}</p>}
            <Button
              onClick={() => close()}
              disabled={settlement.loading}
              reason={command.busy ? '正在提交，请稍候。' : ''}
            >
              {done || template.notice ? '完成' : '取消'}
            </Button>
            {!isExport && !done && !command.busy && !sourceEnded && (
              <Button icon="check" onClick={preflight} busy={activeRead} disabled={!canPreflight}>
                {data ||
                preview.error ||
                sheet.error ||
                staleLocal ||
                (source && source.kind === 'retained') ||
                command.phase === 'rejected'
                  ? '重新预检'
                  : '开始预检'}
              </Button>
            )}
            {isExport && (
              <Button
                transfer="export"
                className="btn primary wb-action wb-primary"
                busy={exporter.busy}
                disabled={controlsDisabled}
                onClick={exportFile}
              >
                导出
              </Button>
            )}
            {!isExport && !done && !replayExpired && (
              <CommandAction
                pending={command.unconfirmed}
                busy={command.busy}
                locked={controlsDisabled}
                onReplay={replayConfirm}
              >
                {data && (
                  <Button
                    icon={mode === 'bulk' ? 'trash-2' : 'check'}
                    className={'btn ' + (mode === 'bulk' ? 'danger' : 'primary wb-action wb-primary')}
                    busy={command.busy}
                    disabled={controlsDisabled}
                    reason={confirmReason}
                    onClick={confirm}
                  >
                    {mode === 'bulk' ? '确认删除' : '确认导入'}
                  </Button>
                )}
              </CommandAction>
            )}
          </>
        }
      >
        <div className="modal-b scroll rm-body" ref={flow.scopeRef}>
          {!done && !command.busy && mode === 'import' && !data && (
            <div className="iopane on">
              <ImportFormatToggle value={templateFormat} onChange={setTemplateFormat} disabled={controlsDisabled} />
              <ImportTemplateRow
                title={label + '导入模板.' + templateFormat}
                subtitle={M.templateHint || '空白表头模板，不含示例物料'}
                disabled={editLocked}
                onDownload={downloadTemplate}
              />
              {source && source.kind === 'retained' && (
                <p role="status">
                  {prunedRows(source.removed) +
                    '。' +
                    (command.unconfirmed
                      ? canPreflight
                        ? '也可点「重新预检」按剔除后的内容重新核对。'
                        : '当前预检已过期。'
                      : canPreflight
                        ? '点「重新预检」按原文件其余的行重新核对，不会重新上传文件；要改用别的文件请点「更换文件」。'
                        : '')}
                </p>
              )}
              <ImportFilePicker
                fileName={source && source.name}
                subtitle={
                  source
                    ? sourceEnded
                      ? canReplaceFile
                        ? '当前预检已失效，请点「更换文件」重新选择文件'
                        : '当前预检已失效'
                      : source.kind === 'retained'
                        ? '已剔除报错的行'
                        : preview.error || sheet.error || staleLocal
                          ? '上次预检没有可用的结果'
                          : WorkbenchFormat.number(source.size, { digits: 0 }) +
                            ' 字节 · ' +
                            source.format.toUpperCase() +
                            ' · 单次导入最多 2,000 行'
                    : undefined
                }
                accept=".csv,.xlsx"
                ariaLabel={'选择' + label + '导入文件'}
                dropTitle="选择 CSV / XLSX 文件"
                dropSubtitle="支持 .xlsx / .csv，选文件后自动识别格式 · 单次导入最多 2,000 行"
                disabled={editLocked}
                onFiles={chooseFile}
              />
              <p className="iohint">
                {M.importHint || (
                  <>
                    按编号增量更新：编号已有的更新，没有的新增，文件以外的物料不会删除。空白格保持原值；要清除规格、单位或备注，请在格子里填“清除”。已被批次物料需求使用的物料不可修改或清除计量单位。
                  </>
                )}
              </p>
            </div>
          )}
          {!done && !command.busy && mode === 'import' && data && (
            <ImportFilePicker
              fileName={source.name}
              subtitle={
                source.format.toUpperCase() +
                ' · ' +
                data.rows.length +
                ' 行' +
                (source.kind === 'retained'
                  ? ' · ' + prunedRows(source.removed) + (canReplaceFile ? '，要找回请点「更换文件」重新上传' : '')
                  : '')
              }
              accept=".csv,.xlsx"
              ariaLabel={'选择' + label + '导入文件'}
              disabled={editLocked}
              onFiles={chooseFile}
            />
          )}
          {!done && !command.busy && isExport && (
            <div className="iopane on">
              {M.ExportScope ? (
                <M.ExportScope
                  value={selection}
                  onChange={(value) => {
                    clearSession();
                    setSelection(value);
                  }}
                  disabled={controlsDisabled}
                  refs={request.refs}
                  error={error || exporter.error}
                />
              ) : (
                <ExportOptions
                  selection={selection}
                  setSelection={(value) => {
                    clearSession();
                    setSelection(value);
                  }}
                  refs={request.refs}
                  disabled={controlsDisabled}
                  scopeLabel={M.scopeLabel || label}
                  kind={M.kind}
                />
              )}
              <ImportFormatToggle value={templateFormat} onChange={setTemplateFormat} disabled={controlsDisabled} />
            </div>
          )}
          {!done && mode === 'bulk' && (
            <p>
              本次勾选了 <b>{request.refs.length}</b> 条{label}，含非当前页和当前筛选外的勾选项。
            </p>
          )}
          {activeRead && (
            <p role="status">
              {command.unconfirmed ? '正在重新预检，上次提交结果仍待确认…' : '正在读取完整预检结果，尚未写入数据…'}
            </p>
          )}
          {exporter.busy && <p role="status">正在核对导出范围并读取文件…</p>}
          <div ref={flow.previewFeedbackRef}>
            <ErrorBox error={error || template.error} excludePaths={scopePaths} />
            <ErrorBox error={shownPreviewError} excludePaths={scopePaths} />
            <ErrorBox error={exporter.error} excludePaths={scopePaths} />
            <ErrorBox error={sheet.error} />
          </div>
          <Issues issues={result ? result.warnings : undefined} />
          {data && (
            <>
              <Preview data={data} mode={mode} contract={M} label={label} />
              <p className="iohint">本批整体确认；任意一行校验不通过，全部不写入。</p>
              {issues && !done && (
                <div className="tmpl-row">
                  <span className="tmpl-ico">
                    <Icon name="file-input" />
                  </span>
                  <div>
                    <div className="tmpl-t">有 {rejectedCount} 行没有通过检查</div>
                    <div className="tmpl-s">
                      {expired
                        ? canPreflight
                          ? '当前预检结果已过期，请点「重新预检」重新核对。'
                          : '当前预检结果已过期。'
                        : canDownloadSheet
                          ? '可以下载问题清单对照修改' +
                            (canPrune ? '，也可以去掉这些行、只按其余的行重新预检' : '') +
                            '。'
                          : '请核对未通过检查的行。'}
                    </div>
                  </div>
                  <Button
                    className="mini"
                    transfer="export"
                    busy={sheet.busy}
                    disabled={controlsDisabled}
                    reason={staleReason}
                    onClick={() => sheet.download(M.paths.errors, data.preview_ref)}
                  >
                    下载问题清单
                  </Button>
                  {prunable && (
                    <Button className="mini" icon="check" disabled={editLocked} reason={staleReason} onClick={prune}>
                      剔除报错行后重新预检
                    </Button>
                  )}
                </div>
              )}
              {needsAcknowledgement && !done && (
                <label className="rm-check">
                  <input
                    type="checkbox"
                    checked={acknowledged}
                    disabled={editLocked || expired}
                    onChange={(event) => setAcknowledged(event.target.checked)}
                  />
                  <span>
                    {mode === 'bulk' ? '已核对完整删除范围及明细，确认删除这些' + label + '。' : M.acknowledgeHint}
                  </span>
                </label>
              )}
            </>
          )}
          {sheet.name && <p role="status">{WorkbenchTerms.download_started(sheet.name)}</p>}
          {template.busy && <p role="status">正在读取下载文件…</p>}
          {template.notice && <p role="status">{template.notice}</p>}
          {deleted ? (
            <Issues issues={command.result.warnings} />
          ) : (
            !isExport && (
              <div ref={flow.commandFeedbackRef}>
                <Feedback command={feedbackCommand} settlement={importSettlement} />
              </div>
            )
          )}
          {done && importSettlement && <SavedResult settlement={importSettlement} subject="当前页面" />}
        </div>
      </Modal>
    </div>
  );
}
function ResourceMaterialActions(props) {
  return <ResourceFileActionFlow {...props} contract={APSResourceMaterial} />;
}

export { ResourceMaterialActions, ResourceFileActionFlow };
export default ResourceMaterialActions;
