"""Candidate trial source reads dispositions from its run archive, dispatches by document kind, and exposes root_base."""

from contextlib import nullcontext
from datetime import date, datetime

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_trial_codec import load_object
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.trial_policy import load_draft_admission_head, load_draft_source, root_base
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.trial_adoption_support import service as trial_adoption_service
from tests.workbench.trial_support import changed, create, read_draft, service, written_scenario
from tests.workbench.trial_support import trial_case as trial_case


def _operation_ref(case, op_id):
    return case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=?", (str(op_id),)
    ).fetchone()[0]


def test_candidate_trial_omits_dispositions_copy_and_completes_full_lifecycle(trial_case):
    """候选来源建稿不往 admission_json 抄 dispositions 副本，建稿→读回→改稿→保存→采用全链经运行归档完成。"""
    case = trial_case
    case.batch("B2")
    waiting = case.operation(batch="B2")
    waiting_ref = _operation_ref(case, waiting)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    with TransactionManager(case.conn).transaction():
        batch_ref = case.ref("batch", "B2")
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=date.today().isoformat()),
            command=True,
            mode="single_instance",
            target_ref=batch_ref,
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope,
            batch_ref,
            normalize_material_changes({
                "removed_keys": [],
                "rows": [{
                    "row_key": None,
                    "material_ref": case.ref("material", "STEEL"),
                    "required_quantity": 3,
                    "available_quantity": 0,
                    "operation_ref": waiting_ref,
                    "arrivals": [],
                }],
            }),
        )

    accepted = case.accept(settings=case.settings("B1", "B2", material_strategy="stage"))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run["state"] == "partial", run
    candidate_ref = run["candidates"][0]["candidate_ref"]

    draft = create(case, {"base": {"candidate_ref": candidate_ref}}, key="cand-no-disp-create-01")
    admission = load_object(
        case.conn.execute(
            "SELECT admission_json FROM WorkbenchTrialDrafts WHERE draft_ref=?",
            (draft["draft_ref"],),
        ).fetchone()[0]
    )
    assert "dispositions" not in admission["source"]
    assert {"run_ref", "identity"} <= set(admission["source"])
    assert "candidate_ref" not in admission["source"]
    assert admission["source"]["identity"]["candidate_ref"] == candidate_ref

    reopened = read_draft(case.conn, draft["draft_ref"])
    assert [row["operation_ref"] for row in reopened["unplanned_operations"]] == [waiting_ref]
    assert reopened["validation"]["constraints_status"] == "valid"

    updated = changed(
        case,
        reopened,
        start="2026-09-09T11:00:00",
        machine="M2",
        operator="O2",
        key="cand-no-disp-change-01",
    )
    assert updated["validation"]["constraints_status"] == "valid"

    saved = written_scenario(service(case.conn), service(case.conn).save(
        updated["draft_ref"],
        {"name": "候选无副本方案"},
        updated["write_context"]["write_token"],
        "cand-no-disp-save-01",
    ))

    adopter = trial_adoption_service(case.conn)
    preview = adopter.preview(saved["scenario_ref"])
    assert preview["validation"]["can_adopt"] is True, preview
    adopted = adopter.adopt(
        saved["scenario_ref"],
        preview["write_context"]["write_token"],
        "cand-no-disp-adopt-01",
        INTENT,
    )
    assert adopted["ok"] is True
    assert adopted["data"]["official_plan"]["version"] == 1


def test_load_draft_source_dispatches_by_document_identity_kind(trial_case, monkeypatch):
    """load_draft_source 按 admission.source.identity.kind 分派（含由候选方案派生的草稿），只读运行归档：不读运行头，
    也不反序列化候选工件。"""
    from core.services.workbench.facts.candidate_store import CandidateStore

    case = trial_case
    accepted = case.accept()
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert run["state"] == "complete", run
    candidate_ref = run["candidates"][0]["candidate_ref"]

    draft = create(case, {"base": {"candidate_ref": candidate_ref}}, key="cand-dispatch-kind-01")
    saved = service(case.conn).save(
        draft["draft_ref"],
        {"name": "候选派生父方案"},
        draft["write_context"]["write_token"],
        "cand-dispatch-save-01",
    )["data"]
    derived = create(case, scenario_ref=saved["scenario_ref"], key="cand-dispatch-derived-01")

    def forbid_candidate(*_args, **_kwargs):
        raise AssertionError("load_draft_source 不应调用 CandidateStore.candidate 反序列化候选工件")

    def forbid_run(*_args, **_kwargs):
        raise AssertionError("load_draft_source 不应调用 CandidateStore.run 读运行头")

    monkeypatch.setattr(CandidateStore, "candidate", forbid_candidate)
    monkeypatch.setattr(CandidateStore, "run", forbid_run)
    repo = service(case.conn).repo
    for draft_ref in (draft["draft_ref"], derived["draft_ref"]):
        head = load_draft_admission_head(repo, draft_ref)
        loaded = load_draft_source(CandidateStore(case.conn), head, (), names=False)
        assert "candidate_ref" not in loaded.document
        assert loaded.document["identity"]["candidate_ref"] == candidate_ref
        assert loaded.run_ref == loaded.saved_run.run_ref == accepted["run_ref"]
        assert loaded.disposition and loaded.closed_out_op_ids == frozenset()


def test_root_base_returns_root_ref_from_source_identity():
    """root_base 从来源文档的 identity 直接返回根计划或根候选引用。"""
    assert root_base({"source": {"identity": {"kind": "official", "plan_ref": "plan-001", "version": 1}}}) == {
        "plan_ref": "plan-001"
    }
    assert root_base({"source": {"identity": {"kind": "candidate", "candidate_ref": "cand-001"}}}) == {
        "candidate_ref": "cand-001"
    }
