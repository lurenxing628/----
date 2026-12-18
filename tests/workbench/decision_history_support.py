"""P7 histories in a controlled SQLite file, reusing the existing one-operation case."""

import json
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime

from flask import Blueprint, Flask, g

from core.models.workbench_command import WorkbenchCommandOutcome
from core.models.workbench_run_history import local_datetime
from core.services.workbench.facts.candidate_projection import completed_dispositions
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.candidate_tasks import validate_candidate_tasks
from core.services.workbench.facts.decision_baseline import read_decision_baseline
from core.services.workbench.facts.decision_metrics import admission_operation_refs
from core.services.workbench.facts.decision_read_model import build_decision_read_models, prepare_admission_read_model
from core.services.workbench.facts.decision_read_models import decode_model
from core.services.workbench.facts.plan_closeout import closed_out_disposition_ids, closeout_scope, official_scope
from core.services.workbench.facts.run_input_codec import restore_execution_projections
from core.services.workbench.facts.version_archive import active_chassis
from core.services.workbench.history_entries.conditions import (
    analyze_prepared_history_conditions,
    compare_history_configurations,
    materialize_history_conditions,
    prepare_history_condition_side,
    prepare_history_condition_source,
)
from core.services.workbench.history_entries.writer import (
    encode_run_finished_entry,
    insert_admitted_run_entry,
    prepare_run_admitted_entry,
    prepare_run_entry_digests,
    record_run_finished,
)
from core.shared.refs import new_ref
from core.shared.strict_json import canonical_json
from data.repositories.workbench_command_repo import WorkbenchCommandRepository
from data.repositories.workbench_run_repo import (
    WorkbenchRunRepository,
    encode_admission_read_model,
    encode_decision_read_models,
)
from tests.workbench.run_candidate_adoption_support import INTENT as CANDIDATE_INTENT
from tests.workbench.run_candidate_adoption_support import preview as candidate_preview
from tests.workbench.run_candidate_adoption_support import service as candidate_service
from tests.workbench.run_candidate_support import compute, connect
from tests.workbench.run_jobs_support import JobCase
from tests.workbench.trial_adoption_support import INTENT as TRIAL_INTENT
from tests.workbench.trial_adoption_support import preview as trial_preview
from tests.workbench.trial_adoption_support import saved_scenario
from tests.workbench.trial_adoption_support import service as trial_adopter
from tests.workbench.trial_support import trial_case
from web.runtime_host import install_wall_clock

BASE = "/api/workbench/v1/scheduling/decision-history"


def compare_conditions(before_packet, after_packet, window):
    """两侧各自独立准备再比对。这里不跑换型扫描，咨询键固定为空，范围外报工只比防占用的那部分；生产读取还会并入两侧换型扫描读过的报工段。"""
    before, after = (
        prepare_history_condition_side(prepare_history_condition_source(packet), window, consulted_actual_keys=frozenset())
        for packet in (before_packet, after_packet)
    )
    before_side, after_side, cond_analysis = analyze_prepared_history_conditions(
        before, after
    )
    conditions = materialize_history_conditions(
        before_side, after_side, cond_analysis, condition_page=1, condition_size=20, all_rows=True
    )
    configurations, objective = compare_history_configurations(
        before_side["prepared"], after_side["prepared"]
    )
    return {"conditions": conditions, "configurations": configurations, "objective": objective}


def exported_history_references(headers, rows):
    """Reconstruct exported collections, preserving null, empty and member order."""
    columns = {label: index for index, label in enumerate(headers)}
    groups = {}
    for row in rows:
        kind = row[columns["记录类型"]]
        if kind == "指标值":
            continue
        assert kind in ("范围引用", "指标覆盖引用")
        metric = row[columns["指标键"]] or None
        assert (metric is None) == (kind == "范围引用")
        key = row[columns["历史条目编号"]], metric, row[columns["引用字段"]]
        groups.setdefault(key, []).append(row)
    result = {}
    for key, members in groups.items():
        first = members[0]
        value_type = first[columns["引用原值类型"]]
        count = first[columns["引用数量"]]
        if value_type == "null":
            assert len(members) == 1 and count in (None, "")
            result[key] = None
        else:
            assert value_type == "array" and len(members) == max(1, int(count))
            result[key] = []
        for position, row in enumerate(members, 1):
            reference, order = row[columns["引用永久编号"]], row[columns["引用顺序"]]
            assert row[columns["引用原值类型"]] == value_type and row[columns["引用数量"]] == count
            if value_type == "null" or int(count) == 0:
                assert reference in (None, "") and order in (None, "")
            else:
                assert int(order) == position
                result[key].append(reference[1:] if reference.startswith("'") else reference)
    return result


