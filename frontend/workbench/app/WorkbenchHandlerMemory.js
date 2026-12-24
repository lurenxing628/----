// 经办人记忆：记住这台机器上最后一次填写的经办人，作为下次弹窗的默认值；本机存储不可用时静默回退会话内存。
import React from './shared/runtime/react.js';

const KEY = 'aps_workbench_handler_v1';
let memoryValue = '';
let memoryAuthoritative = false;

const valid = (value) =>
  typeof value === 'string' &&
  value.trim() === value &&
  value.length > 0 &&
  value.length <= 100 &&
  !value.includes('\u0000');

function read() {
  if (memoryAuthoritative) return memoryValue;
  try {
    const raw = window.localStorage.getItem(KEY);
    if (valid(raw)) {
      memoryValue = raw;
      return raw;
    }
  } catch (_) {
    // 本机存储不可用时静默回退本会话内存记忆。
  }
  return memoryValue;
}

function write(value) {
  const text = typeof value === 'string' ? value.trim() : '';
  if (!valid(text)) return;
  memoryValue = text;
  try {
    window.localStorage.setItem(KEY, text);
    memoryAuthoritative = false;
  } catch (_) {
    memoryAuthoritative = true;
  }
}

function useFormMemory() {
  const initial = React.useRef('');
  return React.useMemo(
    () => ({
      open() {
        const loaded = read();
        initial.current = loaded;
        return loaded;
      },
      changed: (value) => value !== initial.current,
      confirmed(value) {
        write(value);
      },
    }),
    [],
  );
}

const WorkbenchHandlerMemory = Object.freeze({ useFormMemory });
export { useFormMemory, WorkbenchHandlerMemory };
export default WorkbenchHandlerMemory;
