"""Draft and scenario rulings over WorkbenchTrialRepository facts; the repository itself never rejects."""

from typing import Any, Dict, FrozenSet, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from core.models.content import StoredJsonCorrupt, read_stored_json
from core.models.workbench_load_limits import MAX_WINDOW_OPERATIONS
from core.models.workbench_trial import ARRANGEMENT_GEOMETRY_KEYS, reject, same_arrangement
from core.models.workbench_trial_codec import load_object, load_object_with_size
from core.models.workbench_trial_scenario_archive import (
    check_scenario_bytes,
    scenario_snapshot,
    validate_scenario_resources,
)
from core.services.workbench.facts.archived_capture import ArchivedFactsCapture
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.history_documents import frozen_segment_dicts, group_frozen_segments
from core.services.workbench.facts.production_capture import validate_production_archive
from core.services.workbench.facts.trial_origin import TRIAL_FACTS_INVALID, TrialSource
from core.services.workbench.facts.trial_source_candidate import CandidateTrialSource
from core.services.workbench.facts.trial_source_official import (
    OfficialTrialSource,
    PublishedVersion,
    settles_seed_segments,
)
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
from data.repositories.schedule_version_archive_repo import ScheduleVersionArchiveRepository

_CURRENT_FIELDS = frozenset(ARRANGEMENT_GEOMETRY_KEYS)
_SOURCE_BASIS_KINDS = ("planned", "execution_seed", "group_actual_derived")
_DRAFT_BAD_BASIS = "草稿原始行缺少有效的排程来源类型。"
_DRAFT_BAD_CURRENT = "草稿安排字段不完整。"
_SCENARIO_BAD_BASIS = "试调方案原始行缺少有效的排程来源类型。"
_SCENARIO_BAD_CURRENT = "试调方案安排字段不完整。"
_SCENARIO_BAD_ROWS = "试调方案任务的永久行或原始顺序不完整。请刷新后重试。"
_SCENARIO_NOT_FOUND = "未找到指定试调场景。"
REFRESH_CANDIDATE_ROOT = "这份试调来自排产候选，请重新排产后再试调。"
#: 草稿准入只存正式基准身份；排程行与冻结实绩段已在同一份归档的 ``Schedule`` 与 ``ScheduleFrozenSegments`` 表中
#: （``scoped_archive`` 按基准版本只留这一版），不另存一份，读回时由 ``admit_draft_header`` 从那里派生。
_STORED_BASELINE_KEYS = ("plan_ref", "version")


class AdmittedDraftScalars(NamedTuple):
    """草稿准入记下的基准身份（``{"plan_ref", "version"}``）与参与本次试调的批次永久编号
    （``TrialOrigin.participating_batch_refs``），定点读出、不解码整份准入。"""

    baseline: Dict[str, Any]
    participating_batch_refs: FrozenSet[str]


class RefreshDraftSpec(NamedTuple):
    """按现场刷新一份草稿要沿用的准入片段：来源身份、显示范围、派生来源的方案名称（不是派生草稿时为 None），以及它的
    净调整行。"""

    identity: Dict[str, Any]
    scope: Dict[str, Any]
    from_name: Optional[str]
    net_edits: List[Dict[str, Any]]


def _current_fields(value):
    return _CURRENT_FIELDS <= set(value) <= _CURRENT_FIELDS | {"operation_effort"} and (
        "operation_effort" not in value or type(value["operation_effort"]) is dict
    )


def _holds_no_net_edit(revision: int, carried: Optional[int]) -> bool:
    """Whether a draft (or the scenario saved from it, which keeps its draft's ``revision`` and ``derivation``) holds no
    net edit without reading its rows: never edited since creation (revision 1) and carrying no replayed edit from its
    creation (no derivation, or ``derivation.carried == 0``), every row's current arrangement is still its base."""
    return revision == 1 and not carried


