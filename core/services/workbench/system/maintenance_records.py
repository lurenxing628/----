"""Read-only file/event union; maintenance events never carry file capabilities."""

import hashlib
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from core.models.content import StoredJsonCorrupt, read_stored_json
from core.models.workbench_system import SystemQuery, record_matches_query
from core.services.system.maintenance.telemetry import (
    classify_maintenance_result,
    extract_maintenance_result_values,
    parse_job_time,
)
from core.services.workbench.facts.system_journal import MaintenanceReadiness, SystemMaintenanceJournal
from core.services.workbench.facts.system_reads import backup_records, truncate_text
from core.services.workbench.messages import stored_utc_text
from core.shared.pagination import page_count
from core.shared.strict_json import canonical_json
from data.repositories.system_job_state_repo import SystemJobStateRepository
from data.repositories.workbench_system_maintenance_repo import WorkbenchSystemMaintenanceRepository

_AUDIT_LIMIT = 500
_JOBS = {"auto_backup_cleanup": ("cleanup", "备份清理"), "auto_log_cleanup": ("logs_cleanup", "操作日志清理")}
_CLEANUP_STATE_LABELS = {
    "succeeded": "已完成",
    "failed": "操作失败",
    "partial": "部分异常",
    "skipped": "已跳过",
    "unknown": "结果不确定",
}
_CLEANUP_REASON_LABELS = {
    "cleanup": {
        "backup_dir_not_exists": "备份文件夹不存在，已跳过",
    },
    "logs_cleanup": {
        "total_le_min_keep": "操作日志条数未超过最少保留数量，无需清理",
        "no_candidates": "没有超过保留天数的操作日志，无需清理",
    },
}
# 单位为 None 时按任务类型取主计量单位（备份清理用“份”，操作日志清理用“条”）。
_CLEANUP_METRIC_SPECS = (
    ("removed_count", "清理备份数", "份", False),
    ("deleted_count", "清理日志数", "条", False),
    ("total", "扫描总数", None, False),
    ("candidates", "符合清理条件", None, False),
    ("keep_days", "保留天数", "天", False),
    ("RetentionDays", "保留天数", "天", False),
    ("min_keep", "最少保留", "份", False),
    ("KeepCount", "最少保留", "份", False),
    ("min_keep_logs", "最少保留", "条", False),
    ("kept_recent_count", "超龄但按最少保留保底未删", "份", False),
    ("kept_count", "已保留", None, False),
    ("remaining_count", "剩余数量", None, False),
    ("max_delete_per_run", "单次清理上限", None, False),
    ("allow", "本次允许清理", None, False),
    ("time_cost_ms", "耗时", "毫秒", False),
    ("mtime_error_count", "文件时间读取异常", "份", True),
    ("unsafe_backup_count", "跳过异常文件", "份", True),
    ("delete_error_count", "删除失败", "份", True),
    ("deleted_wal_shm_count", "清理临时文件", "个", True),
    ("removed_empty_dir_count", "清理空文件夹", "个", True),
    ("scanned_dir_count", "扫描文件夹", "个", True),
)
_CLEANUP_TEXT_SPECS = (
    ("filename", "文件"),
    ("size_mb_error", "大小读取异常"),
    ("error", "错误信息"),
)


def _journal_body(event):
    lines = ["结果：" + event["state_label"]]
    for field, title in (
        ("message", "说明"),
        ("filename", "目标文件"),
        ("protection_filename", "保护副本"),
        ("note", "备份备注"),
    ):
        if event[field]:
            lines.append(f"{title}：{event[field]}")
    if event["action"] == "restore":
        lines.append("数据库来源：" + event["action_origin"])
    lines.append("操作记录：" + ("已留存" if event["audit_persisted"] else "未确认留存"))
    lines.extend(f"{fact['label']}：{fact['value']}" for fact in event["source_facts"])
    if event["history"]:
        lines.append("执行阶段：")
        lines.extend(f"  {step['time'].replace('T', ' ')} · {step['label']}" for step in event["history"])
    return "\n".join(lines)


