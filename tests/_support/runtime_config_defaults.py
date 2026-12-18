"""测试小库写入的排产配置默认值：与生产启动写默认值同一条路（``config_field_spec.list_config_fields`` 各字段的 ``default``），
不另立事实表。"""

from __future__ import annotations

from typing import Any, Dict

from core.services.scheduler.config.config_field_spec import list_config_fields


def default_snapshot_values() -> Dict[str, Any]:
    return {spec.key: spec.default for spec in list_config_fields()}
