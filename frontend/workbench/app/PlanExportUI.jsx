import React from './shared/runtime/react.js';
import { Button, Modal, ErrorBox } from './ResourceControls.jsx';
import M from './PlanGanttModel.js';
import APSPlanAPI from './PlanAPI.js';
import APSWorkbenchTransport from './shared/network/transport.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { PlanSegmentUI } from './PlanGantt.jsx';

// taskFacts 是宿主按当前结果 result 已准备好的任务事实（PlanGanttModel.prepareTasks），搜索匹配条数直接复用；只有补齐工序或数据过期
// 重新核对拿到新结果对象（fresh）时才按新对象准备。
function PlanExportUI({ result, taskFacts, query, disabled }) {
  const [format, setFormat] = React.useState(null),
    [busy, setBusy] = React.useState(false),
    [error, setError] = React.useState(null),
    [notice, setNotice] = React.useState('');
  const [fresh, setFresh] = React.useState(null),
    [refreshNotice, setRefreshNotice] = React.useState('');
  const [staleSnapshot, setStaleSnapshot] = React.useState(null);
  const active = React.useRef(null);
  React.useEffect(
    () => () => {
      if (active.current) {
        active.current.abort();
        active.current = null;
      }
    },
    [result],
  );
  const ownedFresh = fresh && fresh.base === result ? fresh.value : null;
  const current = ownedFresh || result;
  const currentSnapshot = current ? current.meta.snapshot_ref : null;
  const reason = disabled || !current ? '先读取所选计划，才能导出当前内容。' : '';
  const stale = Boolean(currentSnapshot && staleSnapshot === currentSnapshot);
  const incompleteMatch = Boolean(query.trim() && current && current.data.tasks_complete === false);
  const shouldCompleteTasks = Boolean(
    format && query.trim() && current && current.data.tasks_complete === false && !stale && !error,
  );
  const downloadBlocked = stale || incompleteMatch;
  const downloadReason = stale
    ? '计划数据已更新，请先重新核对导出条数。'
    : incompleteMatch
      ? busy
        ? '正在核对搜索匹配的工序条数，请稍候。'
        : '尚未核对完搜索匹配的工序条数，请先重新核对最新计划。'
      : '';
  React.useEffect(() => {
    if (!shouldCompleteTasks || active.current) return undefined;
    const base = result,
      target = current;
    const controller = new AbortController();
    active.current = controller;
    const wsScope = {};
    if (target.data.scope.range_start !== null) {
      wsScope.range_start = target.data.scope.range_start;
      wsScope.range_end = target.data.scope.range_end;
    }
    setBusy(true);
    APSPlanAPI.completeTasks(target, wsScope, controller.signal)
      .then(
        (completed) => {
          if (!controller.signal.aborted && active.current === controller) {
            setFresh({ base, value: completed });
            setError(null);
          }
        },
        (err) => {
          if (!controller.signal.aborted && active.current === controller && err.name !== 'AbortError') {
            if (err.code === 'snapshot_stale') setStaleSnapshot(target.meta.snapshot_ref);
            setError(err);
          }
        },
      )
      .finally(() => {
        if (active.current === controller) {
          active.current = null;
          setBusy(false);
        }
      });
    return () => {
      controller.abort();
      if (active.current === controller) {
        active.current = null;
        setBusy(false);
      }
    };
  }, [shouldCompleteTasks, current, result]);
  // 搜索匹配条数只在导出窗开着、有搜索词且工序已核对完整时才算；这期间任务事实按当前结果只准备一次（宿主结果直接复用 taskFacts）。
  // 导出格式只决定窗口开没开、不影响条数，切换 CSV / XLSX 不重新准备也不重新匹配。
  const counting = Boolean(format && current && query.trim() && !incompleteMatch);
  const prepared = React.useMemo(
    () => (!counting ? null : current === result ? taskFacts : M.prepareTasks(current.data)),
    [counting, current, result, taskFacts],
  );
  const matchedCount = React.useMemo(() => (prepared ? M.matching(prepared, query).length : 0), [prepared, query]);
  function cancel() {
    if (active.current) active.current.abort();
    active.current = null;
    setBusy(false);
    setFormat(null);
    setRefreshNotice('');
  }
  async function refreshLocal(target, base, controller) {
    setRefreshNotice('计划数据已更新，正在按最新计划重新核对导出条数…');
    const wsScope = {};
    if (target.data.scope.range_start !== null) {
      wsScope.range_start = target.data.scope.range_start;
      wsScope.range_end = target.data.scope.range_end;
    }
    try {
      const updated = await APSPlanAPI.workspace(target.data.plan.plan_ref, wsScope, controller.signal, {
        includeAllTasks: Boolean(query.trim()),
      });
      if (controller.signal.aborted || active.current !== controller) return;
      setFresh({ base, value: updated });
      setStaleSnapshot(null);
      setError(null);
      setRefreshNotice('计划数据已更新，已按最新计划重新核对导出条数，请确认后再次下载。');
    } catch (refreshFailure) {
      if (!controller.signal.aborted && active.current === controller && refreshFailure.name !== 'AbortError') {
        setRefreshNotice('');
        setError(refreshFailure);
      }
    }
  }
  async function recheck() {
    if (busy || !current) return;
    const base = result,
      controller = new AbortController();
    active.current = controller;
    setBusy(true);
    setError(null);
    try {
      await refreshLocal(current, base, controller);
    } finally {
      if (active.current === controller) {
        active.current = null;
        setBusy(false);
      }
    }
  }
  async function download() {
    if (busy || reason || downloadBlocked) return;
    const base = result,
      controller = new AbortController();
    active.current = controller;
    setBusy(true);
    setError(null);
    setNotice('');
    setRefreshNotice('');
    try {
      const scope = { format, snapshot_ref: current.meta.snapshot_ref };
      if (current.data.scope.range_start !== null) {
        scope.range_start = current.data.scope.range_start;
        scope.range_end = current.data.scope.range_end;
      }
      // APSPlanAPI.export 校验导出范围与下载文件名（PlanContract.exportScope / download）。
      const output = await APSPlanAPI.export(current.data.plan.plan_ref, scope, controller.signal);
      if (controller.signal.aborted || active.current !== controller) return;
      APSWorkbenchTransport.saveBlob(output.filename, output.blob);
      setNotice(WorkbenchTerms.download_started(output.filename));
      setFormat(null);
    } catch (failure) {
      if (controller.signal.aborted || active.current !== controller || failure.name === 'AbortError') return;
      if (failure.code === 'snapshot_stale') {
        setStaleSnapshot(current.meta.snapshot_ref);
        await refreshLocal(current, base, controller);
      } else {
        setError(failure);
      }
    } finally {
      if (active.current === controller) {
        active.current = null;
        setBusy(false);
      }
    }
  }
  return (
    <>
      <Button
        transfer="export"
        reason={reason}
        busy={busy}
        onClick={() => {
          setFormat('csv');
          setNotice('');
          setRefreshNotice('');
          if (!stale) setError(null);
        }}
      >
        导出
      </Button>
      {notice && (
        <span role="status" className="plan-muted">
          {notice}
        </span>
      )}
      {format && current && (
        <Modal
          title="导出计划"
          icon="download"
          onClose={cancel}
          footer={
            <>
              <Button onClick={cancel}>{busy ? '取消导出' : '取消'}</Button>
              {(stale || incompleteMatch) && (
                <Button icon="refresh-cw" busy={busy} onClick={recheck}>
                  重新核对最新计划
                </Button>
              )}
              <Button
                transfer="export"
                className="btn primary"
                busy={busy}
                disabled={downloadBlocked}
                reason={downloadReason}
                onClick={download}
              >
                下载 {format.toUpperCase()}
              </Button>
            </>
          }
        >
          <div className="modal-b plan-export-summary">
            <PlanSegmentUI
              value={format}
              options={[
                ['csv', 'CSV'],
                ['xlsx', 'XLSX'],
              ]}
              label="计划导出格式"
              disabled={busy || stale}
              onChange={setFormat}
            />
            <p>
              <strong>{current.data.plan.display_name}</strong>
            </p>
            <p>{M.scopeCaption(current.data)}</p>
            <p>共 {current.data.task_count} 道工序安排，按当前读取的计划内容导出。</p>
            {query.trim() &&
              (incompleteMatch ? (
                busy ? (
                  <p role="status">正在核对搜索“{query}”匹配的工序条数…</p>
                ) : (
                  <p className="plan-danger">
                    尚未核对完搜索“{query}”匹配的工序条数，请点「重新核对最新计划」后再导出。
                  </p>
                )
              ) : (
                <p className="plan-danger">
                  搜索“{query}”找到 {matchedCount} 道安排；本次导出包含所选时间范围的全部 {current.data.task_count}{' '}
                  道安排。
                </p>
              ))}
            {refreshNotice && <p role="status">{refreshNotice}</p>}
            <ErrorBox error={error} />
          </div>
        </Modal>
      )}
    </>
  );
}
export { PlanExportUI };
export default PlanExportUI;