def _cleanup_cutoff_text(action, raw_cutoff):
    """备份清理 cutoff 写入本地时间；操作日志清理按 UTC 对比 OperationLogs.log_time，展示时转为北京时间。"""
    if action != "logs_cleanup":
        return raw_cutoff
    try:
        return stored_utc_text(raw_cutoff)
    except (ValueError, OverflowError):
        return raw_cutoff


def _cleanup_detail_lines(action, detail):
    lines = []
    reason_labels = _CLEANUP_REASON_LABELS[action]
    item_unit = "条" if action == "logs_cleanup" else "份"
    reason = detail.get("reason")
    if reason:
        lines.append("原因：" + reason_labels.get(str(reason), str(reason)))
    elif detail.get("skipped") is True:
        lines.append("原因：本次已跳过清理")
    if detail.get("size_mb") is not None:
        lines.append(f"文件大小：{detail['size_mb']} MB")
    if detail.get("cutoff"):
        lines.append(f"清理截止时间：{_cleanup_cutoff_text(action, detail['cutoff'])}")
    for field, title in _CLEANUP_TEXT_SPECS:
        if detail.get(field):
            lines.append(f"{title}：{detail[field]}")
    for field, title, unit, skip_zero in _CLEANUP_METRIC_SPECS:
        if field in detail and not (skip_zero and detail[field] == 0):
            resolved_unit = item_unit if unit is None else unit
            lines.append(f"{title}：{detail[field]} {resolved_unit}")
    return lines


def _cleanup_body(action, label, state, detail, *, error_message=None, latest_only=False):
    lines = [f"任务：{label}", "结果：" + _CLEANUP_STATE_LABELS.get(state, "结果不确定")]
    if latest_only:
        lines.append("来源：仅最近一次自动任务状态（不含完整历史）")
    if "record_error" in detail:
        lines.append("说明：" + str(detail["record_error"]))
    elif "unparsed_detail" in detail:
        lines.append("说明：上次清理结果的详细信息格式异常，未能解析。")
    else:
        lines.extend(_cleanup_detail_lines(action, detail))
    if error_message:
        lines.append("错误信息：" + str(error_message))
    return "\n".join(lines)


def _event(kind, source, identity, time, status, summary, body_text, *, note: str = ""):
    body = truncate_text(body_text, 32768)
    row = {
        "key": canonical_json([source, str(identity)]),
        "record_kind": kind + "_event",
        "type": kind,
        "time": time,
        "status": status,
        "summary": summary,
        "body": body,
        "event_ref": str(identity),
        "event_source": source,
    }
    if note:
        row["note"] = note
    return row


_JOURNAL_ACTIONS = {
    "restore": ("restore", "恢复 · "),
    "create": ("backup_create", "新增备份 · "),
    "delete": ("backup_delete", "删除备份 · "),
}


def _journal_record(journal: SystemMaintenanceJournal, record: Dict[str, Any]) -> Dict[str, Any]:
    """``record`` passed the journal's read admission; ``updated_at`` is the second-precision local ISO time the
    journal wrote, the same form as the other events' ``time``."""
    kind, prefix = _JOURNAL_ACTIONS[record["action"]]
    event = journal.public(record)
    filename = event["filename"] or "文件名未读取"
    return _event(
        kind,
        "external_maintenance_journal",
        event["job_ref"],
        event["updated_at"],
        event["state"],
        prefix + filename,
        _journal_body(event),
        note=event["note"],
    )


@dataclass(frozen=True)
class _IndexedMaintenanceRow:
    time: str
    key: str
    digest: bytes
    kind: str
    payload: Any


@dataclass(frozen=True)
class MaintenancePageResult:
    """One full-filtered maintenance scan: readiness, full-set snapshot digest, materialized page & optional selection."""

    readiness: MaintenanceReadiness
    rows: List[Dict[str, Any]]
    sources: List[Dict[str, Any]]
    total: int
    number: int
    pages: int
    facts: Tuple[str, bytes]
    selected_backup: Optional[Dict[str, Any]] = None


def _row_digest(row: Dict[str, Any]) -> bytes:
    return hashlib.blake2b(canonical_json(row).encode("utf-8"), digest_size=16).digest()


