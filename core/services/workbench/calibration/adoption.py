"""Preview, serialized confirmation and durable audit for template-only adoption.

Preview and confirmation read evidence the same way: inside the read slot, stored facts in one read transaction,
then the evidence built after it. Confirmation resolves its ``preview_ref``, verifies target identity and
deterministic evidence digest (excluding ``generated_at``) outside any transaction; the write lock only re-checks
that the preview handle is still live and writes while the database is unchanged since the read
(``WorkbenchCommandService.execute_prefetched``), nothing is read or built again under it. Preview takes no input:
the declared operator and optional reason arrive with the confirmation.
"""

import getpass
import hashlib
from datetime import datetime
from functools import partial
from typing import Callable, ContextManager, Optional

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_calibration_adoption import ADOPT_ACTION, adoption_input, adoption_policy
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_execution_input import public_ref
from core.services.workbench import messages
from core.services.workbench.command_prefetch import composite_stamp
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.source_revisions import CALIBRATION_SOURCE_KEYS
from core.shared.strict_json import canonical_json
from data.repositories.workbench_calibration_adoption_repo import WorkbenchCalibrationAdoptionRepository

from .adoption_evidence import build_evidence, read_evidence_facts
from .adoption_policy import adopt_checked_quota
from .method import public_sample, public_suggestion, public_unit_hours

#: 采用记录里整数微秒的新旧定额键与它们的公开小时键。
_ADOPTION_HOURS = {"old_unit_us": "old_unit_hours", "new_unit_us": "new_unit_hours"}
CALIBRATION_PREVIEW_SCOPE = "calibration.adopt"
_PREVIEW_STALE = "本页数据已过期，还没有采用。请刷新页面后重新预检。"


class WorkbenchCalibrationAdoptionService:
    def __init__(
        self,
        conn,
        *,
        integration_enabled: bool,
        preview_retainer,
        preview_admitter,
        clock: Callable[[], datetime],
        admission: Callable[[], ContextManager],
        actor_provider=None,
    ):
        """admission: the read-budget slot, held while evidence is read and built and never under the write lock."""
        self.conn = conn
        self.integration_enabled = integration_enabled
        self.preview_retainer = preview_retainer
        self.preview_admitter = preview_admitter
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
            evidence, selected_by_ref = build_evidence(facts)
        latest = evidence.snapshot["latest_adoption"]
        latest_ref = None if latest is None else latest["adoption_ref"]
        preview_ref = (
            None
            if evidence.blockers
            else self.preview_retainer(
                CALIBRATION_PREVIEW_SCOPE,
                target_identity=("calibration", template_operation_ref, latest_ref),
                normalized_input=None,
                preview_output_digest=_evidence_digest(evidence),
            )
        )
        policy = adoption_policy(evidence.blockers)
        return {
            "template_operation_ref": template_operation_ref,
            "suggestion": public_suggestion(evidence.suggestion),
            "generated_at": evidence.generated_at,
            "samples": [public_sample(selected_by_ref[ref]) for ref in evidence.suggestion["sample_refs"]],
            "effect_scope": "future_template_use_only",
            "latest_adoption": None if latest is None else public_unit_hours(latest, _ADOPTION_HOURS),
            "validation": {"can_adopt": not evidence.blockers, "issues": evidence.blockers},
            "preview_ref": preview_ref,
            **policy,
        }

    def confirm(self, template_operation_ref, request_key, value):
        public_ref(template_operation_ref)
        preview_ref, intent = adoption_input(value)
        record = self.preview_admitter(CALIBRATION_PREVIEW_SCOPE, preview_ref, stale_message=_PREVIEW_STALE)
        if record.target_identity[:2] != ("calibration", template_operation_ref):
            raise WorkbenchCommandRejected("stale_write", _PREVIEW_STALE)
        self._enabled()

        def prefetch():
            # 读额度内：读事务里只取原始事实并记下读取时的库版本；出了读事务再算依据、编码、核大小，核预检摘要与目标身份。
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
                evidence, _ = build_evidence(facts)
                if ("calibration", template_operation_ref, latest_ref) != record.target_identity or _evidence_digest(
                    evidence
                ) != record.preview_output_digest:
                    raise WorkbenchCommandRejected("stale_write", _PREVIEW_STALE)
            evidence.require_adoptable()
            return evidence, stamp

        def confirm_in_lock(_evidence):
            self.preview_admitter(CALIBRATION_PREVIEW_SCOPE, preview_ref, stale_message=_PREVIEW_STALE)

        def mutate(evidence):
            actor = self.actor_provider()
            if type(actor) is not str or not actor.strip() or len(actor) > 512 or "\x00" in actor:
                raise RuntimeError("The server must supply a valid local application operator.")
            now = self.clock()
            after = adopt_checked_quota(self.repo, evidence.template, evidence.suggestion["suggested_unit_us"])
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
            action=ADOPT_ACTION,
            prefetch=prefetch,
            confirm_in_lock=confirm_in_lock,
            mutate=mutate,
        )


def _latest_adoption_ref(template_operation_ref: str, conn) -> Optional[str]:
    row = WorkbenchCalibrationAdoptionRepository(conn).latest_adoption(template_operation_ref)
    return None if row is None else row["adoption_ref"]


def _evidence_digest(evidence) -> str:
    """确定性依据摘要（基于 ``evidence.snapshot``，严格排除 ``generated_at``）。"""
    return hashlib.sha256(canonical_json(evidence.snapshot).encode("utf-8")).hexdigest()
