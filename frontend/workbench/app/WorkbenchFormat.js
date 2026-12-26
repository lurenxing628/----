const unknown = '未知';
const notApplicable = '不适用';
const empty = (value) => value === null || value === undefined || value === '';
const pad = (value) => String(value).padStart(2, '0');
const BEIJING_OFFSET_MS = 8 * 60 * 60 * 1000;
const HOURS_UNIT = ' 小时';

function invalid(kind) {
  throw new TypeError('无法显示：' + kind + '格式不正确。');
}

function parts(value, dateOnly) {
  if (typeof value !== 'string') return invalid('日期时间');
  const match = /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?)?$/.exec(value);
  if (!match || match[0] !== value || (!dateOnly && match[4] === undefined)) return invalid('日期时间');
  const year = Number(match[1]),
    month = Number(match[2]),
    day = Number(match[3]);
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  if (
    year < 1 ||
    month < 1 ||
    month > 12 ||
    day < 1 ||
    day > days[month - 1] ||
    Number(match[4] || 0) > 23 ||
    Number(match[5] || 0) > 59 ||
    Number(match[6] || 0) > 59
  )
    return invalid('日期时间');
  return match;
}

function dateTime(value, { seconds = false, fractions = false } = {}) {
  if (empty(value)) return unknown;
  if ((typeof seconds !== 'boolean' && seconds !== 'auto') || typeof fractions !== 'boolean')
    return invalid('日期时间选项');
  const p = parts(value, false);
  const sec = p[6] || '00';
  const fraction = fractions && p[7] && /[1-9]/.test(p[7]) ? '.' + p[7] : '';
  const showSeconds = seconds === 'auto' ? sec !== '00' : seconds;
  return (
    p[1] + '-' + p[2] + '-' + p[3] + ' ' + p[4] + ':' + p[5] + (showSeconds || fraction ? ':' + sec + fraction : '')
  );
}

// Compact labels only change display. Query values retain their seconds and fractions.
function compactDateTime(value, { year = true } = {}) {
  if (typeof year !== 'boolean') return invalid('日期时间选项');
  const text = dateTime(value);
  return empty(value) || year ? text : text.slice(5);
}

function dateTimeWithTitle(value) {
  if (empty(value)) return { text: unknown, title: unknown };
  const p = parts(value, false);
  const text = p[1] + '-' + p[2] + '-' + p[3] + ' ' + p[4] + ':' + p[5];
  const fraction = p[7] && /[1-9]/.test(p[7]) ? '.' + p[7] : '';
  return { text, title: text + ':' + (p[6] || '00') + fraction };
}

function rangeParts(start, end) {
  const startExact = dateTime(start, { seconds: true, fractions: true });
  const endExact = !empty(start) && start === end ? startExact : dateTime(end, { seconds: true, fractions: true });
  if (empty(start) || empty(end)) {
    const startText = empty(start) ? unknown : startExact.slice(0, 16);
    const endText = empty(end) ? unknown : endExact.slice(0, 16);
    return {
      startExact,
      endExact,
      startText,
      endText,
      text: startText + ' 至 ' + endText,
      title: startExact + ' 至 ' + endExact,
    };
  }
  const startMinute = startExact.slice(0, 16),
    endMinute = endExact.slice(0, 16);
  if (startExact === endExact) {
    return {
      startExact,
      endExact,
      startText: startMinute,
      endText: startMinute,
      text: startMinute.slice(5),
      title: startExact,
    };
  }
  let startText = startMinute,
    endText = endMinute;
  if (startMinute === endMinute) {
    const startSecond = startExact.slice(0, 19),
      endSecond = endExact.slice(0, 19);
    if (startSecond !== endSecond) {
      startText = startSecond;
      endText = endSecond;
    } else {
      startText = startExact;
      endText = endExact;
    }
  }
  const sameYear = startText.slice(0, 4) === endText.slice(0, 4);
  const sameDate = startText.slice(0, 10) === endText.slice(0, 10);
  return {
    startExact,
    endExact,
    startText,
    endText,
    text:
      (sameYear ? startText.slice(5) : startText) +
      ' 至 ' +
      (sameDate ? endText.slice(11) : sameYear ? endText.slice(5) : endText),
    title: startExact + ' 至 ' + endExact,
  };
}

