"""批次在当前正式计划里的成员状态：这一版批次头里有没有它、有没有登记撤出。不读排程行。"""

from __future__ import annotations

import json
from typing import Collection, Dict, NamedTuple, Optional

from .base_repo import BaseRepository
from .schedule_version_archive_repo import ACTIVE_CHASSIS_BATCH_IDS_SQL, LIVE_VERSION_BATCH_IDS_SQL


class PlanMemberships(NamedTuple):
    """批次在当前正式计划（``ScheduleHistory`` 最大版本 ``version``，还没有正式版时为 None）里的状态：``states`` 只列这一版
    批次头里身份仍有效的批次，没在这一版登记撤出为 ``in_plan``、已登记撤出为 ``withdrawn``；不在其中的批次都是
    ``not_in_plan``（从未排过、只在旧版里、旧版整批待料而这一版不含）。"""

    version: Optional[int]
    states: Dict[str, str]


def _plan_membership_sql(narrow: str) -> str:
    """这一版批次头里身份仍有效的批次（``LIVE_VERSION_BATCH_IDS_SQL``）各自是否仍在在用底盘
    （``ACTIVE_CHASSIS_BATCH_IDS_SQL``，即没在这一版登记撤出）；``narrow`` 接在批次头条件后收窄批次号。参数：底盘版本、
    批次头版本，``narrow`` 自带的参数在后。"""
    return (
        f"SELECT l.entity_key AS batch_id, l.entity_key IN ({ACTIVE_CHASSIS_BATCH_IDS_SQL}) AS in_plan"
        f" FROM ({LIVE_VERSION_BATCH_IDS_SQL}= ?{narrow}) l"
    )


_ALL_PLAN_MEMBERSHIPS_SQL = _plan_membership_sql("")
_SCOPED_PLAN_MEMBERSHIPS_SQL = _plan_membership_sql(" AND r.entity_key IN (SELECT value FROM json_each(?))")


class WorkbenchBatchMembershipRepository(BaseRepository):
    def plan_memberships(self, batch_ids: Optional[Collection[str]] = None) -> PlanMemberships:
        """批次在当前正式计划里的状态（``PlanMemberships``）：给了 ``batch_ids`` 只看这些批次（空集合不再读批次头），
        不给就看这一版全部批次。不读排程行。"""
        version = self.fetchvalue('SELECT MAX(version) FROM "ScheduleHistory"')
        if version is None or (batch_ids is not None and not batch_ids):
            return PlanMemberships(version, {})
        if batch_ids is None:
            rows = self.fetchall(_ALL_PLAN_MEMBERSHIPS_SQL, (version, version))
        else:
            rows = self.fetchall(_SCOPED_PLAN_MEMBERSHIPS_SQL, (version, version, json.dumps(list(batch_ids))))
        return PlanMemberships(
            version, {row["batch_id"]: "in_plan" if row["in_plan"] else "withdrawn" for row in rows}
        )
