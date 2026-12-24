// 导出 CSV 的单元格写法，规则与后端 core/services/workbench/facts/export_cells.py 相同：行里的类型就是这一格的写法，
// number 按数写，字符串是文本；代号、是否、时刻在组行时已经写成最终的样子。
// 数字样式的文本：整数、小数、科学计数，可带正负号（与后端 NUMERIC_TEXT 同一口径，\p{Nd} 即 Python 的 \d）。
// 不加撇时表格会把 000001 读成 1、把 1234567890123456 写成科学计数、把 1e5 读成 100000。
const NUMERIC_TEXT = /^[+-]?(?:\p{Nd}+(?:\.\p{Nd}*)?|\.\p{Nd}+)(?:[eE][+-]?\p{Nd}+)?$/u;
// 公式前缀：去掉开头空白后以 = + - @ 开头，或首字符是制表、回车、换行（与后端 sanitize_export_cell 相同）。
const FORMULA_PREFIX = /^(?:\s*[=+@-]|[\t\r\n])/;

// 一个 CSV 格：空值写空；数按数写；文本凡是以单撇开头、数字样式或公式前缀一律加一撇，其余原样；文本格一律加双引号。
function csvCell(value) {
  if (typeof value === 'number') return String(value);
  const text = String(value == null ? '' : value);
  return (
    '"' +
    (NUMERIC_TEXT.test(text) || FORMULA_PREFIX.test(text) || text.startsWith("'") ? "'" + text : text).replace(
      /"/g,
      '""',
    ) +
    '"'
  );
}

// 工厂本地时刻写成 YYYY-MM-DD HH:MM:SS：把日期与时刻之间的 T 换成空格，秒与小数秒按已存原样保留；没有时刻的格子保持空。
function localTimeText(value) {
  return value == null ? value : value.replace('T', ' ');
}

// 是否格写“是 / 否”；入参是布尔。
function booleanText(value) {
  return value ? '是' : '否';
}

export { csvCell, localTimeText, booleanText };
export default { csvCell, localTimeText, booleanText };