function compactRange(start, end) {
  return rangeParts(start, end).text;
}

function rangeWithTitle(start, end) {
  const { text, title } = rangeParts(start, end);
  return { text, title };
}

function date(value) {
  if (empty(value)) return unknown;
  const p = parts(value, true);
  return p[1] + '-' + p[2] + '-' + p[3];
}

function instant(value, { seconds = false } = {}) {
  if (empty(value)) return unknown;
  if (typeof value !== 'string' || typeof seconds !== 'boolean') return invalid('时刻');
  const match = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})$/.exec(value);
  if (!match) return invalid('时刻');
  parts(match[1] + 'T' + match[2] + (match[3] || ''), false);
  if (match[4] !== 'Z' && (Number(match[4].slice(1, 3)) > 23 || Number(match[4].slice(4)) > 59)) return invalid('时刻');
  const point = new Date(value);
  if (!Number.isFinite(point.getTime())) return invalid('时刻');
  // 时刻一律按北京时间（UTC+8）显示，不跟随浏览器时区：同一条记录在任何机器上读到的都是同一个时间。
  const beijing = new Date(point.getTime() + BEIJING_OFFSET_MS);
  const year = beijing.getUTCFullYear();
  if (year < 1 || year > 9999) return invalid('时刻');
  return (
    String(year).padStart(4, '0') +
    '-' +
    pad(beijing.getUTCMonth() + 1) +
    '-' +
    pad(beijing.getUTCDate()) +
    ' ' +
    pad(beijing.getUTCHours()) +
    ':' +
    pad(beijing.getUTCMinutes()) +
    (seconds ? ':' + pad(beijing.getUTCSeconds()) : '')
  );
}

// digits: fixed decimals (default 1). trim: drop trailing zeros so "up to `digits` decimals" is possible for
// values whose stored precision matters (entered hours, cumulative totals, candidate comparisons).
function numberOptions(options, kind) {
  const source = options === undefined ? {} : typeof options === 'number' ? { digits: options } : options;
  if (source === null || typeof source !== 'object') return invalid(kind);
  const { digits = 1, trim = false } = source;
  if (!Number.isInteger(digits) || digits < 0 || digits > 20 || typeof trim !== 'boolean') return invalid(kind);
  return { source, digits, trim };
}

function signedZero(value, digits) {
  // A value that rounds to zero must not read as "-0.0": nothing was reduced.
  return Number(value.toFixed(digits)) === 0 ? 0 : value;
}

const formatters = new Map();
function formatNumber(value, { digits, trim, exact = false }, percent = false) {
  if (exact) return String(value === 0 ? 0 : value);
  const key = (percent ? 'percent:' : 'number:') + digits + ':' + trim;
  let formatter = formatters.get(key);
  if (!formatter) {
    formatter = new Intl.NumberFormat('zh-CN', {
      ...(percent ? { style: 'percent' } : {}),
      minimumFractionDigits: trim ? 0 : digits,
      maximumFractionDigits: digits,
    });
    formatters.set(key, formatter);
  }
  return formatter.format(signedZero(value, digits + (percent ? 2 : 0)));
}

function number(value, options) {
  if (empty(value)) return unknown;
  const { source, digits, trim } = numberOptions(options, '数值');
  const { exact = false, magnitude } = source;
  if (typeof exact !== 'boolean' || magnitude !== undefined) return invalid('数值');
  if (typeof value !== 'number' || !Number.isFinite(value)) return invalid('数值');
  return formatNumber(value, { digits, trim, exact });
}

function integerText(value) {
  if (empty(value)) return unknown;
  if (typeof value !== 'string' || !/^(?:0|[1-9]\d*)$/.test(value)) return invalid('整数字符串');
  const first = value.length % 3 || 3,
    groups = [value.slice(0, first)];
  for (let index = first; index < value.length; index += 3) groups.push(value.slice(index, index + 3));
  return groups.join(',');
}

