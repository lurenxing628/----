"""External file-operation records survive database replacement; reads never replay work."""

import logging
import os
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, List, NoReturn, Optional, Sequence

from core.infrastructure.safe_files import (
    create_fixed_file_exclusive,
    open_fixed_file_for_read_binary,
    remove_fixed_file,
)
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_system import (
    BACKUP_NOTE_MAX_LENGTH,
    JOB_STATES,
    TERMINAL_STATES,
    MaintenanceAdmissionRejected,
    is_maintenance_job_ref,
)
from core.shared.strict_json import canonical_json, load_strict_json

# Readable restore results: verified, restore_failed_rolled_back, before_restore_backup_failed
# or busy (the host could not drain).
_RESTORE_TERMINALS = {
    "succeeded": ("verified",),
    "rolled_back": ("restore_failed_rolled_back",),
    "failed": ("busy", "before_restore_backup_failed"),
}
_JOURNAL_LIMIT = 2000
_RECORD_MAX_BYTES = 256 * 1024
_LOGGER = logging.getLogger(__name__)
# Win7/Windows refuses os.replace while another thread holds the target .json open for reading; keep only the
# target read handle and the post-fsync replace under this short lock.
# When combined with WorkbenchSystemRestoreHost._lock, ALWAYS acquire host._lock BEFORE _JOURNAL_IO_LOCK.
_JOURNAL_IO_LOCK = threading.Lock()


class JournalPrePublishError(OSError):
    """维护记录在发布替换前因 I/O 失败中止，磁盘目标文件未改动。"""


def _wrap_pre_publish_error(exc: OSError) -> JournalPrePublishError:
    if exc.errno is not None:
        return JournalPrePublishError(exc.errno, exc.strerror or str(exc), exc.filename, None, exc.filename2)
    return JournalPrePublishError(str(exc))


def _record_content(row):
    """A record read from disk is stored evidence, not user input: any malformed field is damage to inspect.

    The one admission of every field ``public`` and the result view read, so they index an admitted record.
    """
    if (
        not isinstance(row, dict)
        or row.get("version") != 2
        or not isinstance(row.get("database_scope"), str)
        or not row["database_scope"]
        or not _recorded_state(row.get("state"))
        or not isinstance(row.get("history"), list)
        or not all(map(_recorded_step, row["history"]))
        or row.get("action") not in ("create", "delete", "restore")
        or not is_maintenance_job_ref(row.get("job_ref"))
        or not isinstance(row.get("database_path"), str)
        or not os.path.isabs(row["database_path"])
        or not isinstance(row.get("code"), str)
        or not row["code"]
        or not isinstance(row.get("message"), str)
        or not isinstance(row.get("updated_at"), str)
        or not row["updated_at"]
        or not isinstance(row.get("audit_persisted"), bool)
        or any(name not in row or not _recorded_file(row[name]) for name in ("target", "protection"))
        or not isinstance(row.get("source_verification"), dict)
        or not _recorded_verification(row["action"], row["source_verification"])
        or ("database_origin" in row and not _recorded_origin(row["database_origin"]))
    ):
        raise RuntimeError("维护记录不完整或不属于当前数据库，须人工核查。")
    # 历史 v2 维护记录不含 note 键，在读边界统一归一为 ""；存在时须满足字符串、无空字节与长度上限。
    raw_note = row.get("note", "")
    if type(raw_note) is not str or "\x00" in raw_note or len(raw_note) > BACKUP_NOTE_MAX_LENGTH:
        raise RuntimeError("维护记录不完整或不属于当前数据库，须人工核查。")
    if "note" not in row:
        row["note"] = ""
    return row


