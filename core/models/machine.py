from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple


@dataclass(frozen=True)
class Machine:
    machine_id: str
    #: 设备能做的全部工种；唯一存储是 MachineOpTypes，可以为空。
    op_type_ids: Tuple[str, ...]