def _is_net_edit(original: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    """Rows without a creation execution anchor whose current arrangement differs from their original arrangement."""
    return "execution_anchor" not in original and not same_arrangement(current, original["arrangement"])


def _names_plan_row(original: Mapping[str, Any]) -> bool:
    """Whether naming a trial row's original side reads its plan row's names (``PublishedVersion.row_name``, read only
    where ``TrialLabels.original_resource`` names a resource of the row's original arrangement; a report segment is
    named by its frozen segment): that arrangement holds a machine or an operator."""
    arrangement = original["arrangement"]
    return arrangement["machine_ref"] is not None or arrangement["operator_ref"] is not None


def _official_source(conn, head, rows: Sequence[Mapping[str, Any]], *, names: bool) -> OfficialTrialSource:
    """An official plan base with what its version published (``PublishedVersion``: machine names and frozen seed
    segments): a base that was the newest official plan at the draft's creation takes it from the plan the admission
    captured (``admission["baseline"]``). An older one reads, in the caller's read transaction, only what this reading
    uses from that version's permanent archive: its plan rows' names when the reading names the original side
    (``names``) of an admitted row that holds a machine or an operator there (``_names_plan_row``), and the frozen
    segments from ``ScheduleFrozenSegments`` for the admitted ``rows`` that settle seed segments
    (``settles_seed_segments``)."""
    document = head["admission"]["source"]
    version, baseline = document["identity"]["version"], head["admission"]["baseline"]
    if baseline["version"] == version:
        return OfficialTrialSource.of(document, PublishedVersion.from_baseline(baseline))
    repo = SchedulePlanQueryRepository(conn)
    labels = (
        repo.list_schedule_resource_labels(version=version)
        if names and any(_names_plan_row(row["original"]) for row in rows)
        else ()
    )
    seed_op_refs = [row["operation_ref"] for row in rows if settles_seed_segments(row["original"])]
    if not seed_op_refs:
        return OfficialTrialSource.of(document, PublishedVersion(labels, dict))
    raw_segments = ScheduleVersionArchiveRepository(conn).list_frozen_segments(version, operation_refs=seed_op_refs)
    return OfficialTrialSource.of(
        document,
        PublishedVersion(labels, lambda: frozen_segment_dicts(group_frozen_segments(raw_segments))),
    )


def load_draft_source(store: CandidateStore, head, rows: Sequence[Mapping[str, Any]], *, names: bool) -> TrialSource:
    """The typed base the admitted draft ``head`` stores, dispatched by the source document's own identity kind
    (so derived drafts resolve straight to their root source kind without checking ``base_kind``): a candidate base
    reads its run archive back without the run's head (``SavedRunArchive``) through the caller's request-local
    ``store`` (``CandidateTrialSource.from_stored``); an official plan base what its version published that a reading
    of the admitted ``rows`` (its draft's or a scenario's; none when the reading only restores members) uses
    (``_official_source``), on the store's connection."""
    document = head["admission"]["source"]
    if document["identity"]["kind"] == "candidate":
        # 候选运行记录自身的损坏与超限由读取方如实报出，不改说成草稿损坏。
        return CandidateTrialSource.from_stored(store, document)
    return _official_source(store.conn, head, rows, names=names)


def public_source_identity(source):
    """The trial base's public identity; a candidate base's ``run_ref`` is its source's single ``run_ref``."""
    identity = source["identity"]
    if identity["kind"] == "candidate":
        return {**identity, "run_ref": source["run_ref"]}
    return identity


def root_base(admission) -> Dict[str, str]:
    """The trial's root base reference, read directly from ``admission["source"]["identity"]``."""
    return root_base_from_identity(admission["source"]["identity"])


def root_base_from_identity(identity) -> Dict[str, str]:
    """The root base reference (``{"plan_ref": ...}`` or ``{"candidate_ref": ...}``) a trial source identity names:
    a draft admission's ``source.identity`` or a saved scenario's public ``base_identity``."""
    if identity["kind"] == "candidate":
        return {"candidate_ref": identity["candidate_ref"]}
    return {"plan_ref": identity["plan_ref"]}


def admitted_draft_scalars(repo, draft_ref) -> AdmittedDraftScalars:
    """One draft's admitted baseline and participating batches, point-read without its whole admission; an admission
    that is not valid JSON, or that records no participating batches, is unreadable storage."""
    row = repo.draft_admission_scalars(draft_ref)
    if row is None:
        raise StoredJsonCorrupt()
    baseline_ref, baseline_version, batch_refs = row
    return AdmittedDraftScalars(
        {"plan_ref": baseline_ref, "version": baseline_version}, frozenset(read_stored_json(batch_refs, list))
    )


def stored_admission(admission: Mapping[str, Any], facts: Dict[str, Any]) -> Dict[str, Any]:
    """The form a draft stores its ``admission`` in: ``facts`` (its scoped archive at the admission's baseline version,
    ``ProductionFactsCapture.scoped_archive``) in place of the live tables, and the baseline identity only without the
    plan rows or frozen segments that archive's ``Schedule`` and ``ScheduleFrozenSegments`` tables already hold
    (``admit_draft_header`` derives both back)."""
    baseline = admission["baseline"]
    return {**admission, "facts": facts, "baseline": {key: baseline[key] for key in _STORED_BASELINE_KEYS}}


def admit_draft_header(raw):
    """Pure decode of one fetched draft header row (its ``admission_json``); rejects missing or corrupt storage. The
    admitted ``facts`` archive is handed on as its one decoded ``ArchivedFactsCapture``: the origin
    (``TrialOrigin.saved``), the live capture still matching it (``ProductionFactsCapture.use_admitted_tables``) and
    the adopted suppliers all read that one instance. The baseline's plan rows and frozen segments are derived back
    from its ``Schedule`` and ``ScheduleFrozenSegments`` archive tables (``stored_admission``), so every reader of the
    stored admission sees the baseline its creation captured."""
    if raw is None:
        reject("entity_not_found", "未找到指定草稿，未改查其他草稿或最新计划。", 404)
    head = dict(raw)
    admission: Dict[str, Any] = load_object(head.pop("admission_json"))
    if "facts" not in admission:
        reject("trial_snapshot_invalid", TRIAL_FACTS_INVALID)
    try:
        validate_production_archive(admission["facts"])
    except ValueError:
        reject("trial_snapshot_invalid", TRIAL_FACTS_INVALID)
    facts = admission["facts"] = ArchivedFactsCapture(admission["facts"])
    baseline = admission["baseline"]
    rows = tuple(facts.table("Schedule"))
    baseline["rows"] = rows
    baseline_version = baseline["version"]
    baseline["frozen_segments"] = (
        frozen_segment_dicts(facts.version_archive_scope(baseline_version).frozen_segments)
        if baseline_version is not None and rows
        else {}
    )
    document = admission.get("source")
    identity = document.get("identity") if type(document) is dict else None
    kind = identity.get("kind") if type(identity) is dict else None
    if kind not in ("official", "candidate"):
        reject("trial_snapshot_invalid", TRIAL_FACTS_INVALID)
    if kind == "official" and type(admission.get("execution")) is not dict:
        reject("trial_snapshot_invalid", TRIAL_FACTS_INVALID)
    head["admission"] = admission
    return head


def load_draft_admission_head(repo, draft_ref):
    """Fixed narrow point-read of one draft's head row with only its admission decoded (no ``validation_json``)."""
    return admit_draft_header(repo.draft_admission_header(draft_ref))


def load_draft_head(raw):
    """Decode one already-fetched full draft head row (scalar columns + ``admission_json`` + ``validation_json``)."""
    head = admit_draft_header(raw)
    head["validation"] = load_object(head.pop("validation_json"))
    return head


def load_draft(repo, header, *, names: bool):
    """(head, rows, source) of one draft whose full head row was already fetched, its source dispatched as
    ``load_draft_source`` does: a candidate base's run archive is read before the draft's rows, what an official base's
    version published once they are admitted (``_official_source``; ``names`` when the reading names the original
    side)."""
    head = load_draft_head(header)
    document = head["admission"]["source"]
    if document["identity"]["kind"] == "candidate":
        # 候选运行记录自身的损坏与超限先于草稿行由读取方如实报出，不改说成草稿损坏。
        source: TrialSource = CandidateTrialSource.from_stored(CandidateStore(repo.conn), document)
        return head, _admitted_draft_rows(repo, head), source
    rows = _admitted_draft_rows(repo, head)
    return head, rows, _official_source(repo.conn, head, rows, names=names)


def _admitted_draft_rows(repo, head) -> List[Dict[str, Any]]:
    rows = repo.draft_rows(head["draft_ref"])
    for index, item in enumerate(rows):
        if item["ordinal"] != index:
            reject("trial_snapshot_invalid", "草稿原始行顺序缺失。")
        item["original"] = load_object(item.pop("original_json"))
        if item["original"].get("source_basis_kind") not in _SOURCE_BASIS_KINDS:
            reject("trial_snapshot_invalid", _DRAFT_BAD_BASIS)
        item["current"] = load_object(item.pop("current_json"))
        if not _current_fields(item["current"]):
            reject("trial_snapshot_invalid", _DRAFT_BAD_CURRENT)
    if len(rows) != head["row_count"] or not 0 < len(rows) <= MAX_WINDOW_OPERATIONS:
        reject("trial_snapshot_invalid", "草稿原范围行数不一致，未截断或重建。")
    return rows


def read_refresh_draft_spec(repo, header: Mapping[str, Any]) -> RefreshDraftSpec:
    """Point-read what refreshing the admitted draft ``header`` names keeps of its admission, then its net edits; a
    candidate-rooted draft is rejected before any row is read (no ``validation_json``, whole admission or source), and
    a draft holding no net edit (``_holds_no_net_edit``) reads no row at all."""
    stored = repo.draft_refresh_scalars(header["draft_ref"])
    if stored is None:
        raise StoredJsonCorrupt()
    identity_json, scope_json, from_name, carried = stored
    identity = load_object(identity_json)
    if identity["kind"] == "candidate":
        reject("refresh_candidate_root", REFRESH_CANDIDATE_ROOT, 409)
    scope = load_object(scope_json)
    if _holds_no_net_edit(header["revision"], carried):
        return RefreshDraftSpec(identity, scope, from_name, [])
    net_edits: List[Dict[str, Any]] = []
    count = 0
    for item in repo.iter_draft_replay_rows(header["draft_ref"]):
        if item["ordinal"] != count:
            reject("trial_snapshot_invalid", "草稿原始行顺序缺失。")
        original = load_object(item["original_json"])
        if original.get("source_basis_kind") not in _SOURCE_BASIS_KINDS:
            reject("trial_snapshot_invalid", _DRAFT_BAD_BASIS)
        current = load_object(item["current_json"])
        if not _current_fields(current):
            reject("trial_snapshot_invalid", _DRAFT_BAD_CURRENT)
        count += 1
        if _is_net_edit(original, current):
            net_edits.append({"operation_ref": item["operation_ref"], "original": original, "current": current})
    if count != header["row_count"] or not 0 < count <= MAX_WINDOW_OPERATIONS:
        reject("trial_snapshot_invalid", "草稿原范围行数不一致，未截断或重建。")
    return RefreshDraftSpec(identity, scope, from_name, net_edits)


def read_scenario_replay_source(repo, scenario_ref: str) -> Tuple[Dict[str, str], str, List[Dict[str, Any]]]:
    """Read only the root base, display name and net edits of one saved scenario for draft derivation: its name, root
    identity, revision and carried replay count are point-read from the scenario itself, never its draft's admission,
    and a scenario holding no net edit (``_holds_no_net_edit``) reads no row at all."""
    stored = repo.scenario_replay_header(scenario_ref)
    if stored is None:
        reject("entity_not_found", _SCENARIO_NOT_FOUND, 404)
    name, identity_json, revision, carried = stored
    root = root_base_from_identity(load_object(identity_json))
    if _holds_no_net_edit(revision, carried):
        return root, name, []
    net_edits: List[Dict[str, Any]] = []
    count = 0
    bodies = 0
    for row in repo.iter_scenario_replay_rows(scenario_ref):
        if row["ordinal"] != count:
            reject("trial_snapshot_invalid", "试调方案原始行顺序缺失。")
        original = load_object(row["original_json"])
        if original.get("source_basis_kind") not in _SOURCE_BASIS_KINDS:
            reject("trial_snapshot_invalid", _SCENARIO_BAD_BASIS)
        current, current_bytes = load_object_with_size(row["current_json"])
        bodies += current_bytes
        check_scenario_bytes(bodies)
        if not _current_fields(current):
            reject("trial_snapshot_invalid", _SCENARIO_BAD_CURRENT)
        count += 1
        if count > MAX_WINDOW_OPERATIONS:
            reject("trial_snapshot_invalid", _SCENARIO_BAD_ROWS)
        if _is_net_edit(original, current):
            net_edits.append({"operation_ref": row["operation_ref"], "original": original, "current": current})
    if count == 0:
        reject("trial_snapshot_invalid", _SCENARIO_BAD_ROWS)
    return root, name, net_edits


def require_scenario_scalar_header(repo, scenario_ref):
    """One saved scenario's scalar head row (no JSON archive columns); a missing scenario is not found."""
    header = repo.scenario_scalar_header(scenario_ref)
    if header is None:
        reject("entity_not_found", _SCENARIO_NOT_FOUND, 404)
    return header


def require_scenario_header_without_resources(repo, scenario_ref):
    """One saved scenario's head row with SQL-measured ``resources_bytes`` (no ``resources_json`` text); 404 if missing."""
    header = repo.scenario_header_without_resources(scenario_ref)
    if header is None:
        reject("entity_not_found", _SCENARIO_NOT_FOUND, 404)
    return header


def _load_scenario_core(
    repo, scenario_ref, *, snapshot_json: str, resources_bytes: int
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    archive, header_bytes = load_object_with_size(snapshot_json)
    header_size = check_scenario_bytes(header_bytes + resources_bytes)
    count = 0

    def _stream_rows():
        nonlocal count
        # 与写侧（``encode_scenario``）同一把尺：方案自身存的头、资源、各行现安排与载荷；原工作是草稿行的，不计入。
        bodies = 0
        for row in repo.iter_scenario_rows(scenario_ref):
            if row["ordinal"] != count:
                reject("trial_snapshot_invalid", "试调方案原始行顺序缺失。")
            original = load_object(row["original_json"])
            if original.get("source_basis_kind") not in _SOURCE_BASIS_KINDS:
                reject("trial_snapshot_invalid", _SCENARIO_BAD_BASIS)
            current, current_bytes = load_object_with_size(row["current_json"])
            bodies += current_bytes
            check_scenario_bytes(header_size + bodies)
            if not _current_fields(current):
                reject("trial_snapshot_invalid", _SCENARIO_BAD_CURRENT)
            payload, payload_bytes = load_object_with_size(row["payload_json"])
            bodies += payload_bytes
            check_scenario_bytes(header_size + bodies)
            count += 1
            if count > MAX_WINDOW_OPERATIONS:
                reject("trial_snapshot_invalid", _SCENARIO_BAD_ROWS)
            yield row, original, current, payload

    snapshot, rows = scenario_snapshot(archive, _stream_rows())
    if count == 0:
        reject("trial_snapshot_invalid", _SCENARIO_BAD_ROWS)
    return snapshot, rows


def load_scenario_with_resources(
    repo, scenario_ref
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any]]:
    """(compact snapshot, scenario rows, admitted save-time resources) of one immutable saved
    scenario; every consumer shares the stored-bytes limit.

    The JSON archive columns are fetched once here in the caller's same read transaction."""
    archives = repo.scenario_archives(scenario_ref)
    resources_raw, resources_bytes = load_object_with_size(archives["resources_json"])
    resources = validate_scenario_resources(resources_raw)
    snapshot, rows = _load_scenario_core(
        repo, scenario_ref, snapshot_json=archives["snapshot_json"], resources_bytes=resources_bytes
    )
    return snapshot, rows, resources


def load_scenario_without_resources(
    repo, scenario_ref, *, header
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """(compact snapshot, scenario rows) of one immutable saved scenario without fetching
    ``resources_json``; counts SQL-measured ``resources_bytes`` against ``MAX_TRIAL_BYTES``."""
    resources_bytes = header["resources_bytes"]
    check_scenario_bytes(resources_bytes)
    return _load_scenario_core(
        repo, scenario_ref, snapshot_json=header["snapshot_json"], resources_bytes=resources_bytes
    )
