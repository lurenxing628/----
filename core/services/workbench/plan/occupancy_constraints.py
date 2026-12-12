"""Task feasibility facts do not redefine a resource's own calendar capacity."""

from collections import defaultdict

from core.errors import BusinessError, ValidationError
from core.models.enums import RetentionReason
from core.models.resource_capabilities import machine_type_index, supports_source
from core.services.capacity.plan_calendar_intervals import IntervalIndex
from core.services.capacity.plan_calendar_issues import issue
from core.services.capacity.plan_calendar_windows import available_intervals
from core.services.personnel.operator_qualification import (
    OperatorQualificationError,
    OperatorQualificationService,
    require_machine_authorization,
    require_work_type_qualification,
)
from core.services.workbench.facts.archived_calendar import DowntimeIndex
from core.services.workbench.facts.zero_duration import estimate_point_event


def recorded_op_type_refs(rows):
    """The work-type refs ``rows`` recorded (an operation without a work type records none), the work types task
    feasibility checks them against; the calendar facts read them as a key set."""
    return {row["op_type_ref"] for row in rows if row["op_type_ref"] is not None}


def _downtime_indexes(rows):
    """Per-machine DowntimeIndex over calendar_facts' own downtime rows."""
    by_machine = defaultdict(list)
    for row in rows:
        by_machine[row["machine_id"]].append(row)
    return lambda machine_id: DowntimeIndex(by_machine[machine_id])


