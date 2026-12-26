import { isFailure } from './shared/contract/kit.js';

const present = (value) => value !== null && value !== undefined && value !== '';

function technical(message) {
  const trimmed = message.trim();
  const hasChinese = /[\u4e00-\u9fff]/.test(trimmed);
  return (
    /[0-9a-f]{32,}/i.test(message) ||
    /(?:HTTP\s*[:：]?\s*[1-5]\d\d|状态码\s*[:：]?\s*[1-5]\d\d|\b\w*(?:Error|Exception)\b)/i.test(message) ||
    (!hasChinese && /[a-z]/i.test(trimmed)) ||
    /[\[{]\s*["']?[^\s\]}]+["']?\s*:/.test(message) ||
    (trimmed.startsWith('[') && trimmed.endsWith(']')) ||
    (trimmed.startsWith('{') && trimmed.endsWith('}'))
  );
}

// 界面错误文案只在这里判定：kit 统一错误对象（transport 转来的后端固定文案、前端自己写的中文）的 message 才是用户文案；
// 其余错误（TypeError、浏览器异常等）一律显示 fallback 中文通用句，原文只进折叠的“原始错误信息”。kit 文案里夹着编码时（technical）同样不上屏。
const GENERIC = '操作未完成，请核对后重试。';
const userCopy = (error) => isFailure(error) && !!error.message && !technical(error.message);

// 只能放一句话的地方（按钮禁用理由等）用 errorText，和 WorkbenchError 走同一条规则。
function errorText(error, fallback = GENERIC) {
  return userCopy(error) ? error.message : fallback;
}

const ERROR_ENTRY_LABELS = { code: '错误编号', status: '状态码', requestRef: '结果编号' };

// fields 是 kit 错误的字段行，调用方（ErrorBox）已滤掉页面上就地标红的项。
function errorPresentation(error, { fallback = GENERIC, fields = [], hideMessage = false } = {}) {
  const message = error.message;
  const entries = {},
    messages = [];
  if (present(message) && !userCopy(error)) entries['原始错误信息'] = message;
  if (!hideMessage) messages.push(errorText(error, fallback));
  Object.entries(ERROR_ENTRY_LABELS).forEach(([key, label]) => {
    if (present(error[key])) entries[label] = error[key];
  });
  if (error.name && error.name !== 'Error') entries['错误类型'] = error.name;
  fields.forEach((field, index) => {
    const detail = field.message;
    if (!detail) return;
    if (technical(detail)) {
      entries['填写项说明 ' + (index + 1)] = detail;
      if (!messages.length) messages.push(fallback);
    } else if (!messages.includes(detail)) messages.push(detail);
  });
  return { messages, entries };
}

export { errorText, errorPresentation };