# 维护记录读不出来（文件读不了或内容损坏）时的三种回答：列表、下载与令牌作用域等普通读取停在这里；
# 结果查询不能确认结果；新维护不接收。
JOURNAL_UNREADABLE_READ = "维护记录读不出来，系统已停下，请联系维护人员。"
JOURNAL_UNREADABLE_RESULT = "维护记录读不出来，不能确认结果。系统已停下，请不要再操作，联系维护人员。"
JOURNAL_UNREADABLE_ADMISSION = "维护记录读不出来，不能提交新的维护。请先核对维护记录并联系维护人员。"
# 有维护还没有确认结果时拦下新维护的那句话；没有恢复宿主的维护列表也拿它说明文件维护为什么不可用。
MAINTENANCE_UNFINISHED = "上一次维护还没有确认结果，这次没有执行。请先查看维护记录确认上次维护的结果。"


def _unreadable_record() -> NoReturn:
    raise RuntimeError("维护记录不是严格的 UTF-8 JSON，须人工核查。")


def _recorded_file(value):
    """A record's target or protection copy: none yet, or the file named by a non-empty ``filename``."""
    return value is None or (
        isinstance(value, dict) and isinstance(value.get("filename"), str) and bool(value["filename"])
    )


def _recorded_state(value):
    """A maintenance state the journal writes; a non-text value is damage, never a set lookup."""
    return isinstance(value, str) and value in JOB_STATES


def _recorded_step(step):
    """One history step: the state reached and the non-empty time it was reached."""
    return (
        isinstance(step, dict)
        and _recorded_state(step.get("state"))
        and isinstance(step.get("time"), str)
        and bool(step["time"])
    )


def _recorded_verification(action: str, verification: Dict[str, Any]) -> bool:
    """持久化读边界核验 source_verification 的合法状态枚举，下游投影直接按字典索引。"""
    target_states = _CREATE_FILE_STATES if action == "create" else _FILE_STATES
    return (
        type(verification.get("target")) is str
        and verification["target"] in target_states
        and type(verification.get("protection")) is str
        and verification["protection"] in _FILE_STATES
        and type(verification.get("sqlite_integrity")) is str
        and verification["sqlite_integrity"] in _SQLITE_STATES
    )


def _recorded_origin(value: object) -> bool:
    return type(value) is str and value in ORIGIN_LABELS


def _discard_unpublished(temporary):
    """Remove a record that was never published; a failed removal is logged and never replaces the write's error."""
    try:
        remove_fixed_file(temporary)
    except OSError:
        _LOGGER.warning("维护记录临时文件没有删掉：%s", temporary, exc_info=True)


def _sync_directory(directory):
    """Make a published replace durable; the record is already in effect, so a failure here is only logged."""
    try:
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError:
        _LOGGER.warning("维护记录已写入，但维护目录没有同步到磁盘：%s", directory, exc_info=True)


def system_journal_directory(database_path):
    # The only journal location: it travels with the database (and user-data),
    # never with an installation/log/backup directory, and keeps its history's
    # identity after a move.
    return os.path.realpath(database_path) + ".system-journal"


# 维护各阶段、数据库来源与核对事实的唯一事实源：冷恢复页、热恢复面板、冷热诊断 JSON 与维护事件列表共用。
STATE_LABELS = {
    "accepted": "已接收",
    "checking": "检查中",
    "protecting": "生成保护副本",
    "restoring": "恢复中",
    "rolling_back": "还原中",
    "succeeded": "已完成",
    "failed": "操作失败",
    "rolled_back": "恢复失败，已还原",
    "rollback_failed": "还原失败，需人工核对",
    "recovery_required": "结果不确定，需人工核对",
}
ORIGIN_LABELS = {
    "selected_backup": "来自所选备份",
    "protection_backup": "已还原到恢复前的保护副本",
    "unchanged": "原数据库未被替换",
    "unconfirmed": "维护记录尚未确认数据库来源",
}
_FILE_STATES = {
    "captured": "已记录文件信息",
    "verified": "文件信息未变",
    "not_checked": "尚未核对",
}
_CREATE_FILE_STATES = {
    "verified": "已生成并核对文件信息",
    "not_checked": "尚未生成或未核对",
}
_SQLITE_STATES = {
    "passed": "完整性检查通过",
    "not_checked": "尚未检查",
}
_CREATE_SQLITE_STATES = {
    "passed": "完整性检查通过（尚未做恢复演练）",
    "not_checked": "尚未检查",
}


