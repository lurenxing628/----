"""Strict sparse patches, explicit shipment membership and piece-counted arrivals.

One registration does one forward step or one set of corrections: a new shipment (optionally with its first arrival),
one arrival (optionally reporting its pieces as completed), or corrections of the sending time, the planned return,
the state before arrival and the count returned so far. Pure input checks run at admission; whatever needs the
batch's target quantity or the receipt's latest record runs under the write lock (``receipt_record``)."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Mapping, Optional, Tuple

from core.models.enums import OUTSOURCING_TARGET_KIND_VALUES, OutsourcingConfirmedState
from core.models.workbench_outsourcing import (
    MAX_MEMBERS,
    RECORDABLE_STATES,
    STATE_LABELS,
    reference,
    reject,
)
from core.shared.filled_text import is_filled_text
from core.shared.key_sets import keys_conform
from core.shared.stored_dates import stored_local_iso_datetime

_RECORDABLE_LABELS = [STATE_LABELS[state] for state in RECORDABLE_STATES]
_STATE_REJECTION = "确认状态必须是" + "、".join(_RECORDABLE_LABELS[:-1]) + "或" + _RECORDABLE_LABELS[-1] + "。"
_RETURNED = OutsourcingConfirmedState.RETURNED.value
#: 已有登记可以直接更正的事实。
PATCH_FIELDS = ("sent", "planned", "confirmedState")
#: 一次到货：件数、到货时刻、是否同步生成完工报工，三项同给。
ARRIVAL_FIELDS = ("arrival_quantity", "arrival_at", "sync_production_report")
#: 件数更正：累计回厂件数与最近一次到货时刻成对给出。
COUNT_FIELDS = ("returned_quantity", "last_arrival_at")
#: 改成不同的值就要写更正原因的既有事实。
_CORRECTED_FIELDS = PATCH_FIELDS + COUNT_FIELDS


def text(value, path, label, limit=2000):
    if not is_filled_text(value, limit):
        reject("请填写有效的" + label + "，不能留空或使用非文字内容。", fields=(path,))
    return value.strip()


def factory_time(value: object, path: str, *, parsed_times: Dict[str, datetime]) -> datetime:
    if type(value) is str and value in parsed_times:
        return parsed_times[value]
    if type(value) is not str or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}", value) is None:
        reject("登记时间格式不对，请按 2026-09-13 08:30:00 这样填写。", fields=(path,))
    parsed = stored_local_iso_datetime(value)
    if parsed is None:
        reject("登记时间不是有效日期。", fields=(path,))
    parsed_times[value] = parsed
    return parsed


def target_input(target):
    fields = {"kind", "batch_ref", "supplier_ref", "operation_refs"}
    if type(target) is not dict or set(target) != fields or target["kind"] not in OUTSOURCING_TARGET_KIND_VALUES:
        reject("请选择单工序发出或合并发出，并选好批次、供应商和全部工序。", status=400)
    members = target["operation_refs"]
    if type(members) is not list or not 1 <= len(members) <= MAX_MEMBERS:
        reject("一次最少选 1 道工序、最多选 200 道工序。", status=400)
    members = [reference(ref) for ref in members]
    if len(set(members)) != len(members) or (target["kind"] == "single") != (len(members) == 1):
        reject("单工序只能选一项；合并发出至少两项，成员不可重复。")
    return {
        "kind": target["kind"],
        "batch_ref": reference(target["batch_ref"]),
        "supplier_ref": reference(target["supplier_ref"]),
        "operation_refs": sorted(members),
    }


def normalize_input(payload, *, parsed_times: Dict[str, datetime]) -> Dict[str, Any]:
    if type(payload) is not dict:
        reject("提交内容格式不对，这次登记没有保存。请刷新页面后重试。", status=400)
    creating = "outsourcing_ref" not in payload
    arriving = not set(ARRIVAL_FIELDS).isdisjoint(payload)
    counting = not set(COUNT_FIELDS).isdisjoint(payload)
    arrival = set(ARRIVAL_FIELDS) if arriving else set()
    if creating:
        # 新增登记不带到货时要选到货前的状态；带首批到货时状态由件数推出。
        required = {"declared_operator", "target", "sent", "planned"} | (arrival or {"confirmedState"})
        allowed = required | {"reason", "confirmedState"}
    else:
        required = {"declared_operator", "outsourcing_ref"} | arrival | (set(COUNT_FIELDS) if counting else set())
        allowed = required | {"reason"} | set(PATCH_FIELDS)
    if not keys_conform(payload, required, allowed):
        reject("外协登记缺少必填项或含有多余项，这次登记没有保存。请刷新页面后重试。", status=400)
    if arriving and counting:
        reject("到货登记和件数更正请分两次提交。", status=400)
    result: Dict[str, Any] = {
        "declared_operator": text(payload["declared_operator"], "declared_operator", "经办人", 200)
    }
    if "reason" in payload:
        result["reason"] = text(payload["reason"], "reason", "本次核实或更正原因")
    if creating:
        result["target"] = target_input(payload["target"])
    else:
        result["outsourcing_ref"] = reference(payload["outsourcing_ref"])
    for key in ("sent", "planned"):
        if key in payload:
            factory_time(payload[key], key, parsed_times=parsed_times)
            result[key] = payload[key]
    if "confirmedState" in payload:
        if type(payload["confirmedState"]) is not str or payload["confirmedState"] not in RECORDABLE_STATES:
            reject(_STATE_REJECTION, fields=("confirmedState",))
        result["confirmedState"] = payload["confirmedState"]
    if arriving:
        result.update(_arrival(payload, parsed_times=parsed_times))
    if counting:
        result.update(_count(payload, parsed_times=parsed_times))
    return result


def _arrival(payload, *, parsed_times):
    quantity, synced = payload["arrival_quantity"], payload["sync_production_report"]
    if type(quantity) is not int or quantity < 1:
        reject("到货数量请填正整数。", fields=("arrival_quantity",))
    factory_time(payload["arrival_at"], "arrival_at", parsed_times=parsed_times)
    if type(synced) is not bool:
        reject("同步生成完工报工的选择无效，请刷新页面后重试。", fields=("sync_production_report",))
    return {key: payload[key] for key in ARRIVAL_FIELDS}


def _count(payload, *, parsed_times):
    count, last = payload["returned_quantity"], payload["last_arrival_at"]
    if type(count) is not int or count < 0:
        reject("回厂件数请填 0 或正整数。", fields=("returned_quantity",))
    if (count == 0) != (last is None):
        reject("回厂件数更正为 0 时最近到货时间要留空；不为 0 时要填最近到货时间。", fields=("last_arrival_at",))
    if last is not None:
        factory_time(last, "last_arrival_at", parsed_times=parsed_times)
    return {key: payload[key] for key in COUNT_FIELDS}


def _current(before, payload: Mapping[str, Any], key: str):
    """这次登记之后的 ``key``：载荷给了取载荷，没给沿用已有登记的最新记录（新增登记的发出与计划回厂都在载荷里）。"""
    return payload[key] if key in payload else before[key]


@dataclass(frozen=True)
class ReceiptTimes:
    """这次登记里不能晚于登记时刻的时间（实际发出、到货）及其字段；提交时按真实登记时刻再核一次。"""

    stamped: Tuple[Tuple[str, datetime], ...]

    def check_recording_time(self, now: datetime) -> None:
        late = tuple(key for key, value in self.stamped if value > now)
        if late:
            reject("实际发出和到货时间不能晚于当前时间。", fields=late)


def receipt_times(
    before,
    payload,
    now,
    *,
    parsed_times: Dict[str, datetime],
    earliest_arrival_at: Optional[str],
) -> ReceiptTimes:
    """核对这次登记之后的时间先后：计划回厂不早于实际发出，到货晚于实际发出也晚于上一次到货，都不晚于 ``now``。

    ``before`` 是已有登记的最新记录，新增登记为 None；已有登记修改实际发出时间时，``earliest_arrival_at`` 是该登记
    已有实收到货里最早的一笔，新发出时间必须严格早于它。"""

    def at(key, value):
        return factory_time(value, key, parsed_times=parsed_times)

    sent, planned = at("sent", _current(before, payload, "sent")), at("planned", _current(before, payload, "planned"))
    if planned < sent:
        reject("计划回厂不能早于实际发出时间。", fields=("planned",))
    previous = (
        None
        if before is None or before["last_arrival_at"] is None
        else at("last_arrival_at", before["last_arrival_at"])
    )
    # 每个要晚于实际发出的到货时刻，记在出错时要指出的字段上；保留的上一次到货或历史最早实收到货只会因改了发出时间而不再晚于它。
    later: Dict[str, datetime] = {}
    if "last_arrival_at" in payload:
        if payload["last_arrival_at"] is not None:
            later["last_arrival_at"] = at("last_arrival_at", payload["last_arrival_at"])
    elif previous is not None:
        later["sent"] = previous
    if earliest_arrival_at is not None:
        earliest = at("sent", earliest_arrival_at)
        later["sent"] = earliest if "sent" not in later else min(later["sent"], earliest)
    if "arrival_at" in payload:
        later["arrival_at"] = at("arrival_at", payload["arrival_at"])
    early = tuple(key for key, value in later.items() if value <= sent)
    if early:
        reject("到货时间要晚于实际发出时间。", fields=early)
    if "arrival_at" in payload and previous is not None and later["arrival_at"] <= previous:
        reject("这次到货时间要晚于上一次到货时间。", fields=("arrival_at",))
    times = ReceiptTimes((("sent", sent),) + tuple((key, value) for key, value in later.items() if key != "sent"))
    times.check_recording_time(now)
    return times


@dataclass(frozen=True)
class ReceiptRecord:
    """这次登记写下的物流事实。

    ``values`` 是登记之后的最新记录（回执、预检前后值与下一条事实的前值共用这组键）；``arrival_quantity`` 与
    ``arrival_at`` 是本次到货，件数更正与不带到货的登记为 0 与 None；``reason`` 是写下的原因；``report_start`` 是同步
    完工报工的起算时刻：首批为实际发出，之后为上一次到货。"""

    values: Dict[str, Any]
    arrival_quantity: int
    arrival_at: Optional[str]
    reason: str
    report_start: str


def _state_before_arrival(before, payload) -> str:
    if "confirmedState" in payload:
        return payload["confirmedState"]
    # 还没到货的登记保持原来的状态；件数更正回 0 时原来的到货前状态已经不在了，按在途记。
    return before["confirmedState"] if before["returned_quantity"] == 0 else OutsourcingConfirmedState.IN_TRANSIT.value


def receipt_record(before, payload, *, target_quantity: int) -> ReceiptRecord:
    """按累计回厂件数推出这次登记之后的状态：0 件是到货前状态，不足应回件数是部分回厂，正好回齐是已回厂。

    ``target_quantity`` 是本次外协应回的件数（批次数量，分件工序为 1），超过它的累计拒绝；已有到货件数时不能再选
    确认状态。改了已登记的内容要写更正原因，正向登记不写时按这次做的事记缺省原因。"""
    arriving = "arrival_quantity" in payload
    before_count = 0 if before is None else before["returned_quantity"]
    if arriving:
        count, last = before_count + payload["arrival_quantity"], payload["arrival_at"]
    elif "returned_quantity" in payload:
        count, last = payload["returned_quantity"], payload["last_arrival_at"]
    else:
        count, last = before_count, None if before is None else before["last_arrival_at"]
    if count > target_quantity:
        reject(
            f"累计回厂 {count} 件，超过应回的 {target_quantity} 件。请核对件数。",
            fields=("arrival_quantity" if arriving else "returned_quantity",),
        )
    if count and "confirmedState" in payload:
        reject("已有到货件数时，状态按到货件数自动推出，不能再选确认状态。", fields=("confirmedState",))
    if count == 0:
        state = _state_before_arrival(before, payload)
    else:
        state = _RETURNED if count == target_quantity else OutsourcingConfirmedState.PARTIALLY_RETURNED.value
    values = {
        "sent": _current(before, payload, "sent"),
        "planned": _current(before, payload, "planned"),
        "returned": last if state == _RETURNED else None,
        "confirmedState": state,
        "returned_quantity": count,
        "last_arrival_at": last,
    }
    if "reason" in payload:
        reason = payload["reason"]
    elif before is not None and any(key in payload and payload[key] != before[key] for key in _CORRECTED_FIELDS):
        reject("改了已登记的内容，请填写更正原因。", fields=("reason",))
    else:
        reason = "外协回厂登记" if arriving else "外协发出登记" if before is None else "外协核实登记"
    last_before = None if before is None else before["last_arrival_at"]
    return ReceiptRecord(
        values,
        payload["arrival_quantity"] if arriving else 0,
        payload["arrival_at"] if arriving else None,
        reason,
        values["sent"] if last_before is None else last_before,
    )