@contextmanager
def four_source_case(directory):
    """Real history on the existing small fixture: a run whose selected candidate is adopted, a trial adopted under a
    shortened default calendar, then a second run on that trial baseline whose selected candidate is adopted too.
    Every later history point reuses these archives."""
    generator = trial_case.__wrapped__(directory)
    case = next(generator)
    try:
        run_ref, candidates = compute(case)
        candidate_ref, adopted = _adopt_selected(case, run_ref, "history-candidate-adopt-0001")
        official = adopted["data"]["official_plan"]
        original_periods = case.conn.execute(
            "SELECT periods_json FROM WorkbenchCalendarDefaults WHERE singleton=1"
        ).fetchone()[0]
        case.conn.execute(
            "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
            ('[{"start":"08:00","end":"12:00","day_offset":0}]',),
        )
        case.conn.commit()
        saved = saved_scenario(case, {"base": {"candidate_ref": candidate_ref}}, changed=False, suffix="history-0001")
        trial = trial_adopter(case.conn).adopt(
            saved["scenario_ref"], trial_preview(case, saved), "history-trial-adopt-0001", TRIAL_INTENT
        )
        case.conn.execute("UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1", (original_periods,))
        case.conn.commit()
        second_run_ref, _ = compute(case, key="history-second-run-00000001")
        second_ref, second = _adopt_selected(case, second_run_ref, "history-candidate-adopt-0002")
        case.history_refs = {
            "run_ref": run_ref,
            "candidate_ref": candidate_ref,
            "candidate_refs": candidates,
            "candidate_receipt_ref": adopted["receipt_ref"],
            "candidate_plan_ref": official["plan_ref"],
            "candidate_version": official["version"],
            "scenario_ref": saved["scenario_ref"],
            "draft_ref": saved["draft_ref"],
            "trial_receipt_ref": trial["receipt_ref"],
            "trial_plan_ref": trial["data"]["official_plan"]["plan_ref"],
            "trial_version": trial["data"]["official_plan"]["version"],
            "second_run_ref": second_run_ref,
            "second_candidate_ref": second_ref,
            "second_candidate_receipt_ref": second["receipt_ref"],
            "second_candidate_plan_ref": second["data"]["official_plan"]["plan_ref"],
            "second_candidate_version": second["data"]["official_plan"]["version"],
        }
        yield case
    finally:
        try:
            next(generator)
        except StopIteration:
            pass


def _adopt_selected(case, run_ref, request_key):
    """Formally adopt the candidate selected in ``run_ref``'s saved receipt; returns that candidate and the adoption."""
    receipt = json.loads(
        case.conn.execute("SELECT result_json FROM WorkbenchRunReceipts WHERE run_ref=?", (run_ref,)).fetchone()[0]
    )
    candidate_ref = receipt["selection"]["selected_candidate_ref"]
    adopted = candidate_service(case.conn).adopt(
        candidate_ref, candidate_preview(case, candidate_ref), request_key, CANDIDATE_INTENT
    )
    return candidate_ref, adopted


def copy_case(source, directory):
    path = directory / "history.sqlite"
    conn = connect(path)
    source.conn.backup(conn)
    case = JobCase(conn)
    case.path, case.op_id = path, source.op_id
    case.history_refs = deepcopy(source.history_refs)
    case.app = Flask("decision-history-tests")
    install_wall_clock(case.app, datetime.now)
    return case


def _insert_dict_row(conn, table, row_dict):
    columns = tuple(row_dict)
    placeholders = ",".join("?" for _ in columns)
    conn.execute(
        f"INSERT INTO {table}({','.join(columns)}) VALUES ({placeholders})",
        tuple(row_dict.values()),
    )


