from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Dict, Optional, Tuple, TypeVar

from core.errors import AppError
from core.infrastructure.logging import safe_log
from core.models.content import StoredJsonCorrupt, read_stored_json
from core.models.enums import YesNo
from core.models.system_job_state import SystemJobState
from core.models.workbench_system import CONFIG_FIELDS
from core.services.system.maintenance.backup_task import run_auto_backup
from core.services.system.maintenance.cleanup_task import (
    reraise_if_sqlite_lock,
    run_auto_backup_cleanup,
    run_auto_log_cleanup,
    run_auto_receipt_cleanup,
)
from core.services.system.maintenance.telemetry import (
    classify_maintenance_result,
    extract_maintenance_result_values,
    parse_job_time,
)
from data.repositories.system_config_repo import SystemConfigRepository
from data.repositories.system_job_state_repo import SystemJobStateRepository

from .system_config_service import (
    AutoBackupCleanupConfig,
    AutoBackupConfig,
    AutoLogCleanupConfig,
    SystemConfigService,
)

_ConfigT = TypeVar("_ConfigT", AutoBackupConfig, AutoBackupCleanupConfig, AutoLogCleanupConfig)


@dataclass(frozen=True)
class _MaintenancePlan:
    now: datetime
    backup_cfg_error: Optional[str]
    backup_due: bool
    backup_cleanup_cfg: Optional[AutoBackupCleanupConfig]
    backup_cleanup_cfg_error: Optional[str]
    backup_cleanup_due: bool
    backup_cleanup_blocked_by_last_backup: bool
    due_log_cleanup_cfg: Optional[AutoLogCleanupConfig]
    log_cleanup_cfg_error: Optional[str]
    receipt_cleanup_due: bool

    @property
    def backup_cleanup_runnable(self) -> bool:
        return self.backup_cleanup_due and (self.backup_due or not self.backup_cleanup_blocked_by_last_backup)

    @property
    def exclusive_due(self) -> bool:
        return self.backup_due or self.backup_cleanup_runnable or self.due_log_cleanup_cfg is not None