def _readable_detail(raw):
    """存的维护结果明细；读不出来或字段值不合要求时为 None。

    维护页遇到坏记录也要能打开，由调用方把它显示成排障信息：解码失败只捕获 StoredJsonCorrupt，
    合法 JSON 里的字段问题只捕获准入函数 extract_maintenance_result_values 抛的 ValueError。
    """
    try:
        detail = read_stored_json(raw, dict)
    except StoredJsonCorrupt:
        return None
    try:
        extract_maintenance_result_values(detail)
    except ValueError:
        return None
    return detail


def _detail(value):
    detail = _readable_detail(value)
    return {"unparsed_detail": truncate_text(value, 8192)} if detail is None else detail


def _cleanup_audits(conn):
    records = WorkbenchSystemMaintenanceRepository(conn).cleanup_audit_rows(_AUDIT_LIMIT + 1)
    rows, present = [], set()
    for record in records[:_AUDIT_LIMIT]:
        present.add(record["action"])
        parsed_detail = _detail(record["detail"])
        state = classify_maintenance_result(
            parsed_detail,
            record["action"],
            log_level=record["log_level"],
            error_message=record["error_message"],
            success_status="succeeded",
        )
        action = record["action"]
        label = "备份清理" if action == "cleanup" else "操作日志清理"
        body_text = _cleanup_body(action, label, state, parsed_detail, error_message=record["error_message"])
        time = stored_utc_text(record["log_time"]).replace(" ", "T", 1) if record["log_time"] else None
        rows.append(_event("cleanup", "operation_audit", record["id"], time, state, label, body_text))
    return rows, present, len(records) > _AUDIT_LIMIT


def _latest_cleanup(conn, audited_actions):
    rows, issues = [], []
    for job in SystemJobStateRepository(conn).list_all():
        if job.job_key not in _JOBS and job.job_key != "auto_backup":
            continue
        if job.last_run_time is None and job.last_run_detail is None:
            continue
        label = "自动备份" if job.job_key == "auto_backup" else _JOBS[job.job_key][1]
        detail, field_issues, timestamp = _job_detail(job, label)
        issues.extend(field_issues)
        if job.job_key == "auto_backup":
            continue
        action, label = _JOBS[job.job_key]
        if action in audited_actions:
            continue
        state = classify_maintenance_result(detail, job.job_key, success_status="succeeded")
        rows.append(
            _event(
                "cleanup",
                "latest_job_state_only",
                job.job_key,
                timestamp,
                state,
                label + " · 仅最近状态",
                _cleanup_body(action, label, state, detail, latest_only=True),
            )
        )
        issues.append(
            {
                "code": "cleanup_latest_state_only",
                "message": label + "没有读到对应的操作记录，这里只有最近一次的状态，不是完整历史。",
            }
        )
    return rows, issues


