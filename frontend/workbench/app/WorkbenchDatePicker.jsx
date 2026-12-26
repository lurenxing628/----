import ResourceControls from './ResourceControls.jsx';
import { dateKey, monthDays, moveDay, today } from './shared/contract/kit.js';
import React from './shared/runtime/react.js';
import M from './WorkbenchDatePickerModel.js';

const weekdays = ['一', '二', '三', '四', '五', '六', '日'];

function NavButton({ name, icon, ...props }) {
  const { Icon } = ResourceControls;
  return (
    <button {...props} type="button" className="btn wb-picker-nav" title={name} aria-label={name}>
      <Icon name={icon} />
    </button>
  );
}

function NumberField({ label, value, maximum, width = 2, onChange, initial }) {
  const { Icon } = ResourceControls;
  const id = React.useId();
  const inputRef = React.useRef(null);
  const invalid = value !== '' && Number(value) > maximum;
  function change(next) {
    if (new RegExp('^\\d{0,' + width + '}$').test(next)) onChange(next);
  }
  function increment(delta, buttonNode = null) {
    const next = value === '' ? (delta > 0 ? 0 : maximum) : Number(value) + delta;
    if (next >= 0 && next <= maximum) {
      const willDisable = delta > 0 ? next >= maximum : next <= 0;
      if (willDisable && buttonNode && document.activeElement === buttonNode && inputRef.current) {
        inputRef.current.focus({ preventScroll: true });
      }
      onChange(M.pad(next, width));
    }
  }
  return (
    <div className="wb-picker-field">
      <label htmlFor={id}>{label}</label>
      <div className="wb-picker-input">
        <input
          ref={inputRef}
          id={id}
          className="wb-number-input"
          type="text"
          inputMode="numeric"
          autoComplete="off"
          value={value}
          maxLength={width}
          placeholder={'-'.repeat(width)}
          data-picker-initial={initial || undefined}
          aria-invalid={invalid || undefined}
          onChange={(event) => change(event.target.value)}
          onBlur={() => {
            if (value && !invalid) onChange(M.pad(Number(value), width));
          }}
          onKeyDown={(event) => {
            if (['ArrowUp', 'ArrowDown'].includes(event.key)) {
              event.preventDefault();
              event.stopPropagation();
              increment(event.key === 'ArrowUp' ? 1 : -1);
            }
          }}
        />
        <span className="wb-number-stepper">
          {[1, -1].map((delta) => (
            <button
              key={delta}
              type="button"
              className="wb-number-step"
              aria-label={(delta > 0 ? '增加' : '减少') + label}
              title={(delta > 0 ? '增加' : '减少') + label}
              disabled={value !== '' && (delta > 0 ? Number(value) >= maximum : Number(value) <= 0)}
              onMouseDown={(event) => event.preventDefault()}
              onClick={(event) => increment(delta, event.currentTarget)}
            >
              <span className={'wb-picker-chevron' + (delta > 0 ? ' is-flipped' : '')}>
                <Icon name="chevron-down" />
              </span>
            </button>
          ))}
        </span>
      </div>
    </div>
  );
}

function TimeFields({ time, units, onChange, initial }) {
  const fields = [
    ['hour', '时', 23],
    ['minute', '分', 59],
  ].concat(
    units.seconds ? [['second', '秒', 59]] : [],
    units.fraction ? [['fraction', units.digits === 6 ? '微秒' : '毫秒', 10 ** units.digits - 1]] : [],
  );
  return (
    <div
      className="wb-picker-fields"
      role="group"
      aria-label="时间（24小时制）"
      data-columns={fields.length}
      data-fraction-digits={units.fraction ? units.digits : undefined}
    >
      {fields.map(([key, label, maximum]) => (
        <NumberField
          key={key}
          label={label}
          maximum={maximum}
          width={key === 'fraction' ? units.digits : 2}
          initial={initial && key === 'hour'}
          value={time[key]}
          onChange={(value) => onChange({ ...time, [key]: value })}
        />
      ))}
    </div>
  );
}