class SystemMaintenanceService:
    """
    系统维护（访问完成后，由现有运行线程在空闲时检查）。

    目标：
    - 分钟级自动备份
    - 分钟级自动清理备份文件（保留策略）
    - 分钟级自动清理操作日志（保留策略，避免过度清理）

    约束：
    - 不另启维护线程，复用宿主已有的运行线程（运行线程持有单调时钟节流）
    - 受配置控制的排他维护项在排他维护窗内重读配置与作业状态后执行；无开关的命令回执清理在排他窗外以单事务执行
    """

    # 运行线程的单调时钟节流间隔：避免静态资源/频繁刷新导致重复检查
    CHECK_THROTTLE_SECONDS = 10

    # 清理限额（避免一次请求删太多）
    MAX_BACKUP_DELETE_PER_RUN = 200
    MAX_LOG_DELETE_PER_RUN = 2000
    MIN_KEEP_LOGS = 50  # 至少保留最近 N 条日志，避免过度清理
    RECEIPT_CLEANUP_INTERVAL_MINUTES = 60
    RECEIPT_KEEP_DAYS = 7
    MIN_KEEP_RECEIPTS = 5000
    MAX_RECEIPT_DELETE_PER_RUN = 1000

    JOB_AUTO_BACKUP = "auto_backup"
    JOB_AUTO_BACKUP_CLEANUP = "auto_backup_cleanup"
    JOB_AUTO_LOG_CLEANUP = "auto_log_cleanup"
    JOB_AUTO_RECEIPT_CLEANUP = "auto_receipt_cleanup"

    @classmethod
    def run_if_due(
        cls,
        conn,
        *,
        db_path: str,
        backup_dir: str,
        backup_keep_days_default: int,
        logger,
        op_logger,
        admission_window,
    ) -> None:
        job_repo = SystemJobStateRepository(conn, logger=logger)
        plan = cls._plan(conn, job_repo=job_repo, backup_keep_days_default=backup_keep_days_default, logger=logger)
        if plan.exclusive_due:
            with admission_window():
                # 维护窗内权威重读：确保配置保存返回 200 后，紧随进入维护窗的后台任务 100% 看到最新开关与策略。
                plan = cls._plan(
                    conn, job_repo=job_repo, backup_keep_days_default=backup_keep_days_default, logger=logger
                )
                cls._execute_plan(
                    conn,
                    plan=plan,
                    job_repo=job_repo,
                    db_path=db_path,
                    backup_dir=backup_dir,
                    logger=logger,
                    op_logger=op_logger,
                )
        else:
            cls._log_config_errors(plan, logger)
            if plan.backup_cfg_error is not None and plan.backup_cleanup_cfg is not None:
                cls._log_backup_cleanup_paused(logger)

        if plan.receipt_cleanup_due:
            run_auto_receipt_cleanup(
                conn,
                job_repo=job_repo,
                now=plan.now,
                keep_days=cls.RECEIPT_KEEP_DAYS,
                min_keep_receipts=cls.MIN_KEEP_RECEIPTS,
                max_receipt_delete_per_run=cls.MAX_RECEIPT_DELETE_PER_RUN,
                job_key=cls.JOB_AUTO_RECEIPT_CLEANUP,
                logger=logger,
                op_logger=op_logger,
            )

    @classmethod
    def _plan(
        cls,
        conn,
        *,
        job_repo: SystemJobStateRepository,
        backup_keep_days_default: int,
        logger,
    ) -> _MaintenancePlan:
        try:
            stored_config = SystemConfigRepository(conn, logger=logger).read_values(CONFIG_FIELDS)
            job_rows = job_repo.list_all()
        except AppError as exc:
            reraise_if_sqlite_lock(exc)
            raise
        now = datetime.now()
        active_backup_cfg, backup_cfg_error = cls._parse_config(
            lambda: SystemConfigService.parse_auto_backup(stored_config)
        )
        enabled_backup_cleanup_cfg, backup_cleanup_cfg_error = cls._parse_config(
            lambda: SystemConfigService.parse_auto_backup_cleanup(
                stored_config, backup_keep_days_default=backup_keep_days_default
            )
        )
        active_backup_cleanup_cfg = enabled_backup_cleanup_cfg if backup_cfg_error is None else None
        active_log_cleanup_cfg, log_cleanup_cfg_error = cls._parse_config(
            lambda: SystemConfigService.parse_auto_log_cleanup(stored_config)
        )
        job_states: Dict[str, SystemJobState] = {item.job_key: item for item in job_rows}
        backup_state = job_states.get(cls.JOB_AUTO_BACKUP)
        backup_due = active_backup_cfg is not None and cls._is_due(
            backup_state, now, active_backup_cfg.interval_minutes
        )
        backup_cleanup_due = active_backup_cleanup_cfg is not None and cls._is_due(
            job_states.get(cls.JOB_AUTO_BACKUP_CLEANUP), now, active_backup_cleanup_cfg.interval_minutes
        )
        backup_cleanup_blocked_by_last_backup = active_backup_cfg is not None and not cls._last_auto_backup_succeeded(
            backup_state
        )
        due_log_cleanup_cfg = (
            active_log_cleanup_cfg
            if active_log_cleanup_cfg is not None
            and cls._is_due(job_states.get(cls.JOB_AUTO_LOG_CLEANUP), now, active_log_cleanup_cfg.interval_minutes)
            else None
        )
        receipt_cleanup_due = cls._is_due(
            job_states.get(cls.JOB_AUTO_RECEIPT_CLEANUP), now, cls.RECEIPT_CLEANUP_INTERVAL_MINUTES
        )
        return _MaintenancePlan(
            now=now,
            backup_cfg_error=backup_cfg_error,
            backup_due=backup_due,
            backup_cleanup_cfg=enabled_backup_cleanup_cfg,
            backup_cleanup_cfg_error=backup_cleanup_cfg_error,
            backup_cleanup_due=backup_cleanup_due,
            backup_cleanup_blocked_by_last_backup=backup_cleanup_blocked_by_last_backup,
            due_log_cleanup_cfg=due_log_cleanup_cfg,
            log_cleanup_cfg_error=log_cleanup_cfg_error,
            receipt_cleanup_due=receipt_cleanup_due,
        )

    @classmethod
    def _last_auto_backup_succeeded(cls, st: Optional[SystemJobState]) -> bool:
        if st is None or not st.last_run_detail:
            return False
        try:
            detail = read_stored_json(st.last_run_detail, dict)
            extract_maintenance_result_values(detail)
        except (StoredJsonCorrupt, ValueError):
            return False
        return classify_maintenance_result(detail, cls.JOB_AUTO_BACKUP) in ("completed", "partial")

    @staticmethod
    def _parse_config(parser: Callable[[], _ConfigT]) -> Tuple[Optional[_ConfigT], Optional[str]]:
        try:
            cfg = parser()
        except ValueError as exc:
            return None, str(exc)
        return (cfg if cfg.enabled == YesNo.YES.value else None), None

    @staticmethod
    def _log_config_errors(plan: _MaintenancePlan, logger) -> None:
        if plan.backup_cfg_error is not None:
            safe_log(
                logger, "error", f"自动备份配置无效，已跳过本轮自动备份并暂停本轮自动清理备份：{plan.backup_cfg_error}"
            )
        if plan.backup_cleanup_cfg_error is not None:
            safe_log(logger, "error", f"自动清理备份配置无效，已跳过本轮自动清理备份：{plan.backup_cleanup_cfg_error}")
        if plan.log_cleanup_cfg_error is not None:
            safe_log(
                logger, "error", f"自动清理操作日志配置无效，已跳过本轮自动清理操作日志：{plan.log_cleanup_cfg_error}"
            )

    @staticmethod
    def _log_backup_cleanup_paused(logger) -> None:
        # B01(2)：当轮自动备份失败或配置无效无法核实备份状态时跳过本轮自动清理——
        # 没有新的好备份落地时不修剪历史备份，避免『备份失败/配置损坏 + 清理照跑』把仅存的好备份删光。
        # 不写 cleanup job_state，下一轮备份恢复正常后清理照常恢复执行。
        safe_log(
            logger,
            "warning",
            "本轮自动备份失败或配置无效，已跳过本轮自动清理备份（reason=auto_backup_failed_this_round，"
            "原因见 auto_backup 的 error 日志与 OperationLogs）。",
        )

    @classmethod
    def _execute_plan(
        cls,
        conn,
        *,
        plan: _MaintenancePlan,
        job_repo: SystemJobStateRepository,
        db_path: str,
        backup_dir: str,
        logger,
        op_logger,
    ) -> None:
        cls._log_config_errors(plan, logger)

        # 1) 自动备份
        failed_this_round = plan.backup_cfg_error is not None
        backup_blocked = failed_this_round or (not plan.backup_due and plan.backup_cleanup_blocked_by_last_backup)
        if plan.backup_due:
            ok = run_auto_backup(
                conn,
                job_repo=job_repo,
                now=plan.now,
                db_path=db_path,
                backup_dir=backup_dir,
                job_key=cls.JOB_AUTO_BACKUP,
                logger=logger,
                op_logger=op_logger,
            )
            # 到期但备份失败时，保留现有好备份，阻止本轮清理。
            failed_this_round = not ok
            backup_blocked = not ok

        # 2) 自动清理备份（保留策略）
        if plan.backup_cleanup_cfg is not None:
            if failed_this_round:
                cls._log_backup_cleanup_paused(logger)
            elif not backup_blocked and plan.backup_cleanup_due:
                run_auto_backup_cleanup(
                    conn,
                    job_repo=job_repo,
                    now=plan.now,
                    backup_dir=backup_dir,
                    keep_days=plan.backup_cleanup_cfg.keep_days,
                    max_backup_delete_per_run=cls.MAX_BACKUP_DELETE_PER_RUN,
                    job_key=cls.JOB_AUTO_BACKUP_CLEANUP,
                    logger=logger,
                    op_logger=op_logger,
                )

        # 3) 自动清理操作日志（保留策略）
        if plan.due_log_cleanup_cfg is not None:
            run_auto_log_cleanup(
                conn,
                job_repo=job_repo,
                now=plan.now,
                keep_days=plan.due_log_cleanup_cfg.keep_days,
                min_keep_logs=cls.MIN_KEEP_LOGS,
                max_log_delete_per_run=cls.MAX_LOG_DELETE_PER_RUN,
                job_key=cls.JOB_AUTO_LOG_CLEANUP,
                logger=logger,
                op_logger=op_logger,
            )

    @classmethod
    def _is_due(cls, st: Optional[SystemJobState], now: datetime, interval_minutes: int) -> bool:
        last_run = parse_job_time(st.last_run_time if st else None).value
        if last_run is None:
            return True
        return now - last_run >= timedelta(minutes=interval_minutes)