def query_maintenance_records(
    conn,
    backup_dir: str,
    journal: SystemMaintenanceJournal,
    query: SystemQuery,
    *,
    selected_filename: Optional[str] = None,
    materialize_page: bool = True,
    require_ready: bool = False,
) -> MaintenancePageResult:
    """Single-pass maintenance scan: admits every journal file, builds a lightweight sorted index over all filtered
    matches for full-set snapshot verification, and materializes only the requested page (plus optional backup file)."""
    record_kind = query["record_kind"]
    include_files = record_kind != "maintenance_event"
    include_events = record_kind != "backup_file"
    normalized_text = query["query"].strip().lower()

    files: List[Dict[str, Any]] = []
    sources: List[Dict[str, Any]] = []
    existing_names = set()
    latest_notes: Dict[str, Tuple[str, str, str]] = {}
    if include_files:
        files, file_issues = backup_records(backup_dir)
        sources.extend(file_issues)
        existing_names = {row["filename"] for row in files}

    entries: List[_IndexedMaintenanceRow] = []

    def on_record(record: Dict[str, Any]) -> None:
        if include_files and record["action"] == "create":
            target = record["target"]
            if target is not None and record["note"]:
                filename = target["filename"]
                if filename in existing_names:
                    stamp = (record["updated_at"], record["job_ref"])
                    prev = latest_notes.get(filename)
                    if prev is None or stamp > (prev[0], prev[1]):
                        latest_notes[filename] = (record["updated_at"], record["job_ref"], record["note"])
        if include_events:
            row = _journal_record(journal, record)
            if record_matches_query(row, query, normalized_text=normalized_text):
                entries.append(
                    _IndexedMaintenanceRow(
                        time=row["time"] or "",
                        key=row["key"],
                        digest=_row_digest(row),
                        kind="journal",
                        payload=record["job_ref"],
                    )
                )

    readiness = journal.scan(on_record=on_record)
    if require_ready:
        readiness.assert_ready()

    selected_backup: Optional[Dict[str, Any]] = None
    if include_files:
        for file_row in files:
            name = file_row["filename"]
            note_entry = latest_notes.get(name)
            row = {**file_row, "record_kind": "backup_file", "note": "" if note_entry is None else note_entry[2]}
            if record_matches_query(row, query, normalized_text=normalized_text):
                entries.append(
                    _IndexedMaintenanceRow(
                        time=row["time"] or "",
                        key=row["key"],
                        digest=_row_digest(row),
                        kind="inline",
                        payload=row,
                    )
                )
                if selected_filename is not None and name == selected_filename:
                    selected_backup = row

    truncated = False
    if include_events:
        audits, present, truncated = _cleanup_audits(conn)
        latest, latest_issues = _latest_cleanup(conn, present)
        for row in audits:
            if record_matches_query(row, query, normalized_text=normalized_text):
                entries.append(
                    _IndexedMaintenanceRow(
                        time=row["time"] or "",
                        key=row["key"],
                        digest=_row_digest(row),
                        kind="inline",
                        payload=row,
                    )
                )
        for row in latest:
            if record_matches_query(row, query, normalized_text=normalized_text):
                entries.append(
                    _IndexedMaintenanceRow(
                        time=row["time"] or "",
                        key=row["key"],
                        digest=_row_digest(row),
                        kind="inline",
                        payload=row,
                    )
                )
        sources.extend(latest_issues)

    sources.append(
        {
            "code": "maintenance_sources",
            "message": f"这里分三部分列出：备份文件的基本信息、已核对的维护操作记录、最近 {_AUDIT_LIMIT} 条清理记录；记录里的文件现在不一定还在。",
        }
    )
    if truncated:
        sources.append(
            {"code": "cleanup_audit_window_truncated", "message": "清理记录超过本次能读的条数，这里不是完整历史。"}
        )

    entries.sort(key=lambda item: (item.time, item.key), reverse=True)

    hasher = hashlib.blake2b(digest_size=16)
    hasher.update(b"maintenance-v1\0")
    hasher.update(str(len(entries)).encode("ascii") + b"\0")
    for entry in entries:
        hasher.update(entry.digest)
    hasher.update(b"\0")
    hasher.update(canonical_json(sources).encode("utf-8"))
    facts = ("canonical", hasher.digest())

    total = len(entries)
    size = query["page_size"]
    pages = page_count(total, size)
    number = min(query["page"], pages)
    page_rows: List[Dict[str, Any]] = []
    if materialize_page:
        for entry in entries[(number - 1) * size : number * size]:
            if entry.kind == "inline":
                page_rows.append(entry.payload)
            else:
                page_rows.append(_journal_record(journal, journal.read_job(entry.payload)))

    return MaintenancePageResult(
        readiness=readiness,
        rows=page_rows,
        sources=sources,
        total=total,
        number=number,
        pages=pages,
        facts=facts,
        selected_backup=selected_backup,
    )


def _job_detail(job, label):
    """Report malformed persisted job fields without publishing parser input."""
    issues = []
    parsed = parse_job_time(job.last_run_time)
    timestamp = None if parsed.value is None else parsed.value.isoformat(timespec="seconds")
    if parsed.state == "invalid":
        issues.append(
            {
                "code": "maintenance_last_time_invalid",
                "job_key": job.job_key,
                "message": label + "：上次执行时间记录异常，系统会在下次执行后重新记录。",
            }
        )
    raw = job.last_run_detail
    if raw is None or raw == "":
        return {}, issues, timestamp
    detail = _readable_detail(raw)
    if detail is None:
        message = "上次结果记录异常，详细内容请让维护人员查看日志。"
        issues.append(
            {"code": "maintenance_last_detail_invalid", "job_key": job.job_key, "message": label + "：" + message}
        )
        detail = {"record_error": message}
    return detail, issues, timestamp
