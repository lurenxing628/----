"""The probe's site: one local app on an out-of-repository database with the managed run worker, and its factory clock."""

import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from tools.wufenchang_demo.builder import serve_database
from web.bootstrap.launcher_paths import current_runtime_owner
from web.bootstrap.launcher_runtime_lock import acquire_runtime_lock, release_runtime_lock
from web.bootstrap.workbench_run_runtime import install_workbench_run_runtime
from web.runtime_host import install_wall_clock
from web.sample_suite.sample_constraint_checks import require
from web.sample_suite.sample_http import SampleClient

_RUNTIME_STOP_SECONDS = 60
_RUNTIME_EXTENSION = "workbench_run_runtime"


class FactoryClock:
    """The factory-local wall clock the app reads: it starts at a scripted instant and then runs at real speed.

    Pinning the instant makes the past/future split of the sample plan the same on every run; ``advance_to`` moves it
    forward between stages while no request is in flight."""

    def __init__(self, start: datetime) -> None:
        self._origin = (start, time.monotonic())

    def __call__(self) -> datetime:
        base, mark = self._origin
        return base + timedelta(seconds=time.monotonic() - mark)

    def advance_to(self, instant: datetime) -> None:
        require(instant > self(), f"现场时钟只能向后推进：{instant} 不晚于当前 {self()}。")
        self._origin = (instant, time.monotonic())


@contextmanager
def served_site(database: Path, work_dir: Path, clock: FactoryClock) -> Iterator[SampleClient]:
    """Serve ``database`` with its logs, backups and launcher lock under ``work_dir``, the factory ``clock`` and the
    managed run worker (``install_workbench_run_runtime``) that executes ``CMD_SOLVE`` in the Go solver.

    Once the lock is held, leaving -- normally, on a failure or on an interrupt -- stops the registered runtime and
    releases the lock only after the runtime confirmed it stopped. A cleanup failure is raised unless an earlier
    exception is already leaving, which is then kept."""
    with serve_database(database, work_dir) as (base_url, app):
        install_wall_clock(app, clock)
        scope = str(work_dir / "launcher")
        lock: Optional[Dict[str, Any]] = None
        primary_exc: Optional[BaseException] = None
        try:
            lock = acquire_runtime_lock(
                scope, owner=current_runtime_owner(), exe_path=sys.executable, db_path=app.config["DATABASE_PATH"]
            )
            runtime = install_workbench_run_runtime(app, runtime_lock=lock)
            require(runtime.status["ready"] is True, f"排产运行时没有就绪：{runtime.status}")
            yield SampleClient(base_url, request_prefix="dynamic-site-e2e-")
        except BaseException as exc:
            primary_exc = exc
            raise
        finally:
            if lock is not None:
                # The runtime registers itself before it starts, so an install that raised may still have one.
                registered = app.extensions.get(_RUNTIME_EXTENSION)
                stopped = True
                if registered is not None:
                    stopped = registered.shutdown(timeout=_RUNTIME_STOP_SECONDS)
                    if not stopped and primary_exc is None:
                        raise RuntimeError(
                            f"排产运行时 {_RUNTIME_STOP_SECONDS} 秒内没有停下，运行锁保留：{registered.status}"
                        )
                if stopped:
                    released = release_runtime_lock(scope, expected_payload=lock)
                    if not released and primary_exc is None:
                        raise RuntimeError(f"排产运行锁释放失败：{scope}")
