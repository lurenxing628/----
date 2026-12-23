"""Join managed computations before exit backups and release of launcher locks."""

from typing import Optional, Protocol

from .launcher_runtime_lock import RuntimeLockError
from .workbench_request_lifecycle import lookup_workbench_request_lifecycle
from .workbench_system_restore_recovery import (
    RECOVERY,
    WorkbenchSystemRestoreRecoveryHost,
    check_system_restore_startup,
    configure_system_restore_recovery,
)


class ManagedRuntime(Protocol):
    """What lock_state["runtime"] holds: the normal WorkbenchRunRuntime or the restore recovery host."""

    @property
    def db_path(self) -> str: ...

    def shutdown(self, wait: bool) -> bool: ...


def stop_run_runtime(runtime: Optional[ManagedRuntime]):
    if runtime is None:
        return
    gate = lookup_workbench_request_lifecycle(runtime.db_path)
    if gate is not None and gate.shutdown(wait=True) is not True:
        raise RuntimeError("仍有请求或数据库连接未安全结束，不能释放数据库运行锁。")
    if runtime.shutdown(wait=True) is not True:
        raise RuntimeError("排产后台线程尚未停止，不能释放数据库运行锁。")


def install_run_lifecycle(deps, app, lock_state):
    from .workbench_system_restore import install_workbench_system_restore_host

    if app.extensions.get(RECOVERY):
        return _install_recovery_lifecycle(app, lock_state)
    runtime = deps.install_run_runtime(app, runtime_lock=lock_state["payload"])
    lock_state["runtime"] = runtime
    if not runtime.ready:
        raise RuntimeError("排产运行恢复检查未通过：" + str(runtime.status["reason"]))
    try:
        install_workbench_system_restore_host(app, runtime=runtime)
    except Exception:
        # A journal/ownership check can fail after the worker was installed.
        # Never publish that half-assembled runtime as an accepting instance.
        app.logger.exception("Restore host installation failed; closing normal runtime")
        stop_run_runtime(runtime)
        recovery_check = check_system_restore_startup(app.config["DATABASE_PATH"], app.logger)
        configure_system_restore_recovery(app, job_ref=recovery_check.job_ref)
        return _install_recovery_lifecycle(app, lock_state)
    return runtime


def _install_recovery_lifecycle(app, lock_state):
    host = WorkbenchSystemRestoreRecoveryHost(app, lock_state["payload"])
    lock_state["runtime"] = host
    return host


def release_runtime_after_jobs(deps, lock_state, lock_scope):
    runtime = lock_state.get("runtime")
    stop_run_runtime(runtime)
    directory = lock_state.get("contract_cleanup_dir")
    if directory is not None:
        result = deps.delete_runtime_contract_files(
            directory, expected_lock=lock_state["payload"], expected_contract=lock_state["contract"]
        )
        if not result.ok:
            raise RuntimeLockError(
                "原实例运行时文件清理失败：" + "; ".join(failure.error or failure.reason for failure in result.failures)
            )
    if not deps.release_runtime_lock(lock_scope, expected_payload=lock_state["payload"]):
        raise RuntimeLockError("原实例运行锁释放失败，请查看运行时日志。")