def operation_origin_label(action: str, database_origin: str) -> str:
    if action == "create":
        return "不适用（新增备份不改动当前数据库）"
    if action == "delete":
        return "不适用（删除备份不改动当前数据库）"
    return ORIGIN_LABELS[database_origin]


def operation_source_facts(
    action: str, filename: Optional[str], source_verification: Dict[str, Any]
) -> List[Dict[str, str]]:
    if action == "create":
        return [
            {"label": "新增备份文件", "value": _CREATE_FILE_STATES[source_verification["target"]]},
            {"label": "备份完整性检查", "value": _CREATE_SQLITE_STATES[source_verification["sqlite_integrity"]]},
        ]
    if action == "delete":
        return [
            {"label": "目标备份文件", "value": "已记录目标备份文件" if filename else "尚未记录目标文件"},
            {"label": "检查范围", "value": "仅删除所选备份文件，不涉及保护副本和数据库完整性检查"},
        ]
    return [
        {"label": "所选备份文件", "value": _FILE_STATES[source_verification["target"]]},
        {"label": "保护副本文件", "value": _FILE_STATES[source_verification["protection"]]},
        {"label": "数据库完整性检查", "value": _SQLITE_STATES[source_verification["sqlite_integrity"]]},
    ]


@dataclass(frozen=True)
class MaintenanceReadiness:
    """What one complete pass over the admitted maintenance records says about new maintenance.

    ``database_scope`` is the journal's original database scope, the same one ``database_scope_of`` names;
    ``unfinished`` is the first record without a final result; ``matched_job`` carries the record matching
    an optional ``job_ref`` observed during the same pass.
    """

    database_scope: str
    unfinished: Optional[Dict[str, Any]]
    matched_job: Optional[Dict[str, Any]] = None

    def assert_ready(self) -> None:
        """An unfinished record blocks new maintenance."""
        if self.unfinished is not None:
            raise MaintenanceAdmissionRejected("maintenance_active", MAINTENANCE_UNFINISHED)


