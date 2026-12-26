"""Fresh application startup makes the first real run independent of old config pages."""

from contextlib import nullcontext
from datetime import datetime

from core.infrastructure.database import get_connection
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.wb_run_support import JobCase
from web.bootstrap.factory import create_app_core


def test_fresh_application_first_real_worker_run_needs_no_config_page(db_env):
    conn = get_connection(db_env)
    try:
        app = create_app_core()
        conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M1','Lathe')")
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1')")
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Operator')")
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
        conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Part')")
        case = JobCase(conn)
        case.batch("B1")
        case.operation()
        conn.commit()
        with app.app_context():
            accepted = case.accept(settings=case.settings(hold_window=None))
            outcome = WorkbenchRunWorker(conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
                accepted["run_ref"], admit_claim=nullcontext(True)
            )
        assert outcome["state"] == "complete"
        assert outcome["candidates"]
        assert conn.execute("SELECT COUNT(*) FROM WorkbenchRunCandidateTasks").fetchone()[0] > 0
    finally:
        conn.close()
