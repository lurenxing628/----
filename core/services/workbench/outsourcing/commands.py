"""Preview and confirm exact shipment intent using the shared receipt transaction."""

import getpass
from datetime import datetime
from typing import Callable, cast

from core.models.workbench_command import WorkbenchCommandOutcome
from core.models.workbench_outsourcing import reject
from core.models.workbench_outsourcing_input import normalize_input, prepare_values
from core.services.workbench.commands import WorkbenchCommandService

from .projection import values
from .service import WorkbenchOutsourcingService


class WorkbenchOutsourcingCommandService:
    def __init__(self, conn, *, clock: Callable[[], datetime], actor_provider=None, context_factory):
        self.reader = WorkbenchOutsourcingService(conn)
        self.clock = clock
        self.commands = WorkbenchCommandService(conn)
        self.actor_provider = actor_provider or getpass.getuser
        self.context_factory = context_factory

    def now(self):
        return self.clock().replace(microsecond=0)

    def _prepare(self, payload, *, parsed_times, now: datetime, ticket=None, prepared_new_values=None):
        ref = payload.get("outsourcing_ref")
        previous, header = None, None
        if ref is not None:
            header, previous = self.reader.admitted_receipt(ref)
        target = header["target"] if header else payload["target"]
        sources = self.reader.sources.capture(
            [target],
            include_routes=header is None,
            include_memberships=header is None,
        )
        source = sources.load_facts(target)
        memberships = sources.memberships(target["operation_refs"]) if header is None else None
        snapshot = {
            "input": payload,
            "source": source["scoped"],
            "memberships": memberships,
            "header": header,
            "latest_fact_ref": previous["fact_ref"] if previous else None,
        }
        if ticket is not None:
            ticket.confirm(snapshot)
        sources.validate_target_rules(
            target,
            source["supplier"],
            source["operations"],
            new_registration=header is None,
        )
        if header is None and memberships:
            reject(
                "这些工序已经有外协登记了；请打开原来的登记修改，不要重复登记或换组。",
                "constraint_conflict",
                409,
            )
        before = values(previous) if previous else None
        prepared_values = (
            prepared_new_values
            if prepared_new_values is not None
            else prepare_values(before, payload, now, parsed_times=parsed_times)
        )
        after = prepared_values.values
        return {
            "ref": ref,
            "target": target,
            "source": source,
            "previous": previous,
            "before": before,
            "after": after,
            "input": payload,
            "snapshot": snapshot,
            "subject": ref or target["batch_ref"],
            "values": prepared_values,
        }

    def preview(self, payload, *, now: datetime):
        """Read-only preview at ``now``, the request's one clock reading."""
        parsed_times = {}
        normalized = normalize_input(payload, parsed_times=parsed_times)
        with self.reader.read_snapshot():
            prepared = self._prepare(normalized, parsed_times=parsed_times, now=now)
            return {
                "outsourcing_ref": prepared["ref"],
                "target": prepared["source"]["public"],
                "before": prepared["before"],
                "after": prepared["after"],
                "input": normalized,
                "can_confirm": True,
                "write_context": self.context_factory(
                    prepared["subject"], ["confirm"], prepared["snapshot"]
                ),
            }

    def execute(self, payload, *, request_key, admit_context):
        parsed_times = {}
        normalized = normalize_input(payload, parsed_times=parsed_times)
        subject = cast(
            str,
            normalized["outsourcing_ref"]
            if "outsourcing_ref" in normalized
            else cast(dict, normalized["target"])["batch_ref"],
        )

        def admit_ticket():
            now = self.now()
            # 新增登记的纯输入一致性（422 字段定位）不依赖库状态，先于验票拒绝无效输入；
            # 涉及库事实的 memberships 与来源规则均留在锁内事实核票之后。
            prepared_new_values = (
                prepare_values(None, normalized, now, parsed_times=parsed_times)
                if "outsourcing_ref" not in normalized
                else None
            )
            ticket = admit_context(subject, "confirm")
            return ticket, prepared_new_values

        def guard(admitted):
            ticket, prepared_new_values = admitted
            prepared = self._prepare(
                normalized,
                parsed_times=parsed_times,
                now=self.now(),
                ticket=ticket,
                prepared_new_values=prepared_new_values,
            )
            actor = self.actor_provider()
            if type(actor) is not str or not actor.strip() or "\x00" in actor or len(actor) > 200:
                raise RuntimeError("Actual local application operator is required")
            prepared["actor"] = actor.strip()
            return prepared

        def mutate(prepared):
            now = self.now()
            # Revalidate at the actual recording time; never store preview's clock.
            prepared["values"].check_recording_time(now)
            now_text = now.isoformat(timespec="seconds")
            refs = self.reader.repo.append(
                prepared,
                request_key=request_key,
                local_operator=prepared["actor"],
                now=now_text,
            )
            return WorkbenchCommandOutcome(
                "committed",
                {
                    **refs,
                    **prepared["after"],
                    "target": prepared["source"]["public"],
                    "declared_operator": normalized["declared_operator"],
                    "local_operator": prepared["actor"],
                    "reason": normalized["reason"],
                    "confirmed_at": now_text,
                    "refresh_required": True,
                },
            )

        return self.commands.execute(
            request_key=request_key,
            action="outsourcing.confirm",
            context_ref=subject,
            normalized_input=normalized,
            admit_ticket=admit_ticket,
            guard=guard,
            mutate=mutate,
        )
