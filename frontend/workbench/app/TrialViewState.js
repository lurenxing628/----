import React from './shared/runtime/react.js';
import TrialControls from './TrialControls.jsx';
import { object, failure, isSearchText } from './shared/contract/kit.js';

const PREFIX = 'aps_workbench_trial_view_v1:',
  EVENT = 'aps-workbench-trial-view-changed';
const fields = ['mode', 'baseline', 'only_changed', 'query', 'result_tab'];
const tabs = ['delivery', 'capacity', 'preparation', 'history', 'adoptions', 'issues', 'tasks', 'unplanned'];
const exact = (value, keys) =>
  object(value) &&
  Object.keys(value).length === keys.length &&
  keys.every((key) => Object.prototype.hasOwnProperty.call(value, key));
// 偏好按打开的草稿或方案各存一份：试调读取结果自带它的编号。
const identity = (data) =>
  data.scenario_ref === undefined
    ? { kind: 'draft', ref: data.draft_ref }
    : { kind: 'scenario', ref: data.scenario_ref };
const key = (target) => PREFIX + target.kind + ':' + target.ref;
function preferences(value) {
  if (
    !exact(value, fields) ||
    !['machine', 'operator', 'batch'].includes(value.mode) ||
    typeof value.baseline !== 'boolean' ||
    typeof value.only_changed !== 'boolean' ||
    !isSearchText(value.query) ||
    !tabs.includes(value.result_tab)
  ) {
    throw failure('试调查看偏好的项或格式无效，原记录没有被覆盖。', { code: 'invalid_preferences' });
  }
  return value;
}
function defaults(data) {
  const scope = data.scope;
  return {
    mode: scope.resource_type || 'machine',
    baseline: true,
    only_changed: false,
    query: scope.query === undefined ? '' : scope.query,
    result_tab: 'delivery',
  };
}
function readByKey(target, name) {
  let raw;
  try {
    raw = window.localStorage.getItem(name);
  } catch (_) {
    throw failure('本机试调查看偏好读取失败。', { code: 'read_unavailable' });
  }
  if (raw === null) return null;
  const corrupt = () => failure('本机试调查看偏好损坏，原记录未覆盖。', { code: 'corrupt_preferences' });
  if (raw.length > 2048) throw corrupt();
  let value;
  try {
    value = JSON.parse(raw);
  } catch (_) {
    throw corrupt();
  }
  if (
    !exact(value, ['schema_version', 'kind', 'ref', 'preferences']) ||
    value.schema_version !== 1 ||
    value.kind !== target.kind ||
    value.ref !== target.ref
  ) {
    throw failure('本机试调查看偏好的版本或所属记录不一致，没有恢复其他记录。', { code: 'invalid_identity' });
  }
  return preferences(value.preferences);
}
const unsavedError = () => failure('本次查看偏好尚未保存，本页选择已保留。', { code: 'write_unavailable' });
// 写前读一次最新存储再合并：本机存储另一页签可能刚写过。补丁只来自甘特与结果页签的固定项（分组、两个勾选、
// 限长的搜索框和结果页签），不再校验；读回的存储照常经 preferences 准入。
function writeByKey(target, name, initial, patch) {
  const value = { ...(readByKey(target, name) || initial), ...patch };
  try {
    window.localStorage.setItem(
      name,
      JSON.stringify({ schema_version: 1, kind: target.kind, ref: target.ref, preferences: value }),
    );
  } catch (_) {
    throw unsavedError();
  }
  return value;
}
function clearByKey(name) {
  try {
    window.localStorage.removeItem(name);
  } catch (_) {
    throw failure('查看偏好清除失败，请重试。', { code: 'clear_unavailable' });
  }
}
function useView(data, onReset) {
  const target = identity(data),
    name = key(target),
    initial = defaults(data),
    signature = JSON.stringify(initial);
  const pending = React.useRef({ name, patch: {} }),
    active = React.useRef(name);
  active.current = name;
  const onResetRef = React.useRef(onReset);
  onResetRef.current = onReset;
  if (pending.current.name !== name) pending.current = { name, patch: {} };
  function loaded(fallbackBase = initial) {
    try {
      return { name, base: readByKey(target, name) || initial, error: null };
    } catch (error) {
      return { name, base: fallbackBase, error };
    }
  }
  const [state, setState] = React.useState(() => loaded());
  const mountedKey = React.useRef({ name, signature });
  const current = state.name === name ? state : loaded();
  const hasPending = Object.keys(pending.current.patch).length > 0;
  const currentValue = hasPending ? { ...current.base, ...pending.current.patch } : current.base;
  const notify = (value, isReset) =>
    window.dispatchEvent(new CustomEvent(EVENT, { detail: { key: name, value, reset: isReset, source: pending } }));
  function change(patch) {
    if (active.current !== name) return false;
    const merged = { ...pending.current.patch, ...patch };
    pending.current.patch = merged;
    try {
      const saved = writeByKey(target, name, initial, merged);
      pending.current.patch = {};
      setState({ name, base: saved, error: null });
      notify(saved, false);
      return true;
    } catch (error) {
      setState((previous) => ({ name, base: previous.name === name ? previous.base : current.base, error }));
      return false;
    }
  }
  function reload() {
    if (active.current !== name) return;
    if (Object.keys(pending.current.patch).length) change({});
    else setState((previous) => loaded(previous.name === name ? previous.base : initial));
  }
  function reset() {
    if (active.current !== name) return false;
    try {
      clearByKey(name);
    } catch (error) {
      setState((previous) => ({ name, base: previous.name === name ? previous.base : current.base, error }));
      return false;
    }
    pending.current.patch = {};
    setState({ name, base: initial, error: null });
    notify(initial, true);
    if (onResetRef.current) onResetRef.current();
    return true;
  }
  React.useEffect(() => {
    function applyBase(nextBase, nextError) {
      setState((previous) => {
        const prevBase = previous.name === name ? previous.base : initial;
        const base = nextBase || prevBase;
        const pendingNow = Object.keys(pending.current.patch).length > 0;
        const error =
          nextError ||
          (pendingNow
            ? previous.name === name && previous.error && previous.error.code === 'write_unavailable'
              ? previous.error
              : unsavedError()
            : null);
        return { name, base, error };
      });
    }
    function refresh(peerValue) {
      if (active.current !== name) return;
      if (peerValue !== undefined) {
        applyBase(peerValue, null);
        return;
      }
      try {
        applyBase(readByKey(target, name) || initial, null);
      } catch (error) {
        applyBase(null, error);
      }
    }
    const local = (event) => {
      const detail = event.detail;
      if (!detail || detail.key !== name || detail.source === pending) return;
      if (detail.reset) {
        if (active.current !== name) return;
        pending.current.patch = {};
        setState({ name, base: detail.value, error: null });
        if (onResetRef.current) onResetRef.current();
        return;
      }
      refresh(detail.value);
    };
    const external = (event) => {
      if (event.key === name || event.key === null) refresh();
    };
    const initialMount =
      mountedKey.current && mountedKey.current.name === name && mountedKey.current.signature === signature;
    mountedKey.current = null;
    if (!initialMount) refresh();
    window.addEventListener(EVENT, local);
    window.addEventListener('storage', external);
    return () => {
      window.removeEventListener(EVENT, local);
      window.removeEventListener('storage', external);
    };
  }, [name, signature]);
  return { value: currentValue, error: current.error, pending: hasPending, change, reload, reset };
}
function Notice({ state, label }) {
  if (!state.error) return null;
  const U = TrialControls;
  return React.createElement(
    'div',
    { className: 'tt-notice', role: 'region', 'aria-label': label },
    React.createElement(U.ErrorBox, { error: state.error }),
    React.createElement(
      'div',
      { className: 'tt-tools' },
      React.createElement(
        U.Button,
        { icon: 'refresh-cw', onClick: state.reload, 'aria-label': '刷新' + label },
        state.pending ? '重试保存偏好' : '刷新偏好',
      ),
      React.createElement(
        U.Button,
        { icon: 'rotate-ccw', onClick: state.reset, 'aria-label': '清除' + label },
        '清除本机的这份偏好',
      ),
    ),
  );
}
const TrialViewState = { useView, Notice };
export { TrialViewState, useView, Notice };
export default TrialViewState;
