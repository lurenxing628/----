import { failure } from '../contract/kit.js';

const NATIVE_INPUT_SELECTOR = 'input[type="date"],input[type="time"],input[type="datetime-local"],input[type="number"]';
const TYPE_LABELS = {
  date: '日期',
  time: '时间',
  'datetime-local': '日期时间',
  number: '数字',
};

// 扫描本次提交编辑区内的原生日期/时间/数字输入框：仅拦截浏览器判定为 badInput 的半填/半删态，
// 真正清空（value === "" 且 badInput === false）、禁用、只读与分页器输入框均原样放行。
function findBadNativeInputs(container) {
  if (!container) return null;
  const fields = [];
  let unmatchedMessage = '';
  for (const input of container.querySelectorAll(NATIVE_INPUT_SELECTOR)) {
    if (input.disabled || input.readOnly || input.closest('.wb-pager')) continue;
    if (!input.validity.badInput) continue;
    const message = TYPE_LABELS[input.type] + '未填写完整，请补全或清除后再保存。';
    const holder = input.closest('[data-field-path]');
    const path = holder ? holder.getAttribute('data-field-path') : '';
    if (path) fields.push({ path, message });
    else if (!unmatchedMessage) unmatchedMessage = message;
  }
  if (!fields.length && !unmatchedMessage) return null;
  const topMessage = unmatchedMessage
    ? fields.length
      ? '部分输入未填写完整，请补全或清除后再保存。'
      : unmatchedMessage
    : fields.length === 1
      ? fields[0].message
      : '请核对标红的项。';
  return failure(topMessage, { fields });
}

export { findBadNativeInputs };