class TaskConstraints:
    """Feasibility of plan rows against today's resources, calendars and qualifications: each row is checked by its
    own recorded facts (resources, work-type ref, quantities), never by looking up its operation in the live tables,
    and each issue counts distinct operations by permanent ref.

    ``calendar_lookup``/``downtime_lookup`` reuse a calendar factory's projections of the
    same captured sources; without them each resource is projected from ``calendar_facts``."""

    def __init__(self, calendar_facts, *, calendar_lookup=None, downtime_lookup=None, point_calendar=None):
        self.available = calendar_facts["sources"] is not None
        self.resources = calendar_facts["resources"]
        self.calendar_lookup = calendar_lookup
        self.issues = defaultdict(set)
        self.indexes, self.qualification_cache, self.skills_cache = {}, {}, {}
        if not self.available:
            return
        facts = calendar_facts["sources"]
        self.point_calendar = calendar_facts["engine"] if point_calendar is None else point_calendar
        self.records = {kind: {row[kind + "_id"]: row for row in facts[kind + "s"]}
                        for kind in ("machine", "operator")}
        self.op_types = {row["op_type_ref"]: row["op_type_id"] for row in facts["operation_types"]}
        self.machine_types = machine_type_index(facts["machines"], facts["machine_capabilities"])
        self.work_types = {row["op_type_id"]: row for row in facts["work_types"]}
        self.skill_profiles, self.skill_rows = defaultdict(list), defaultdict(list)
        for name, index in (("skill_profiles", self.skill_profiles), ("skills", self.skill_rows)):
            for row in facts[name]:
                index[row["operator_id"]].append(row)
        self.authorized_pairs = {(row["operator_id"], row["machine_id"]) for row in facts["authorizations"]}
        self.downtime_lookup = (downtime_lookup if downtime_lookup is not None
                                else _downtime_indexes(facts["downtimes"]))

    def _add(self, code, operation_ref):
        self.issues[code].add(operation_ref)

    def check(self, row, start, end, *, row_start, row_end):
        if row["basis_kind"] == "execution_seed":
            return
        operation_ref = row["operation_ref"]
        if not self.available:
            self._add("assignment_calendar_unavailable", operation_ref)
            return
        is_wip_continuation = row["retention_reason"] == RetentionReason.WIP_CONTINUATION.value
        priority = row["batch_priority"]
        point = bool(row["is_point_event"])
        if point and not is_wip_continuation:
            self._check_point_calendar(row, priority, start)
        for kind in ("machine", "operator"):
            key = row[kind + "_id"]
            if key is None:
                self._add("assignment_resource_missing", operation_ref)
                continue
            if self.records[kind][key]["status"] != "active":
                self._add("assignment_resource_inactive", operation_ref)
            # CalendarEngine schedules with operator_id, not the global machine
            # capacity denominator. Night-shift personnel do not fail this check
            # merely because their machine's display calendar is a day shift.
            # WIP continuation tails inherit the already-admitted field report
            # resources and ETA span; they are not re-evaluated against normal
            # shift boundaries or permanent machine/work-type authorizations.
            if not point and not is_wip_continuation and kind == "operator":
                self._check_calendar(kind, key, priority, row, start, end, row_start=row_start, row_end=row_end)
        if not point:
            self._check_downtime(row, start, end)
        if not is_wip_continuation:
            self._check_type_and_qualification(row)

    def _check_point_calendar(self, row, priority, at):
        try:
            start, end = estimate_point_event(
                self.point_calendar,
                setup_hours=row["setup_hours"],
                unit_hours=row["unit_hours"],
                quantity=row["quantity"],
                priority=priority,
                machine_id=row["machine_id"],
                operator_id=row["operator_id"],
                start=at,
            )
            if start != at or end != at:
                self._add("assignment_outside_calendar", row["operation_ref"])
        except (ValidationError, BusinessError, ValueError):
            self._add("assignment_calendar_unavailable", row["operation_ref"])

    def _check_downtime(self, row, start, end):
        key = ("downtime", row["machine_id"])
        if key not in self.indexes:
            self.indexes[key] = IntervalIndex.from_normalized(self.downtime_lookup(row["machine_id"]).intervals)
        # Clipping a task to the view can leave end < start (a negative span); only positive overlap is downtime.
        if self.indexes[key].hours_between(start, end) > 0:
            self._add("assignment_machine_downtime", row["operation_ref"])

    def _check_calendar(self, kind, key, priority, row, start, end, *, row_start, row_end):
        operation_ref = row["operation_ref"]
        mode = "normal" if priority == "normal" else "urgent"
        cache_key = kind, key, mode
        if cache_key not in self.indexes:
            projection = (self.calendar_lookup(kind, key) if self.calendar_lookup is not None
                          else self.resources[kind].get(key))
            # A streamed projection owns a whole resource window. Retain its
            # two permission indexes and release the daily projection at once.
            modes = ("normal", "urgent") if self.calendar_lookup is not None else (mode,)
            for selected_mode in modes:
                windows = available_intervals(projection, selected_mode) if projection is not None else None
                self.indexes[kind, key, selected_mode] = IntervalIndex.from_normalized(windows) if windows is not None else None
        index = self.indexes[cache_key]
        if index is None:
            self._add("assignment_calendar_unavailable", operation_ref)
        # Native jobs pause between work periods. View clipping is not a real job boundary.
        elif ((not index.contains(start) and start == row_start)
              or (not index.contains(end, ending=True) and end == row_end)):
            self._add("assignment_outside_calendar", operation_ref)

    def _check_type_and_qualification(self, row):
        operation_ref, mid, oid = row["operation_ref"], row["machine_id"], row["operator_id"]
        # 行记下的工种编号若没有（工序未定工种）或该工种已删除，就是未知工种。
        code = self.op_types.get(row["op_type_ref"])
        work_type = self.work_types.get(code)
        if work_type is None or mid is None or not self.machine_types[mid]:
            self._add("assignment_work_type_unknown", operation_ref)
        elif not supports_source(work_type["category"], "internal") or code not in self.machine_types[mid]:
            self._add("assignment_work_type_mismatch", operation_ref)
        if oid is None:
            return
        cache_key = oid, mid, code
        if cache_key not in self.qualification_cache:
            try:
                if oid not in self.skills_cache:
                    self.skills_cache.update(OperatorQualificationService.project_facts(
                        self.skill_profiles[oid], self.skill_rows[oid]))
                require_machine_authorization(self.authorized_pairs, oid, mid)
                require_work_type_qualification(self.skills_cache, oid, code)
                failure = None
            except OperatorQualificationError as exc:
                failure = {"operator_machine_not_authorized": "assignment_not_authorized",
                           "operator_skill_not_qualified": "assignment_not_qualified"}[exc.details["reason"]]
            self.qualification_cache[cache_key] = failure
        if self.qualification_cache[cache_key] is not None:
            self._add(self.qualification_cache[cache_key], operation_ref)

    def public(self):
        return [issue(code, operation_count=len(ids)) for code, ids in sorted(self.issues.items())]