def clone_run(case, accepted, *, change_input=None, change_artifact=None, change_facts=None, change_receipt=None):
    """Append a complete historical archive; copied production facts keep their original identity."""
    conn, original_ref = case.conn, case.history_refs["run_ref"]
    source = dict(conn.execute("SELECT * FROM WorkbenchRunJobs WHERE run_ref=?", (original_ref,)).fetchone())
    ref, key = new_ref(), new_ref()
    source.update(
        run_ref=ref,
        request_key=key,
        input_ref="history-reuse-" + ref,
        accepted_at=accepted,
        started_at=accepted,
        finished_at=accepted,
        executor_ref=new_ref(),
    )
    if change_input is not None:
        value = json.loads(source["normalized_input_json"])
        change_input(value)
        source["normalized_input_json"] = canonical_json(value)
    if change_facts is not None:
        value = json.loads(source["conditions_archive_json"])
        change_facts(value)
        source["conditions_archive_json"] = canonical_json(value)
    _insert_dict_row(conn, "WorkbenchRunJobs", source)

    candidates = [
        dict(row)
        for row in conn.execute("SELECT * FROM WorkbenchRunCandidates WHERE run_ref=? ORDER BY sequence", (original_ref,))
    ]
    mapping = {row["candidate_ref"]: new_ref() for row in candidates}

    def remap(value):
        if isinstance(value, dict):
            return {(mapping.get(k, k) if isinstance(k, str) else k): remap(item) for k, item in value.items()}
        if isinstance(value, list):
            return [remap(item) for item in value]
        return mapping.get(value, ref if value == original_ref else value) if isinstance(value, str) else value

    for row in candidates:
        artifact = remap(json.loads(row["artifact_json"]))
        if change_artifact is not None:
            change_artifact(artifact)
        new_candidate = mapping[row["candidate_ref"]]
        _insert_dict_row(
            conn,
            "WorkbenchRunCandidates",
            {**row, "candidate_ref": new_candidate, "run_ref": ref, "artifact_json": canonical_json(artifact)},
        )
        for task in conn.execute(
            "SELECT * FROM WorkbenchRunCandidateTasks WHERE candidate_ref=? ORDER BY ordinal",
            (row["candidate_ref"],),
        ):
            task_dict = dict(task)
            task_dict["row_ref"] = new_ref()
            task_dict["candidate_ref"] = new_candidate
            _insert_dict_row(conn, "WorkbenchRunCandidateTasks", task_dict)

    receipt = conn.execute("SELECT * FROM WorkbenchRunReceipts WHERE run_ref=?", (original_ref,)).fetchone()
    result = remap(json.loads(receipt["result_json"]))
    if change_receipt is not None:
        change_receipt(result)
    run_receipt_ref = new_ref()
    conn.execute(
        "INSERT INTO WorkbenchRunReceipts VALUES (?,?,?,?,?)",
        (run_receipt_ref, ref, receipt["state"], canonical_json(result), accepted),
    )
    saved_process = conn.execute("SELECT process_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?",
                                 (original_ref,)).fetchone()[0]
    original = conn.execute(
        "SELECT * FROM WorkbenchCommandReceipts WHERE request_key=(SELECT request_key FROM WorkbenchRunJobs WHERE run_ref=?)",
        (original_ref,),
    ).fetchone()
    WorkbenchCommandRepository(conn).insert(
        request_key=key,
        receipt_ref=new_ref()[:32],
        action=original["action"],
        context_ref=source["input_ref"],
        input_json=original["input_json"],
        outcome=WorkbenchCommandOutcome("committed", {"run_ref": ref}),
    )
    source_unplanned_by_candidate = {
        mapping[row["candidate_ref"]]: json.loads(row["summary_json"])["catalog"]["unplanned_reason_summary"]
        for row in conn.execute(
            "SELECT candidate_ref, summary_json FROM WorkbenchRunCandidateReadModels WHERE run_ref=?",
            (original_ref,),
        )
    }
    _save_cloned_read_models(conn, ref, original_ref, run_receipt_ref, accepted,
                             remap(json.loads(saved_process)), source_unplanned_by_candidate)
    conn.commit()
    return ref, mapping[case.history_refs["candidate_ref"]]


def _active_official(facts, dates):
    """The copied admission's active official scope, judged as production admission judges it (``plan_closeout``)
    on the archived baseline version's active chassis (``active_chassis`` over the archive's own live refs), from the
    archived execution of every operation of its batches."""
    projections = restore_execution_projections(facts.execution_archive).by_ref
    chassis = active_chassis(facts.baseline_archive, batch_ids=facts.baseline_chassis_batch_ids,
                             operation_ids_by_ref=facts.operations, operations=facts.tables["BatchOperations"])
    operations = facts.tables["BatchOperations"].values()
    return official_scope(
        operations,
        facts.operation_refs,
        chassis,
        projections,
        dates.start,
        context_verdicts=facts.context_verdicts,
        batches_by_id=facts.tables["Batches"],
        closeout_by_batch=closeout_scope(operations, (), chassis.batch_ids),
    ).active_official_op_ids


