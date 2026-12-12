"""Request-local reads of original history sources inside one read snapshot."""

from datetime import datetime
from typing import Any, Dict, FrozenSet, List, Mapping, NamedTuple, Optional, Tuple, Union

from core.algorithm_contracts.changeover_events import ChangeoverPhysicalKey, ChangeoverScan
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.facts.candidate_read_source import CandidateReadSource, SavedRun, load_saved_run
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.candidate_tasks import validate_candidate_tasks
from core.services.workbench.facts.candidate_values import corrupt
from core.services.workbench.facts.decision_read_models import decode_model
from core.services.workbench.facts.trial_scenario_archive import load_verified_scenario, saved_effective_members
from core.services.workbench.history_entries.conditions import (
    prepare_history_condition_side,
    prepare_history_condition_source,
)
from core.services.workbench.history_entries.conditions_source import outside_consulted_keys
from core.services.workbench.history_entries.metric_window import fixed_history_window, source_start
from core.services.workbench.history_entries.packets import (
    EmptyComparisonPacket,
    HistoryPacket,
    LightRunPacket,
    RunPacket,
    TrialPacket,
)
from core.services.workbench.run.decision import decision_history_candidate
from core.services.workbench.run.decision_source import AdmittedDecisionQuery, DecisionRunFacts, DecisionSource
from core.services.workbench.run.schedule_row_constraints import TrialIntervals
from core.services.workbench.trial.constraints import build_archived_trial_intervals
from core.services.workbench.trial.occupancy import UnarrangedActuals, admission_actuals
from core.services.workbench.trial.preparation import current_window_changeovers, saved_scenario_execution
from core.shared.local_datetime import LocalWindow
from data.repositories.workbench_run_repo import WorkbenchRunRepository


def _condition_key(packet):
    if isinstance(packet, EmptyComparisonPacket):
        return ("empty", packet.source_issue["code"], packet.source_issue["message"])
    if isinstance(packet, RunPacket):
        return ("run", packet.ref, packet.candidate_ref)
    if isinstance(packet, TrialPacket):
        return ("trial", packet.ref, None)
    raise TypeError(f"不支持的历史条件数据包类型：{type(packet).__name__}")


class TrialCurrentSide(NamedTuple):
    """A saved scenario's current side, restored once per request as the scenario read restores it: the rows still
    effective at its save (``active_rows``, their refs ``active_refs``) with the effective members, the save-time
    execution and the rows settled over it and over the continuation tails its save settled them on, and the valid
    historical work those rows hold no row of (``actuals``, ``trial.occupancy.admission_actuals``)."""

    active_rows: List[Dict[str, Any]]
    active_refs: FrozenSet[str]
    effective_refs: FrozenSet[str]
    execution: Mapping[str, Dict[str, Any]]
    intervals: TrialIntervals
    actuals: Tuple[UnarrangedActuals, ...]


def _cached(cache, key, load):
    """This request's one read of ``key``. A failed read is not kept: a history request ends at its first failure
    (a repository 404 becomes a 500 through ``_translate_missing_source``), so nothing reads the key again."""
    if key not in cache:
        cache[key] = load()
    return cache[key]


def _translate_missing_source(load):
    try:
        return load()
    except WorkbenchCommandRejected as exc:
        if exc.status != 404:
            raise
        raise WorkbenchCommandRejected(
            "history_source_invalid", "历史记录的保存来源缺失，请联系维护人员核对。", 500
        ) from exc


