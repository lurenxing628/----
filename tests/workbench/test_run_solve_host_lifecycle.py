"""失败后的定向对账：worker 写结果失败放锁后，定向对账有界等待排产锁再把运行落成中断，启动恢复仍只试一次。求解进程宿主的
停机打断、看门狗超时与运行中进度由 ``test_run_real_compute_lifecycle.py`` 在真实计算下逐格核对。"""

import json
import threading
from datetime import datetime

from core.services.scheduler.schedule_lock import RUN_SCHEDULE_LOCK
from core.services.workbench.run.worker_claim import claim_run
from core.services.workbench.run.worker_recovery import recover_unfinished_runs
from tests.workbench.wb_run_support import job_case as _job_case  # noqa: F401


def _terminal(conn, run_ref):
    state, result_json = conn.execute(
        "SELECT j.state, r.result_json FROM WorkbenchRunJobs j JOIN WorkbenchRunReceipts r USING (run_ref) "
        "WHERE j.run_ref=?",
        (run_ref,),
    ).fetchone()
    return state, json.loads(result_json)


def test_targeted_reconciliation_waits_briefly_for_the_scheduler_lock(job_case):
    """worker 写结果失败放锁后，在途采用请求可能先抢到排产锁：定向对账有界等它放锁再把运行落成中断；启动恢复仍只试一次。"""
    case = job_case
    ref = case.accept(key="targeted-reconcile-waits")["run_ref"]
    assert claim_run(case.conn, ref, lambda: datetime.now().isoformat(timespec="microseconds")) is None
    held, release = threading.Event(), threading.Event()

    def hold_lock():
        with RUN_SCHEDULE_LOCK:
            held.set()
            assert release.wait(10)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    try:
        assert held.wait(10)
        assert recover_unfinished_runs(case.conn, clock=datetime.now) == {"recovered": [], "scheduling_busy": True}
        threading.Timer(0.3, release.set).start()
        assert recover_unfinished_runs(case.conn, clock=datetime.now, run_ref=ref) == {
            "recovered": [ref],
            "scheduling_busy": False,
        }
    finally:
        release.set()
        holder.join(10)
    state, receipt = _terminal(case.conn, ref)
    assert state == "interrupted" and receipt["error"]["code"] == "run_interrupted"