def _save_cloned_read_models(
    conn,
    run_ref,
    source_run_ref,
    run_receipt_ref,
    finished_at,
    process,
    unplanned_by_candidate,
):
    """A copied archive gets read models and durable history entry from the same verified sources; ``process`` is
    the source run's saved search process with the copy's identities."""
    store, repo = CandidateStore(conn), WorkbenchRunRepository(conn)
    run = repo.head(run_ref)
    receipt = store.receipt(run)
    rows = [store.candidate(row["candidate_ref"]) for row in store.candidate_manifest(run_ref)]
    capture = store.capture(run_ref)
    facts = store.generation_facts(capture)
    admitted_head = {**run, "state": "queued", "started_at": None, "finished_at": None}
    insert_admitted_run_entry(conn, prepare_run_admitted_entry(
        head=admitted_head, accepted=local_datetime(run["accepted_at"]), baseline=facts.baseline))
    prepared = {}
    for candidate in rows:
        tasks = validate_candidate_tasks(store, candidate, facts)
        prepared[candidate["candidate_ref"]] = {
            "raw_tasks": tasks.raw_tasks,
            "intervals": tasks.task_intervals,
            "scheduled_op_ids": tasks.scheduled_op_ids,
            "unplanned_reason_summary": unplanned_by_candidate[candidate["candidate_ref"]],
        }
    selected = receipt.selection["selected_candidate_ref"]
    selected_cand = next(row for row in rows if row["candidate_ref"] == selected)
    entry_digests = prepare_run_entry_digests(
        run_ref, capture, facts, receipt, selected_cand, prepared[selected]["raw_tasks"]
    )
    record_run_finished(conn, encode_run_finished_entry(
        run_ref=run_ref,
        accepted_at=run["accepted_at"],
        started_at=run["started_at"],
        finished_at=finished_at,
        result=receipt,
        entry_digests=entry_digests,
    ), run_receipt_ref)
    source_scope = decode_model(repo.decision_read_model(source_run_ref, ("scope",)), ("scope",))["scope"]
    capture["run_options"] = source_scope["run_options"]
    raw_dispositions = store.dispositions(run_ref)
    disposition = completed_dispositions(raw_dispositions, expected_refs=admission_operation_refs(facts, capture["input"].settings))
    official = read_decision_baseline(capture, facts, disposition)
    dates = capture["input"].dates
    admission = prepare_admission_read_model(
        run,
        capture,
        official,
        facts=facts,
        disposition=disposition,
        active_official_op_ids=_active_official(facts, dates),
        closed_out_op_ids=closed_out_disposition_ids(
            raw_dispositions,
            dates.start,
            operations=facts.tables["BatchOperations"].values(),
            context_verdicts=facts.context_verdicts,
            batches_by_id=facts.tables["Batches"],
        )[1],
    )
    repo.insert_admission_read_model(run_ref, encode_admission_read_model(admission))
    models = build_decision_read_models(
        run,
        capture,
        receipt,
        rows,
        prepared,
        facts=facts,
        process=process,
        admission=admission,
        disposition=disposition,
        original_infeasible_batch_refs=frozenset(),
    )
    repo.finish_prepared_decision_read_models(run_ref, encode_decision_read_models(models))


def api(case):
    from web.routes.workbench.decision_history import register_decision_history_routes

    bp = Blueprint("p7_decision_history", __name__)
    register_decision_history_routes(bp)
    case.app.register_blueprint(bp)

    @case.app.before_request
    def bind():
        g.db = connect(case.path)
        g.db.execute("PRAGMA query_only=ON")

    @case.app.teardown_request
    def close(error):
        g.db.close()

    return case.app.test_client()


def read(client, **query):
    if isinstance(query.get("metric_keys"), list):
        query["metric_keys"] = ",".join(query["metric_keys"])
    response = client.get(BASE, query_string=query)
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.headers["Cache-Control"] == "no-store"
    return response.get_json()
