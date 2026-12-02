from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Tuple

from core.models.enums import YesNo
from core.models.workbench_system import CONFIG_FIELDS, config_int_max
from data.repositories.system_config_repo import SystemConfigRepository


@dataclass(frozen=True)
class AutoBackupConfig:
    enabled: str
    interval_minutes: int


@dataclass(frozen=True)
class AutoBackupCleanupConfig:
    enabled: str
    keep_days: int
    interval_minutes: int


@dataclass(frozen=True)
class AutoLogCleanupConfig:
    enabled: str
    keep_days: int
    interval_minutes: int


@dataclass
class SystemConfigSnapshot:
    auto_backup_enabled: str
    auto_backup_interval_minutes: int
    auto_backup_cleanup_enabled: str
    auto_backup_keep_days: int
    auto_backup_cleanup_interval_minutes: int
    auto_log_cleanup_enabled: str
    auto_log_cleanup_keep_days: int
    auto_log_cleanup_interval_minutes: int


def config_fields_projection(
    snapshot: SystemConfigSnapshot, raw: Mapping[str, Any]
) -> Tuple[Dict[str, Any], List[str]]:
    values: Dict[str, Any] = {
        "auto_backup_enabled": snapshot.auto_backup_enabled,
        "auto_backup_interval_minutes": snapshot.auto_backup_interval_minutes,
        "auto_backup_cleanup_enabled": snapshot.auto_backup_cleanup_enabled,
        "auto_backup_keep_days": snapshot.auto_backup_keep_days,
        "auto_backup_cleanup_interval_minutes": snapshot.auto_backup_cleanup_interval_minutes,
        "auto_log_cleanup_enabled": snapshot.auto_log_cleanup_enabled,
        "auto_log_cleanup_keep_days": snapshot.auto_log_cleanup_keep_days,
        "auto_log_cleanup_interval_minutes": snapshot.auto_log_cleanup_interval_minutes,
    }
    defaulted_fields = [key for key in CONFIG_FIELDS if raw.get(key) is None]
    return values, defaulted_fields


class SystemConfigService:
    """
    系统管理配置服务（SystemConfig）。

    说明：
    - 这里的配置用于 /system 页面（自动备份/自动清理等），不与 ScheduleConfig 混用。
    - 默认值以“保守”为原则：自动任务默认关闭。
    """

    def __init__(self, conn, logger=None):
        self.repo = SystemConfigRepository(conn, logger=logger)

    @staticmethod
    def parse_yes_no_value(key: str, raw: Any) -> str:
        if raw is None:
            return YesNo.NO.value
        if type(raw) is not str:
            raise ValueError(f"系统配置 {key} 存储类型无效")
        if raw not in (YesNo.YES.value, YesNo.NO.value):
            raise ValueError(f"系统配置 {key} 取值无效")
        return raw

    @staticmethod
    def parse_int_value(key: str, raw: Any, default: int) -> int:
        if raw is None:
            return default
        if type(raw) is not str:
            raise ValueError(f"系统配置 {key} 存储类型无效")
        if not (raw.isascii() and raw.isdigit()):
            raise ValueError(f"系统配置 {key} 取值无效")
        value = int(raw)
        if not (1 <= value <= config_int_max(key)):
            raise ValueError(f"系统配置 {key} 取值越界")
        return value

    @classmethod
    def parse_auto_backup(cls, stored_values: Mapping[str, Any]) -> AutoBackupConfig:
        return AutoBackupConfig(
            enabled=cls.parse_yes_no_value("auto_backup_enabled", stored_values.get("auto_backup_enabled")),
            interval_minutes=cls.parse_int_value("auto_backup_interval_minutes", stored_values.get("auto_backup_interval_minutes"), default=60),
        )

    @classmethod
    def parse_auto_backup_cleanup(
        cls, stored_values: Mapping[str, Any], backup_keep_days_default: int
    ) -> AutoBackupCleanupConfig:
        return AutoBackupCleanupConfig(
            enabled=cls.parse_yes_no_value(
                "auto_backup_cleanup_enabled", stored_values.get("auto_backup_cleanup_enabled")
            ),
            keep_days=cls.parse_int_value(
                "auto_backup_keep_days", stored_values.get("auto_backup_keep_days"), default=backup_keep_days_default
            ),
            interval_minutes=cls.parse_int_value(
                "auto_backup_cleanup_interval_minutes",
                stored_values.get("auto_backup_cleanup_interval_minutes"),
                default=1440,
            ),
        )

    @classmethod
    def parse_auto_log_cleanup(cls, stored_values: Mapping[str, Any]) -> AutoLogCleanupConfig:
        return AutoLogCleanupConfig(
            enabled=cls.parse_yes_no_value(
                "auto_log_cleanup_enabled", stored_values.get("auto_log_cleanup_enabled")
            ),
            keep_days=cls.parse_int_value(
                "auto_log_cleanup_keep_days", stored_values.get("auto_log_cleanup_keep_days"), default=30
            ),
            interval_minutes=cls.parse_int_value(
                "auto_log_cleanup_interval_minutes",
                stored_values.get("auto_log_cleanup_interval_minutes"),
                default=60,
            ),
        )

    def is_auto_backup_enabled(self) -> bool:
        value = self.parse_yes_no_value(
            "auto_backup_enabled", self.repo.get_value("auto_backup_enabled")
        )
        return value == YesNo.YES.value

    def snapshot_with_storage(self, backup_keep_days_default: int) -> Tuple[SystemConfigSnapshot, Dict[str, Any]]:
        stored = self.repo.read_values(CONFIG_FIELDS)
        backup = self.parse_auto_backup(stored)
        backup_cleanup = self.parse_auto_backup_cleanup(stored, backup_keep_days_default)
        log_cleanup = self.parse_auto_log_cleanup(stored)
        snapshot = SystemConfigSnapshot(
            auto_backup_enabled=backup.enabled,
            auto_backup_interval_minutes=backup.interval_minutes,
            auto_backup_cleanup_enabled=backup_cleanup.enabled,
            auto_backup_keep_days=backup_cleanup.keep_days,
            auto_backup_cleanup_interval_minutes=backup_cleanup.interval_minutes,
            auto_log_cleanup_enabled=log_cleanup.enabled,
            auto_log_cleanup_keep_days=log_cleanup.keep_days,
            auto_log_cleanup_interval_minutes=log_cleanup.interval_minutes,
        )
        return snapshot, stored
