import React from './shared/runtime/react.js';
import A from './SystemMaintenanceAPI.js';
import C from './SystemMaintenanceControls.jsx';
import WorkbenchGuards from './WorkbenchGuards.js';
import { Modal } from './ResourceControls.jsx';
import { fieldErrors, fieldMessages, stale } from './resource-contract.js';
import { useQuery } from './shared/session/query.js';
import { useWriteBasis } from './shared/session/write-basis.js';
import { useGuardedRun } from './shared/session/preview-session.js';
import { failure, sameFieldValue, reconcileDraft, reconcileNotice } from './shared/contract/kit.js';

const fieldKind = field => field.switch ? 'exact' : 'number';
const sameConfig = (a, b) => A.fields.every(field => sameFieldValue(fieldKind(field), a[field.key], b[field.key]));

function SystemMaintenanceConfig({ revision, command, active, tab, ...preferences }) {
  const [draft, setDraft] = React.useState(null), [validated, setValidated] = React.useState(false);
  const [base, setBase] = React.useState(null), [replace, setReplace] = React.useState(false), [mergeError, setMergeError] = React.useState(null);
  const mounted = React.useRef(true);
  React.useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const request = useQuery(signal => A.read('config', {}, signal), [revision], { enabled: active }), incoming = request.result && request.result.data;
  // 配置读取持有写入依据：保存送出的票被明确判过期后，「确认结果」只清本次反馈，重新读到八项配置才恢复保存资格。
  const basis = useWriteBasis(command.ledger, request.result);
  const validation = A.normalize(draft || {}), changed = Boolean(base && draft && !sameConfig(draft, base.values));
  const onConfigTab = tab === 'config';
  const configBusy = Boolean(command.busy && command.intent && command.intent.action === 'config');
  const configRefreshing = command.configRefreshing;
  const refreshing = request.loading || configRefreshing;
  const configError = command.intent && command.intent.action === 'config' ? command.error : null;
  const baseRejected = Boolean(base) && !basis.usable(base.write_context.write_token);
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    dirty: Boolean(changed || configBusy || configRefreshing || command.configUnconfirmed),
    message: configBusy
      ? '配置正在保存中，结果尚未确认；离开将放弃本次保存核对，确认离开吗？'
      : command.configUnconfirmed
        ? '上次配置保存结果尚未确认，离开前请先核对当前配置。'
        : '系统自动维护配置存在未保存修改，确认离开当前页面吗？'
  });
  React.useEffect(() => {
    if (!onConfigTab && !command.busy && !configRefreshing) {
      if (command.configUnconfirmed) command.abandonConfig();
      if (base) { setDraft({ ...base.values }); setValidated(false); setReplace(false); setMergeError(null); }
    }
  }, [onConfigTab, base, command.configUnconfirmed, command.busy, configRefreshing]);
  React.useEffect(() => {
    if (!incoming) return;
    // A receipt or revision alone cannot settle a draft; all eight read-back values must match.
    const matchesDraft = Boolean(draft && sameConfig(draft, incoming.values));
    const matchesBase = Boolean(base && sameConfig(base.values, incoming.values));
    // 新读到的配置晚于已有的过期拒绝，接纳它之后那条过期反馈就不再成立。
    if (!changed || matchesDraft) {
      setBase(incoming); setDraft({ ...incoming.values }); setValidated(false); setMergeError(null);
      if (stale(configError)) command.clearConfigRejection();
    } else if (matchesBase) {
      setBase(incoming); setMergeError(null);
      if (stale(configError)) command.clearConfigRejection();
    }
  }, [incoming]);
  // 保存被拒时后端把出错的那一项报在设置键名上；记下被拒时的草稿，草稿没再改就标在那一行，改了任何一项交给下次保存再判。
  const [rejectedDraft, setRejectedDraft] = React.useState(null);
  React.useEffect(() => { setRejectedDraft(configError ? draft : null); }, [configError]);
  const rejected = rejectedDraft !== null && rejectedDraft === draft ? fieldErrors(configError) : [];
  const remoteChanged = Boolean(incoming && base && !sameConfig(base.values, incoming.values));
  const needsMerge = Boolean(remoteChanged && changed && !sameConfig(draft, incoming.values));
  const ready = Boolean(incoming && base && !needsMerge);
  const reason = command.locked ? command.lockedReason
    : baseRejected ? '维护配置已变化，请先刷新最新配置并合并核对后再保存。'
    : needsMerge ? '已读到新的配置数据，请先采用最新配置并合并草稿后再保存。'
    : !ready ? '请先点「刷新配置」读取正式配置。' : '';
  const editLocked = !!reason || configRefreshing || command.configUnconfirmed;
  const configActionBusy = () => command.isConfigBusy() || command.busy || configRefreshing;
  // 刷新配置走受守卫的读取：有未决保存时由守卫确认一次离开，刷新锁与保存、重放、「确认结果」共用，读到才放弃那次保存的原键；
  // 读取失败由 request.error 显示，草稿、原键与重放入口都留着。保留草稿时新读取交给上面的八项对账；放弃草稿才整份替换。
  const reread = useGuardedRun({ intent: command.configSession, guardOwner, getSubject: () => 'system-config' });
  function replaceDraft(res) {
    command.clearConfigRejection();
    setBase(res.data); setDraft({ ...res.data.values }); setValidated(false);
  }
  async function refreshConfig({ discardDraft }) {
    setMergeError(null);
    await reread.run(() => request.reloadAndWait(), discardDraft ? { onCommit: replaceDraft } : {});
  }
  // 放弃草稿：有未决保存时，放弃它的确认就是守卫那一次，直接刷新；没有未决时先开放弃窗确认丢弃修改。
  const requestDiscard = () => command.configUnconfirmed ? refreshConfig({ discardDraft: true }) : setReplace(true);
  async function acceptIncoming() {
    if (!incoming || !base || configActionBusy()) return;
    if (command.configUnconfirmed) {
      if (!await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
      if (!mounted.current || configActionBusy()) return;
      command.abandonConfig();
    } else command.clearConfigRejection();
    const specs = A.fields.map(field => ({ key: field.key, label: field.label, kind: fieldKind(field) }));
    const merged = reconcileDraft(draft, base.values, incoming.values, specs);
    const notice = reconcileNotice(merged);
    setBase(incoming);
    setDraft(merged.draft);
    setValidated(false);
    setMergeError(notice ? failure(notice) : null);
  }
  function updateField(key, nextValue) {
    setMergeError(null);
    setDraft({ ...draft, [key]: nextValue });
  }
  return <div className="sm-configuration sm-configuration-full">
    <C.Preferences {...preferences} />
    <section className="sm-section sm-maintenance-config"><div className="sm-section-head"><h3>本机自动维护配置</h3><C.Button icon="refresh-cw" aria-label="刷新配置" busy={refreshing} disabled={command.busy || configRefreshing}
      onClick={() => refreshConfig({ discardDraft: !changed })} /></div>
      <C.ErrorBox error={request.error} /><C.ErrorBox error={mergeError} />{refreshing && <p className="sm-note" role="status">正在读取八项维护配置…</p>}
      {baseRejected && ready && <div className="sm-notice" role="status">当前维护配置数据已过期，请刷新最新配置以保留您的修改并核对差异。
        <div className="sm-actions"><C.Button icon="refresh-cw" busy={refreshing} disabled={command.busy || configRefreshing} onClick={() => refreshConfig({ discardDraft: false })}>刷新最新配置（保留草稿）</C.Button></div></div>}
      {command.configUnconfirmed && changed && !baseRejected && !needsMerge && <div className="sm-notice" role="status">上次配置保存结果尚未确认；可刷新最新配置（保留草稿）核对差异，或放弃草稿并刷新。
        <div className="sm-actions"><C.Button icon="refresh-cw" busy={refreshing} disabled={command.busy || configRefreshing} onClick={() => refreshConfig({ discardDraft: false })}>刷新最新配置（保留草稿）</C.Button>
          <C.Button icon="rotate-ccw" disabled={command.busy || configRefreshing} onClick={requestDiscard}>放弃草稿</C.Button></div></div>}
      {needsMerge && <div className="sm-notice" role="status">已读到新的配置数据，你填的内容没有被覆盖。采用后将按项合并：未改项更新为最新配置，已改项保留，双方同时改动项按最新配置对齐并提示。
        <details><summary>最新已存配置</summary>{A.fields.map(field => <p key={field.key}>{field.label}：{field.switch ? (incoming.values[field.key] === 'yes' ? '已开启' : '已关闭') : String(incoming.values[field.key])}</p>)}</details>
        <div className="sm-actions"><C.Button icon="check" disabled={command.busy || configRefreshing} onClick={acceptIncoming}>采用最新配置并合并草稿</C.Button>
          <C.Button icon="rotate-ccw" disabled={command.busy || configRefreshing} onClick={requestDiscard}>放弃草稿</C.Button></div></div>}
      {draft && base && <form className="sm-config-form" noValidate onSubmit={event => { event.preventDefault(); setValidated(true);
        if (command.configUnconfirmed && !command.configReplayLocked && !configRefreshing) { command.replayConfig(); return; }
        if (validation.valid && !reason && !configRefreshing) command.execute('config', base.write_context.write_token, validation.values);
      }}><div className="sm-config-groups">{[['backup', '备份规则'], ['logs', '操作日志规则']].map(([group, label]) => <fieldset className="sm-config-group" key={group}><legend>{label}</legend>
        {A.fields.filter(field => field.group === group).map(field => { const problem = validated && validation.errors[field.key] || fieldMessages(rejected, field.key).join(' ');
          return <div className="sm-config-row sm-config-row-wide" key={field.key}>
          <label htmlFor={'sm-maintenance-' + field.key}>{field.label}</label><div>
            {field.switch ? <label className="sm-draft-checkbox"><input id={'sm-maintenance-' + field.key} type="checkbox" checked={draft[field.key] === 'yes'} disabled={editLocked} aria-invalid={!!problem}
              aria-describedby={'sm-maintenance-help-' + field.key} onChange={event => updateField(field.key, event.target.checked ? 'yes' : 'no')} /><span>开启</span><span className="sm-switch-state">{draft[field.key] === 'yes' ? '当前：已开启' : '当前：已关闭'}</span></label> : <div className="sm-number">
              <input id={'sm-maintenance-' + field.key} type="number" step={1} value={draft[field.key]} disabled={editLocked} aria-invalid={!!problem}
                aria-describedby={'sm-maintenance-help-' + field.key} onChange={event => updateField(field.key, event.target.value)} /><span>{field.unit}</span></div>}
            <small id={'sm-maintenance-help-' + field.key} className={problem ? 'sm-error' : 'sm-meta'}>{problem || (field.switch ? '正式配置' : '填写整数，单位：' + field.unit)}</small>
            {base.defaulted_fields.includes(field.key) ? <small className="sm-meta">默认值，尚未保存</small> : <small className="sm-meta">已存值：{field.switch ? base.values[field.key] === 'yes' ? '已开启' : '已关闭' : base.values[field.key]}</small>}
          </div>
        </div>; })}
      </fieldset>)}</div>
        <div className="sm-form-footer"><span className="sm-meta">{changed ? '有未保存修改' : base.defaulted_fields.length ? '含默认项，还需核对后保存' : '当前值已读取'}</span><div className="sm-actions">
          <C.Button icon="rotate-ccw" disabled={command.configUnconfirmed ? (command.busy || configRefreshing) : (!!reason || configRefreshing || !changed)} onClick={requestDiscard}>放弃草稿</C.Button><C.Button icon="save" type="submit" className="btn primary" disabled={command.configUnconfirmed ? (command.busy || command.configReplayLocked || configRefreshing) : (!!reason || configRefreshing)} reason={command.configUnconfirmed ? command.configReplayReason : reason}>保存维护配置</C.Button>
        </div></div>{validated && !validation.valid && <p className="sm-error" role="alert">有几项填得不对，配置没有保存。请修正标红的项。</p>}
      </form>}
      <details className="sm-rules sm-config-help"><summary>生效范围与自动维护规则</summary>
        <p>软件正常运行时，打开工作台页面或操作数据会按间隔检查备份和清理；静态文件和健康检查不会触发维护。没有后台定时任务，不保证在指定时刻执行；正常退出时的备份另行执行，也受自动备份开关控制。</p>
        <p>日志清理只清操作记录，不清除运行文件日志。备份失败时会跳过本轮备份清理，保底规则不会删掉全部近期副本。</p></details>
    </section>
    {replace && <Modal title="放弃当前草稿并刷新？" icon="history" locked={command.busy || configRefreshing} onClose={() => setReplace(false)}
      footer={<><C.Button disabled={command.busy || configRefreshing} onClick={() => setReplace(false)}>保留草稿</C.Button><C.Button icon="refresh-cw" disabled={command.busy || configRefreshing} onClick={() => { setReplace(false); refreshConfig({ discardDraft: true }); }}>放弃并刷新</C.Button></>}><div className="modal-b form"><p>未保存修改将被丢弃。</p></div></Modal>}
  </div>;
}

export { SystemMaintenanceConfig };
export default SystemMaintenanceConfig;
