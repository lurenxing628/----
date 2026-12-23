import React from './shared/runtime/react.js';

const entries = new Map(),
  listeners = new Set();
let pending = null,
  listening = false,
  externalPermit = null,
  nextPrompt = 0;

function matchesOwner(entry, options) {
  if (options.owners !== undefined) return options.owners.includes(entry.owner);
  return options.owner === undefined || entry.owner === options.owner;
}

function affected(options = {}) {
  const rows = [];
  for (const entry of entries.values()) {
    if (entry.dirty && matchesOwner(entry, options)) rows.push(entry);
  }
  return rows;
}

function hasDirty() {
  for (const entry of entries.values()) {
    if (entry.dirty) return true;
  }
  return false;
}

function promptFor(request, rows) {
  return { id: request.id, messages: Array.from(new Set(rows.map((entry) => entry.message))) };
}

function beforeLeave(event) {
  if (externalPermit) {
    externalPermit = null;
    return;
  }
  if (!hasDirty()) return;
  event.preventDefault();
  event.returnValue = '';
}

function getPrompt() {
  if (!pending) return null;
  return promptFor(pending, affected(pending.options));
}

function notify(prompt) {
  listeners.forEach((listener) => listener(prompt));
}

function subscribe(listener) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
    if (!listeners.size && pending) resolvePrompt(pending.id, false);
  };
}

function sync() {
  externalPermit = null;
  let anyDirty = false;
  const matched = pending ? [] : null;
  for (const entry of entries.values()) {
    if (!entry.dirty) continue;
    anyDirty = true;
    if (matched && matchesOwner(entry, pending.options)) matched.push(entry);
  }
  if (anyDirty !== listening) {
    if (anyDirty) window.addEventListener('beforeunload', beforeLeave);
    else window.removeEventListener('beforeunload', beforeLeave);
    listening = anyDirty;
  }
  if (pending) {
    if (!matched.length) {
      // Everything the prompt protected has been saved or unmounted; leaving is safe, so close the empty prompt.
      const request = pending;
      pending = null;
      notify(null);
      request.resolve(true);
      return;
    }
    notify(promptFor(pending, matched));
  }
}

function register(entry) {
  const token = {};
  entries.set(token, entry);
  sync();
  return () => {
    entries.delete(token);
    sync();
  };
}

function useDirtyGuard({ owner, dirty, message }) {
  const generated = React.useId(),
    scope = owner || generated,
    value = React.useRef(null);
  if (!value.current) value.current = { owner: scope, dirty: !!dirty, message };
  React.useLayoutEffect(() => {
    Object.assign(value.current, { owner: scope, dirty: !!dirty, message });
    sync();
  }, [scope, dirty, message]);
  React.useLayoutEffect(() => register(value.current), []);
  return scope;
}

// 提示框由 WorkbenchGuardHost 承接：它与所有页面同挂在工作台根上，挂载即订阅，先于任何离开操作。
function confirmLeave(options = {}) {
  const rows = affected(options);
  if (!rows.length) return Promise.resolve(true);
  if (pending) return Promise.resolve(false);
  return new Promise((resolve) => {
    pending = { id: ++nextPrompt, options, resolve };
    notify(promptFor(pending, rows));
  });
}

async function leaveExternal(navigate) {
  if (!(await confirmLeave())) return false;
  const permit = {};
  externalPermit = permit;
  window.setTimeout(() => {
    if (externalPermit === permit) externalPermit = null;
  }, 0);
  try {
    navigate();
  } catch (error) {
    externalPermit = null;
    throw error;
  }
  return true;
}

function resolvePrompt(id, leave) {
  if (!pending || pending.id !== id) return;
  const request = pending;
  pending = null;
  notify(null);
  request.resolve(leave);
}

function clearOwner(owner) {
  let changed = false;
  entries.forEach((entry) => {
    if (entry.owner === owner && entry.dirty) {
      entry.dirty = false;
      changed = true;
    }
  });
  if (changed) sync();
}

const WorkbenchGuards = {
  register,
  useDirtyGuard,
  clearOwner,
  hasDirty,
  confirmLeave,
  leaveExternal,
  getPrompt,
  subscribe,
  resolvePrompt,
};
export {
  register,
  useDirtyGuard,
  clearOwner,
  hasDirty,
  confirmLeave,
  leaveExternal,
  getPrompt,
  subscribe,
  resolvePrompt,
  WorkbenchGuards,
};
export default WorkbenchGuards;
