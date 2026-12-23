// 工作台前端唯一的契约原语：形状谓词、深比较、工厂日历日期、工厂本地时间与统一错误对象。
// 统一错误对象：{ message, code, fields, conflicts, status, requestRef }。

const object = (value) => value !== null && typeof value === 'object' && !Array.isArray(value);
const text = (value) => typeof value === 'string';
const nonempty = (value) => typeof value === 'string' && value.length > 0;
// 后端永久编号：48 位小写十六进制。
const ref48 = (value) => typeof value === 'string' && /^[0-9a-f]{48}$/.test(value);
// 后端回执与请求编号：32 位小写十六进制。
const hex32 = (value) => typeof value === 'string' && /^[0-9a-f]{32}$/.test(value);
// 后端快照、预检与写入令牌：32 位 URL 安全字符。十六进制的回执编号不用它。
const token32 = (value) => typeof value === 'string' && /^[A-Za-z0-9_-]{32}$/.test(value);
// 正式、候选甘特与试调共用的搜索词：最多 200 字（后端 core/models/workbench_trial.py 的 is_search_text 同一口径）。
// 搜索框按它限长，页面定位、试调显示范围和试调查看偏好按它准入。
const SEARCH_MAX_LENGTH = 200;
const isSearchText = (value) => typeof value === 'string' && value.length <= SEARCH_MAX_LENGTH;

function canonical(value) {
  return JSON.stringify(value, (_, item) =>
    object(item)
      ? Object.keys(item)
          .sort()
          .reduce((out, key) => {
            out[key] = item[key];
            return out;
          }, {})
      : item,
  );
}
const equal = (a, b) => canonical(a) === canonical(b);
// 十进制数值字面量：允许可选正负号、小数与科学计数法（如 1e1、.5、1.），排除空白、0x/0b/0o 进制字面量与 Infinity/NaN。
const DECIMAL_TEXT = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/;
function parseDecimalText(value) {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  if (!trimmed || !DECIMAL_TEXT.test(trimmed)) return null;
  const num = Number(trimmed);
  return Number.isFinite(num) ? num : null;
}
function sameNumText(a, b) {
  const ta = a == null ? '' : String(a).trim();
  const tb = b == null ? '' : String(b).trim();
  if (ta === '' && tb === '') return true;
  const na = parseDecimalText(ta),
    nb = parseDecimalText(tb);
  if (na !== null && nb !== null) return na === nb;
  return ta === tb;
}
function sameTrimText(a, b) {
  return (a == null ? '' : String(a).trim()) === (b == null ? '' : String(b).trim());
}
// Python 3.8 str.isspace() 的精确 29 个空白码点（与 core/models/enums.py:PYTHON38_ISSPACE_CODEPOINTS 同源）。
const PY_SPACE = '[\\x09-\\x0d\\x1c-\\x20\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000]';
const BLANK_PY_SPACE = new RegExp('^' + PY_SPACE + '*$');
const TRIM_PY_SPACE = new RegExp('^' + PY_SPACE + '+|' + PY_SPACE + '+$', 'g');
const SURROUNDING_PY_SPACE = new RegExp('^' + PY_SPACE + '|' + PY_SPACE + '$');
const trimPySpace = (value) => value.replace(TRIM_PY_SPACE, '');
const isBlankPySpace = (value) => BLANK_PY_SPACE.test(value);
const hasSurroundingPySpace = (value) => SURROUNDING_PY_SPACE.test(value);
function normalizeSecondText(value) {
  const raw = value == null ? '' : String(value).trim().replace(' ', 'T');
  if (!raw) return '';
  const padded = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(raw) ? raw + ':00' : raw;
  return localSecond(padded) ? padded : raw;
}
const sameSecondText = (a, b) => normalizeSecondText(a) === normalizeSecondText(b);
function normalizeLocalTimeText(value) {
  const raw = value == null ? '' : String(value).trim().replace(' ', 'T');
  if (!raw) return '';
  const match = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?$/.exec(raw);
  if (!match) return raw;
  const second = match[2] || '00';
  const fraction = (match[3] || '').padEnd(6, '0');
  const normalized = match[1] + ':' + second + (fraction === '000000' ? '' : '.' + fraction);
  return localTime(normalized) ? normalized : raw;
}
const sameLocalTimeText = (a, b) => normalizeLocalTimeText(a) === normalizeLocalTimeText(b);
// 无序引用集合：严格区分 null/undefined（未登记）与 []（明确空集合）。
function sameRefSet(a, b) {
  if (a == null && b == null) return true;
  if (!Array.isArray(a) || !Array.isArray(b)) return false;
  const sa = new Set(a),
    sb = new Set(b);
  if (sa.size !== sb.size) return false;
  for (const item of sa) if (!sb.has(item)) return false;
  return true;
}
function samePeriods(a, b) {
  if (a === b) return true;
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
  return a.every((p, i) => {
    const q = b[i];
    return p === q || Boolean(p && q && p.start === q.start && p.end === q.end && p.day_offset === q.day_offset);
  });
}
function sameMultiset(a, b, sameItem) {
  if (a === b) return true;
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
  const used = new Array(b.length).fill(false);
  for (const left of a) {
    let matched = false;
    for (let i = 0; i < b.length; i++) {
      if (!used[i] && sameItem(left, b[i])) {
        used[i] = true;
        matched = true;
        break;
      }
    }
    if (!matched) return false;
  }
  return true;
}
function sameFieldValue(kind, a, b) {
  if (kind === 'number') return sameNumText(a, b);
  if (kind === 'trim') return sameTrimText(a, b);
  if (kind === 'second') return sameSecondText(a, b);
  if (kind === 'localTime') return sameLocalTimeText(a, b);
  if (kind === 'refSet') return sameRefSet(a, b);
  if (kind === 'periods') return samePeriods(a, b);
  return a === b;
}
// 通用三路合并：按业务字段/联动组算三方差异，服从新基线可写权限（writable=false 强制采用新基线并记入 locked）。
// 双方都改且不等价时按新基线对齐：conflicts 返纯中文业务字段名（供 reconcileNotice），conflictDetails 返结构化
// { key, label, base, local, fresh }（供调用方直接展示三方证据，不再按中文标签反查）。
function reconcileDraft(local, base, fresh, specs) {
  const next = { ...fresh };
  const conflicts = [],
    conflictDetails = [],
    locked = [];
  for (const spec of specs) {
    const writable = spec.writable !== false;
    if (Array.isArray(spec.keys)) {
      const localChanged = !spec.same(local, base);
      const remoteChanged = !spec.same(fresh, base);
      const sameAsFresh = spec.same(local, fresh);
      if (!writable) {
        if (localChanged && !sameAsFresh) locked.push(spec.label);
      } else if (localChanged && !remoteChanged) {
        for (const k of spec.keys) next[k] = local[k];
      } else if (localChanged && remoteChanged && !sameAsFresh) {
        conflicts.push(spec.label);
        const pick = (src) => Object.fromEntries(spec.keys.map((k) => [k, src[k]]));
        conflictDetails.push({
          key: spec.id || spec.keys.join('+'),
          label: spec.label,
          base: pick(base),
          local: pick(local),
          fresh: pick(fresh),
        });
      }
      continue;
    }
    const key = spec.key;
    const same = spec.same ?? ((a, b) => sameFieldValue(spec.kind, a, b));
    const localChanged = !same(local[key], base[key]);
    const remoteChanged = !same(fresh[key], base[key]);
    const sameAsFresh = same(local[key], fresh[key]);
    if (!writable) {
      if (localChanged && !sameAsFresh) locked.push(spec.label);
    } else if (localChanged && !remoteChanged) {
      next[key] = local[key];
    } else if (localChanged && remoteChanged && !sameAsFresh) {
      conflicts.push(spec.label);
      conflictDetails.push({
        key,
        label: spec.label,
        base: base[key],
        local: local[key],
        fresh: fresh[key],
      });
    }
  }
  return { draft: next, conflicts, conflictDetails, locked };
}
function reconcileNotice({ conflicts = [], locked = [] }) {
  const parts = [];
  if (conflicts.length) parts.push('以下项与最新资料同时被修改，已先按最新资料对齐：' + conflicts.join('、'));
  if (locked.length) parts.push('以下项因最新状态已锁定或改为只读，未沿用旧草稿：' + locked.join('、'));
  return parts.length ? parts.join('；') + '。请核对后再保存。' : '';
}