function DateGrid({ view, cursor, selected, props, root, onBrowse, onChoose }) {
  const first = view.slice(0, 7) + '-01',
    leading = M.weekday(first),
    count = monthDays(Number(view.slice(0, 4)), Number(view.slice(5, 7)));
  const dates = Array.from({ length: 42 }, (_, index) => {
    const offset = index - leading;
    if ((first === '0001-01-01' && offset < 0) || (first === '9999-12-01' && offset >= count)) return null;
    return moveDay(first, offset);
  });
  function keydown(event, day) {
    const offsets = {
      ArrowLeft: -1,
      ArrowRight: 1,
      ArrowUp: -7,
      ArrowDown: 7,
      Home: -M.weekday(day),
      End: 6 - M.weekday(day),
    };
    let next;
    if (Object.hasOwn(offsets, event.key)) next = moveDay(day, offsets[event.key]);
    else if (['PageUp', 'PageDown'].includes(event.key))
      next = M.moveMonth(day, (event.key === 'PageUp' ? -1 : 1) * (event.shiftKey ? 12 : 1));
    else if (['Enter', ' '].includes(event.key)) {
      event.preventDefault();
      event.stopPropagation();
      onChoose(day, true);
      return;
    } else return;
    event.preventDefault();
    event.stopPropagation();
    onBrowse(next, true);
  }
  const currentDay = today();
  return (
    <div
      className="wb-picker-grid"
      ref={root}
      role="grid"
      aria-label={view.slice(0, 4) + ' 年 ' + Number(view.slice(5, 7)) + ' 月'}
    >
      <div role="row" className="wb-picker-row">
        {weekdays.map((day) => (
          <span role="columnheader" className="wb-picker-weekday" key={day}>
            周{day}
          </span>
        ))}
      </div>
      {Array.from({ length: 6 }, (_, week) => (
        <div role="row" key={week} className="wb-picker-row">
          {dates.slice(week * 7, week * 7 + 7).map((day, index) => {
            if (!day) return <span key={'empty-' + index} role="gridcell" />;
            const allowed = M.daySelectable(props, day),
              outside = day.slice(0, 7) !== view.slice(0, 7);
            return (
              <button
                key={day}
                type="button"
                role="gridcell"
                data-date={day}
                data-outside={outside || undefined}
                className={'wb-picker-day' + (outside ? ' is-outside' : '') + (day === selected ? ' is-selected' : '')}
                aria-label={day}
                title={day + (allowed ? '' : '（不可选）')}
                aria-selected={day === selected}
                aria-disabled={!allowed}
                aria-current={day === currentDay ? 'date' : undefined}
                tabIndex={day === cursor ? 0 : -1}
                data-picker-initial={day === cursor || undefined}
                onFocus={() => {
                  if (day !== cursor) onBrowse(day, false, true);
                }}
                onKeyDown={(event) => keydown(event, day)}
                onClick={() => {
                  if (allowed) onChoose(day, true);
                }}
              >
                {Number(day.slice(8))}
              </button>
            );
          })}
        </div>
      ))}
    </div>
  );
}

