"""求解进程宿主瞬停与零写库中断语义。真实计算下的停机打断、看门狗超时与零开库轮询进度由
``test_run_real_compute_lifecycle.py`` 逐格核对。"""

from datetime import datetime

from core.infrastructure.solve_host import SolveHost
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests.workbench.wb_run_support import job_case as _job_case  # noqa: F401
from tests.workbench.wb_run_support import observe_worker_transactions


def test_closed_solve_host_interrupts_bundle_with_zero_database_writes(job_case, monkeypatch):
    """已关闭的 SolveHost 瞬间打断在途求解，worker 返回 interrupted 终态且不向 SQLite 写入脏运行记录。"""
    case = job_case
    bundle = case.prepare_bundle(key="closed-solve-host-interrupt-01")
    closed = SolveHost()
    closed.close()

    worker = WorkbenchRunWorker(str(case.path), clock=datetime.now, solve_host=closed)
    with observe_worker_transactions(monkeypatch) as (log, opened):
        outcome = worker.execute_bundle(bundle)
    assert opened == [] and log.write_transactions() == []
    assert outcome.state == "interrupted"
    assert outcome.error is not None and outcome.error["code"] == "run_interrupted"
    assert outcome.result_persisted is False
    assert closed.progress_for(bundle.run_ref) is None
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunJobs").fetchone()[0] == 0
    assert case.conn.execute("SELECT COUNT(*) FROM WorkbenchRunReceipts").fetchone()[0] == 0
