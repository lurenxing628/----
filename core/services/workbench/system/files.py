"""File operations use maintenance_window plus an external durable result, not SQLite receipts."""

import os
import sqlite3
from datetime import datetime
from typing import Callable

from core.infrastructure.backup import (
    AdmittedBackup,
    BackupManager,
    BackupPrePublishError,
    admit_backup,
    backup_file_io_lock,
)
from core.infrastructure.maintenance_lock import maintenance_window
from core.infrastructure.migration_state import OLDER_VERSION_GUIDANCE
from core.infrastructure.operation_logging import OperationLogger
from core.infrastructure.safe_files import remove_fixed_file
from core.infrastructure.sqlite_integrity import BackupIntegrityError, BackupVersionIncompatibleError
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_system import MaintenanceAdmissionRejected
from core.services.workbench.facts.system_journal import JournalPrePublishError, SystemMaintenanceJournal
from core.services.workbench.facts.system_reads import backup_signature

_BACKUP_REJECTED = (
    "所选备份无法读取、文件损坏或结构不完整，原数据库没有改动，软件照常可用，不用重启。请换一个完整备份再试。"
)
_MAINTENANCE_UNAVAILABLE = (
    "维护记录无法写入磁盘，这次维护没有开始，备份文件和主数据库均未改动，软件照常可用。请检查磁盘空间和目录权限后重试。"
)
_BACKUP_STAGE_ERRORS = (OSError, sqlite3.Error, BackupIntegrityError)


def maintenance_unconfirmed_error(job_ref: str, *, host_stopped: bool) -> WorkbenchCommandRejected:
    """Unified 503 unconfirmed failure once a maintenance job_ref is durably accepted."""
    stop_text = "系统已停止维护" if host_stopped else "后续维护已阻断"
    return WorkbenchCommandRejected(
        "maintenance_unconfirmed",
        f"维护记录写入失败，这次维护结果未能确认，{stop_text}。请保留维护记录编号 {job_ref} 并联系维护人员核对，勿重复提交。",
        503,
    )


def _is_within_directory(path, directory):
    try:
        return os.path.commonpath((path, directory)) == directory
    except ValueError:
        return False


def audit_backup_operation(conn, logger, *, action, job_ref, code, state):
    """Operation log of one finished backup file operation (create, delete or restore)."""
    return OperationLogger(conn, logger).info(
        module="system",
        action="workbench_" + action,
        target_type="backup",
        detail={"job_ref": job_ref, "code": code, "state": state},
    )


