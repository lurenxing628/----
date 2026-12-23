const pickerTypes = ['date', 'time', 'month', 'datetime-local'];

function label(input) {
  const described = (input.getAttribute('aria-labelledby') || '')
    .split(/\s+/)
    .filter(Boolean)
    .map((id) => document.getElementById(id))
    .filter(Boolean)
    .map((node) => node.textContent.trim())
    .join(' ');
  const direct = described || input.getAttribute('aria-label');
  if (direct) return direct;
  const labels = Array.from(input.labels || [])
    .map((node) => {
      const copy = node.cloneNode(true);
      copy.querySelectorAll('input,select,textarea,button,.req,.fhint').forEach((child) => child.remove());
      return copy.textContent.trim();
    })
    .filter(Boolean);
  return labels.join(' ') || input.name || (input.tagName === 'SELECT' ? '选择选项' : '输入值');
}

function available(input) {
  return input.isConnected && !input.matches(':disabled') && !input.readOnly && !input.closest('[inert]');
}

function setProperty(input, property, value) {
  if (!available(input)) return false;
  const view = input.ownerDocument.defaultView;
  const constructor = input.tagName === 'SELECT' ? view.HTMLSelectElement : view.HTMLInputElement;
  // 只有 input.value 与 select.selectedIndex 两种写法，都是浏览器原生带 setter 的属性。
  const descriptor = Object.getOwnPropertyDescriptor(constructor.prototype, property);
  const before = input.value;
  // Use the native setter so React observes the existing input/change contract.
  descriptor.set.call(input, value);
  if (input.value !== before) {
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
  }
  return true;
}

function kind(input) {
  if (!input || !available(input)) return null;
  if (input.tagName === 'SELECT' && !input.multiple && input.size <= 1) return 'select';
  if (input.tagName === 'INPUT' && input.type === 'text' && input.dataset.pickerType === 'factory-local')
    return 'factory-local';
  return input.tagName === 'INPUT' && pickerTypes.includes(input.type) ? input.type : null;
}

function rows(input) {
  return Array.from(input.options)
    .map((option, index) => ({
      index,
      value: option.value,
      label: option.label,
      group: option.parentElement.tagName === 'OPTGROUP' ? option.parentElement.label : '',
      disabled: option.disabled || (option.parentElement.tagName === 'OPTGROUP' && option.parentElement.disabled),
      hidden: option.hidden || option.parentElement.hidden,
    }))
    .filter((row) => !row.hidden);
}

const setValue = (input, value) => setProperty(input, 'value', value);
const selectIndex = (input, index) => setProperty(input, 'selectedIndex', index);

const APSWorkbenchControlBridge = { label, available, kind, rows, setValue, selectIndex };
export { label, available, kind, rows, setValue, selectIndex, APSWorkbenchControlBridge };
export default APSWorkbenchControlBridge;
