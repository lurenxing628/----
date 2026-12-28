"""Request-local reads of original history sources inside one read snapshot.

A history read takes out every source its projection reads in its read step (``history.queries``), then seals the
reader: the projection runs after the snapshot closes and any further query raises."""

import json
from datetime import datetime
from typing import Any, Dict, FrozenSet, Hashable, List, Mapping, NamedTuple, Optional, Protocol, Sequence, Tuple, Union

from core.models.workbench_changeover import ChangeoverPhysicalKey
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.facts.candidate_read_source import CandidateReadSource, SavedRun, load_saved_run
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.candidate_tasks import validate_candidate_tasks
from core.services.workbench.facts.candidate_values import corrupt
from core.services.workbench.facts.changeover_scans import ChangeoverScan, ChangeoverScans
from core.services.workbench.facts.decision_read_models import decode_model
from core.services.workbench.facts.resource_projection import OccupancyBudget
from core.services.workbench.facts.trial_scenario_archive import (
    load_verified_scenario_for_store,
    saved_effective_members,
)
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
from core.services.workbench.trial.impacts import load_trial_impacts
from core.services.workbench.trial.occupancy import admission_actuals
from core.services.workbench.trial.preparation import current_changeover_input, saved_scenario_execution
from core.shared.local_datetime import LocalWindow
from core.shared.strict_json import canonical_json
from data.repositories.workbench_run_repo import WorkbenchRunRepository

_SEALED_MESSAGE = (
    "历史读快照已关闭，投影阶段不能再查数据库。请在历史读取步骤（读快照内，HistoryReader.seal 之前）先取出这项来源。"
)