// 工厂日历日只做年月日算术，不经过本机 Date，结果与浏览器时区无关。
function monthDays(year, month) {
  return [
    31,
    year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0) ? 29 : 28,
    31,
    30,
    31,
    30,
    31,
    31,
    30,
    31,
    30,
    31,
  ][month - 1];
}
const monthKey = (year, month) => String(year).padStart(4, '0') + '-' + String(month).padStart(2, '0');
const dateKey = (year, month, day) => monthKey(year, month) + '-' + String(day).padStart(2, '0');
// 整月的起止日（含首尾）：日历导出与清除范围的默认值。
const monthRange = ({ year, month }) => ({
  start_date: dateKey(year, month, 1),
  end_date: dateKey(year, month, monthDays(year, month)),
});
function calendarDay(year, month, day) {
  return year >= 1 && month >= 1 && month <= 12 && day >= 1 && day <= monthDays(year, month);
}
const isDate = (value) =>
  typeof value === 'string' &&
  /^\d{4}-\d{2}-\d{2}$/.test(value) &&
  calendarDay(Number(value.slice(0, 4)), Number(value.slice(5, 7)), Number(value.slice(8)));
function dateRange(value, prefix = '') {
  const validStart = object(value) && isDate(value.start_date);
  if (!validStart || !isDate(value.end_date))
    throw failure('请选择正确的开始和结束日期。', {
      fields: [{ path: prefix + (!validStart ? 'start_date' : 'end_date'), message: '请按 2026-09-13 这样填写日期。' }],
    });
  if (value.start_date > value.end_date)
    throw failure('结束日期不能早于开始日期。', {
      fields: [{ path: prefix + 'end_date', message: '结束日期不能早于开始日期。' }],
    });
  return { start_date: value.start_date, end_date: value.end_date };
}
// 按日历逐日挪动 YYYY-MM-DD。
function moveDay(value, offset) {
  let [year, month, day] = value.split('-').map(Number);
  const direction = Math.sign(offset);
  for (let i = 0; i < Math.abs(offset); i++) {
    day += direction;
    if (day < 1) {
      month--;
      if (month === 0) {
        year--;
        month = 12;
      }
      day = monthDays(year, month);
    }
    if (day > monthDays(year, month)) {
      day = 1;
      month++;
      if (month === 13) {
        year++;
        month = 1;
      }
    }
  }
  return dateKey(year, month, day);
}
// “今天”“本月”取本机日期，是唯一读本机时钟的日期原语。
function today() {
  const now = new Date();
  return dateKey(now.getFullYear(), now.getMonth() + 1, now.getDate());
}
function thisMonth() {
  const now = new Date();
  return { year: now.getFullYear(), month: now.getMonth() + 1 };
}

