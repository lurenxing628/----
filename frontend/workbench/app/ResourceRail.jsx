import React from './shared/runtime/react.js';
import C from './resource-contract.js';
import { Button, Icon, MetricValue } from './ResourceControls.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { errorText } from './WorkbenchReferences.jsx';

// 假期默认效率不是 known 时查这张表，后端只产出这两种（calendar_summary.py 的 _holiday_efficiency）。
const labels = { not_configured: '未填写', unavailable: '暂无数据' };
const weekdays = ['一', '二', '三', '四', '五', '六', '日'];
const amount = (value) => WorkbenchFormat.number(value, { digits: 1 });
const integer = (value) => WorkbenchFormat.number(value, { digits: 0 });
const countLabels = { ...WorkbenchTerms.resource_statuses, leave: '请假', pending_review: '待复核' };
const chipOrder = ['process', 'material', 'op_int', 'machine', 'operator', 'op_ext', 'supplier'];
// 汇总读取失败时，非 kit 错误（TypeError 等）显示这句。
const READ_FALLBACK = '产能链读取失败，请刷新后重试。';
// 首次展开；手动选择在同一页会话内跨节点保留，不因窗口尺寸改变而重置。
const COLLAPSED_CHOICE_KEY = 'aps_resource_rail_collapsed';
function readCollapsedChoice() {
  try {
    const value = sessionStorage.getItem(COLLAPSED_CHOICE_KEY);
    return { collapsed: value === 'true' ? true : value === 'false' ? false : null, error: '' };
  } catch (_) {
    return { collapsed: null, error: '无法读取产能链显示设置，当前已展开，仍可手动收起。' };
  }
}
function processText(item) {
  if (!item || item.status === 'unavailable') return { lead: '工艺阶段暂无数据', pending: '', lines: [] };
  if (item.status === 'zero') return { lead: '暂无零件', pending: '', lines: [] };
  const counts = item.counts;
  return {
    lead: '已就绪 ' + counts.ready + ' / ' + counts.total + ' 项',
    pending: [
      ['route', '待路线'],
      ['source', '待归属'],
      ['hours', '待工时'],
    ]
      .filter(([key]) => counts[key] > 0)
      .map(([key, label]) => label + ' ' + counts[key])
      .join(' · '),
    lines: [
      '待补：路线 ' + counts.route + ' / 归属 ' + counts.source + ' / 工时 ' + counts.hours,
      '已齐：路线 ' +
        counts.route_confirmed +
        ' / 归属 ' +
        counts.source_confirmed +
        ' / 工时 ' +
        counts.hours_confirmed,
    ],
  };
}
function itemLines(items, key) {
  if (!items || key === 'process' || key === 'material' || key === 'calendar') return [];
  const counts = items[key].counts;
  const states = Object.keys(countLabels)
    .filter((state) => counts[state] > 0)
    .map((state) => countLabels[state] + ' ' + integer(counts[state]));
  const facts =
    key === 'op_int'
      ? [
          ['without_machines', '未关联设备'],
          ['available_operators', '匹配人员'],
        ]
      : key === 'op_ext'
        ? [
            ['merge_mode_unset', '周期规则未设'],
            ['available_suppliers', '匹配供应商'],
          ]
        : [];
  facts.forEach(([field, label]) => states.push(label + ' ' + integer(counts[field])));
  return states;
}
// 这一天的工作窗口逐段写（段间午休照样断开）：起点已在次日的段、终点跨过零点的段写“次日”。
const clock = (text) => text.slice(11, 16);
const windowText = (date, item) =>
  (item.start.slice(0, 10) === date ? '' : '次日 ') +
  clock(item.start) +
  '–' +
  (item.end.slice(0, 10) === item.start.slice(0, 10) ? '' : '次日 ') +
  clock(item.end);
