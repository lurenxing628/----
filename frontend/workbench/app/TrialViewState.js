import React from './shared/runtime/react.js';
import { object, isSearchText } from './shared/contract/kit.js';

const PREFIX = 'aps_workbench_trial_view_v1:';
const fields = ['mode', 'baseline', 'only_changed', 'query', 'result_tab'];
const tabs = ['delivery', 'capacity', 'preparation', 'history', 'adoptions', 'issues', 'tasks', 'unplanned'];
const memoryByKey = new Map();
const subscribers = new Set();
let listenedWindow = null;

function parseKey(name) {
  if (typeof name !== 'string' || !name.startsWith(PREFIX)) return null;
  const rest = name.slice(PREFIX.length);
  const sep = rest.indexOf(':');
  if (sep <= 0) return null;
  return { kind: rest.slice(0, sep), ref: rest.slice(sep + 1) };
}

function notifySubscribers(name, next) {
  for (const subscriber of subscribers) {
    if (name === null || subscriber.name === name) subscriber.onChange(next);
  }
}

function getRawByKey(name) {
  try {
    return typeof window !== 'undefined' && window.localStorage ? window.localStorage.getItem(name) : null;
  } catch (_) {
    return null;
  }
}

function handleStorage(event) {
  if (event.key === null) {
    memoryByKey.clear();
    notifySubscribers(null, null);
    return;
  }
  const target = parseKey(event.key);
  if (!target) return;
  if (event.newValue === null) {
    memoryByKey.delete(event.key);
    notifySubscribers(event.key, null);
    return;
  }
  const next = readByKey(target, event.key);
  if (next) {
    memoryByKey.set(event.key, next);
    notifySubscribers(event.key, next);
  } else {
    memoryByKey.delete(event.key);
    notifySubscribers(event.key, null);
  }
}

function ensureStorageListener() {
  if (typeof window === 'undefined' || typeof window.addEventListener !== 'function') return;
  if (listenedWindow === window) return;
  if (listenedWindow && typeof listenedWindow.removeEventListener === 'function') {
    listenedWindow.removeEventListener('storage', handleStorage);
  }
  window.addEventListener('storage', handleStorage);
  listenedWindow = window;
}

ensureStorageListener();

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

function validPreferences(value) {
  return (
    exact(value, fields) &&
    ['machine', 'operator', 'batch'].includes(value.mode) &&
    typeof value.baseline === 'boolean' &&
    typeof value.only_changed === 'boolean' &&
    isSearchText(value.query) &&
    tabs.includes(value.result_tab)
  );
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
  const raw = getRawByKey(name);
  if (raw === null || raw.length > 2048) return null;
  let value;
  try {
    value = JSON.parse(raw);
  } catch (_) {
    return null;
  }
  if (
    !exact(value, ['schema_version', 'kind', 'ref', 'preferences']) ||
    value.schema_version !== 1 ||
    value.kind !== target.kind ||
    value.ref !== target.ref ||
    !validPreferences(value.preferences)
  ) {
    return null;
  }
  return value.preferences;
}

function writeByKey(target, name, value) {
  ensureStorageListener();
  memoryByKey.set(name, value);
  try {
    if (typeof window !== 'undefined' && window.localStorage) {
      window.localStorage.setItem(
        name,
        JSON.stringify({ schema_version: 1, kind: target.kind, ref: target.ref, preferences: value }),
      );
    }
  } catch (_) {
    // 浏览器存储禁用或写满时静默留在内存，不打断查看。
  }
}

function useView(data) {
  const target = data ? identity(data) : null;
  const name = target ? key(target) : '';
  const initial = data ? defaults(data) : null;
  const signature = initial ? JSON.stringify(initial) : '';

  function resolveInitial() {
    if (!target || !initial) return null;
    const cached = memoryByKey.get(name);
    if (cached) return cached;
    const saved = readByKey(target, name);
    if (saved) {
      memoryByKey.set(name, saved);
      return saved;
    }
    return initial;
  }

  const [state, setState] = React.useState(() => ({ name, value: resolveInitial() }));
  const currentValue = state.name === name ? state.value : resolveInitial();

  React.useEffect(() => {
    if (!name || !target || !initial) {
      setState({ name: '', value: null });
      return undefined;
    }
    ensureStorageListener();
    setState((prev) => (prev.name === name ? prev : { name, value: resolveInitial() }));
    const subscriber = {
      name,
      onChange(next) {
        const resolved = next || initial;
        setState((prev) => (prev.name === name && prev.value === resolved ? prev : { name, value: resolved }));
      },
    };
    subscribers.add(subscriber);
    return () => {
      subscribers.delete(subscriber);
    };
  }, [name, signature]);

  const change = React.useCallback(
    (patch) => {
      if (!name || !target || !initial) return;
      const base = resolveInitial();
      const next = { ...base, ...patch };
      writeByKey(target, name, next);
      setState({ name, value: next });
      notifySubscribers(name, next);
    },
    [name, signature],
  );

  return currentValue ? { value: currentValue, change } : null;
}

const TrialViewState = { useView };
export { TrialViewState, useView };
export default TrialViewState;