function percent(ratio, options) {
  if (empty(ratio)) return unknown;
  const { source, digits, trim } = numberOptions(options, '百分比');
  if (source.exact !== undefined || source.magnitude !== undefined) return invalid('百分比');
  if (typeof ratio !== 'number' || !Number.isFinite(ratio)) return invalid('百分比');
  return formatNumber(ratio, { digits, trim }, true);
}

// 日历效率（比值）：按万分比录入，百分数保留到两位小数并去掉多余的零，80.25% 与 0.01% 都照原值显示。
function efficiency(ratio) {
  return percent(ratio, { digits: 2, trim: true });
}

function hours(value, options) {
  if (empty(value)) return unknown;
  const { source, digits, trim } = numberOptions(options, '工时');
  const { exact = false, magnitude = false } = source;
  if (typeof exact !== 'boolean' || typeof magnitude !== 'boolean') return invalid('工时');
  if (typeof value !== 'number' || !Number.isFinite(value)) return invalid('工时');
  if (magnitude && !exact) {
    const part = magnitudeParts(value, { digits, trim });
    return (value < 0 ? '-' : '') + part.text + HOURS_UNIT;
  }
  return formatNumber(value, { digits, trim, exact }) + HOURS_UNIT;
}

// 浏览态工时统一展示原语：正文最多 3 位小数、去尾零并保护非零极小值（不到 0.001），title 保留完整原值；表头已带单位时传 unit: false。
function hoursWithTitle(value, { unit = true } = {}) {
  if (empty(value)) return { text: unknown, title: unknown };
  if (typeof value !== 'number' || !Number.isFinite(value)) return invalid('工时');
  const suffix = unit ? HOURS_UNIT : '';
  const part = magnitudeParts(value, { digits: 3, trim: true });
  return {
    text: (value < 0 ? '-' : '') + part.text + suffix,
    title: formatNumber(value, { exact: true }) + suffix,
  };
}

// 时长写成“X 小时 Y 分钟”（日历可排工时、默认工作时间与时段草稿合计）：先四舍五入到整分钟，整点不写分钟。
function hoursMinutes(value) {
  const total = Math.round(value * 60);
  return Math.floor(total / 60) + HOURS_UNIT + (total % 60 ? ' ' + (total % 60) + ' 分钟' : '');
}

// 非零量级与差值共用同一舍入判定：有限非零值按目标 digits 舍入为 0 时写“不到 <最小步长>”，避免真实变化显示成 0。
function magnitudeParts(value, parsed) {
  const abs = Math.abs(value);
  if (value !== 0 && Number(abs.toFixed(parsed.digits)) === 0) {
    const step = formatNumber(Math.pow(10, -parsed.digits), { digits: parsed.digits, trim: true });
    return { tiny: true, step, text: '不到 ' + step };
  }
  return { tiny: false, text: formatNumber(abs, parsed) };
}

function magnitude(value, { digits = 1, trim = false } = {}) {
  if (empty(value)) return unknown;
  const parsed = numberOptions({ digits, trim }, '数值');
  if (typeof value !== 'number' || !Number.isFinite(value)) return invalid('数值');
  return magnitudeParts(value, parsed).text;
}

function directionalDelta(
  value,
  { digits = 2, trim = false, positive = '增加', negative = '减少', zero = '持平', unit = '' } = {},
) {
  if (empty(value)) return unknown;
  const parsed = numberOptions({ digits, trim }, '差值');
  if (typeof value !== 'number' || !Number.isFinite(value)) return invalid('差值');
  if (value === 0) return zero;
  const part = magnitudeParts(value, parsed);
  return (value > 0 ? positive : negative) + (part.tiny ? '' : ' ') + part.text + unit;
}

function signedDelta(value, { digits = 2, trim = false, compact = false } = {}) {
  if (empty(value)) return unknown;
  const parsed = numberOptions({ digits, trim }, '差值');
  if (typeof value !== 'number' || !Number.isFinite(value)) return invalid('差值');
  if (value === 0) return '0';
  const part = magnitudeParts(value, parsed);
  if (compact && part.tiny) return (value > 0 ? '+' : '−') + '<' + part.step;
  return (value > 0 ? '+' : '-') + part.text;
}