class HistoryReader:
    """Load only requested entries; repeated adoption events share their source."""

    def __init__(self, conn, *, common_window: Optional[LocalWindow]):
        if not conn.in_transaction:
            raise RuntimeError("History sources require the caller's read transaction")
        self.conn = conn
        self.common_window = common_window
        self.store = CandidateStore(conn)
        self.run_repo = WorkbenchRunRepository(conn)
        self._runs = {}
        self._admitted_batches = {}
        self._candidates = {}
        self._scenarios = {}
        self._entries = {}
        self._metric_packets = {}
        self._sources = {}
        self._decision_runs: Dict[str, DecisionRunFacts] = {}
        self._decisions = {}
        self._condition_sources = {}
        self._condition_sides = {}
        self._trial_sides: Dict[str, TrialCurrentSide] = {}
        self._trial_scans: Dict[Tuple[str, LocalWindow], ChangeoverScan] = {}
        self._window_bounds: Dict[Tuple[datetime, int], LocalWindow] = {}
        self.history_metrics_cache = {}

    def window_bounds(self, packet: HistoryPacket, resource_window_days: int) -> LocalWindow:
        if self.common_window is not None:
            return self.common_window
        key = (source_start(packet), resource_window_days)
        if key not in self._window_bounds:
            self._window_bounds[key] = fixed_history_window(*key)
        return self._window_bounds[key]

    def prepared_condition_source(self, packet):
        key = _condition_key(packet)
        if key not in self._condition_sources:
            self._condition_sources[key] = prepare_history_condition_source(packet)
        return self._condition_sources[key]

    def condition_source(self, packet):
        return self.prepared_condition_source(packet)["source"]

    def condition_pair(self, before, after, window: Optional[LocalWindow]):
        """Both sides' production conditions for the comparison ``window``. Each compares the outside actuals either
        side's changeover scan of that window consults (the union of their ``consulted_keys``), read from its own
        archive: two candidates of one run share its archive, so the pre-window actual each follows on its own machine
        is one fact on both, and only an archive that adds, removes or changes such an actual differs. A side without
        saved arrangements (an empty side, a run that saved no result) consults none and still reads the other's.
        Without a window nothing is scanned."""
        consulted = frozenset() if window is None else self._consulted(before, window) | self._consulted(after, window)
        return self._condition_side(before, window, consulted), self._condition_side(after, window, consulted)

    def _consulted(self, packet, window: LocalWindow) -> FrozenSet[ChangeoverPhysicalKey]:
        if isinstance(packet, TrialPacket) or isinstance(packet, RunPacket) and packet.candidate is not None:
            return self.changeover_scan(packet, window).consulted_keys
        return frozenset()

    def _condition_side(self, packet, window: Optional[LocalWindow], consulted: FrozenSet[ChangeoverPhysicalKey]):
        """One side's conditions, kept by the consulted segments its archive holds (``outside_consulted_keys``), not
        by the whole union: its pairs share it while the scans consult nothing more of its archive."""
        prepared = self.prepared_condition_source(packet)
        read = outside_consulted_keys(prepared["source"], consulted)
        key = (_condition_key(packet), window, read)
        if key not in self._condition_sides:
            self._condition_sides[key] = prepare_history_condition_side(prepared, window, consulted_actual_keys=read)
        return self._condition_sides[key]

    def trial_side(self, packet: TrialPacket) -> TrialCurrentSide:
        if packet.ref not in self._trial_sides:
            origin = packet.origin
            active_rows, active_refs, effective_refs = saved_effective_members(packet.saved, packet.rows, origin)
            execution = saved_scenario_execution(packet.saved, packet.rows)
            self._trial_sides[packet.ref] = TrialCurrentSide(
                active_rows, active_refs, effective_refs, execution,
                build_archived_trial_intervals(
                    packet.rows, origin, saved=packet.saved, execution=execution, active_refs=active_refs
                ),
                admission_actuals(origin, active_refs),
            )
        return self._trial_sides[packet.ref]

    def changeover_scan(self, packet: Union[RunPacket, TrialPacket], window: LocalWindow) -> ChangeoverScan:
        """A saved side's one actual changeover scan over ``window``, shared by its metrics and conditions: a run
        candidate's (``DecisionChangeovers.scan``), a trial's current side (``current_window_changeovers``)."""
        if isinstance(packet, RunPacket):
            return self.run_source(packet.ref, packet.candidate_ref, window=window).changeovers.scan(packet.candidate_ref)
        key = (packet.ref, window)
        if key not in self._trial_scans:
            side = self.trial_side(packet)
            self._trial_scans[key] = current_window_changeovers(
                side.active_rows, packet.origin, active_refs=side.active_refs, start=window.start, end=window.end,
                trial_intervals=side.intervals, actuals=side.actuals,
            )
        return self._trial_scans[key]

    def _admitted(self, run_ref):
        """The run's admitted batches by permanent ref, as its decision read model's scope saved them."""
        if run_ref not in self._admitted_batches:
            scope = decode_model(self.run_repo.decision_read_model(run_ref, ("scope",)), ("scope",))["scope"]
            self._admitted_batches[run_ref] = {row["batch_ref"]: row for row in scope["batches"]}
        return self._admitted_batches[run_ref]

    def _run(self, run_ref) -> SavedRun:
        return _cached(
            self._runs,
            run_ref,
            lambda: load_saved_run(self.store, self.store.run(run_ref), self.store.candidate_manifest(run_ref)),
        )

    def _candidate(self, run_ref, candidate_ref):
        def load():
            saved = self._run(run_ref)
            manifest = self.store.candidate_manifest(run_ref)
            if not any(row["candidate_ref"] == candidate_ref for row in manifest):
                if self.store.candidate_run(candidate_ref) != run_ref:
                    raise WorkbenchCommandRejected("history_source_invalid", "历史候选与原排产编号不一致。", 500)
                corrupt()
            candidate = self.store.candidate(candidate_ref)
            return CandidateReadSource.of(saved, candidate, validate_candidate_tasks(self.store, candidate, saved.facts))

        return _cached(self._candidates, (run_ref, candidate_ref), load)

    def read(self, descriptor) -> Union[RunPacket, TrialPacket]:
        entry_ref = descriptor["entry_ref"]
        if entry_ref not in self._entries:
            self._entries[entry_ref] = self._read(descriptor)
        return self._entries[entry_ref]

    def metric_packet(self, descriptor) -> HistoryPacket:
        """Return a lightweight packet for metric projection when full archive deserialization is unnecessary."""
        entry_ref = descriptor["entry_ref"]
        if entry_ref in self._entries:
            return self._entries[entry_ref]
        if entry_ref not in self._metric_packets:
            self._metric_packets[entry_ref] = self._build_metric_packet(descriptor)
        return self._metric_packets[entry_ref]

    def _build_metric_packet(self, descriptor) -> HistoryPacket:
        refs, kind, ref = self._descriptor_identity(descriptor)
        entry_ref = descriptor["entry_ref"]
        candidate_ref = refs["candidate_ref"]
        if kind == "trial" or candidate_ref is None:
            packet = self._read_resolved(entry_ref, refs, kind, ref)
            self._entries[entry_ref] = packet
            return packet
        # A run's catalog entry joins its stored input, admitted there (catalog.admitted_run_input).
        run_input = descriptor["run_input"]
        if run_input is None:
            raise WorkbenchCommandRejected("history_source_invalid", "历史记录的保存来源缺失，请联系维护人员核对。", 500)
        return LightRunPacket(ref, run_input, candidate_ref, self._admitted(ref))

    @staticmethod
    def _descriptor_identity(descriptor):
        source_kind, refs = descriptor["source_kind"], descriptor["source"]
        if source_kind in ("run", "candidate_adoption"):
            return refs, "run", refs["run_ref"]
        if source_kind == "trial_adoption":
            return refs, "trial", refs["scenario_ref"]
        raise ValueError(f"未知历史来源类型：{source_kind!r}")

    def _read(self, descriptor) -> Union[RunPacket, TrialPacket]:
        refs, kind, ref = self._descriptor_identity(descriptor)
        return self._read_resolved(descriptor["entry_ref"], refs, kind, ref)

    def _read_resolved(self, entry_ref, refs, kind, ref) -> Union[RunPacket, TrialPacket]:
        if kind == "run":
            return _translate_missing_source(lambda: self._read_run(ref, entry_ref, refs["candidate_ref"]))
        return _translate_missing_source(lambda: self._read_trial(ref, entry_ref))

    def _read_run(self, ref, entry_ref, candidate_ref) -> RunPacket:
        saved = self._run(ref)
        if candidate_ref is None:
            return RunPacket(ref, entry_ref, saved.capture, saved.facts, saved.receipt, None, None)
        source = self._candidate(ref, candidate_ref)
        return RunPacket(ref, entry_ref, saved.capture, saved.facts, saved.receipt, source.candidate, source.raw_tasks)

    def _read_trial(self, ref, entry_ref) -> TrialPacket:
        source = _cached(
            self._scenarios,
            ref,
            lambda: load_verified_scenario(self.conn, ref),
        )
        return TrialPacket(ref, entry_ref, source.saved, source.head, source.rows, source.origin)

    def source_state(self, descriptor):
        refs, kind, ref = self._descriptor_identity(descriptor)
        return {
            "kind": kind,
            "ref": ref,
            "entry_ref": descriptor["entry_ref"],
            "source": refs,
            "state": descriptor["state"],
            "source_issue": None,
        }

    def run_source(self, run_ref, candidate_ref, *, window: Optional[LocalWindow]):
        """``candidate_ref``'s decision source over ``window``; every window of one run shares the run's
        window-independent facts (``DecisionRunFacts``), read once per request."""
        key = (run_ref, candidate_ref, window)

        def load():
            admitted = AdmittedDecisionQuery(
                comparison_mode="candidates",
                reference_candidate_ref=None,
                selected_candidate_ref=candidate_ref,
                window=window,
                resource_view="full_candidate",
            )
            source = _translate_missing_source(
                lambda: DecisionSource(
                    self.store,
                    run_ref,
                    admitted_query=admitted,
                    run_facts=_cached(self._decision_runs, run_ref, lambda: DecisionRunFacts(self.store, run_ref)),
                )
            )
            if candidate_ref is not None and source.selected is None:
                owner = _translate_missing_source(lambda: self.store.candidate_run(candidate_ref))
                if owner != run_ref:
                    raise WorkbenchCommandRejected("history_source_invalid", "历史候选与原排产编号不一致。", 500)
                corrupt()
            return source

        return _cached(self._sources, key, load)

    def decision(self, run_ref, window: Optional[LocalWindow], *, candidate_ref, metric_keys):
        key = (run_ref, candidate_ref, window, tuple(metric_keys))
        return _cached(
            self._decisions,
            key,
            lambda: decision_history_candidate(
                self.run_source(run_ref, candidate_ref, window=window),
                metric_keys=metric_keys,
            ),
        )
