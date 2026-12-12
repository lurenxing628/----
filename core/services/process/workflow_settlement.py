"""工艺确认章的唯一结算器：零件的三枚章与它每道工序的两枚章只由这里按零件当前的工艺事实判定并写入。

- 路线章：零件有活跃工序即成立。
- 工序归属章：工序活跃且归属没有问题（``TemplateSourceFacts.issues`` 为空）；工序工时章：工序归属章成立且工时合法
  （``valid_hours``）。已软删工序的两枚章恒为空。
- 零件归属章：路线章成立且每道活跃工序的归属章成立；零件工时章：零件归属章成立且每道活跃工序的工时章成立。

章只在翻转时写：应有而无的盖上本次结算的时刻，应无而有的清掉，有无已经相符的原样保留。所以章上的时刻表示“自该时刻起
资料持续齐全”，不是人工确认的时刻；事实没变的零件再结算一次不写任何一行，也就不推进来源修订。
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Collection, Dict, List, Mapping, Optional, Sequence, Tuple

from data.repositories.part_operation_repo import PartOperationRepository
from data.repositories.part_repo import PartRepository
from data.repositories.workbench_process_query_repo import WorkbenchProcessQueryRepository

from .template_source import TemplateSourceFacts
from .workflow_state import confirmation_stamp, valid_hours

_PART_STAMPS = ("route_confirmed_at", "source_confirmed_at", "hours_confirmed_at")
_OPERATION_STAMPS = ("source_confirmed_at", "hours_confirmed_at")


@dataclass(frozen=True)
class SettledPart:
    """一件零件结算后的确认章，键都是表的列名：``stamps`` 是三枚零件章，可直接交给 ``project_part_workflow``；
    ``operations`` 按工序 id 给出它每道工序（含已软删）的两枚章，可直接交给 ``project_operation_confirmation``；
    ``flipped`` 表示这次结算有没有盖上或清掉其中任何一枚。"""

    stamps: Dict[str, Optional[str]]
    operations: Dict[int, Dict[str, Optional[str]]]
    flipped: bool


def _active_operation_wanted(
    op: Mapping[str, Any], source_facts: TemplateSourceFacts, op_types: Mapping[str, Mapping[str, Any]]
) -> Tuple[bool, bool]:
    """活跃工序两枚章各自应不应有：归属没有问题时应有归属章，归属章应有且工时合法时应有工时章。"""
    op_type = None if op["op_type_id"] is None else op_types[op["op_type_id"]]
    group = source_facts.group_of(op)
    source = not source_facts.issues(
        op,
        type_name=None if op_type is None else op_type["name"],
        category=None if op_type is None else op_type["category"],
        group=group,
    )
    return source, source and valid_hours(op, group)


def _settle(
    row: Mapping[str, Any], columns: Sequence[str], wanted: Sequence[bool], stamp: str
) -> Tuple[Dict[str, Optional[str]], bool]:
    """``row`` 上 ``columns`` 这几枚章按 ``wanted``（逐枚应不应有）结算后的值（键是列名），以及其中有没有翻转：有无已与
    应有相符的原样保留，应有而无的取 ``stamp``，应无而有的清空。"""
    current = {column: row[column] for column in columns}
    settled = {
        column: value if (value is not None) == want else (stamp if want else None)
        for (column, value), want in zip(current.items(), wanted)
    }
    return settled, settled != current


def settle_part_workflows(
    conn: sqlite3.Connection, part_nos: Collection[str], *, now: datetime
) -> Dict[str, SettledPart]:
    """在调用方的写事务里结算 ``part_nos`` 这些零件的确认章，按零件号返回结算结果；不存在的零件号不出现在结果里。

    零件、它们的全部工序（含已软删）与外协段，以及活跃工序与外协段用到的工种、供应商目录各读一次，与零件数无关；
    翻转了的章每张表用一条语句写入，本次盖上的章共用 ``now`` 换算出的同一个时刻（``confirmation_stamp``）。"""
    if not part_nos:
        return {}
    query = WorkbenchProcessQueryRepository(conn)
    parts, operations, groups = query.part_closure(list(part_nos))
    active = [op for op in operations if op["status"] == "active"]
    catalog = query.catalog_rows_by_ids(
        {op["op_type_id"] for op in active if op["op_type_id"] is not None},
        {row["supplier_id"] for row in active + groups if row["supplier_id"] is not None},
    )
    op_types = {row["op_type_id"]: row for row in catalog["OpTypes"]}
    source_facts = TemplateSourceFacts(
        active, groups, catalog["Suppliers"], catalog["WorkbenchSupplierOpTypes"], catalog["WorkbenchSupplierProfiles"]
    )
    stamp = confirmation_stamp(now)
    operations_of: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for op in operations:
        operations_of[op["part_no"]].append(op)
    settled: Dict[str, SettledPart] = {}
    part_writes: Dict[str, Dict[str, Optional[str]]] = {}
    operation_writes: Dict[int, Dict[str, Optional[str]]] = {}
    for part in parts:
        part_no = part["part_no"]
        operation_stamps: Dict[int, Dict[str, Optional[str]]] = {}
        active_wanted: List[Tuple[bool, bool]] = []
        operations_flipped = False
        for op in operations_of[part_no]:
            if op["status"] == "active":
                wanted = _active_operation_wanted(op, source_facts, op_types)
                active_wanted.append(wanted)
            else:
                wanted = (False, False)
            stamps, changed = _settle(op, _OPERATION_STAMPS, wanted, stamp)
            operation_stamps[op["id"]] = stamps
            if changed:
                operation_writes[op["id"]] = stamps
                operations_flipped = True
        route_ready = bool(active_wanted)
        source_ready = route_ready and all(source for source, _hours in active_wanted)
        hours_ready = source_ready and all(hours for _source, hours in active_wanted)
        stamps, changed = _settle(part, _PART_STAMPS, (route_ready, source_ready, hours_ready), stamp)
        if changed:
            part_writes[part_no] = stamps
        settled[part_no] = SettledPart(stamps, operation_stamps, operations_flipped or changed)
    PartRepository(conn).write_confirmations(part_writes)
    PartOperationRepository(conn).write_confirmations(operation_writes)
    return settled
