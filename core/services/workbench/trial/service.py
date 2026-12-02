"""Persistent draft lifecycle. No publish, actual writes, or latest-base fallback."""

import getpass
from datetime import datetime
from typing import Callable

from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_trial import (
    CHANGE,
    CREATE,
    DISCARD,
    SAVE,
    change_input,
    create_input,
    discard_input,
    reference,
    reject,
    save_input,
)
from core.models.workbench_trial_scenario_archive import encode_scenario, encode_scenario_resources
from core.services.scheduler.execution.execution_ledger_adapter import ledger_read_snapshot
from core.services.workbench import messages
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
from core.services.workbench.facts.production_capture import official_baseline
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.trial_origin import TrialOrigin, invalid_trial_snapshot
from core.services.workbench.facts.trial_policy import (
    load_draft,
    load_draft_admission,
    load_scenario_with_resources,
    public_source_identity,
    require_scenario_scalar_header,
)
from core.services.workbench.facts.trial_scenario_archive import bind_scenario_rows, scenario_issue_refs
from core.shared.refs import new_ref
from data.repositories.workbench_preflight_facts_repo import WorkbenchActiveScopeRepository
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository

from .base import prepare_base
from .capacity import active_trial_rows, trial_capacity
from .constraints import build_archived_trial_intervals
from .facts import live_context, saved_capture, stored_trial_scope, trial_source_state
from .preparation import (
    ScenarioLabels,
    apply_changeovers,
    apply_preparation,
    preparation_projection,
    trial_changeovers,
)
from .projection import (
    draft_projection,
    public_scenario_resources,
    scenario_edit_context,
    scenario_resources_snapshot,
    scenario_tasks,
    write_snapshot,
)
from .validation import TrialValidator


