"""Share earliest slots between operations released inside one constant-efficiency span.

For fixed resource occupancy and constant positive processing time, let T be the earliest
feasible start found for release S. Every release r with S <= adjust(r) <= T has the same
earliest feasible start: its feasible set is a subset of the first one and still contains
T. The native walk finds that minimum only while the attempt end is monotone in the attempt
start, which holds when every certified work window the walk can touch, from S up to the
result's end, reports the same efficiency (shift lengths and non-working gaps never break
monotonicity; a faster later day would). A single window is the smallest such span; a
chain of same-efficiency windows extends the proof across days, so saturated resources
whose slots land days later can still share. Only non-aborted scoring slot estimates enter
this cache; operation-specific changeover penalties are always recomputed.
"""

from core.algorithm_contracts.material_release import released_start
from core.errors import BusinessError, ErrorCode

from . import internal_slot
from .calendar_timing_memo import TimingCalendar
from .owned_timeline import owned_segment_round_reader

_UNSUPPORTED = object()
_LIMIT = 1024
# Certified windows a span proof may chain; one per calendar day is the practical maximum.
_MAX_SPAN_WINDOWS = 64


def constant_efficiency_span(calendar: TimingCalendar, start, end, priority, operator_id):
    """True when certified work windows chain from ``start`` past ``end`` with one efficiency throughout.

    Each window certifies a constant policy; the next one starts at the first working instant
    after the previous window ends. A cross-midnight window, a non-certified instant or a
    change of efficiency ends the proof.
    """
    efficiency = None
    cursor = start
    for _ in range(_MAX_SPAN_WINDOWS):
        window = calendar.certified_slot_window(cursor, priority=priority, operator_id=operator_id)
        if window is None:
            return False
        current = calendar.get_efficiency(cursor, operator_id=operator_id)
        if efficiency is None:
            efficiency = current
        elif current != efficiency:
            return False
        if end <= window[1]:
            return True
        try:
            cursor = calendar.adjust_to_working_time(window[1], priority=priority, operator_id=operator_id)
        except BusinessError as exc:
            if exc.code != ErrorCode.CALENDAR_ERROR:
                raise
            return False
    return False


class SharedSlotEstimateCache:
    """Bounded to one SGS round; native owner revisions also detect intervening mutations."""

    def __init__(self):
        # Shared answers over the whole decode (never reset per round); the score cache retires key reuse on it.
        self.hits = 0
        self._entries = {}
        self._owners = {}

    def clear(self):
        self._entries.clear()
        self._owners.clear()

    def _token(self, values):
        entry = self._owners.get(id(values))
        if entry is None or entry[0] is not values:
            reader = owned_segment_round_reader(values)
            if reader is None:
                return () if type(values) in (tuple, list) and not values else _UNSUPPORTED
            entry = self._owners[id(values)] = (values, reader)
        return entry[1]()

    def resolve(self, *, state, calendar, op, priority, machine_id, operator_id, prev_end,
                total_hours, end_dt_exclusive, compute):
        key = self._key(
            state, calendar, priority, machine_id, operator_id, total_hours, end_dt_exclusive, op.fixed_finish_by,
        )
        if key is None:
            return compute()
        entry = self._entries.get(key)
        if entry is not None:
            release = released_start(op, max(prev_end, state.base_time))
            if release <= entry[1].start_time:
                try:
                    earliest = calendar.adjust_to_working_time(
                        release,
                        priority=priority,
                        operator_id=operator_id,
                    )
                except BusinessError as exc:
                    if exc.code != ErrorCode.CALENDAR_ERROR:
                        raise
                else:
                    if entry[0] <= earliest <= entry[1].start_time:
                        self.hits += 1
                        # entry[1].scan_span is already a conservative superset of the later release's actual scan.
                        return internal_slot.refresh_changeover_penalty(
                            entry[1], op=op, machine_id=machine_id, last_op_type_by_machine=state.last_op_type_by_machine)
        estimate = compute()
        scan_span = estimate.scan_span
        if scan_span is None:
            return estimate
        anchor = scan_span[0]
        if estimate.end_time <= estimate.start_time:
            return estimate
        if constant_efficiency_span(calendar, anchor, estimate.end_time, priority, operator_id):
            if len(self._entries) >= _LIMIT:
                # Evict the oldest entry of the round instead of dropping every proof at once.
                del self._entries[next(iter(self._entries))]
            self._entries[key] = (anchor, estimate)
        return estimate

    def _key(self, state, calendar, priority, machine_id, operator_id, total_hours, end_dt_exclusive, fixed_finish_by):
        # The score cache passes its memoized timing calendar and the decode's own values: naive datetimes,
        # finite float hours, text priority and resource ids. A zero-hour estimate never enters the cache
        # (resolve keeps only start < end), and the key carries the hours and effective upper finish bound.
        machine = self._token(state.machine_timeline.get(machine_id, ()))
        operator = self._token(state.operator_timeline.get(operator_id, ()))
        if machine is _UNSUPPORTED or operator is _UNSUPPORTED:
            return None
        return (
            calendar, machine_id, operator_id, machine, operator, total_hours, priority, end_dt_exclusive,
            fixed_finish_by,
        )
