"""Pre-database startup admission and a permanently read-only recovery host."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional

from core.services.workbench.facts.system_journal import (
    SystemMaintenanceJournal,
    assert_system_maintenance_ready,
    system_journal_directory,
)
from web.runtime_host import (
    RESTORE_HOST_EXTENSION,
    RUN_DISPATCHER_EXTENSION,
)

from .workbench_request_lifecycle import lookup_workbench_request_lifecycle
from .workbench_run_runtime_lock import verify_runtime_lock_ownership
from .workbench_system_restore_status import RestoreStatusTransport

if TYPE_CHECKING:
    from .workbench_system_restore import WorkbenchSystemRestoreHost

RECOVERY = "workbench_system_restore_recovery"


@dataclass(frozen=True)
class StartupRestoreCheck:
    database_path: str
    journal_dir: str
    recovery_required: bool
    job_ref: Optional[str]


class ColdSystemRestoreRecoveryApp:
    """Pure WSGI cold-recovery host: serves journal-only endpoints with zero Flask or SQLite."""

    def __init__(
        self,
        *,
        config: Dict[str, Any],
        logger: Any,
        wsgi_app: Callable[..., Any],
    ):
        self.config = config
        self.logger = logger
        self.extensions: Dict[str, Any] = {RECOVERY: True}
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        return self.wsgi_app(environ, start_response)


def check_system_restore_startup(database_path: str, logger: Any) -> StartupRestoreCheck:
    """Verify the external maintenance journal before Flask, templates, schema or SQLite."""
    directory = system_journal_directory(database_path)
    try:
        unfinished = SystemMaintenanceJournal(directory, database_path).readiness().unfinished
        if unfinished is not None:
            logger.warning(
                "System maintenance unconfirmed (job_ref=%s); starting journal-only recovery host",
                unfinished["job_ref"],
            )
            return StartupRestoreCheck(database_path, directory, True, unfinished["job_ref"])
        gate = lookup_workbench_request_lifecycle(database_path)
        if gate is not None and gate.status["state"] != "accepting":
            raise RuntimeError("Database lifecycle already stopped; restart the process")
    except Exception:
        logger.exception("System maintenance unconfirmed; starting journal-only recovery host")
        return StartupRestoreCheck(database_path, directory, True, None)
    return StartupRestoreCheck(database_path, directory, False, None)


def _cold_recovery_status(job_ref):
    return {
        "state": "recovery_required",
        "restart_required": True,
        "restart_supported": False,
        "automatic_resume": False,
        "operations_available": False,
        "result_source": "external_maintenance_journal",
        "references": "unconfirmed_do_not_use",
        "job_ref": job_ref,
    }


def make_workbench_system_restore_recovery_app(database_path, journal_dir, logger, *, job_ref):
    """Optional pre-factory WSGI host for pending/corrupt records; no DB access.

    The launcher calls this instead of normal factory/worker initialization when
    the startup journal check raises. It retains its original launcher lock.
    Never remove a record or resume ordinary operation from this application.
    """

    def journal_factory():
        return SystemMaintenanceJournal(journal_dir, database_path)

    fixed_status = _cold_recovery_status(job_ref)

    def status():
        return fixed_status

    def observe_job(reference):
        journal = journal_factory()
        return fixed_status, journal.lookup_job(reference), journal

    return RestoreStatusTransport(
        None,
        journal_factory,
        status,
        status,
        observe_job,
        logger,
    )


def make_cold_system_restore_recovery_host(
    config: Dict[str, Any],
    logger: Any,
    *,
    check: StartupRestoreCheck,
) -> ColdSystemRestoreRecoveryApp:
    host_config = {
        **config,
        "WORKBENCH_SYSTEM_JOURNAL_DIR": check.journal_dir,
        "WORKBENCH_RUN_RUNTIME_REASON": RECOVERY,
    }
    wsgi_app = make_workbench_system_restore_recovery_app(
        check.database_path, check.journal_dir, logger, job_ref=check.job_ref
    )
    return ColdSystemRestoreRecoveryApp(
        config=host_config,
        logger=logger,
        wsgi_app=wsgi_app,
    )


def prepare_system_restore_startup(app, *, startup_check: StartupRestoreCheck) -> bool:
    """Run before templates, schema or any database connection."""
    app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"] = startup_check.journal_dir
    if startup_check.recovery_required:
        configure_system_restore_recovery(app, job_ref=startup_check.job_ref)
        return True
    app.extensions["workbench_startup_maintenance_verified"] = True
    return False


def configure_system_restore_recovery(app, *, job_ref):
    app.config.update(
        WORKBENCH_RUN_JOBS_ENABLED=False,
        WORKBENCH_CANDIDATE_ADOPTION_ENABLED=False,
        WORKBENCH_CALIBRATION_ADOPTION_ENABLED=False,
        WORKBENCH_RUN_RUNTIME_REASON=RECOVERY,
    )
    app.extensions.pop(RUN_DISPATCHER_EXTENSION, None)
    app.extensions[RECOVERY] = True
    app.wsgi_app = make_workbench_system_restore_recovery_app(
        app.config["DATABASE_PATH"], app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"], app.logger, job_ref=job_ref
    )


class WorkbenchSystemRestoreRecoveryHost:
    def __init__(self, app, runtime_lock):
        self.db_path = verify_runtime_lock_ownership(app.config["DATABASE_PATH"], runtime_lock)

    def shutdown(self, wait=True):
        # No worker or DB exists here. The owning server joins its HTTP handlers
        # before the entrypoint finally releases the launcher's original locks.
        return True


def exit_backup_ready(manager) -> bool:
    app = manager.app
    host: Optional[WorkbenchSystemRestoreHost] = app.extensions.get(RESTORE_HOST_EXTENSION)
    if app.extensions.get(RECOVERY):
        raise RuntimeError("系统处于恢复保护状态，不能打开数据库")
    if host is not None:
        state = host.static_status()["state"]
        if state == "restart_required":
            return False
        if state != "ready":
            raise RuntimeError("恢复状态尚未确认，不能打开数据库")
    assert_system_maintenance_ready(manager.db_path, app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"])
    return True
