"""EA backend integration factories for zero-duration point operations."""

from datetime import datetime

from core.services.workbench.run.candidate_adoption import WorkbenchRunCandidateAdoptionService
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_support import compute
from web.routes.workbench.write_context import admit_write_context, issue_write_context


def adoption_service(conn):
    return WorkbenchRunCandidateAdoptionService(conn, integration_enabled=True,
        context_factory=issue_write_context, context_admitter=admit_write_context,
        clock=datetime.now)


def point_candidate(case, *, setup_us=0, unit_us=0, quantity=3, settings=None):
    case.conn.execute("UPDATE BatchOperations SET setup_us=?,unit_us=? WHERE id=?", (setup_us, unit_us, case.op_id))
    case.conn.execute("UPDATE Batches SET quantity=? WHERE batch_id='B1'", (quantity,))
    case.conn.commit()
    return compute(case, settings)[1][0]


def adopt(case, ref, key="ea-adopt-point-0001"):
    svc = adoption_service(case.conn)
    preview = svc.preview(ref)
    assert preview["validation"]["can_adopt"], preview
    result = svc.adopt(ref, preview["write_context"]["write_token"], key, INTENT)
    assert result["ok"], result
    return result["data"]["official_plan"]