function MonthGrid({ view, cursor, selected, props, root, onBrowse, onChoose, browseMonth }) {
  const year = view.slice(0, 4),
    selectedMonth = selected.slice(0, 7),
    currentMonth = today().slice(0, 7);
  const availability = React.useMemo(
    () => Array.from({ length: 12 }, (_, index) => M.monthSelectable(props, year + '-' + M.pad(index + 1))),
    [year, props.type, props.value, props.valueAttribute, props.min, props.max, props.step],
  );
  function keydown(event, key) {
    const month = Number(key.slice(5)),
      offsets = {
        ArrowLeft: -1,
        ArrowRight: 1,
        ArrowUp: -3,
        ArrowDown: 3,
        Home: -((month - 1) % 3),
        End: 2 - ((month - 1) % 3),
        PageUp: -12,
        PageDown: 12,
      };
    if (Object.hasOwn(offsets, event.key)) {
      const boundary =
        (event.key === 'PageUp' && key.startsWith('0001-')) || (event.key === 'PageDown' && key.startsWith('9999-'));
      event.preventDefault();
      event.stopPropagation();
      onBrowse(boundary ? key + '-01' : M.moveMonth(key, offsets[event.key]), true);
    } else if (['Enter', ' '].includes(event.key)) {
      event.preventDefault();
      event.stopPropagation();
      onChoose(key);
    }
  }
  return (
    <div className="wb-picker-grid wb-picker-months" ref={root} role="grid" aria-label={view.slice(0, 4) + ' 年月份'}>
      {Array.from({ length: 4 }, (_, row) => (
        <div role="row" className="wb-picker-row" key={row}>
          {Array.from({ length: 3 }, (_, column) => {
            const number = row * 3 + column + 1,
              key = year + '-' + M.pad(number),
              allowed = availability[number - 1];
            return (
              <button
                type="button"
                role="gridcell"
                key={key}
                data-date={key}
                data-view-month={key === browseMonth || undefined}
                className={'wb-picker-day' + (key === selectedMonth ? ' is-selected' : '')}
                aria-label={key}
                aria-selected={key === selectedMonth}
                aria-current={key === currentMonth ? 'date' : undefined}
                aria-disabled={!allowed}
                tabIndex={key === cursor.slice(0, 7) ? 0 : -1}
                data-picker-initial={key === cursor.slice(0, 7) || undefined}
                title={key + (key === browseMonth ? '（当前浏览）' : '') + (allowed ? '' : '（不可选）')}
                onKeyDown={(event) => keydown(event, key)}
                onFocus={() => {
                  if (key !== cursor.slice(0, 7)) onBrowse(key + '-01', false, true);
                }}
                onClick={() => {
                  if (allowed) onChoose(key);
                }}
              >
                {number} 月
              </button>
            );
          })}
        </div>
      ))}
    </div>
  );
}