class SystemMaintenanceJournal:
    def __init__(self, directory, database_path):
        self.directory = directory
        self._path_scope = os.path.normcase(os.path.realpath(database_path))

    def _path(self, job_ref):
        """``job_ref`` is admitted: a query boundary, a validated record or ``begin``'s new reference."""
        return os.path.join(self.directory, job_ref + ".json")

    def _parse_bytes(self, path, content: bytes):
        if len(content) > _RECORD_MAX_BYTES:
            raise RuntimeError("维护记录超过允许大小，须人工核查。")
        row = _record_content(load_strict_json(content, on_malformed=_unreadable_record))
        if os.path.abspath(path) != os.path.abspath(self._path(row["job_ref"])):
            raise RuntimeError("维护请求记录与文件身份不符，须人工核查。")
        if (
            row["action"] == "restore"
            and row["state"] in TERMINAL_STATES
            and row["code"] not in _RESTORE_TERMINALS[row["state"]]
        ):
            raise RuntimeError("恢复记录没有可确认的终态，须人工核查。")
        return row

    def _read_bytes(self, path) -> bytes:
        with _JOURNAL_IO_LOCK:
            with open_fixed_file_for_read_binary(path) as stream:
                return stream.read(_RECORD_MAX_BYTES + 1)

    def _read(self, path):
        return self._parse_bytes(path, self._read_bytes(path))

    def read_job_bytes(self, job_ref) -> Optional[bytes]:
        """Short I/O-lock read of one job file's raw bytes; returns None when the file does not exist."""
        try:
            return self._read_bytes(self._path(job_ref))
        except FileNotFoundError:
            return None

    def parse_job_bytes(self, job_ref, content: Optional[bytes]):
        """Validate and admit raw bytes read by ``read_job_bytes`` outside any lock."""
        if content is None:
            return None
        return self._parse_bytes(self._path(job_ref), content)

    def lookup_job(self, job_ref):
        return self.parse_job_bytes(job_ref, self.read_job_bytes(job_ref))

    def _json_paths(self):
        with _JOURNAL_IO_LOCK:
            try:
                with os.scandir(self.directory) as entries:
                    json_entries = [entry for entry in entries if entry.name.endswith(".json")]
            except FileNotFoundError:
                return []
            return [entry.path for entry in sorted(json_entries, key=lambda entry: entry.name)]

    def collection(self):
        """The listed records; a journal over the list's capacity is not listed."""
        records, _overflow_paths = self.capture_bounded()
        if records is None:
            raise WorkbenchCommandRejected(
                "maintenance_record_capacity",
                "维护记录条数超过一次能读的上限，这次没有列出。请让维护人员清理维护目录后再看。",
                413,
            )
        return records

    def capture_bounded(self):
        """Enumerate the journal directory once.

        Returns ``(records, None)`` when within ``_JOURNAL_LIMIT``, or ``(None, paths)`` when over capacity so callers
        can reuse the single directory enumeration without a second ``os.scandir``.
        """
        paths = self._json_paths()
        if len(paths) > _JOURNAL_LIMIT:
            return None, paths
        return [self._read(path) for path in paths], None

    def readiness(self, *, job_ref: Optional[str] = None) -> MaintenanceReadiness:
        """Every record in one directory pass, keeping only the readiness; the list's capacity does not apply."""
        return self.readiness_in_paths(self._json_paths(), job_ref=job_ref)

    def readiness_in_paths(self, paths, *, job_ref: Optional[str] = None) -> MaintenanceReadiness:
        """Read every path of one directory enumeration, holding no record list."""
        return self.readiness_of(map(self._read, paths), job_ref=job_ref)

    def readiness_of(self, records: Iterable[Dict[str, Any]], *, job_ref: Optional[str] = None) -> MaintenanceReadiness:
        """Consume every admitted record, also after the first unfinished one: a later unreadable record is damage
        (``maintenance_unconfirmed``), never readiness."""
        first = unfinished = matched = None
        for row in records:
            if first is None:
                first = row
            if unfinished is None and row["state"] not in TERMINAL_STATES:
                unfinished = row
            if job_ref is not None and row["job_ref"] == job_ref:
                matched = row
        return MaintenanceReadiness(self._saved_scope(first), unfinished, matched)

    def database_scope_of(self, records: Sequence[Dict[str, Any]]) -> str:
        """The original database scope of ``records``, one complete name-ordered list already read."""
        return self._saved_scope(records[0] if records else None)

    def _saved_scope(self, first: Optional[Dict[str, Any]]) -> str:
        """The scope saved by the first record in name order survives a moved database; only an empty history
        (no first record) derives it from the current path."""
        return self._path_scope if first is None else first["database_scope"]

    def admit_readiness(self, *, job_ref: Optional[str] = None) -> MaintenanceReadiness:
        """Capture readiness (and optional matching job_ref) in one pass before guards; caller owns the window."""
        try:
            readiness = self.readiness(job_ref=job_ref)
        except (OSError, RuntimeError) as exc:
            raise MaintenanceAdmissionRejected("maintenance_unconfirmed", JOURNAL_UNREADABLE_ADMISSION) from exc
        readiness.assert_ready()
        return readiness

    def admission(self) -> str:
        """Capture readiness before guards; the caller owns the maintenance window."""
        return self.admit_readiness().database_scope

    def begin(
        self,
        action,
        *,
        database_scope: str,
        now: datetime,
        publish_with=None,
        job_ref: Optional[str] = None,
        note: str = "",
    ):
        """Write the accepted external crash-protection record under the caller's maintenance window."""
        resolved_ref = uuid.uuid4().hex if job_ref is None else job_ref
        row = {
            "version": 2,
            "database_scope": database_scope,
            "database_path": self._path_scope,
            "job_ref": resolved_ref,
            "action": action,
            "state": "accepted",
            "code": "accepted",
            "message": "维护已接收，还没有完成。",
            "history": [],
            "target": None,
            "protection": None,
            "audit_persisted": False,
            "note": note,
            "source_verification": {
                "basis": "file_signature_and_sqlite",
                "target": "not_checked",
                "protection": "not_checked",
                "sqlite_integrity": "not_checked",
            },
        }
        return self.record(row, "accepted", now=now, publish_with=publish_with)

    def record(self, row, state, *, now: datetime, publish_with=None, **values):
        """``now`` comes from the writer's clock; readers construct journals without one.

        JSON encoding and temporary file fsync stay outside locks. Replacing the record file publishes it; when
        ``publish_with`` is given, it wraps the short replace section (enforcing ``host._lock -> _JOURNAL_IO_LOCK``)
        so host state switches atomically with the published record.
        """
        updated = {**row, **values, "state": state, "updated_at": now.strftime("%Y-%m-%dT%H:%M:%S")}
        updated["history"] = row["history"] + [{"state": state, "time": updated["updated_at"]}]
        content = canonical_json(updated)
        path = self._path(row["job_ref"])
        temporary = path + "." + uuid.uuid4().hex + ".tmp"
        try:
            fd = create_fixed_file_exclusive(temporary)
        except OSError as exc:
            raise _wrap_pre_publish_error(exc) from exc
        published = False
        is_initial = not row["history"]

        def replace_published():
            nonlocal published
            with _JOURNAL_IO_LOCK:
                try:
                    os.replace(temporary, path)
                except OSError as exc:
                    if is_initial:
                        try:
                            os.lstat(path)
                        except FileNotFoundError:
                            raise _wrap_pre_publish_error(exc) from exc
                        except OSError:
                            pass
                    raise
                published = True
                row.clear()
                row.update(updated)

        try:
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
            except OSError as exc:
                raise _wrap_pre_publish_error(exc) from exc
            if publish_with is None:
                replace_published()
            else:
                publish_with(replace_published, updated)
        except BaseException:
            if not published:
                _discard_unpublished(temporary)
            raise
        # Windows cannot open a directory for fsync; elsewhere the published rename is made durable here.
        if os.name != "nt":
            _sync_directory(self.directory)
        return row

    @staticmethod
    def public(row):
        action = row["action"]
        filename = row["target"]["filename"] if row["target"] else None
        database_origin = row.get("database_origin", "unconfirmed")
        source_verification = row["source_verification"]
        history = [{**step, "label": STATE_LABELS[step["state"]]} for step in row["history"]]
        return {
            "job_ref": row["job_ref"],
            "action": action,
            "state": row["state"],
            "state_label": STATE_LABELS[row["state"]],
            "terminal": row["state"] in TERMINAL_STATES,
            "code": row["code"],
            "message": row["message"],
            "updated_at": row["updated_at"],
            "protection_filename": row["protection"]["filename"] if row["protection"] else None,
            "filename": filename,
            "note": row["note"],
            "audit_persisted": row["audit_persisted"],
            "history": history,
            "result_source": "external_maintenance_journal",
            "source_verification": source_verification,
            "database_origin": database_origin,
            "action_origin": operation_origin_label(action, database_origin),
            "source_facts": operation_source_facts(action, filename, source_verification),
            "restart_required": row.get("restart_required", False),
            "restart_scope": "restoring_process" if action == "restore" else None,
            "references_require_reload": action == "restore",
        }


def assert_system_maintenance_ready(database_path, journal_dir) -> None:
    """Host hook: call BEFORE opening/migrating/writing the DB; never auto-resume."""
    SystemMaintenanceJournal(journal_dir, database_path).readiness().assert_ready()
