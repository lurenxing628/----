"""Preview, serialized confirmation and durable receipt for template-only adoption.

Preview and confirmation read evidence the same way: inside the read slot, stored facts in one read transaction,
then the evidence built after it. Confirmation reuses that evidence, and the canonical text its write token binds,
under the write lock only while the database is unchanged since the read; otherwise the shared prefetch protocol
reads again, the last time under the lock. Preview takes no input: the write token binds the evidence alone, and the
declared operator and optional reason arrive with the confirmation.
"""

import getpass
from datetime import datetime
from typing import Callable, ContextManager

from core.infrastructure.transaction import TransactionManager
from core.models.content import content_text
from core.models.workbench_calibration_adoption import ADOPT_ACTION, adoption_input, closed_context
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_execution_input import public_ref
from core.services.workbench import messages
from core.services.workbench.command_prefetch import write_stamp
from core.services.workbench.commands import WorkbenchCommandService
from data.repositories.workbench_calibration_adoption_repo import WorkbenchCalibrationAdoptionRepository

from .adoption_evidence import build_evidence, read_evidence_facts
from .adoption_policy import adopt_checked_quota


class WorkbenchCalibrationAdoptionService:
    def __init__(self, conn, *, integration_enabled: bool, context_factory, context_admitter,
                 clock: Callable[[], datetime], admission: Callable[[], ContextManager], actor_provider=None):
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

    def _prefetch(self, template_operation_ref):
        """读额度内：读事务里只取原始事实并记下读取时的库版本；出了读事务再算依据、编码、核大小，并备好凭据绑定的文本。"""
        with self.admission():
            with TransactionManager(self.conn).transaction():
                facts = read_evidence_facts(self.conn, self.repo, template_operation_ref, self.clock)
                stamp = write_stamp(self.conn)
            evidence = build_evidence(facts)
            return (evidence, _binding(evidence)), stamp

    def preview(self, template_operation_ref):
        self._outer()
        public_ref(template_operation_ref)
        self._enabled()
        with self.admission():
            with TransactionManager(self.conn).transaction():
                facts = read_evidence_facts(self.conn, self.repo, template_operation_ref, self.clock)
            evidence = build_evidence(facts)
        context = (closed_context(evidence.blockers) if evidence.blockers else
                   self.context_factory(template_operation_ref, [ADOPT_ACTION], _binding(evidence)))
        return {"template_operation_ref": template_operation_ref, "suggestion": evidence.suggestion,
                "generated_at": evidence.generated_at, "samples": evidence.samples,
                "effect_scope": "future_template_use_only", "latest_adoption": evidence.snapshot["latest_adoption"],
                "validation": {"can_adopt": not evidence.blockers, "issues": evidence.blockers}, "write_context": context}

    def confirm(self, template_operation_ref, write_token, request_key, value):
        public_ref(template_operation_ref)
        intent = adoption_input(value)
        command = {"request_key": request_key, "action": ADOPT_ACTION, "context_ref": template_operation_ref,
                   "normalized_input": intent}

        def admit_ticket():
            ticket = self.context_admitter(write_token, template_operation_ref, ADOPT_ACTION)
            self._enabled()
            return ticket

        def prefetch(_ticket):
            return self._prefetch(template_operation_ref)

        def recompute():
            evidence = build_evidence(read_evidence_facts(self.conn, self.repo, template_operation_ref, self.clock))
            return evidence, _binding(evidence)

        def guard(prefetched, ticket):
            # 写锁里库没变就沿用锁外算好的依据和绑定文本；凭据核对和可采用判断照旧在写锁里做。
            evidence, binding = prefetched.current(recompute)
            ticket.confirm(binding)
            evidence.require_adoptable()
            return evidence

        def mutate(evidence):
            actor = self.actor_provider()
            if type(actor) is not str or not actor.strip() or len(actor) > 512 or "\x00" in actor:
                raise RuntimeError("The server must supply a valid local application operator.")
            now = self.clock()
            after = adopt_checked_quota(
                self.repo, evidence.template, evidence.suggestion["suggested_unit_hours"], now=now
            )
            # 采用时间是写入这一刻；依据生成时间（evidence.generated_at）另记，两者格式一致、精确到秒。
            audit = self.repo.append(evidence, after, intent, request_key=request_key, actor=actor,
                                     adopted_at=now.isoformat(timespec="seconds"))
            return WorkbenchCommandOutcome("committed", {**audit,
                "sample_refs": evidence.suggestion["sample_refs"], "sample_revisions": evidence.suggestion["sample_revisions"],
                "effect_scope": "future_template_use_only"})

        return self.commands.execute_prefetched(
            **command,
            admit_ticket=admit_ticket,
            prefetch=prefetch,
            guard=guard,
            mutate=mutate,
        )


def _binding(evidence):
    """写入凭据绑定的依据快照规范文本：在写锁外算好，锁内核对凭据只对这段文本求摘要，不再序列化整棵快照。"""
    return content_text(evidence.snapshot)