function WorkbenchDatePicker(props) {
  const { Icon } = ResourceControls;
  const { type, value: rawValue = '', onCommit, onClose, label } = props;
  const value = type === 'factory-local' ? rawValue.trim().replace(' ', 'T') : rawValue;
  const [initial] = React.useState(() => M.seed(props)),
    units = M.precision(props),
    pickerRef = React.useRef(null),
    lastFocused = React.useRef(null),
    root = React.useRef(null),
    focus = React.useRef(false);
  const [view, setView] = React.useState(initial),
    [cursor, setCursor] = React.useState(initial);
  const [pickerView, setPickerView] = React.useState(type === 'month' ? 'months' : type === 'time' ? 'time' : 'days');
  const monthAnchor = React.useRef(initial),
    showMonths = pickerView === 'months';
  const [year, setYear] = React.useState(initial.slice(0, 4)),
    [yearError, setYearError] = React.useState('');
  const [selected, setSelected] = React.useState(
    type === 'month' ? (M.monthParts(value) ? value : '') : M.dateParts(value.slice(0, 10)) ? value.slice(0, 10) : '',
  );
  const [time, setTime] = React.useState(() => M.readTime(value, units)),
    [edited, setEdited] = React.useState(false);
  const hasDate = type !== 'time',
    dateTime = ['datetime-local', 'factory-local'].includes(type),
    hasTime = type === 'time' || dateTime;
  const clock = M.timeValue(time, units),
    candidate = dateTime ? (selected && clock ? selected + 'T' + clock : '') : type === 'time' ? clock : selected;
  const check = M.validate(props, candidate),
    id = React.useId();
  React.useLayoutEffect(() => {
    if (!focus.current || !root.current) return;
    focus.current = false;
    const cell = root.current.querySelector('[data-date="' + (showMonths ? cursor.slice(0, 7) : cursor) + '"]');
    if (cell) {
      lastFocused.current = cell;
      cell.focus({ preventScroll: true });
    }
  }, [cursor, view, showMonths]);
  React.useLayoutEffect(() => {
    const container = pickerRef.current;
    const previous = lastFocused.current;
    if (!container || !container.isConnected || !previous) return;
    const lost = !previous.isConnected || previous.disabled || !container.contains(previous);
    const dropped =
      !document.activeElement || document.activeElement === document.body || document.activeElement === previous;
    if (!lost || !dropped) return;
    const cell =
      root.current && root.current.querySelector('[data-date="' + (showMonths ? cursor.slice(0, 7) : cursor) + '"]');
    const target =
      (cell && !cell.disabled && cell.getClientRects().length ? cell : null) ||
      ResourceControls.focusableItems(container)[0];
    if (target) {
      lastFocused.current = target;
      target.focus({ preventScroll: true });
    }
  }, [view, cursor, showMonths, time, yearError]);
  function browse(next, shouldFocus, keepView) {
    focus.current = shouldFocus;
    setCursor(next);
    if (!keepView) {
      setView(next);
      setYear(next.slice(0, 4));
      setYearError('');
    }
  }
  const yearApplied =
    !hasDate || (/^\d{1,4}$/.test(year) && Number(year) >= 1 && M.pad(Number(year), 4) === view.slice(0, 4));
  function choose(next, fromGrid = false) {
    if (!yearApplied) {
      applyYear();
      return;
    }
    const validated = type === 'month' || !dateTime ? M.validate(props, next) : null;
    const allowed = type === 'month' ? validated.valid : M.daySelectable(props, next);
    if (!allowed) return;
    setEdited(true);
    setSelected(next);
    if (type !== 'month') setPickerView('days');
    if (dateTime) browse(next, fromGrid);
    else onCommit(validated.value);
  }
  function chooseMonth(key) {
    if (type === 'month') {
      choose(key);
      return;
    }
    if (!yearApplied) {
      applyYear();
      return;
    }
    if (!M.monthSelectable(props, key)) return;
    const [targetYear, targetMonth] = M.monthParts(key),
      targetDay = Math.min(Number(monthAnchor.current.slice(8)), monthDays(targetYear, targetMonth));
    setPickerView('days');
    browse(dateKey(targetYear, targetMonth, targetDay), true);
  }
  function toggleMonths() {
    const anchor = yearApplied ? cursor : applyYear();
    if (!anchor) return;
    if (showMonths) {
      setPickerView('days');
      browse(monthAnchor.current, true);
    } else {
      monthAnchor.current = anchor;
      setPickerView('months');
      browse(anchor, true);
    }
  }
  function applyYear() {
    if (!/^\d{1,4}$/.test(year) || Number(year) < 1 || Number(year) > 9999) {
      setYearError('年份须为 1 至 9999。');
      return;
    }
    const month = Number(view.slice(5, 7)),
      day = Math.min(Number(cursor.slice(8)), monthDays(Number(year), month));
    const next = dateKey(Number(year), month, day);
    browse(next, false);
    return next;
  }
  function confirm() {
    if (!yearApplied) {
      applyYear();
      return;
    }
    if (check.valid && !yearError) onCommit(check.value);
    else setEdited(true);
  }
  const currentDay = today(),
    shortcut = type === 'month' ? currentDay.slice(0, 7) : currentDay;
  const shortcutAllowed =
    hasDate && (type === 'month' ? M.validate(props, shortcut).valid : M.daySelectable(props, shortcut));
  const move = showMonths ? 12 : 1;
  const browseYear = /^\d{1,4}$/.test(year) && Number(year) >= 1 ? Number(year) : Number(view.slice(0, 4));
  const browseBase = dateKey(
    browseYear,
    Number(view.slice(5, 7)),
    Math.min(Number(view.slice(8)), monthDays(browseYear, Number(view.slice(5, 7)))),
  );
  const previous = M.moveMonth(browseBase, -move),
    next = M.moveMonth(browseBase, move);
  const title =
    label ||
    {
      date: '选择日期',
      time: '选择时间',
      month: '选择月份',
      'datetime-local': '选择日期和时间',
      'factory-local': '选择日期和时间',
    }[type];
  return (
    <div
      ref={pickerRef}
      className="wb-date-picker"
      data-picker-type={type}
      data-picker-view={pickerView}
      onFocusCapture={(event) => {
        lastFocused.current = event.target;
      }}
      onKeyDown={(event) => {
        if (event.key === 'Enter' && event.target.tagName === 'INPUT' && event.target.closest('.wb-picker-fields')) {
          event.preventDefault();
          event.stopPropagation();
          confirm();
        }
      }}
    >
      <div className="wb-popup-header">
        <strong id={id} className="wb-picker-title">
          {title}
        </strong>
        <NavButton icon="x" name="关闭日期时间选择" onClick={onClose} />
      </div>
      {hasDate && (
        <>
          <div className="wb-picker-actions">
            <NavButton
              name={showMonths ? '上一年' : '上个月'}
              icon="chevron-left"
              disabled={showMonths ? browseYear <= 1 : previous === view}
              onClick={() => browse(previous, false)}
            />
            <label className="wb-picker-year">
              <input
                type="text"
                inputMode="numeric"
                aria-label="年份"
                value={year}
                maxLength={4}
                autoComplete="off"
                aria-invalid={!!yearError}
                onChange={(event) => {
                  if (/^\d{0,4}$/.test(event.target.value)) {
                    setYear(event.target.value);
                    setYearError('');
                  }
                }}
                onBlur={applyYear}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') {
                    event.preventDefault();
                    event.stopPropagation();
                    applyYear();
                  }
                }}
              />
              年
            </label>
            {type !== 'month' && (
              <button
                type="button"
                className="btn wb-picker-month"
                aria-label={showMonths ? '返回日历' : '选择月份'}
                aria-expanded={showMonths}
                title={showMonths ? '返回日历' : '选择月份'}
                onClick={toggleMonths}
              >
                {showMonths ? '返回日历' : Number(view.slice(5, 7)) + ' 月'}
                <span className={'wb-picker-chevron' + (showMonths ? ' is-flipped' : '')}>
                  <Icon name="chevron-down" />
                </span>
              </button>
            )}
            <NavButton
              name={showMonths ? '下一年' : '下个月'}
              icon="chevron-right"
              disabled={showMonths ? browseYear >= 9999 : next === view}
              onClick={() => browse(next, false)}
            />
          </div>
          {showMonths ? (
            <MonthGrid
              {...{ view, cursor, selected, props, root }}
              browseMonth={type === 'month' ? undefined : monthAnchor.current.slice(0, 7)}
              onBrowse={browse}
              onChoose={chooseMonth}
            />
          ) : (
            <DateGrid {...{ view, cursor, selected, props, root }} onBrowse={browse} onChoose={choose} />
          )}
        </>
      )}
      {hasTime && (
        <>
          <div className={'wb-picker-actions wb-picker-time-head' + (hasDate ? ' has-date' : '')}>
            <span>{dateTime ? selected || '尚未选择日期' : '24 小时制'}</span>
          </div>
          <TimeFields
            time={time}
            units={units}
            initial={type === 'time'}
            onChange={(nextTime) => {
              setTime(nextTime);
              setEdited(true);
            }}
          />
        </>
      )}
      {(yearError || (edited && !check.valid && hasTime)) && (
        <div role="status" className="wb-picker-error">
          {yearError || check.message}
        </div>
      )}
      <div className="wb-popup-footer">
        <button type="button" className="btn" onClick={() => onCommit('')}>
          清除
        </button>
        {hasDate && (
          <button type="button" className="btn" disabled={!shortcutAllowed} onClick={() => choose(shortcut)}>
            {type === 'month' ? '当前月份' : '今天'}
          </button>
        )}
        <span className="wb-picker-spacer" />
        <button type="button" className="btn" onClick={onClose}>
          取消
        </button>
        {hasTime && (
          <button
            type="button"
            className="btn primary wb-action wb-primary"
            disabled={!check.valid || !!yearError || !yearApplied}
            onClick={confirm}
          >
            <Icon name="check" />
            确认
          </button>
        )}
      </div>
    </div>
  );
}

export { WorkbenchDatePicker };
export default WorkbenchDatePicker;