// 后端时间唯一由 isoformat() 写出：没有小数，或正好 6 位且不全为 0。只认这种规范形状，按真实日历判定。
function localTime(value) {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.(?!000000$)\d{6})?(?![\s\S])/.test(value))
    return false;
  const [year, month, day, hour, minute, second] = value.slice(0, 19).split(/[-T:]/).map(Number);
  return calendarDay(year, month, day) && hour < 24 && minute < 60 && second < 60;
}
// 秒级时间：信封 as_of、报工与外协登记。
const localSecond = (value) => localTime(value) && value.length === 19;
// 本机当前秒级时间（YYYY-MM-DDTHH:MM:SS），供报工与外协显式填入当前时刻。
function localNow(now = new Date()) {
  const pad = (value) => String(value).padStart(2, '0');
  return (
    dateKey(now.getFullYear(), now.getMonth() + 1, now.getDate()) +
    'T' +
    pad(now.getHours()) +
    ':' +
    pad(now.getMinutes()) +
    ':' +
    pad(now.getSeconds())
  );
}

const failures = new WeakSet();
function failure(
  message,
  { code = null, fields = [], conflicts = [], status = null, requestRef = null, confirmedUncommitted = false } = {},
) {
  const error = Object.assign(new Error(message), {
    code,
    fields,
    conflicts,
    status,
    requestRef,
    confirmedUncommitted: Boolean(confirmedUncommitted),
  });
  failures.add(error);
  return error;
}
const isFailure = (error) => failures.has(error);
// 领域校验函数：领域给出本领域数据不完整时的通用文案与错误选项，调用处可换成具体文案。
const checker =
  (fallback, details) =>
  (valid, message = fallback) => {
    if (!valid) throw failure(message, details);
  };
// 唯一共享 SQLite 命令回执定型点：T.command 已保证 payload 为 ok===true 对象，这里校验 result / 32 位十六进制 receipt_ref / data 对象，交出定型回执。
function commandReceipt(payload, allowedResults, message = '保存结果不完整，请刷新页面核对最新状态。') {
  if (!allowedResults.includes(payload.result) || !hex32(payload.receipt_ref) || !object(payload.data))
    throw failure(message);
  return payload;
}

const APSContractKit = {
  object,
  text,
  nonempty,
  ref48,
  hex32,
  token32,
  SEARCH_MAX_LENGTH,
  isSearchText,
  canonical,
  equal,
  parseDecimalText,
  sameNumText,
  sameTrimText,
  trimPySpace,
  isBlankPySpace,
  hasSurroundingPySpace,
  normalizeSecondText,
  sameSecondText,
  sameLocalTimeText,
  sameRefSet,
  samePeriods,
  sameMultiset,
  sameFieldValue,
  reconcileDraft,
  reconcileNotice,
  monthDays,
  monthKey,
  dateKey,
  monthRange,
  isDate,
  dateRange,
  moveDay,
  today,
  thisMonth,
  localTime,
  localSecond,
  localNow,
  failure,
  isFailure,
  checker,
  commandReceipt,
};
export {
  object,
  text,
  nonempty,
  ref48,
  hex32,
  token32,
  SEARCH_MAX_LENGTH,
  isSearchText,
  canonical,
  equal,
  parseDecimalText,
  sameNumText,
  sameTrimText,
  trimPySpace,
  isBlankPySpace,
  hasSurroundingPySpace,
  normalizeSecondText,
  sameSecondText,
  sameLocalTimeText,
  sameRefSet,
  samePeriods,
  sameMultiset,
  sameFieldValue,
  reconcileDraft,
  reconcileNotice,
  monthDays,
  monthKey,
  dateKey,
  monthRange,
  isDate,
  dateRange,
  moveDay,
  today,
  thisMonth,
  localTime,
  localSecond,
  localNow,
  failure,
  isFailure,
  checker,
  commandReceipt,
  APSContractKit,
};
export default APSContractKit;
