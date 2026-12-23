import C from './TrialContract.js';
import TrialAdoptionHistoryAPI from './TrialAdoptionHistoryAPI.js';
import { failure, token32 } from './shared/contract/kit.js';

const KEY = 'trialAdoptionHistory';
const VALID_TABS = ['delivery', 'capacity', 'preparation', 'history', 'adoptions', 'issues', 'tasks', 'unplanned'];
const VALID_SIZES = [10, 20, 50];
const DEFAULT_WRITE_ERROR = '本页试调页签记录保存失败，返回后可能无法恢复。';
const RESTART_WARNING = '正式采用已生效，但本页查看状态保存失败；返回后筛选可能无法恢复。';
const defaults = () => ({ tab: 'delivery', status: 'all', page: 1, size: 20 });
const memoryByEntry = new Map();
const writeErrorByEntry = new Map();
const restartWarningByEntry = new Map();
const listeners = new Set();

function currentEntryKey(scenarioRef) {
  const state = history.state;
  const wb = state && state.workbench;
  // WorkbenchNavigation.navigate 写入的条目 uid 与 boot_id 成对；旧版导航写过只带正 key 的条目，直达首屏没有条目。
  if (wb && Number.isSafeInteger(wb.uid) && wb.uid > 0) return 'b:' + wb.boot_id + ':' + wb.uid + '|' + scenarioRef;
  if (wb && Number.isSafeInteger(wb.key) && wb.key > 0) return 'k:' + wb.key + '|' + scenarioRef;
  return 'root|' + scenarioRef;
}

function notify(scenarioRef, entryKey, tab) {
  const writeError = writeErrorByEntry.get(entryKey) || null;
  for (const listener of listeners) listener(scenarioRef, entryKey, tab, writeError);
}
function subscribe(scenarioRef, listener) {
  const wrapped = (ref, entryKey, tab, writeError) => {
    if (ref === scenarioRef && entryKey === currentEntryKey(scenarioRef)) listener(tab, writeError);
  };
  listeners.add(wrapped);
  return () => {
    listeners.delete(wrapped);
  };
}

function readHistoryEntry(scenarioRef) {
  const state = history.state;
  const saved = state && state[KEY];
  return saved && saved.scenario_ref === scenarioRef ? saved : null;
}
function validateSaved(saved) {
  C.check(
    VALID_TABS.includes(saved.tab) &&
      TrialAdoptionHistoryAPI.states.includes(saved.status) &&
      Number.isSafeInteger(saved.page) &&
      saved.page > 0 &&
      VALID_SIZES.includes(saved.size) &&
      (!saved.snapshot_ref || token32(saved.snapshot_ref)),
    '采用记录的查看状态恢复不了，请点「刷新采用记录」。',
  );
  return saved;
}
function readTabEntry(scenarioRef) {
  const mem = memoryByEntry.get(currentEntryKey(scenarioRef));
  if (mem) return { tab: mem.tab };
  const saved = readHistoryEntry(scenarioRef);
  if (!saved) return null;
  return { tab: validateSaved(saved).tab };
}
function readWriteError(scenarioRef) {
  return writeErrorByEntry.get(currentEntryKey(scenarioRef)) || null;
}
function restore(scenarioRef) {
  const mem = memoryByEntry.get(currentEntryKey(scenarioRef));
  if (mem) return mem;
  const saved = readHistoryEntry(scenarioRef);
  if (!saved) return defaults();
  return validateSaved(saved);
}
// 写入 history.state 失败时本条目改存内存、记下本地提示并通知订阅者，调用方照常继续，不再向外抛错。
function remember(scenarioRef, patch, errorMessage = DEFAULT_WRITE_ERROR) {
  const entryKey = currentEntryKey(scenarioRef);
  let base;
  try {
    base = restore(scenarioRef);
  } catch (_) {
    base = defaults();
  }
  const saved = { ...base, ...patch, scenario_ref: scenarioRef };
  let failed = false;
  try {
    history.replaceState({ ...history.state, [KEY]: saved }, '', location.href);
  } catch (_) {
    failed = true;
  }
  if (failed) {
    memoryByEntry.set(entryKey, saved);
    writeErrorByEntry.set(entryKey, failure(errorMessage));
  } else {
    memoryByEntry.delete(entryKey);
    writeErrorByEntry.delete(entryKey);
  }
  notify(scenarioRef, entryKey, saved.tab);
}
// 本页确收这个方案的采用后，先无条件在内存将查看状态重置为无旧票首屏，再尝试同步到 history.state；
// history.replaceState 失败时只记录本地提示，绝不向外抛错阻断宿主刷新与采用记录重读。
function restart(scenarioRef) {
  const entryKey = currentEntryKey(scenarioRef);
  const prev = memoryByEntry.get(entryKey) || readHistoryEntry(scenarioRef);
  restartWarningByEntry.delete(entryKey);
  writeErrorByEntry.delete(entryKey);
  if (!prev) return;
  const next = {
    scenario_ref: scenarioRef,
    tab: VALID_TABS.includes(prev.tab) ? prev.tab : 'delivery',
    status: TrialAdoptionHistoryAPI.states.includes(prev.status) ? prev.status : 'all',
    page: 1,
    size: VALID_SIZES.includes(prev.size) ? prev.size : 20,
    snapshot_ref: null,
  };
  let saved = false;
  try {
    history.replaceState({ ...history.state, [KEY]: next }, '', location.href);
    saved = true;
  } catch (_) {}
  if (saved) {
    memoryByEntry.delete(entryKey);
  } else {
    memoryByEntry.set(entryKey, next);
    restartWarningByEntry.set(entryKey, failure(RESTART_WARNING));
  }
  notify(scenarioRef, entryKey, next.tab);
}
function clear(scenarioRef) {
  const entryKey = currentEntryKey(scenarioRef);
  if (readHistoryEntry(scenarioRef)) {
    const next = { ...history.state };
    delete next[KEY];
    history.replaceState(next, '', location.href);
  }
  memoryByEntry.delete(entryKey);
  writeErrorByEntry.delete(entryKey);
  restartWarningByEntry.delete(entryKey);
  notify(scenarioRef, entryKey, null);
}
function consumeRestartWarning(scenarioRef) {
  const entryKey = currentEntryKey(scenarioRef);
  const warning = restartWarningByEntry.get(entryKey) || null;
  if (warning) restartWarningByEntry.delete(entryKey);
  return warning;
}
const TrialAdoptionHistoryState = {
  readTabEntry,
  readWriteError,
  restore,
  remember,
  restart,
  clear,
  consumeRestartWarning,
  subscribe,
};
export {
  TrialAdoptionHistoryState,
  readTabEntry,
  readWriteError,
  restore,
  remember,
  restart,
  clear,
  consumeRestartWarning,
  subscribe,
};
export default TrialAdoptionHistoryState;
