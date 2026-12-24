"""Schema 版本状态：当前程序支持的版本号、库里存的版本号、新旧版本库的拒绝规则，以及当前库准入
``require_current_database``（非空库启动与数据库文件准入共用）。

结构契约本身（DDL 模块登记与逐对象核对）在 ``schema_registry``。
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from .schema_registry import schema_contract_issues
from .schema_structure import SchemaStructure

CURRENT_SCHEMA_VERSION = 56

#: 旧版本库被拒绝（启动直连旧库、系统维护恢复旧版备份）时共用的下一步引导：不升级迁移，换到新库后按说明书导入资料。
OLDER_VERSION_GUIDANCE = (
    "请原样保留旧版文件夹（含旧库）备查；在新的空文件夹启动当前程序建立新库，再按使用说明书「工作台能导入导出的表」里"
    "「换到新库」一列，下载当前版本模板整理好基础资料后导入新库；正式计划、现场报工等运行记录不跨库导入，留在旧版文件夹里备查。"
)


class MigrationContractError(RuntimeError):
    """Schema 契约不满足：坏库或旧版本库必须暴露，不能被当前 schema 静默补成好库。"""

    def __init__(
        self,
        message: str,
        *,
        mismatch_kind: str,
        expected_version: int,
        actual_version: Optional[int],
    ) -> None:
        super().__init__(message)
        self.mismatch_kind = mismatch_kind
        self.expected_version = expected_version
        self.actual_version = actual_version


class SchemaVersionMismatchError(MigrationContractError):
    """已标定正整数 SchemaVersion 与当前程序支持版本不兼容（older_version / newer_version）。"""

    actual_version: int

    def __init__(
        self,
        message: str,
        *,
        mismatch_kind: str,
        expected_version: int,
        actual_version: int,
    ) -> None:
        super().__init__(
            message,
            mismatch_kind=mismatch_kind,
            expected_version=expected_version,
            actual_version=actual_version,
        )


def ensure_schema_version_not_older(db_version: int) -> None:
    if db_version < CURRENT_SCHEMA_VERSION:
        prefix = [
            f"检测到数据库 SchemaVersion={db_version} 低于当前程序支持版本 {CURRENT_SCHEMA_VERSION}。",
            "系统不支持旧版数据库迁移，也不会用当前 schema.sql 静默补齐残缺结构。",
        ]
        if db_version > 0:
            raise SchemaVersionMismatchError(
                " ".join(
                    [
                        *prefix,
                        OLDER_VERSION_GUIDANCE,
                    ]
                ),
                mismatch_kind="older_version",
                expected_version=CURRENT_SCHEMA_VERSION,
                actual_version=db_version,
            )
        raise MigrationContractError(
            " ".join(
                [
                    *prefix,
                    "请重建数据库或恢复与当前版本匹配的完整备份后再重试。",
                ]
            ),
            mismatch_kind="unversioned",
            expected_version=CURRENT_SCHEMA_VERSION,
            actual_version=db_version,
        )


def ensure_schema_version_not_newer(db_version: int) -> None:
    if db_version > CURRENT_SCHEMA_VERSION:
        raise SchemaVersionMismatchError(
            " ".join(
                [
                    f"检测到数据库 SchemaVersion={db_version} 高于当前程序支持版本 {CURRENT_SCHEMA_VERSION}。",
                    "为避免旧程序破坏高版本数据库，已阻断启动/迁移。",
                    "不支持数据库降级迁移。",
                    "请升级到对应版本程序后再打开，并保留当前数据库目录备查。",
                ]
            ),
            mismatch_kind="newer_version",
            expected_version=CURRENT_SCHEMA_VERSION,
            actual_version=db_version,
        )


def ensure_current_schema_contract(conn: sqlite3.Connection) -> None:
    """只用于 SchemaVersion 已等于 CURRENT_SCHEMA_VERSION 的库（当前库准入、schema.sql 生成核对）。"""
    issues = schema_contract_issues(SchemaStructure(conn))
    if not issues:
        return
    visible_issues = issues[:8]
    issue_lines = [f"结构问题：{item}" for item in visible_issues]
    if len(issues) > len(visible_issues):
        issue_lines.append(f"其余结构问题 {len(issues) - len(visible_issues)} 项略。")
    raise MigrationContractError(
        " ".join(
            [
                f"检测到数据库 SchemaVersion={CURRENT_SCHEMA_VERSION} 等于当前程序支持版本，但表结构不满足当前契约。",
                "为避免陈旧结构静默冒充当前版本，已阻断启动/迁移。",
                *issue_lines,
                "请恢复完整备份，或重建与当前程序版本匹配的数据库后再重试。",
            ]
        ),
        mismatch_kind="schema_mismatch",
        expected_version=CURRENT_SCHEMA_VERSION,
        actual_version=CURRENT_SCHEMA_VERSION,
    )


def get_schema_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute("SELECT version FROM SchemaVersion WHERE id=1").fetchone()
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        # 仅在“表/列不存在”等可预期场景回落 0；其它错误必须可观测（向上抛出）
        if "no such table" in msg or "no such column" in msg:
            return 0
        raise
    if not row:
        return 0
    version = row[0]
    if type(version) is not int:
        raise MigrationContractError(
            "数据库版本号不是整数，请恢复完整备份，或重建与当前程序版本匹配的数据库后再重试。",
            mismatch_kind="invalid_version",
            expected_version=CURRENT_SCHEMA_VERSION,
            actual_version=None,
        )
    return version


def require_current_database(conn: sqlite3.Connection) -> None:
    """当前库准入：库必须是当前版本、结构满足当前契约；旧版本、新版本或结构走样的库以 MigrationContractError 拒绝，
    不迁移、不用当前 schema.sql 补齐。非空库启动与数据库文件准入（``backup.admit_backup``：系统维护恢复的备份、分卷交付的预置业务库）共用这一条规则。"""
    version = get_schema_version(conn)
    ensure_schema_version_not_older(version)
    ensure_schema_version_not_newer(version)
    ensure_current_schema_contract(conn)