class WorkbenchTrialService:
    def __init__(self, conn, *, context_factory, context_admitter, clock: Callable[[], datetime],
                 actor_provider=None):
        self.conn = conn
        self.repo = WorkbenchTrialRepository(conn)
        self.context_factory, self.context_admitter = context_factory, context_admitter
        self.clock, self.actor_provider = clock, actor_provider or getpass.getuser

    def _now(self):
        return self.clock().isoformat(timespec="seconds")

    def _create_snapshot(self, admission, rows, live):
        return {
            "input": admission["input"],
            "revisions": live["revisions"],
            "rows": [(row["source_row_ref"], row["current"]) for row in rows],
        }

    def preview_create(self, value):
        intent = create_input(value)
        with candidate_read_snapshot(self.conn):
            with ledger_read_snapshot(self.conn) as ledger:
                admission, rows, live, resolved_anchors, batch_ready_dates = prepare_base(
                    self.conn, intent, ledger=ledger
                )
                evaluation = TrialValidator(
                    admission,
                    rows,
                    live,
                    resolved_anchors=resolved_anchors,
                    batch_ready_dates=batch_ready_dates,
                ).evaluate_current()
                context = self.context_factory(
                    next(iter(intent["base"].values())),
                    [CREATE],
                    self._create_snapshot(admission, rows, live),
                )
                return {
                    "base": intent["base"],
                    "base_identity": public_source_identity(admission["source"]),
                    "scope": intent["scope"],
                    "task_count": len(rows),
                    "validation": evaluation.validation,
                    "write_context": context,
                }

    def create(self, value, write_token, request_key):
        intent = create_input(value)
        base_ref = next(iter(intent["base"].values()))

        def guard(ticket):
            with ledger_read_snapshot(self.conn) as ledger:
                admission, rows, live, resolved_anchors, batch_ready_dates = prepare_base(
                    self.conn, intent, ledger=ledger
                )
                ticket.confirm(self._create_snapshot(admission, rows, live))
                evaluation = TrialValidator(
                    admission,
                    rows,
                    live,
                    resolved_anchors=resolved_anchors,
                    batch_ready_dates=batch_ready_dates,
                ).evaluate_current()
                # 草稿行都属于来源批次（TrialOrigin.batches）；归档留下这些批次、基线版本与有报工工序所在的批次。
                origin = live["origin"]
                scoped_facts = live["capture"].scoped_archive(
                    origin.batches,
                    baseline_version=admission["baseline"]["version"],
                    extra_batch_ids=[batch["batch_id"] for batch in origin.batches.values()],
                    busy_operation_refs=[
                        op_ref for op_ref, snap in live["execution"].items() if snap["execution_state"] != "unreported"
                    ],
                )
                stored_admission = {**admission, "facts": scoped_facts}
                return stored_admission, rows, live, evaluation

        def mutate(prepared):
            admission, rows, live, evaluation = prepared
            head, stored = self.repo.create(
                admission, rows, evaluation.validation, request_key, self.actor_provider(), self._now()
            )
            return WorkbenchCommandOutcome("committed", self._projection(head, stored, live, evaluation, changes=[]))

        return WorkbenchCommandService(self.conn).execute(
            request_key=request_key,
            action=CREATE,
            context_ref=base_ref,
            normalized_input=intent,
            admit_ticket=lambda: self.context_admitter(write_token, base_ref, CREATE),
            guard=guard,
            mutate=mutate,
        )

    def require_draft_header(self, draft_ref):
        header = self.repo.draft_scalar_header(draft_ref)
        if header is None:
            reject("entity_not_found", "未找到指定草稿，未改查其他草稿或最新计划。", 404)
        return header

    def require_scenario_scalar_header(self, scenario_ref):
        return require_scenario_scalar_header(self.repo, reference(scenario_ref))

    def _loaded(self, ref, *, header, ledger, source_state):
        full_header = {**header, **self.repo.draft_archives(ref)}
        head, rows, source = load_draft(self.repo, full_header)
        origin = TrialOrigin.saved(head["admission"], rows, source)
        capture, facts_unchanged = saved_capture(self.conn, head["admission"], source_state)
        capture.bind_scope(stored_trial_scope(self.conn, origin, WorkbenchActiveScopeRepository(self.conn).latest_version()))
        live = live_context(
            self.conn,
            origin,
            capture,
            ledger=ledger,
            source_state=source_state,
            baseline=official_baseline(capture),
            facts_unchanged=facts_unchanged,
        )
        return head, rows, live

    def _projection(self, head, rows, live, evaluation=None, *, changes=None, scenario_ref=None):
        """``evaluation``: 这份行的同一次核对（``TrialEvaluation``）；不给时现核对。"""
        if evaluation is None:
            evaluation = TrialValidator(head["admission"], rows, live).evaluate_saved()
        result = draft_projection(head, rows, evaluation, live, self.context_factory, scenario_ref=scenario_ref)
        result["change_history"] = self.repo.public_history(head["draft_ref"]) if changes is None else changes
        return result

    def get(self, draft_ref, *, header, source_state):
        """The draft's projection, read on in the caller's read transaction, where it already read the draft's
        ``header`` (``require_draft_header``) and the trial source state (``trial_source_state``)."""
        with ledger_read_snapshot(self.conn) as ledger:
            return self._projection(*self._loaded(draft_ref, header=header, ledger=ledger, source_state=source_state))

    def _execute(self, action, ref, intent, token, key, prepare, mutate):
        reference(ref)

        def guard(ticket):
            header = self.require_draft_header(ref)
            if header["status"] != "editing":
                raise WorkbenchCommandRejected("stale_write", messages.STALE)
            with ledger_read_snapshot(self.conn) as ledger:
                head, rows, live = self._loaded(
                    ref,
                    header=header,
                    ledger=ledger,
                    source_state=trial_source_state(self.conn),
                )
                ticket.confirm(write_snapshot(head, rows, live))
                return prepare(head, rows, live)

        return WorkbenchCommandService(self.conn).execute(
            request_key=key,
            action=action,
            context_ref=ref,
            normalized_input=intent,
            admit_ticket=lambda: self.context_admitter(token, ref, action),
            guard=guard,
            mutate=mutate,
        )

    def change(self, draft_ref, value, write_token, request_key):
        intent = change_input(value)

        def prepare(head, rows, live):
            row = next((item for item in rows if item["task_ref"] == intent.task_ref), None)
            if row is None:
                reject("task_not_in_draft", "这条工序不属于当前试调草稿，没有调整。请回到本草稿重新选择。", 404)
            validator = TrialValidator(head["admission"], rows, live)
            before = row["current"]
            row["current"], plan = validator.adjusted(row, intent)
            return head, rows, live, row, before, validator.evaluate_adjusted(plan)

        def mutate(prepared):
            head, rows, live, row, before, evaluation = prepared
            if before == row["current"]:
                return WorkbenchCommandOutcome(
                    "unchanged",
                    self._projection(head, rows, live, evaluation),
                    history_revision=head["revision"],
                )
            now = self._now()
            checked = evaluation.validation
            revision = self.repo.change(head, row, before, checked, request_key, self.actor_provider(), now)
            current_head = dict(head, revision=revision, validation=checked, updated_at=now)
            return WorkbenchCommandOutcome(
                "committed",
                self._projection(current_head, rows, live, evaluation),
                history_revision=revision,
            )

        return self._execute(CHANGE, draft_ref, intent.to_command_input(), write_token, request_key, prepare, mutate)

    def save(self, draft_ref, value, write_token, request_key):
        intent = save_input(value)

        def prepare(head, rows, live):
            scenario_ref = new_ref()
            evaluation = TrialValidator(head["admission"], rows, live).evaluate_saved()
            snapshot = self._projection(head, rows, live, evaluation, scenario_ref=scenario_ref)
            # The arrangements this save keeps for the source run's hold window: the check's frozen seeds, the same
            # held_arrangements the run admission and trial adoption use. Saving makes every row read-only below, so
            # the rows' edit_context no longer tells which of them were frozen.
            snapshot["frozen_operation_refs"] = sorted(
                row["operation_ref"] for row in rows if row["original"]["operation"]["id"] in evaluation.frozen)
            resources_data = scenario_resources_snapshot(live, snapshot["resources"])
            return head, rows, live, scenario_ref, snapshot, evaluation, resources_data

        def mutate(prepared):
            head, rows, live, scenario_ref, snapshot, evaluation, resources_data = prepared
            snapshot.update(scenario_ref=scenario_ref, name=intent["name"], status="saved", saved_at=self._now())
            # 保存的任务与草稿行同序（tasks_projection），一次配对给出新编号、行映射与场景行。
            active_refs = {row["row_ref"] for row in evaluation.active_rows}
            old_to_new, row_map, scenario_rows, scenario_active = {}, {}, [], []
            for row, task in zip(rows, snapshot["tasks"]):
                task.update(source_row_ref=task["row_ref"], source_task_ref=task["task_ref"], row_ref=new_ref(),
                            task_ref=new_ref(), edit_context=scenario_edit_context())
                old_to_new[task["source_task_ref"]] = task["task_ref"]
                row_map[task["source_row_ref"]] = task["row_ref"]
                scenario_rows.append(dict(row, row_ref=task["row_ref"]))
                if row["row_ref"] in active_refs:
                    scenario_active.append(scenario_rows[-1])
            for task in snapshot["tasks"]:
                task["predecessor_refs"] = [old_to_new[ref] for ref in task["predecessor_refs"]]
                task["issues"] = scenario_issue_refs(task["issues"], old_to_new)
            # 核对结果与草稿投影共用，改成方案编号时另建一份。
            snapshot["validation"] = dict(
                snapshot["validation"], issues=scenario_issue_refs(snapshot["validation"]["issues"], old_to_new)
            )
            intervals = evaluation.trial_intervals
            trial_intervals = {
                "current_occupancy_by_row": {row_map[key]: val for key, val in intervals["current_occupancy_by_row"].items()},
                "original_occupancy_by_row": {row_map[key]: val for key, val in intervals["original_occupancy_by_row"].items()},
                "current_actual_rows": frozenset(row_map[key] for key in intervals["current_actual_rows"]),
                "original_actual_rows": frozenset(row_map[key] for key in intervals["original_actual_rows"]),
            }
            apply_changeovers(
                snapshot["comparison"],
                trial_changeovers(
                    scenario_rows,
                    ScenarioLabels(live["origin"], resources_data),
                    trial_intervals=trial_intervals,
                    active_rows=scenario_active,
                ),
            )
            snapshot["preview_target"] = "/api/workbench/v1/trial/scenarios/" + snapshot["scenario_ref"]
            resources_json, resources_bytes = encode_scenario_resources(resources_data)
            encoded = encode_scenario(snapshot, resources_bytes=resources_bytes)
            self.repo.save(
                head,
                snapshot,
                encoded,
                resources_json,
                request_key,
                self.actor_provider(),
                snapshot["saved_at"],
            )
            return WorkbenchCommandOutcome("committed", snapshot)

        return self._execute(SAVE, draft_ref, intent, write_token, request_key, prepare, mutate)

    def discard(self, draft_ref, value, write_token, request_key):
        intent = discard_input(value)

        def prepare(head, rows, live):
            return head, TrialValidator(head["admission"], rows, live).evaluate_saved().validation

        def mutate(prepared):
            head, checked = prepared
            self.repo.transition(head, "discarded", checked, self._now())
            return WorkbenchCommandOutcome(
                "committed",
                {"draft_ref": draft_ref, "status": "discarded", "validation": checked, "history_retained": True},
            )

        return self._execute(DISCARD, draft_ref, intent, write_token, request_key, prepare, mutate)

    def scenario(self, scenario_ref, *, header):
        """The saved scenario's projection, read on in the caller's read transaction, where it already read the
        scenario's scalar ``header`` (``require_scenario_scalar_header``)."""
        scenario_header, saved, saved_resources = load_scenario_with_resources(
            self.repo, scenario_ref, header=header
        )
        head, rows, source = load_draft_admission(self.repo, saved["draft_ref"])
        admission = head["admission"]
        projected = bind_scenario_rows(saved, rows)
        origin = TrialOrigin.saved(admission, projected, source)
        contexts = origin.contexts(projected)
        trial_intervals = build_archived_trial_intervals(
            projected,
            execution={row["operation_ref"]: task["execution"] for task, row in zip(saved["tasks"], projected)},
        )
        # The scenario and its resources were read for this request only; the result is built on them.
        result = saved
        result["tasks"] = scenario_tasks(saved, projected, trial_intervals=trial_intervals)
        result["resources"] = public_scenario_resources(saved_resources)
        pairs, preparation = preparation_projection(
            admission,
            saved_operation_efforts(admission["source"]["operation_effort"], on_corrupt=invalid_trial_snapshot),
            saved_operation_efforts(saved["operation_effort"], on_corrupt=invalid_trial_snapshot),
            current_evidence={"kind": "scenario", "scenario_ref": saved["scenario_ref"]},
            contexts=contexts,
        )
        # 未安排清单与范围是否完整沿用保存时按当时现场核对的结果（含已删除或被替换的原因），只补回各道工时。
        apply_preparation(result["tasks"], result["unplanned_operations"], pairs)
        result["comparison"]["preparation_common"] = preparation
        # 资源占用与保存时同一范围：保存时核对报出已删除或被替换的行不占资源。
        result["capacity"] = trial_capacity(
            projected,
            origin.calendar_tables,
            source_ref={"kind": "trial_draft", "draft_ref": head["draft_ref"]},
            trial_intervals=trial_intervals,
            active_rows=active_trial_rows(projected, saved["validation"]["issues"]),
        )
        result["change_history"] = self.repo.public_history(
            head["draft_ref"], through_revision=scenario_header["revision"]
        )
        return result
