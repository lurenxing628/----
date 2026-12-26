"""Preview, serialized confirmation and durable receipt for template-only adoption.

Preview and confirmation read evidence the same way: inside the read slot, stored facts in one read transaction,
then the evidence built after it. Confirmation checks its write token against that evidence's canonical text and
its adoptability outside any transaction; the write lock only re-checks the token is live and writes while the
database is unchanged since the read (``WorkbenchCommandService.execute_prefetched``), nothing is read or built
again under it. Preview takes no input: the write token binds the evidence alone, and the declared operator and
optional reason arrive with the confirmation.
"""

import getpass
from datetime import datetime
from functools import partial
from typing import Callable, ContextManager, Optional

from core.infrastructure.transaction import TransactionManager
from core.models.content import content_text
from core.models.workbench_calibration_adoption import ADOPT_ACTION, adoption_input, closed_context
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_execution_input import public_ref
from core.services.workbench import messages
from core.services.workbench.command_prefetch import composite_stamp
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.source_revisions import CALIBRATION_SOURCE_KEYS
from data.repositories.workbench_calibration_adoption_repo import WorkbenchCalibrationAdoptionRepository

from .adoption_evidence import build_evidence, read_evidence_facts
from .adoption_policy import adopt_checked_quota
from .method import public_sample, public_suggestion, public_unit_hours

#: 采用记录里整数微秒的新旧定额键与它们的公开小时键。
_ADOPTION_HOURS = {"old_unit_us": "old_unit_hours", "new_unit_us": "new_unit_hours"}


class WorkbenchCalibrationAdoptionService:
    def __init__(
        self,
        conn,
        *,
        integration_enabled: bool,
        context_factory,
        context_admitter,
        clock: Callable[[], datetime],
        admission: Callable[[], ContextManager],
        actor_provider=None,
    ):
        """admission: the read-budget slot, held while evidence is read and built and never under the write lock."""
        self.conn = conn
        self.integration_enabled = integration_enabled
        self.context_factory = context_factory
        self.context_admitter = context_admitter
        self.clock = clock
        self.admission = admission
        self.actor_provider = actor_provider or getpass.getuser
        self.repo = WorkbenchCalibrationAdoptionRepository(conn)
        self.commands = WorkbenchCommandService(conn)

    def _enabled(self):
        if not self.integration_enabled:
            raise WorkbenchCommandRejected("calibration_adoption_not_connected", messages.UNAVAILABLE, 503)

    def _outer(self):
        if self.conn.in_transaction:
            raise RuntimeError("Calibration adoption must own the outer transaction.")

    def preview(self, template_operation_ref):
        self._outer()
        public_ref(template_operation_ref)
        self._enabled()
        with self.admission():
            with TransactionManager(self.conn).transaction():
                facts = read_evidence_facts(self.conn, self.repo, template_operation_ref, self.clock)
            evidence = build_evidence(facts)
        context = (
            closed_context(evidence.blockers)
            if evidence.blockers
            else self.context_factory(template_operation_ref, [ADOPT_ACTION], _binding(evidence))
        )
        latest = evidence.snapshot["latest_adoption"]
        return {
            "template_operation_ref": template_operation_ref,
            "suggestion": public_suggestion(evidence.suggestion),
            "generated_at": evidence.generated_at,
            "samples": [public_sample(sample) for sample in evidence.samples],
            "effect_scope": "future_template_use_only",
            "latest_adoption": None if latest is None else public_unit_hours(latest, _ADOPTION_HOURS),
            "validation": {"can_adopt": not evidence.blockers, "issues": evidence.blockers},
            "write_context": context,
        }

    def confirm(self, template_operation_ref, write_token, request_key, value):
        public_ref(template_operation_ref)
        intent = adoption_input(value)
        command = {
            "request_key": request_key,
            "action": ADOPT_ACTION,
            "context_ref": template_operation_ref,
            "normalized_input": intent,
        }

        def admit_ticket():
            ticket = self.context_admitter(write_token, template_operation_ref, ADOPT_ACTION)
            self._enabled()
            return ticket

        def prefetch(ticket):
            # 读额度内：读事务里只取原始事实并记下读取时的库版本；出了读事务再算依据、编码、核大小，核写票绑定的依据文本。
            with self.admission():
                with TransactionManager(self.conn).transaction():
                    facts = read_evidence_facts(self.conn, self.repo, template_operation_ref, self.clock)
                    latest_ref = None if facts.latest_adoption is None else facts.latest_adoption["adoption_ref"]
                    stamp = composite_stamp(
                        self.conn,
                        CALIBRATION_SOURCE_KEYS,
                        extra_value=latest_ref,
                        read_extra=partial(_latest_adoption_ref, template_operation_ref),
                    )
                evidence = build_evidence(facts)
                ticket.confirm(_binding(evidence))
            evidence.require_adoptable()
            return evidence, stamp

        def mutate(evidence):
            actor = self.actor_provider()
            if type(actor) is not str or not actor.strip() or len(actor) > 512 or "\x00" in actor:
                raise RuntimeError("The server must supply a valid local application operator.")
            now = self.clock()
            after = adopt_checked_quota(self.repo, evidence.template, evidence.suggestion["suggested_unit_us"], now=now)
            # 采用时间是写入这一刻；依据生成时间（evidence.generated_at）另记，两者格式一致、精确到秒。
            audit = self.repo.append(
                evidence,
                after,
                intent,
                request_key=request_key,
                actor=actor,
                adopted_at=now.isoformat(timespec="seconds"),
            )
            return WorkbenchCommandOutcome(
                "committed",
                {
                    **public_unit_hours(audit, _ADOPTION_HOURS),
                    "sample_refs": evidence.suggestion["sample_refs"],
                    "sample_revisions": evidence.suggestion["sample_revisions"],
                    "effect_scope": "future_template_use_only",
                },
            )

        return self.commands.execute_prefetched(
            **command,
            admit_ticket=admit_ticket,
            prefetch=prefetch,
            confirm_in_lock=lambda ticket: ticket.confirm_live(),
            mutate=mutate,
        )


def _latest_adoption_ref(template_operation_ref: str, conn) -> Optional[str]:
    row = WorkbenchCalibrationAdoptionRepository(conn).latest_adoption(template_operation_ref)
    return None if row is None else row["adoption_ref"]


def _binding(evidence):
    """写入凭据绑定的依据快照规范文本。"""
    return content_text(evidence.snapshot)