function dayText(day) {
  const origin = day.explicit ? '单独设置' : '按默认（未单独设置）';
  const value = day.effective;
  return (
    day.date +
    ' · ' +
    origin +
    '\n' +
    (value.windows.map((item) => windowText(day.date, item)).join('、') || '无工作时段') +
    (value.crosses_midnight ? '（跨夜，归班次起始日）' : '') +
    '\n班次 ' +
    WorkbenchFormat.hours(value.hours) +
    ' × 效率 ' +
    WorkbenchFormat.efficiency(value.efficiency) +
    '；折算标准工时 ' +
    WorkbenchFormat.hours(value.effective_hours) +
    '\n普通件 ' +
    (value.allow_normal ? '允许' : '不允许') +
    ' / 急件及特急件 ' +
    (value.allow_urgent ? '允许' : '不允许') +
    (value.rest_reason === 'priorities_disabled' ? '；普通件和急件都不许可，但班次工时不是 0' : '')
  );
}
function CalendarSummary({ value, error, loading, node, disabled, onNode }) {
  const stats = value && value.stats,
    standard = value && value.standard_hours;
  const standardText = standard ? WorkbenchFormat.hours(standard.value) : '暂无数据';
  // 未读到或读取失败时整份周格用占位日：没有班次，逐格显示“未知”。
  const days = value
    ? value.days
    : weekdays.map((label, index) => ({ weekday: index, date: label, status: 'unavailable' }));
  const source = stats
    ? stats.configured_days === 0
      ? '本周全部按默认规则'
      : '单独设置 ' + integer(stats.configured_days) + ' 天 · 按默认 ' + integer(stats.default_days) + ' 天'
    : '来源暂无数据';
  const differentPriorities =
    stats &&
    (stats.normal_effective_hours !== stats.effective_hours || stats.urgent_effective_hours !== stats.effective_hours);
  return (
    <button
      type="button"
      className="hb-block hero hb-cal-block"
      aria-label="工作日历 · 全局"
      style={{ font: 'inherit', color: 'inherit', textAlign: 'left' }}
      disabled={disabled}
      aria-pressed={node === 'calendar'}
      onClick={() => onNode('calendar')}
    >
      <span className="rail-calendar-summary">
        <span className="rail-calendar-heading">
          <span className="hb-bhead">
            <span className="hb-bdot cal" />
            <span className="hb-bname">工作日历</span>
            <span className="hb-bmeas">自制 · 全局</span>
          </span>
          <span className="rail-calendar-range">
            <MetricValue pending={loading}>
              {value ? value.week_start + ' 至 ' + value.week_end : '日期暂无数据'}
            </MetricValue>
          </span>
        </span>
        <span className="rail-calendar-stats">
          <span className="rail-calendar-stat" data-calendar-week-hours>
            <span className="rail-calendar-stat-label">本周折算标准工时</span>{' '}
            <span className="rail-calendar-stat-value">
              <MetricValue pending={loading}>
                {stats ? WorkbenchFormat.hours(stats.effective_hours) : '暂无数据'}
              </MetricValue>
            </span>
          </span>
          <span className="rail-calendar-stat">
            <span className="rail-calendar-stat-label">工作日</span>
            <span className="rail-calendar-stat-value">
              <MetricValue pending={loading}>{stats ? integer(stats.work_days) + ' 天' : '暂无数据'}</MetricValue>
            </span>
          </span>
          <span className="rail-calendar-stat">
            <span className="rail-calendar-stat-label">休息 / 禁排</span>
            <span className="rail-calendar-stat-value">
              <MetricValue pending={loading}>{stats ? integer(stats.rest_days) + ' 天' : '暂无数据'}</MetricValue>
            </span>
          </span>
        </span>
        {differentPriorities && (
          <span className="rail-calendar-facts" title="普通件和急件可共用同一时段，两项折算标准工时不能相加。">
            普通件折算 {WorkbenchFormat.hours(stats.normal_effective_hours)} · 急件折算{' '}
            {WorkbenchFormat.hours(stats.urgent_effective_hours)}
          </span>
        )}
      </span>
      <span className="rail-calendar-week">
        <span className="rail-calendar-unit">每日折算标准工时（小时）</span>
        <span className="hb-cal-strip">
          {days.map((day) => {
            const effective = day.effective,
              rest = effective && effective.is_rest;
            return (
              <span
                className={'hb-seg' + (rest ? ' rest' : '') + (!loading && !effective ? ' unavailable' : '')}
                key={day.date}
                data-calendar-date={day.date}
                data-calendar-source={day.source}
                data-calendar-status={day.status}
                title={value ? dayText(day) : loading ? '正在读取工作日历' : error || '工作日历暂无数据'}
              >
                <span className="hb-sl">{weekdays[day.weekday]}</span>
                <span className="rail-day-value">
                  <MetricValue pending={loading}>
                    {effective
                      ? rest
                        ? effective.rest_reason === 'priorities_disabled'
                          ? '禁排'
                          : '休息'
                        : amount(effective.effective_hours)
                      : '未知'}
                  </MetricValue>
                </span>
              </span>
            );
          })}
        </span>
        <span className="rail-calendar-source">
          <MetricValue pending={loading}>
            {source} · <span className="rail-calendar-shift">标准班次 {standardText} / 日</span>
          </MetricValue>
        </span>
      </span>
    </button>
  );
}
function ResourceRail({ node, counts, onNode, onNavigate, disabled }) {
  const summary = counts.summary,
    data = summary.result && summary.result.data,
    items = data ? data.readiness.items : null,
    calendar = data ? data.calendar : null;
  const [choice, setChoice] = React.useState(readCollapsedChoice);
  const compact = choice.collapsed === true;
  const process = compact ? null : processText(items && items.process);
  function toggle() {
    const next = !compact;
    let error = '';
    try {
      sessionStorage.setItem(COLLAPSED_CHOICE_KEY, String(next));
    } catch (_) {
      error = '无法保存产能链显示设置，当前显示已切换；重新打开时可能恢复原设置。';
    }
    setChoice({ collapsed: next, error });
  }
  const readError = summary.error && errorText(summary.error, READ_FALLBACK);
  const countText = (key) => {
    const item = counts[key];
    return item.total !== null
      ? integer(item.total) + ' ' + C.nodes[key].unit
      : summary.loading
        ? '未读取'
        : '暂无数据';
  };
  const notices = [
    ...new Set(
      [
        readError,
        ...(data
          ? [
              ...items.process.issues.map((issue) => C.nodes.process.label + '：' + issue.message),
              ...calendar.holiday_default_efficiency.issues.map((issue) => '假期默认效率：' + issue.message),
            ]
          : []),
      ].filter(Boolean),
    ),
  ];
  const tile = (key, tone) => {
    const text = countText(key);
    const lines = itemLines(items, key),
      issues = key === 'process' && items ? items.process.issues.map((issue) => issue.message) : [];
    return (
      <button
        type="button"
        className={'hb-tile ' + tone}
        key={key}
        disabled={disabled}
        data-rail-node={key}
        title={[C.nodes[key].label, ...lines, ...issues, readError].filter(Boolean).join('；')}
        aria-pressed={node === key}
        onClick={() => onNode(key)}
      >
        <span className={'hb-tico ' + tone}>
          <Icon name={C.nodes[key].icon} />
        </span>
        <span className="hb-tbody">
          <span className="rail-tile-title">
            <span className="hb-tname">{C.nodes[key].label}</span>
            <span className="hb-tmeta">
              <MetricValue pending={summary.loading}>{text}</MetricValue>
            </span>
          </span>
          {key === 'process' ? (
            <>
              <span className="hb-tmeta rail-process-progress">
                <MetricValue pending={summary.loading}>{process.lead}</MetricValue>
              </span>
              {process.pending && <span className="hb-tmeta rail-pending">{process.pending}</span>}
            </>
          ) : (
            lines.length > 0 && (
              <span className="rail-tile-facts">
                {lines.map((line) => (
                  <span className="hb-tmeta" key={line}>
                    <MetricValue pending={summary.loading}>{line}</MetricValue>
                  </span>
                ))}
              </span>
            )
          )}
        </span>
      </button>
    );
  };
  const lane = (label, tone, keys) => (
    <div className={'hb-lane ' + (tone === 'int' ? 'intl' : 'extl')}>
      <div className="hb-lane-head">
        <span className="hb-lane-dot" />
        <span className="hb-lane-name">{label}</span>
        <span className="hb-lane-meas">{tone === 'int' ? '按工时排产' : '按自然日周期'}</span>
      </div>
      <div
        className={'hb-lane-row rail-resource-links' + (keys.length === 2 ? ' rail-resource-pair' : '')}
        data-resource-source={keys[0]}
        data-resource-targets={keys.slice(1).join(' ')}
      >
        <div className="rail-branch-source">{tile(keys[0], tone)}</div>
        <span className={'rail-branch-link' + (keys.length > 2 ? ' fork' : '')} aria-hidden="true">
          <Icon name="arrow-right" />
        </span>
        <div className="rail-branch-targets">{keys.slice(1).map((key) => tile(key, tone))}</div>
      </div>
    </div>
  );
  const chip = (key) => (
    <button
      type="button"
      key={key}
      data-rail-node={key}
      aria-pressed={node === key}
      disabled={disabled}
      title={[C.nodes[key].label, itemLines(items, key).join(' / ')].filter(Boolean).join('；')}
      onClick={() => onNode(key)}
    >
      <Icon name={C.nodes[key].icon} />
      <span>{C.nodes[key].label}</span>
      {key !== 'calendar' && (
        <b>
          <MetricValue pending={summary.loading}>{countText(key)}</MetricValue>
        </b>
      )}
    </button>
  );
  return (
    <section
      className={'rail' + (compact ? ' rail-collapsed' : '')}
      data-collapsed={compact ? 'true' : 'false'}
      aria-label="产能链"
      aria-busy={!!summary.loading}
    >
      <div className="rail-bar">
        <span className="rail-cap">产能链</span>
        {summary.loading && (
          <span className="rail-read-state" role="status">
            正在读取…
          </span>
        )}
        <Button
          className="btn link rail-toggle"
          icon={compact ? 'chevron-down' : 'chevron-up'}
          aria-expanded={!compact}
          onClick={toggle}
        >
          {compact ? '展开产能链' : '收起产能链'}
        </Button>
      </div>
      {choice.error && (
        <p className="muted" role="alert">
          {choice.error}
        </p>
      )}
      {notices.length > 0 && (
        <ul className="rail-notices" role="alert">
          {notices.map((text) => (
            <li key={text}>{text}</li>
          ))}
        </ul>
      )}
      {compact && (
        <div className="seg rail-compact" role="group" aria-label="产能链快捷切换">
          {chipOrder.concat('calendar').map(chip)}
        </div>
      )}
      {!compact && (
        <>
          <div className="flow">
            <div className="hb-hub" style={{ width: '100%' }}>
              <div className="hb-block hero rail-input">
                <div className="hb-bhead">
                  <span className="hb-bdot io" />
                  <span className="hb-bname">工艺与物料</span>
                </div>
                <div className="hb-bbody">
                  {tile('process', 'io')}
                  {tile('material', 'io')}
                </div>
              </div>
              <div className="hb-flowarr" aria-hidden="true">
                <Icon name="arrow-right" />
              </div>
              <div className="hb-block hero hb-ops">
                <div className="hb-bhead">
                  <span className="hb-bdot fk" />
                  <span className="hb-bname">加工资源</span>
                </div>
                <div className="hb-bbody">
                  {lane('自制链', 'int', ['op_int', 'machine', 'operator'])}
                  {lane('外协链', 'ext', ['op_ext', 'supplier'])}
                </div>
              </div>
              <div className="hb-flowarr" aria-hidden="true">
                <Icon name="arrow-right" />
              </div>
              <CalendarSummary
                value={calendar}
                loading={summary.loading}
                error={readError}
                node={node}
                disabled={disabled}
                onNode={onNode}
              />
            </div>
          </div>
          <div className="rail-foot">
            <div className="hb-r-top">
              {(process.lines.length > 0 || calendar) && (
                <details className="rail-details">
                  <summary>工艺资料进度与日历规则</summary>
                  <div className="rail-detail-content">
                    {process.lines.length > 0 && (
                      <div>
                        <strong>工艺资料进度</strong>
                        {process.lines.map((line) => (
                          <p key={line}>{line}</p>
                        ))}
                      </div>
                    )}
                    {calendar && (
                      <div>
                        <strong>工作日历规则</strong>
                        <p>{calendar.basis}</p>
                        <p>工厂日期 {calendar.factory_today} · 按班次起始日统计</p>
                        <p>折算标准工时按许可时段乘以效率计算。普通件和急件可共用同一时段，两项不能相加。</p>
                        <p>
                          假期录入默认效率：
                          {calendar.holiday_default_efficiency.status === 'known'
                            ? WorkbenchFormat.efficiency(calendar.holiday_default_efficiency.value)
                            : labels[calendar.holiday_default_efficiency.status]}
                          。{calendar.holiday_default_efficiency.basis}
                        </p>
                      </div>
                    )}
                  </div>
                </details>
              )}
              <span className="hb-r-spacer" />
              <Button
                className="hb-r-next"
                icon="arrow-right"
                disabled={disabled}
                onClick={() => onNavigate('batches')}
              >
                下一步 · 批次管理
              </Button>
            </div>
          </div>
        </>
      )}
    </section>
  );
}

export { ResourceRail };
export default ResourceRail;