class SystemFileWorkspace:
    def __init__(self, *, database_path, backup_dir, journal_dir, logger, clock: Callable[[], datetime]):
        self.database_path, self.backup_dir, self.logger, self.clock = database_path, backup_dir, logger, clock
        self.journal = SystemMaintenanceJournal(journal_dir, database_path)
        root, backups = os.path.realpath(journal_dir), os.path.realpath(backup_dir)
        if _is_within_directory(root, backups):
            raise MaintenanceAdmissionRejected(
                "maintenance_unavailable", "维护记录必须放在单独的维护目录里，不能放在备份目录里。"
            )

    def selected_path(self, selected):
        """``selected`` is the server-issued backup token: a listed ``aps_backup_*.db`` name and its signature."""
        path = os.path.join(self.backup_dir, selected["filename"])
        try:
            signature = backup_signature(path)
        except OSError as exc:
            raise WorkbenchCommandRejected(
                "entity_not_found", "所选备份已不存在或读不到，请刷新后重新选择。", 404
            ) from exc
        if signature != selected["signature"]:
            raise WorkbenchCommandRejected(
                "stale_write", "这个备份文件已经变了，没有执行任何操作。请刷新后重新选择并确认。"
            )
        return path

    def _replay_file_job(self, existing, *, action, note, guard, scope):
        if existing["action"] != action:
            raise WorkbenchCommandRejected(
                "request_key_conflict",
                "这个维护编号已经用于其他维护操作，这次没有执行。请刷新页面后重试。",
                409,
            )
        if action == "create":
            if existing["note"] != note:
                raise WorkbenchCommandRejected(
                    "request_key_conflict",
                    "这个维护编号已经用过，且备注内容不同，这次没有新增备份。请刷新页面后重试。",
                    409,
                )
            return self.journal.public(existing)
        selected = guard(scope)
        if not existing["target"] or existing["target"]["filename"] != selected["filename"]:
            raise WorkbenchCommandRejected(
                "request_key_conflict",
                "这个维护编号已经用于其他备份文件，这次没有执行。请刷新页面后重试。",
                409,
            )
        return self.journal.public(existing)

    def execute(self, *, action, guard, audit, on_accepted=None, on_unconfirmed=None, job_ref=None, note=""):
        """Create or delete a backup file (the route fixes ``action``)."""
        with maintenance_window(self.database_path, logger=self.logger, action="workbench_" + action):
            readiness = self.journal.admit_readiness(job_ref=job_ref)
            scope = readiness.database_scope
            if readiness.matched_job is not None:
                return self._replay_file_job(readiness.matched_job, action=action, note=note, guard=guard, scope=scope)
            selected = guard(scope)
            path = self.selected_path(selected) if selected else None
            # Target identity is durable before any physical file mutation.
            try:
                row = self.journal.begin(action, database_scope=scope, now=self.clock(), job_ref=job_ref, note=note)
            except JournalPrePublishError as exc:
                self.logger.exception("系统文件维护受理记录写入失败，维护未开始 action=%s", action)
                raise MaintenanceAdmissionRejected("maintenance_unavailable", _MAINTENANCE_UNAVAILABLE) from exc
            job_ref = row["job_ref"]
            if on_accepted is not None:
                on_accepted(job_ref)
            try:
                target = (
                    {"filename": BackupManager.format_filename("manual_" + job_ref[:12], now=self.clock())}
                    if action == "create"
                    else selected
                )
                try:
                    self.journal.record(row, "checking", now=self.clock(), target=target)
                except OSError:
                    self.logger.exception("维护前写入检查记录失败，尚未触碰备份文件 job_ref=%s", job_ref)
                    return self._finish(
                        row,
                        action,
                        (
                            "failed",
                            "storage_failure",
                            "维护前写入检查记录失败，没有改动备份文件和主数据库，软件照常可用。请检查磁盘空间后重试。",
                        ),
                        audit,
                    )
                try:
                    outcome, extra = self._perform_file(row, action, path)
                except _BACKUP_STAGE_ERRORS:
                    self.logger.exception("系统文件维护结果待核查 job_ref=%s", job_ref)
                    self.journal.record(
                        row,
                        "recovery_required",
                        now=self.clock(),
                        code="storage_failure",
                        message="维护过程中磁盘出错，这次结果还不能确认。请不要再操作，联系维护人员。",
                    )
                    if on_unconfirmed is not None:
                        on_unconfirmed(job_ref)
                    return self.journal.public(row)
                return self._finish(row, action, outcome, audit, extra=extra)
            except Exception as exc:
                if on_unconfirmed is not None:
                    on_unconfirmed(job_ref)
                self.logger.exception("系统文件维护记录写入失败，结果待核查 job_ref=%s", job_ref)
                raise maintenance_unconfirmed_error(job_ref, host_stopped=on_unconfirmed is not None) from exc

    def accept_restore(
        self,
        *,
        guard,
        check_ready: Callable[[], None],
        publish_accepted: Callable[[Callable[[], None], dict], None],
        publish_checking: Callable[[Callable[[], None], dict], None],
        job_ref=None,
    ):
        """Short maintenance section only; release it BEFORE waiting for HTTP/workers.

        A lightweight host readiness check runs before the write token, selected file check and full-database
        backup admission. The backup is admitted outside the host's state lock: a damaged or other-version backup
        is rejected (409) with no record, the host stays ready and nothing needs a restart. JSON encoding and
        fsync stay outside the host lock too; only ``publish_accepted`` (which re-checks readiness before
        publishing ``accepted``) and ``publish_checking`` (which publishes ``checking`` and switches the host to
        ``draining``) hold the short host lock around ``os.replace``.
        """
        with maintenance_window(self.database_path, logger=self.logger, action="restore_accept"):
            readiness = self.journal.admit_readiness(job_ref=job_ref)
            scope = readiness.database_scope
            check_ready()
            if readiness.matched_job is not None:
                raise WorkbenchCommandRejected(
                    "request_key_conflict",
                    "这个维护编号已经用过，这次恢复没有执行。请刷新页面后重试。",
                    409,
                )
            selected = guard(scope)
            admitted = self._admit(self.selected_path(selected))
            try:
                row = self._accept(
                    selected,
                    database_scope=scope,
                    publish_accepted=publish_accepted,
                    publish_checking=publish_checking,
                    job_ref=job_ref,
                )
            except BaseException:
                admitted.connection.close()
                raise
            return row, admitted

    def _admit(self, path):
        try:
            return admit_backup(path)
        except BackupIntegrityError as exc:
            self.logger.error("所选备份没有通过恢复准入，已拒绝恢复（原数据库未修改）：%s：%s", path, exc)
            if isinstance(exc, BackupVersionIncompatibleError):
                if exc.mismatch_kind == "older_version":
                    message = (
                        f"所选备份是 v{exc.actual_version} 旧版数据，当前程序仅支持 v{exc.expected_version}，"
                        "不支持旧版升级迁移；原数据库没有改动，软件照常可用，不用重启。" + OLDER_VERSION_GUIDANCE
                    )
                else:
                    message = (
                        f"所选备份是 v{exc.actual_version} 新版数据，高于当前程序支持的 v{exc.expected_version}，"
                        "不支持降级恢复；原数据库没有改动，软件照常可用，不用重启。请升级程序后再试。"
                    )
                raise WorkbenchCommandRejected("backup_version_incompatible", message) from exc
            raise WorkbenchCommandRejected("backup_integrity_failed", _BACKUP_REJECTED) from exc

    def _accept(self, selected, *, database_scope: str, publish_accepted, publish_checking, job_ref=None):
        try:
            row = self.journal.begin(
                "restore",
                database_scope=database_scope,
                now=self.clock(),
                publish_with=publish_accepted,
                job_ref=job_ref,
            )
        except JournalPrePublishError as exc:
            self.logger.exception("系统文件维护受理记录写入失败，维护未开始 action=restore")
            raise MaintenanceAdmissionRejected("maintenance_unavailable", _MAINTENANCE_UNAVAILABLE) from exc
        # The selected file matched the confirmed one and passed integrity, version and structure admission.
        verification = {**row["source_verification"], "target": "verified", "sqlite_integrity": "passed"}
        self.journal.record(
            row,
            "checking",
            now=self.clock(),
            publish_with=publish_checking,
            restart_required=True,
            target=selected,
            source_verification=verification,
            database_origin="unconfirmed",
            code="host_draining",
            message="所选备份已通过完整性与版本检查，恢复已接收，正在停止当前操作和排产；"
            "请不要关闭页面，稍后在本页查看结果。",
        )
        return row

    def finish_restore(self, row, admitted: AdmittedBackup, *, audit, confirm_host, publish_terminal):
        """Host already owns the HTTP lease, joined worker and original scheduler lock.

        ``row`` is the record ``accept_restore`` wrote; while the host drains nothing else writes the journal.
        """
        with maintenance_window(self.database_path, logger=self.logger, action="restore_host"):
            outcome = self._perform_restore(row, admitted)
            return self._finish(
                row,
                "restore",
                outcome,
                audit,
                confirm_host=confirm_host,
                publish_terminal=publish_terminal,
            )

    def _finish(self, row, action, outcome, audit, *, confirm_host=None, publish_terminal=None, extra=None):
        state, code, message = outcome
        persisted = False
        if state == "succeeded":
            try:
                persisted = bool(audit(action=action, job_ref=row["job_ref"], code=code, state=state))
            except Exception:
                self.logger.exception("系统文件维护留痕失败 job_ref=%s", row["job_ref"])
        evidence = extra if extra is not None else {}
        if action == "restore":
            origin = {"succeeded": "selected_backup", "rolled_back": "protection_backup", "failed": "unchanged"}
            evidence["database_origin"] = origin.get(state, "unconfirmed")
        if confirm_host is not None:
            confirm_host()
        self.journal.record(
            row,
            state,
            now=self.clock(),
            publish_with=publish_terminal,
            code=code,
            message=message,
            audit_persisted=persisted,
            **evidence,
        )
        return self.journal.public(row)

    def _perform_restore(self, row, admitted):
        """Protection copy, then the one copy onto the database; only that copy's failure rolls back.

        Failing to write ``restoring`` before touching the database returns ``failed`` (unchanged) with the
        registered protection copy kept; if writing that terminal result also fails, the host marks it unconfirmed.
        """
        protected = self._protect(row)
        if protected is None:
            # The host has drained and stopped for this restore, so only a restart lets the user try again.
            return (
                "failed",
                "before_restore_backup_failed",
                "恢复前的保护副本没有生成成功，原数据库没有改动。请检查磁盘空间和备份目录权限，重启本软件后再试。",
            )
        manager, protection = protected
        try:
            self.journal.record(row, "restoring", now=self.clock())
        except OSError:
            self.logger.exception("恢复开始前维护记录写入失败，已中止恢复（原库未改动） job_ref=%s", row["job_ref"])
            return (
                "failed",
                "before_restore_backup_failed",
                "恢复开始前维护记录写入失败，原数据库没有改动。请检查磁盘空间和目录权限，重启本软件后再试。",
            )
        try:
            manager.overwrite(admitted.connection)
        except (OSError, sqlite3.Error):
            self.logger.exception("数据库恢复失败，改用恢复前保护副本还原 job_ref=%s", row["job_ref"])
            return self._roll_back(row, manager, protection)
        return (
            "succeeded",
            "verified",
            "已恢复所选备份（恢复前已通过完整性与版本检查）。请重启本软件再打开工作台，只刷新页面不够。",
        )

    def _protect(self, row):
        """The manager and registered protection copy, or None when it was not made; the database is untouched either way."""
        try:
            self.journal.record(row, "protecting", now=self.clock())
        except OSError:
            self.logger.exception("恢复前保护阶段维护记录写入失败，已中止恢复（原库未改动） job_ref=%s", row["job_ref"])
            return None
        try:
            manager = BackupManager(self.database_path, self.backup_dir, logger=self.logger)
            # A second restore in the same second must not overwrite its selected source.
            path = manager.backup(suffix=row["job_ref"] + "_before_restore")
        except _BACKUP_STAGE_ERRORS:
            self.logger.exception("恢复前保护副本没有生成，已中止恢复（原库未改动） job_ref=%s", row["job_ref"])
            return None
        verification = {**row["source_verification"], "protection": "captured"}
        protection = {"filename": os.path.basename(path)}
        try:
            self.journal.record(
                row, "protecting", now=self.clock(), source_verification=verification, protection=protection
            )
        except OSError:
            # The backup directory never keeps a protection copy that the restore's receipt does not report.
            self.logger.exception(
                "恢复前保护副本没有登记进维护记录，已中止恢复（原库未改动） job_ref=%s", row["job_ref"]
            )
            self._withdraw_protection(path)
            return None
        return manager, path

    def _withdraw_protection(self, path):
        try:
            with backup_file_io_lock(path):
                remove_fixed_file(path)
        except OSError:
            self.logger.warning("恢复前保护副本没有登记进维护记录，也没有删掉，须人工清理：%s", path, exc_info=True)

    def _roll_back(self, row, manager, protection):
        try:
            self.journal.record(row, "rolling_back", now=self.clock())
        except OSError:
            self.logger.warning(
                "恢复失败准备还原时，未能写入还原中维护记录，将继续还原保护副本 job_ref=%s",
                row["job_ref"],
                exc_info=True,
            )
        try:
            manager.roll_back(protection)
        except (OSError, sqlite3.Error):
            self.logger.exception("数据库恢复失败且自动还原失败 job_ref=%s", row["job_ref"])
            return (
                "rollback_failed",
                "restore_failed_rollback_failed",
                "恢复失败，自动还原也没有成功。请不要再操作，留好恢复前的保护副本并联系维护人员。",
            )
        self.logger.error("数据库恢复失败，已自动还原到恢复前保护副本：%s", protection)
        return (
            "rolled_back",
            "restore_failed_rolled_back",
            "恢复没有成功，已自动还原到恢复前的保护副本。请重启本软件后核对上次操作结果。",
        )

    def _perform_file(self, row, action, path):
        if action == "delete":
            try:
                remove_fixed_file(path, missing_ok=False)
            except OSError:
                self.logger.warning(
                    "删除备份文件失败，未能删除所选文件 job_ref=%s path=%s", row["job_ref"], path, exc_info=True
                )
                return (
                    "failed",
                    "delete_failed",
                    "所选备份文件已不存在、当前正被占用或无法删除，未被删除的文件仍保留在原处。请刷新列表核对并关闭占用后重试。",
                ), None
            return ("succeeded", "deleted", "已删除所选备份文件，删除不能撤销。"), None
        try:
            manager = BackupManager(self.database_path, self.backup_dir, logger=self.logger)
            manager.backup_named(row["target"]["filename"])
        except BackupPrePublishError:
            self.logger.exception("新增备份在发布前失败，原数据库未改动 job_ref=%s", row["job_ref"])
            return (
                "failed",
                "backup_failed",
                "新增备份失败，没有生成正式备份文件，原数据库没有改动，软件照常可用。请检查磁盘空间和备份目录权限后重试。",
            ), None
        verification = {**row["source_verification"], "target": "verified", "sqlite_integrity": "passed"}
        return ("succeeded", "backup_verified", "备份已新增并通过完整性检查；还没有做过恢复演练。"), {
            "source_verification": verification
        }