class TrialHistoryEntryCache(Protocol):
    """Byte-pool cache for immutable trial-history metric projections (0 snapshot slots, zero core->web import)."""

    def get_trial_entry(self, key: Hashable) -> Optional[bytes]: ...
    def put_trial_entry(self, key: Hashable, data: bytes) -> None: ...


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
    execution and the rows settled over it and over the continuation tails its save settled them on."""

    active_rows: List[Dict[str, Any]]
    active_refs: FrozenSet[str]
    effective_refs: FrozenSet[str]
    execution: Mapping[str, Dict[str, Any]]
    intervals: TrialIntervals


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
    """Load only requested entries; repeated adoption events share their source. Every changeover scan the request's
    read step registers (a run candidate's through its decision source, a trial's current side here) shares one
    batch: the projection's first scan sends them all to the kernel in one frame. Every resource index the request
    measures (each run window's decision source, each trial's metrics) keeps its cells in one ``occupancy_budget``."""

    def __init__(
        self,
        conn,
        *,
        common_window: Optional[LocalWindow],
        entry_cache: Optional[TrialHistoryEntryCache] = None,
    ):
        if not conn.in_transaction:
            raise RuntimeError("History sources require the caller's read transaction")
        self._conn, self._sealed = conn, False
        self.common_window = common_window
        self.entry_cache = entry_cache
        self._store = CandidateStore(conn)
        self._run_repo = WorkbenchRunRepository(conn)
        self._runs = {}
        self._admission_models = {}
        self._trial_impacts = {}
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
        self._changeover_scans = ChangeoverScans()
        self.occupancy_budget = OccupancyBudget()
        self._window_bounds: Dict[Tuple[datetime, int], LocalWindow] = {}
        self.history_metrics_cache = {}
        self.cached_trial_metrics: Dict[Tuple[str, Tuple[str, ...]], Dict[str, Any]] = {}

    def trial_cache_key(
        self, scenario_ref: str, resource_window_days: int, metric_keys: Tuple[str, ...]
    ) -> Tuple[Any, ...]:
        common_key = (
            None
            if self.common_window is None
            else (self.common_window.start.isoformat(), self.common_window.end.isoformat())
        )
        return ("trial_history_entry", scenario_ref, common_key, resource_window_days, metric_keys)

    def lookup_cached_trial_metrics(
        self,
        scenario_ref: str,
        resource_window_days: int,
        metric_keys: Sequence[str],
        *,
        superset_keys: Optional[Sequence[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Look up cached trial metrics in request memory or the shared byte pool; slice superset cache when present."""
        req_tuple = tuple(metric_keys)
        mem = self.cached_trial_metrics.get((scenario_ref, req_tuple))
        if mem is not None:
            return mem
        candidates = [req_tuple]
        if superset_keys is not None:
            sup_tuple = tuple(superset_keys)
            if sup_tuple != req_tuple:
                sup_mem = self.cached_trial_metrics.get((scenario_ref, sup_tuple))
                if sup_mem is not None:
                    sliced = {**sup_mem, "metrics": {key: sup_mem["metrics"][key] for key in req_tuple}}
                    self.cached_trial_metrics[(scenario_ref, req_tuple)] = sliced
                    return sliced
                candidates.append(sup_tuple)
        if self.entry_cache is None:
            return None
        for keys_tuple in candidates:
            raw = self.entry_cache.get_trial_entry(self.trial_cache_key(scenario_ref, resource_window_days, keys_tuple))
            if raw is None:
                continue
            decoded = json.loads(raw)
            self.cached_trial_metrics[(scenario_ref, keys_tuple)] = decoded
            if keys_tuple == req_tuple:
                return decoded
            sliced = {**decoded, "metrics": {key: decoded["metrics"][key] for key in req_tuple}}
            self.cached_trial_metrics[(scenario_ref, req_tuple)] = sliced
            return sliced
        return None

    def store_cached_trial_metrics(
        self,
        scenario_ref: str,
        resource_window_days: int,
        metric_keys: Sequence[str],
        projected: Dict[str, Any],
    ) -> None:
        keys_tuple = tuple(metric_keys)
        self.cached_trial_metrics[(scenario_ref, keys_tuple)] = projected
        if self.entry_cache is not None:
            self.entry_cache.put_trial_entry(
                self.trial_cache_key(scenario_ref, resource_window_days, keys_tuple),
                canonical_json(projected).encode("utf-8"),
            )

    def cached_trial_window(self, scenario_ref: str) -> Optional[LocalWindow]:
        """Recover the resource window bounds from an already-hit trial cache entry without deserializing admission JSON."""
        for (ref, _keys), projected in self.cached_trial_metrics.items():
            if ref == scenario_ref:
                rw = projected["reading_context"]["resource_window"]
                if rw["start"] is not None and rw["end"] is not None:
                    return LocalWindow(
                        datetime.fromisoformat(rw["start"]),
                        datetime.fromisoformat(rw["end"]),
                        end_inclusive=False,
                    )
        return None

    def _unsealed(self, value):
        if self._sealed:
            raise RuntimeError(_SEALED_MESSAGE)
        return value

    @property
    def conn(self):
        return self._unsealed(self._conn)

    @property
    def store(self) -> CandidateStore:
        return self._unsealed(self._store)

    @property
    def run_repo(self) -> WorkbenchRunRepository:
        return self._unsealed(self._run_repo)

    def seal(self) -> None:
        """Close this request's history reads with its read snapshot: every source the read step took out stays
        readable for the projection, any further query (its own or a decision source's) raises."""
        self._sealed = True
        for source in self._sources.values():
            source.seal()

    def admission_model(self, run_ref):
        """The run's decision read model context and memberships, decoded once per request."""
        return _cached(
            self._admission_models,
            run_ref,
            lambda: decode_model(
                self.run_repo.decision_read_model(run_ref, ("context", "memberships")), ("context", "memberships")
            ),
        )

    def trial_impacts(self, packet: TrialPacket):
        """The saved scenario's persisted plan impacts (``load_trial_impacts``), read once per request."""
        return _cached(
            self._trial_impacts,
            packet.ref,
            lambda: load_trial_impacts(self.conn, packet.head["admission"], scenario_ref=packet.saved["scenario_ref"]),
        )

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

    def materialize_condition_pair(self, before, after, window: Optional[LocalWindow]) -> None:
        """Register what ``condition_pair`` scans over ``window``: each saved side's changeover scan."""
        if window is None:
            return
        for packet in (before, after):
            if isinstance(packet, TrialPacket) or isinstance(packet, RunPacket) and packet.candidate is not None:
                self.materialize_changeover_scan(packet, window)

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
                active_rows,
                active_refs,
                effective_refs,
                execution,
                build_archived_trial_intervals(
                    packet.rows, origin, saved=packet.saved, execution=execution, active_refs=active_refs
                ),
            )
        return self._trial_sides[packet.ref]

    def _trial_changeover_handle(self, packet: TrialPacket, window: LocalWindow) -> int:
        """A trial's current side scanned over ``window``, its members the operations of the rows still effective at
        its save (``current_changeover_input``), after the valid historical work those rows hold no row of
        (``trial.occupancy.admission_actuals``), read when the scan is first registered."""
        side = self.trial_side(packet)
        return self._changeover_scans.register(
            ("trial", packet.ref),
            lambda: current_changeover_input(
                side.active_rows,
                packet.origin,
                trial_intervals=side.intervals,
                actuals=admission_actuals(packet.origin, side.active_refs),
            ),
            scope=side.active_refs,
            window=(window.start, window.end),
        )

    def materialize_changeover_scan(self, packet: Union[RunPacket, TrialPacket], window: LocalWindow) -> None:
        """Register ``changeover_scan`` of ``packet`` over ``window`` in the request's changeover batch."""
        if isinstance(packet, RunPacket):
            self.run_source(packet.ref, packet.candidate_ref, window=window).materialize_changeovers(
                packet.candidate_ref
            )
        else:
            self._trial_changeover_handle(packet, window)

    def changeover_scan(self, packet: Union[RunPacket, TrialPacket], window: LocalWindow) -> ChangeoverScan:
        """A saved side's one actual changeover scan over ``window``, shared by its metrics and conditions: a run
        candidate's (``DecisionChangeovers.scan``), a trial's current side (``_trial_changeover_handle``)."""
        if isinstance(packet, RunPacket):
            return self.run_source(packet.ref, packet.candidate_ref, window=window).changeovers.scan(
                packet.candidate_ref
            )
        return self._changeover_scans.scan(self._trial_changeover_handle(packet, window))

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
            return CandidateReadSource.of(
                saved, candidate, validate_candidate_tasks(self.store, candidate, saved.facts)
            )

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
        candidate_ref = refs["candidate_ref"]
        if kind == "trial" or candidate_ref is None:
            packet = self._read_resolved(refs, kind, ref)
            self._entries[descriptor["entry_ref"]] = packet
            return packet
        # A run's catalog entry joins its stored input, admitted there (catalog.admitted_run_input).
        run_input = descriptor["run_input"]
        if run_input is None:
            raise WorkbenchCommandRejected(
                "history_source_invalid", "历史记录的保存来源缺失，请联系维护人员核对。", 500
            )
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
        return self._read_resolved(refs, kind, ref)

    def _read_resolved(self, refs, kind, ref) -> Union[RunPacket, TrialPacket]:
        if kind == "run":
            return _translate_missing_source(lambda: self._read_run(ref, refs["candidate_ref"]))
        return _translate_missing_source(lambda: self._read_trial(ref))

    def _read_run(self, ref, candidate_ref) -> RunPacket:
        saved = self._run(ref)
        if candidate_ref is None:
            return RunPacket(ref, saved.capture, saved.facts, saved.receipt, None, None)
        source = self._candidate(ref, candidate_ref)
        return RunPacket(ref, saved.capture, saved.facts, saved.receipt, source.candidate, source.raw_tasks)

    def _read_trial(self, ref) -> TrialPacket:
        source = _cached(
            self._scenarios,
            ref,
            lambda: load_verified_scenario_for_store(self.store, ref),
        )
        return TrialPacket(ref, source.saved, source.head, source.rows, source.origin)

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
                    changeover_scans=self._changeover_scans,
                    occupancy_budget=self.occupancy_budget,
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
