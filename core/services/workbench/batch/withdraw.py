"""Withdraw one batch from the current official plan: a permanent registration on the latest version, nothing else."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Mapping

from core.models.workbench_batch import object_fields
from core.models.workbench_command import WorkbenchCommandOutcome
from core.models.workbench_outsourcing_input import text
from core.services.workbench.facts.scheduling_preferences import prune_batches
from data.repositories.schedule_version_archive_repo import ScheduleVersionArchiveRepository

from .facts import index_relations, require_withdrawable
from .scope import BatchFactScope

_INPUT_FIELDS = ("declared_operator", "reason")


def normalize_withdraw_input(payload) -> Dict[str, str]:
    """撤出要填经办人与撤出原因，两项与外协登记同一准入。"""
    object_fields(payload, _INPUT_FIELDS, _INPUT_FIELDS)
    return {
        "declared_operator": text(payload["declared_operator"], "declared_operator", "经办人", 200),
        "reason": text(payload["reason"], "reason", "撤出原因"),
    }


@dataclass(frozen=True)
class LocatedWithdrawal:
    """写锁内过了撤出门的一批：``version`` 是它所在的当前正式版，``batch_revision`` 是当前批次修订号。"""

    ref: str
    batch_id: str
    version: int
    batch_revision: int


def locate_withdrawal(scope: BatchFactScope, ref: str) -> LocatedWithdrawal:
    """在命令写锁内按单批事实过撤出门（层 ②），先于双基线核对；拒绝原因与能力投影同取一张文案表。"""
    identity, batch = scope.batch_with_identity(ref)
    relations = index_relations(scope.load())[batch["batch_id"]]
    require_withdrawable(relations)
    return LocatedWithdrawal(ref, batch["batch_id"], relations["plan_membership"]["version"], identity.revision)


class WorkbenchBatchWithdrawService:
    def __init__(self, conn, *, clock: Callable[[], datetime], actor_provider: Callable[[], str]):
        """``clock`` 是应用墙钟，``actor_provider`` 给本机操作者；都由路由注入。"""
        self.conn = conn
        self.archive = ScheduleVersionArchiveRepository(conn)
        self.clock = clock
        self.actor_provider = actor_provider

    def apply(
        self, located: LocatedWithdrawal, payload: Mapping[str, Any], *, request_key: str
    ) -> WorkbenchCommandOutcome:
        """在当前正式版登记撤出这一批；``request_key`` 是本命令回执的请求键。撤出最后一批也只写这条登记，版本归档与
        活表都不动。"""
        withdrawn_at = self.clock().isoformat(timespec="seconds")
        self.archive.record_withdrawal(
            version=located.version,
            batch_ref=located.ref,
            batch_id=located.batch_id,
            withdrawn_at=withdrawn_at,
            local_operator=self.actor_provider(),
            declared_operator=payload["declared_operator"],
            reason=payload["reason"],
            request_key=request_key,
        )
        prune_batches(self.conn, (located.ref,))
        return WorkbenchCommandOutcome(
            "committed",
            {
                "entity_ref": located.ref,
                "business_code": located.batch_id,
                "version": located.version,
                "withdrawn_at": withdrawn_at,
            },
        )