function signedMinutes(value) {
  return value == null ? unknown : signedDelta(value, { trim: true }) + ' 分钟';
}

// 当前报工的一项（现场当前与已撤销报工、撤销确认、报表报工记录、校准当前报工、实际甘特色块共用）：用户没填
// （库里的空值、空串，或没有资源名称）写“未填写”，其余交 formatKnown；零与原文保真，单位由 formatKnown 在有值时拼。
function currentReportValue(value, formatKnown = String) {
  return empty(value) ? '未填写' : formatKnown(value);
}

// 报工更正前后的一项，与报工导出 core/services/workbench/report/exports.py::_revision_value 同字：时刻写空格写法并保留秒，
// 数量、有效工时写原精度、不带单位，没有值写“未知”，其余一项（备注）原样，空串也原样。
const REVISION_TIMES = new Set(['actual_start', 'actual_end']);
const REVISION_NUMBERS = new Set(['completed_quantity', 'effective_processing_hours']);
const yesNo = (value) => (value ? '是' : '否');
function reportRevisionValue(key, value, { hoursApplicable }) {
  if (key === 'effective_processing_hours' && hoursApplicable === false) return notApplicable;
  if (value === null) return unknown;
  if (REVISION_TIMES.has(key)) return dateTime(value, { seconds: true });
  if (REVISION_NUMBERS.has(key)) return number(value, { exact: true });
  return value;
}

function reportHistorySummary(history) {
  return {
    first: history[0],
    latest: history[history.length - 1],
    correctionCount: history.length - 1,
  };
}

function reportTemporaryCoverTransition(history, index, { applicable }) {
  if (applicable === false) return { before: notApplicable, after: notApplicable, text: notApplicable, changed: false };
  const after = yesNo(history[index].temporary_cover);
  if (index === 0) return { before: '新增，无原值', after, text: after, changed: false };
  const before = yesNo(history[index - 1].temporary_cover);
  return { before, after, text: before + ' → ' + after, changed: before !== after };
}

// 已是中文的消息列表写成一格，与导出 core/services/workbench/facts/export_cells.py::messages_text 同字：
// 用“；”连接；核过没有缺项写“无”。
function issueText(messages) {
  return messages.length ? messages.join('；') : '无';
}

// 资源展示统一为“编码 · 名称”，按完整编码前缀去重，避免 M1 误吞 M10。
function resourceLabel(code, label) {
  if (empty(code)) return empty(label) ? unknown : label;
  if (empty(label) || label === code) return code;
  if (label.startsWith(code)) {
    const match = /^(?:\s*·\s*|\s+)(\S[\s\S]*)$/.exec(label.slice(code.length));
    if (match) return code + ' · ' + match[1];
  }
  return code + ' · ' + label;
}

const WorkbenchFormat = Object.freeze({
  dateTime,
  compactDateTime,
  dateTimeWithTitle,
  rangeParts,
  compactRange,
  rangeWithTitle,
  date,
  instant,
  number,
  integerText,
  percent,
  efficiency,
  hours,
  hoursWithTitle,
  hoursMinutes,
  magnitude,
  directionalDelta,
  signedDelta,
  signedMinutes,
  currentReportValue,
  reportRevisionValue,
  reportHistorySummary,
  reportTemporaryCoverTransition,
  issueText,
  resourceLabel,
});
export {
  dateTime,
  compactDateTime,
  dateTimeWithTitle,
  rangeParts,
  compactRange,
  rangeWithTitle,
  date,
  instant,
  number,
  integerText,
  percent,
  efficiency,
  hours,
  hoursWithTitle,
  hoursMinutes,
  magnitude,
  directionalDelta,
  signedDelta,
  signedMinutes,
  currentReportValue,
  reportRevisionValue,
  reportHistorySummary,
  reportTemporaryCoverTransition,
  issueText,
  resourceLabel,
  WorkbenchFormat,
};
export default WorkbenchFormat;
