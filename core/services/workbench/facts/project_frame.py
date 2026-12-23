"""一帧 ``CMD_PROJECT`` 组合请求：若干输出位共用机台/人员目录、窗口表、安排表与日历上下文，在 SQLite 事务外只调一次内核。

机台与人员目录按永久键升序编号，同一帧的全部贡献方用同一种永久键；窗口按 ``(起, 止)`` 去重登记；安排表只供行约束与
占用共用。每个输出位每帧只有一个贡献方：多处需求先在该位自己的批量器里汇总，再用 ``add`` 一次置位并交出名下字段；
帧跑完后各贡献方从同一份响应读自己的表。日历上下文由登记的编码器在 ``run`` 时一次编出，视界覆盖全部窗口（窗口所在
自然日连同前一日）与贡献方另行声明的策略日。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from core.infrastructure.kernel_session import default_kernel_session
from core.infrastructure.wire_codec import ArrangementInputRow, ProjectRequest, ProjectResponse, WindowInputRow
from core.models.duration import DAY_US

# (视界首个策略日, 视界末个策略日, 机台永久键表, 人员永久键表) -> 日历上下文的请求字段（cal_* 与 downtimes）。
CalendarEncoder = Callable[[int, int, Sequence[str], Sequence[str]], Mapping[str, Any]]


class ProjectFrame:
    def __init__(self, machine_keys: Iterable[str], operator_keys: Iterable[str]) -> None:
        self.machine_keys: Tuple[str, ...] = tuple(sorted(set(machine_keys)))
        self.operator_keys: Tuple[str, ...] = tuple(sorted(set(operator_keys)))
        self.machines: Dict[str, int] = {key: idx for idx, key in enumerate(self.machine_keys)}
        self.operators: Dict[str, int] = {key: idx for idx, key in enumerate(self.operator_keys)}
        self._windows: Dict[Tuple[int, int], int] = {}
        self._arrangements: List[ArrangementInputRow] = []
        self._calendar: Optional[CalendarEncoder] = None
        self._policy_days: List[Tuple[int, int]] = []
        self._mask = 0
        self._fields: Dict[str, Any] = {}

    def window(self, start_us: int, end_excl_us: int) -> int:
        """登记查询窗口 ``[start_us, end_excl_us)``（点窗口两端相等），同一窗口只占一行。"""
        return self._windows.setdefault((start_us, end_excl_us), len(self._windows))

    def arrangement(
        self, start_us: int, end_us: int, op_idx: int, machine_key: Optional[str], operator_key: Optional[str]
    ) -> int:
        """登记一条完整未裁剪的安排，返回它在安排表里的下标。"""
        self._arrangements.append(
            ArrangementInputRow(
                start_us,
                end_us,
                op_idx,
                machine_key is not None,
                0 if machine_key is None else self.machines[machine_key],
                operator_key is not None,
                0 if operator_key is None else self.operators[operator_key],
            )
        )
        return len(self._arrangements) - 1

    def calendar(self, encoder: CalendarEncoder) -> None:
        """登记本帧唯一的日历上下文编码器。"""
        self._calendar = encoder

    def policy_days(self, first_day: int, last_day: int) -> None:
        """声明日历视界还须包含纪元日 ``[first_day, last_day]``（配置口径查询、归属工时要的次日）。"""
        self._policy_days.append((first_day, last_day))

    def add(self, bit: int, **fields: Any) -> None:
        """置输出位 ``bit`` 并交出它名下的请求字段。"""
        self._mask |= bit
        self._fields.update(fields)

    def run(self) -> ProjectResponse:
        fields = dict(self._fields)
        if self._calendar is not None:
            first_day, last_day = self._horizon()
            fields.update(self._calendar(first_day, last_day, self.machine_keys, self.operator_keys))
        return default_kernel_session().project(
            ProjectRequest(
                output_mask=self._mask,
                machine_count=len(self.machine_keys),
                operator_count=len(self.operator_keys),
                windows=[WindowInputRow(start, end) for start, end in self._windows],
                arrangements=self._arrangements,
                **fields,
            )
        )

    def _horizon(self) -> Tuple[int, int]:
        days = list(self._policy_days)
        for start, end in self._windows:
            last = (end - 1) // DAY_US if end > start else start // DAY_US
            days.append((start // DAY_US - 1, last))
        return min(first for first, _last in days), max(last for _first, last in days)
