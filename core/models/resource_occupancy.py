"""本厂设备人员的一段历史实占：排产前就已占着资源、不推进批次进度也不出排程行的正时长报工段。"""

from datetime import datetime
from typing import NamedTuple, Optional


class ResourceOccupancy(NamedTuple):
    """一道工序在一台设备与一名人员上的一段正时长实占（范围外已完工实际、暂停让机工序的历史段）。"""

    op_id: int
    op_type_id: Optional[str]
    start_time: datetime
    end_time: datetime
    machine_id: str
    operator_id: str
