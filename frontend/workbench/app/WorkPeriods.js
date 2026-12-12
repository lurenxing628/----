const clock = value => typeof value === 'string' && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(value);
const minutes = value => Number(value.slice(0, 2)) * 60 + Number(value.slice(3));

function bounds(row) {
  const start = minutes(row.start), end = minutes(row.end), offset = row.day_offset * 1440;
  return [start + offset, end + offset + (end <= start ? 1440 : 0)];
}

function inspect(value) {
  if (!Array.isArray(value) || value.length > 8) return { error: '每天最多填写 8 个工作时段。', hours: null };
  let previous = null, first = null, totalMinutes = 0;
  for (const row of value) {
    if (!clock(row.start) || !clock(row.end)) return { error: '请补齐每段开始和结束时刻。', hours: null };
    if (![0, 1].includes(row.day_offset) || first === null && row.day_offset !== 0) return { error: '首段须从当天开始。', hours: null };
    const [low, high] = bounds(row);
    if (first === null) first = low;
    if (previous !== null && low < previous) return { error: '工作时段应按时间先后填写，不能重叠。', hours: null };
    if (high > first + 1440) return { error: '全部工作时段不能跨越超过 24 小时。', hours: null };
    previous = high;
    totalMinutes += high - low;
  }
  return { error: null, hours: totalMinutes / 60 };
}

function validate(value) {
  return inspect(value).error;
}

function hours(value) {
  return inspect(value).hours;
}

const duration = value => { const total = Math.round(value * 60); return Math.floor(total / 60) + ' 小时' + (total % 60 ? ' ' + total % 60 + ' 分钟' : ''); };

function describe(value) {
  return value.map(row => (row.day_offset ? '次日 ' : '') + row.start + '–'
    + (row.end <= row.start ? '次日 ' : '') + row.end).join('、') || '无工作时段';
}

// 工作日却没有可排工时：全局日历和个人日历编辑这一天时按草稿实时显示，不拦保存。事实句与日历文件导入预检
// （calendar_files/files.py 的 zero_hour_workday_note）相同，后半句的操作提示针对表单控件：只补时段、两项许可都不允许仍排不了产。
const zeroHoursNote = '这一天是工作日，但可排工时是 0，排产时一道工序也排不进来。要上班请填写工作时间，并把要排的类别设为允许；要休息请改选休息。';

const APSWorkPeriods = { inspect, validate, hours, describe, duration, zeroHoursNote };
export { inspect, validate, hours, describe, duration, zeroHoursNote, APSWorkPeriods };
export default APSWorkPeriods;
