"""Draft and scenario rulings over WorkbenchTrialRepository facts; the repository itself never rejects."""

from core.models.workbench_load_limits import MAX_WINDOW_OPERATIONS
from core.models.workbench_trial import reject
from core.models.workbench_trial_codec import load_object, load_object_with_size
from core.models.workbench_trial_scenario_archive import (
    check_scenario_bytes,
    scenario_snapshot,
    validate_scenario_resources,
)
from core.services.workbench.facts.candidate_facts import admit_generation_facts
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.production_capture import validate_production_archive
from core.services.workbench.facts.trial_origin import (
    TRIAL_FACTS_INVALID,
    CandidateTrialSource,
    OfficialTrialSource,
    TrialSource,
)

_CURRENT_FIELDS = {"machine_ref", "operator_ref", "machine_id", "operator_id", "start", "end"}
_SOURCE_BASIS_KINDS = ("planned", "execution_seed", "group_actual_derived")


def _current_fields(value):
    return _CURRENT_FIELDS <= set(value) <= _CURRENT_FIELDS | {"operation_effort"} and (
        "operation_effort" not in value or type(value["operation_effort"]) is dict
    )


def _trial_source(conn, base_kind, admission) -> TrialSource:
    """The draft's stored base as its typed source; a candidate base reads its run archive back from the run."""
    document = admission.get("source")
    if type(document) is not dict:
        reject("trial_snapshot_invalid", TRIAL_FACTS_INVALID)
    if base_kind != "candidate_ref":
        return OfficialTrialSource.of(document)
    run_ref = document.get("run_ref")
    if type(run_ref) is not str or not run_ref:
        reject("trial_snapshot_invalid", TRIAL_FACTS_INVALID)
    # 候选运行记录自身的损坏与超限由读取方如实报出，不改说成草稿损坏。
    capture = CandidateStore(conn).capture(run_ref)
    return CandidateTrialSource(document, capture, admit_generation_facts(capture))


def public_source_identity(source):
    """The trial base's public identity; a candidate base's ``run_ref`` is its source's single ``run_ref``."""
    identity = source["identity"]
    if identity["kind"] == "candidate":
        return {**identity, "run_ref": source["run_ref"]}
    return identity


def admit_draft_header(raw):
    """Pure decode of one fetched draft header row (its ``admission_json``); rejects missing or corrupt storage."""
    if raw is None:
        reject("entity_not_found", "未找到指定草稿，未改查其他草稿或最新计划。", 404)
    head = dict(raw)
    admission = load_object(head.pop("admission_json"))
    if "facts" not in admission:
        reject("trial_snapshot_invalid", TRIAL_FACTS_INVALID)
    try:
        validate_production_archive(admission["facts"])
    except ValueError:
        reject("trial_snapshot_invalid", TRIAL_FACTS_INVALID)
    head["admission"] = admission
    return head


def load_draft_admission_head(repo, draft_ref):
    """Fixed narrow point-read of one draft's head row with only its admission decoded (no ``validation_json``)."""
    return admit_draft_header(repo.draft_admission_header(draft_ref))


def load_draft_admission(repo, draft_ref):
    """(head, rows, source) of one draft without reading or decoding ``validation_json``."""
    head = load_draft_admission_head(repo, draft_ref)
    rows, source = load_draft_rows(repo, head)
    return head, rows, source


def load_draft_head(raw):
    """Decode one already-fetched full draft head row (scalar columns + ``admission_json`` + ``validation_json``)."""
    head = admit_draft_header(raw)
    head["validation"] = load_object(head.pop("validation_json"))
    return head


def load_draft(repo, header):
    """(head, rows, source) of one draft whose full head row (scalar + archives) was already fetched."""
    head = load_draft_head(header)
    rows, source = load_draft_rows(repo, head)
    return head, rows, source


def load_draft_rows(repo, head):
    """(rows, source) of the draft ``load_draft_head`` admitted: its decoded rows and the typed base its admission
    stores."""
    source = _trial_source(repo.conn, head["base_kind"], head["admission"])
    rows = []
    for item in repo.draft_rows(head["draft_ref"]):
        if item["ordinal"] != len(rows):
            reject("trial_snapshot_invalid", "草稿原始行顺序缺失。")
        orig_raw, curr_raw = item.pop("original_json"), item.pop("current_json")
        item["original"] = load_object(orig_raw)
        if item["original"].get("source_basis_kind") not in _SOURCE_BASIS_KINDS:
            reject("trial_snapshot_invalid", "草稿原始行缺少有效的排程来源类型。")
        item["current"] = load_object(curr_raw)
        if not _current_fields(item["current"]):
            reject("trial_snapshot_invalid", "草稿安排字段不完整。")
        rows.append(item)
    if len(rows) != head["row_count"] or not 0 < len(rows) <= MAX_WINDOW_OPERATIONS:
        reject("trial_snapshot_invalid", "草稿原范围行数不一致，未截断或重建。")
    return rows, source


def require_scenario_scalar_header(repo, scenario_ref):
    """One saved scenario's scalar head row (no JSON archive columns); a missing scenario is not found."""
    header = repo.scenario_scalar_header(scenario_ref)
    if header is None:
        reject("entity_not_found", "未找到指定试调场景。", 404)
    return header


def require_scenario_header(repo, scenario_ref):
    """One saved scenario's head row (JSON columns undecoded); a missing scenario is not found."""
    header = repo.scenario_header(scenario_ref)
    if header is None:
        reject("entity_not_found", "未找到指定试调场景。", 404)
    return header


def _resolve_scenario_header(repo, scenario_ref, header):
    return (
        {**header, **repo.scenario_archives(scenario_ref)}
        if "snapshot_json" not in header
        else header
    )


def load_scenario_with_resources(repo, scenario_ref, *, header):
    """(header, compact snapshot, admitted save-time resources) of one immutable saved scenario; every consumer
    shares the stored-bytes limit.

    When ``header`` is a scalar header (no JSON archive columns), the JSON columns are fetched once here in the
    caller's same read transaction."""
    resolved_header = _resolve_scenario_header(repo, scenario_ref, header)
    resources_raw, resources_bytes = load_object_with_size(resolved_header["resources_json"])
    resources = validate_scenario_resources(resources_raw)
    archive, header_bytes = load_object_with_size(resolved_header["snapshot_json"])
    header_size = check_scenario_bytes(header_bytes + resources_bytes)
    tasks, bodies = [], 0
    for row in repo.iter_scenario_rows(scenario_ref):
        task, task_bytes = load_object_with_size(row["payload_json"])
        bodies += task_bytes
        check_scenario_bytes(header_size + bodies)
        tasks.append((task, row))
    snapshot = scenario_snapshot(archive, tasks)
    return resolved_header, snapshot, resources
