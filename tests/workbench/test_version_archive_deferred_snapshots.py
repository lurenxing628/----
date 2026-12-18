"""A published stage plan freezes each operation it leaves pending for material with the same work snapshot its
arranged tasks record: code, type, source, standard hours, its own external cycle, target and batch quantities and
supplier (``ScheduleDeferredOperations``), from the candidate's generation facts."""
from contextlib import nullcontext
from datetime import datetime

import pytest

from core.models.duration import DAY_US, HOUR_US
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.test_material_stage_release import add_requirement
from tests.workbench.trial_adoption_support import external_operation
from tests.workbench.trial_support import trial_case as _trial_case

_WORK_COLUMNS = (
    "op_code", "op_type_name", "op_type_ref", "op_type_label", "source", "setup_us", "unit_us", "ext_us",
    "quantity", "batch_quantity", "quantity_basis", "quantity_reason", "supplier_id", "supplier_ref", "supplier_label",
)


@pytest.fixture(name="trial_case")
def _case(tmp_path):
    yield from _trial_case.__wrapped__(tmp_path)


def _adopt_partial_run(case, deferred_op):
    """Real stage run whose ``deferred_op`` waits for material, adopted through the candidate adoption service."""
    add_requirement(case, deferred_op, [])
    case.conn.commit()
    accepted = case.accept(settings=case.settings(material_strategy="stage"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result["state"] == "partial", result
    ref = result["candidates"][0]["candidate_ref"]
    adopter = service(case.conn)
    preview = adopter.preview(ref)
    assert preview["validation"]["can_adopt"] is True, preview
    return adopter.adopt(ref, preview["write_context"]["write_token"], "deferred-snapshot-adopt", INTENT)["data"]


def _deferred_work(case, version):
    rows = case.conn.execute(
        "SELECT operation_ref, reason, " + ", ".join(_WORK_COLUMNS) + " FROM ScheduleDeferredOperations WHERE version=?",
        (version,),
    ).fetchall()
    return {row["operation_ref"]: dict(row) for row in rows}


def _operation_ref(case, op_id):
    return case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)
    ).fetchone()[0]


def test_candidate_adoption_freezes_internal_deferred_operation_work(trial_case):
    case = trial_case
    deferred = case.operation(seq=2, setup_us=HOUR_US // 2, unit_us=HOUR_US // 4)
    adopted = _adopt_partial_run(case, deferred)["official_plan"]
    assert _deferred_work(case, adopted["version"]) == {_operation_ref(case, deferred): {
        "operation_ref": _operation_ref(case, deferred),
        "reason": "material_not_ready",
        "op_code": "B1-2",
        "op_type_name": "Turning",
        "op_type_ref": case.ref("op_type", "T1"),
        "op_type_label": "Turning",
        "source": "internal",
        "setup_us": HOUR_US // 2,
        "unit_us": HOUR_US // 4,
        "ext_us": None,
        "quantity": 3,
        "batch_quantity": 3,
        "quantity_basis": "run_admission",
        "quantity_reason": None,
        "supplier_id": None,
        "supplier_ref": None,
        "supplier_label": None,
    }}


def test_candidate_adoption_freezes_external_deferred_operation_cycle_and_supplier(trial_case):
    case = trial_case
    deferred = external_operation(case)
    op_code = case.conn.execute("SELECT op_code FROM BatchOperations WHERE id=?", (deferred,)).fetchone()[0]
    adopted = _adopt_partial_run(case, deferred)["official_plan"]
    assert _deferred_work(case, adopted["version"]) == {_operation_ref(case, deferred): {
        "operation_ref": _operation_ref(case, deferred),
        "reason": "material_not_ready",
        "op_code": op_code,
        "op_type_name": "Heat treatment",
        "op_type_ref": case.ref("op_type", "EXT"),
        "op_type_label": "Heat treatment",
        "source": "external",
        "setup_us": None,
        "unit_us": None,
        "ext_us": 2 * DAY_US,
        "quantity": 3,
        "batch_quantity": 3,
        "quantity_basis": "run_admission",
        "quantity_reason": None,
        "supplier_id": "S1",
        "supplier_ref": case.ref("supplier", "S1"),
        "supplier_label": "Supplier",
    }}
