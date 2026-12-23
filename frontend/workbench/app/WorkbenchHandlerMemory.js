// 经办人记忆：只记住这台机器上最后一次填写的经办人，作为下次的默认值。它不是登录身份，
// 服务端仍按每次提交的字面值校验；本机存储不可用时按空值处理，并把原因随结果返回给调用方。
import React from './shared/runtime/react.js';

const KEY = 'aps_workbench_handler_v1';
const valid = (value) =>
  typeof value === 'string' &&
  value.trim() === value &&
  value.length > 0 &&
  value.length <= 100 &&
  !value.includes('\u0000');
const parsed = (raw) =>
  raw === null
    ? { value: '', error: '' }
    : valid(raw)
      ? { value: raw, error: '' }
      : { value: '', error: '本机记住的经办人格式无效，这次不预填。' };

function read() {
  try {
    const raw = window.localStorage.getItem(KEY);
    return parsed(raw);
  } catch (_) {
    return { value: '', error: '本机经办人记忆无法读取，这次不预填。' };
  }
}

const listeners = new Set();
function write(value) {
  const text = typeof value === 'string' ? value.trim() : '';
  if (!valid(text)) return { error: '经办人为空或过长，没有记住。' };
  let result;
  try {
    window.localStorage.setItem(KEY, text);
    result = { value: text, error: '' };
  } catch (_) {
    result = { value: '', error: '本机经办人记忆无法写入，下次仍需手填。' };
  }
  for (const listener of listeners) listener(result);
  return result;
}

// 经办人输入框下方的说明：解释预填值从哪来，或者为什么这次没能用上记忆；不可编辑时保留真实读错说明，隐藏“可以直接改”预填提示。
function hint(current, memory, editable = true) {
  if (memory.error) return memory.error;
  return editable && memory.value && memory.value === current ? '已按本机上次填写的经办人预填，可以直接改。' : '';
}

function useHint(current) {
  const [memory, setMemory] = React.useState(read);
  React.useEffect(() => {
    listeners.add(setMemory);
    const changed = (event) => {
      if (event.key === KEY || event.key === null) setMemory(parsed(event.key === null ? null : event.newValue));
    };
    window.addEventListener('storage', changed);
    return () => {
      listeners.delete(setMemory);
      window.removeEventListener('storage', changed);
    };
  }, []);
  return hint(current, memory);
}

// 一个填写窗的经办人记忆协议（开窗初值 + 确收后写）：
// - open()：开窗或重置草稿时调用，只读一次本机记忆并交回初值；草稿预填、脏判断基线与字段预填提示共用这一份，不随其他标签页的写入漂移，也不触发额外状态更新。
// - changed(value)：当前填写的经办人是否已偏离这份初值，供脏判断使用。
// - hint(current, editable = true)：按本次开窗记录返回预填或读错提示，不受其他标签页 storage 写入干扰；editable 为假时仅保留读错提示。
// - confirmed(value)：只在服务端确收命令后、用这次冻结提交的经办人写一次；结果未知或被拒都不写。
//   本机存储写不进去时只把原因留在 notice 里给界面提示，已确认的命令照常是已确认。
function useFormMemory() {
  const initial = React.useRef({ value: '', error: '' });
  const [notice, setNotice] = React.useState('');
  return React.useMemo(
    () => ({
      open() {
        const loaded = read();
        initial.current = loaded;
        return loaded.value;
      },
      changed: (value) => value !== initial.current.value,
      hint: (current, editable = true) => hint(current, initial.current, editable),
      confirmed(value) {
        setNotice(write(value).error);
      },
      notice,
    }),
    [notice],
  );
}

const WorkbenchHandlerMemory = Object.freeze({ useHint, useFormMemory });
export { useHint, useFormMemory, WorkbenchHandlerMemory };
export default WorkbenchHandlerMemory;
