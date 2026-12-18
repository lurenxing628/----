"""求解进程宿主的测试支撑。业务用例共用 ``SHARED_SOLVE_HOST``：每次求解都是一次性子进程、求解之间不留状态，会话结束时由
``tests/conftest.py`` 关闭；要验证打断/关闭/超时语义的生命周期用例用 ``solve_host`` 夹具拿独立实例（用例结束即关闭，
打断仍在途的求解、不留子进程）。另提供等首帧进度的辅助。"""

import time

import pytest

from core.infrastructure.solve_host import SolveHost

SHARED_SOLVE_HOST = SolveHost()


@pytest.fixture(name="solve_host")
def solve_host():
    host = SolveHost()
    try:
        yield host
    finally:
        host.close()


def wait_solve_progress(host, run_ref, timeout=30.0):
    """等 ``run_ref`` 的求解写出首帧进度：此时求解子进程已登记、正在流式读帧。"""
    deadline = time.monotonic() + timeout
    while True:
        progress = host.progress_for(run_ref)
        if progress is not None:
            return progress
        assert time.monotonic() < deadline, "求解没有写出进度帧"
        time.sleep(0.005)
