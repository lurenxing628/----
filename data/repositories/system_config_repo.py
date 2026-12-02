from __future__ import annotations

import json
from typing import Any, Dict, Iterable, Optional

from .base_repo import BaseRepository


class SystemConfigRepository(BaseRepository):
    """系统配置仓库（SystemConfig）。用于系统管理：自动备份/自动清理等设置项。"""

    def get_value(self, config_key: str) -> Optional[Any]:
        return self.fetchvalue("SELECT config_value FROM SystemConfig WHERE config_key = ?", (config_key,))

    def read_values(self, keys: Iterable[str]) -> Dict[str, Any]:
        rows = self.fetchall(
            "SELECT config_key, config_value FROM SystemConfig WHERE config_key IN (SELECT value FROM json_each(?))",
            (json.dumps(list(keys)),),
        )
        return {row["config_key"]: row["config_value"] for row in rows}

    def set(self, config_key: str, config_value: str, description: Optional[str] = None) -> None:
        self.execute(
            """
            INSERT INTO SystemConfig (config_key, config_value, description, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(config_key) DO UPDATE SET
              config_value = excluded.config_value,
              description = COALESCE(excluded.description, SystemConfig.description),
              updated_at = CURRENT_TIMESTAMP
            WHERE SystemConfig.config_value IS NOT excluded.config_value
               OR SystemConfig.description IS NOT COALESCE(excluded.description, SystemConfig.description)
            """,
            (config_key, config_value, description),
        )
