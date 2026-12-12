"""Persistent draft lifecycle. No publish, actual writes, or latest-base fallback."""

import getpass
from datetime import datetime
from typing import Callable

from core.models.workbench_action_values import StagedWriteSnapshot
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_trial import (
    CHANGE,
    CREATE,
    DISCARD,
    REFRESH,
    SAVE,
    change_input,
    create_input,
    discard_input,
    draft_write_snapshot,
    reference,
    refresh_input,
    reject,
    save_input,
)
from core.services.scheduler.execution.execution_ledger_adapter import ledger_read_snapshot
from core.services.workbench import messages
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.trial_origin import invalid_trial_snapshot
from core.services.workbench.facts.trial_policy import (
    public_source_identity,
    require_scenario_scalar_header,
    stored_admission,
)
from core.services.workbench.facts.trial_scenario_archive import (
    bind_verified_scenario,
    saved_effective_members,
)
from core.shared.refs import new_ref
from data.repositories.workbench_preflight_facts_repo import WorkbenchActiveScopeRepository
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository

from .arrangements import TrialLabels
from .capacity import trial_capacity
from .cascade import plan_edit
from .constraints import build_archived_trial_intervals
from .facts import trial_source_state
from .impacts import (
    impact_color_summary,
    load_trial_impacts,
    persist_trial_impacts,
    project_trial_impact_row,
)
from .occupancy import admission_actuals, closed_out_actuals
from .preparation import (
    apply_changeovers,
    apply_preparation,
    effective_closed_out_unarranged_refs,
    preparation_projection,
    saved_scenario_execution,
    trial_changeovers,
)
from .projection import (
    comparison_from_impacts,
    draft_projection,
    public_scenario_resources,
    scenario_tasks,
)
from .rebase import (
    admit_refresh_scalars,
    issue_subjects,
    prepare_create_draft,
    prepare_refresh_from_scalars,
)
from .scenario_build import (
    encode_prepared_scenario,
    evaluate_scenario_for_adopt,
    load_live_draft,
    prepare_scenario_for_adopt,
    scenario_operation_effort,
)
from .validation import TrialValidator


def _create_head(latest):
    """建稿写票的轻量头：签票时的最新正式计划。确认时先比它，正式计划换了版本就不再重建底稿。"""
    return {"baseline_ref": latest["plan_ref"], "baseline_version": latest["version"]}


def _change_receipt(head, revision, cascaded_successor_count):
    """改稿的回执：草稿、改后修订号、状态与同步顺延的后道数。首发响应、存下的回执与同一操作编号的重放都是这几项标量，
    完整视图由写后读草稿取得。"""
    return {"draft_ref": head["draft_ref"], "revision": revision, "status": head["status"],
            "cascaded_successor_count": cascaded_successor_count}


class WorkbenchTrialService:
    def __init__(self, conn, *, context_factory, context_admitter, clock: Callable[[], datetime],
                 actor_provider=None):
        self.conn = conn
        self.repo = WorkbenchTrialRepository(conn)
        self.context_factory, self.context_admitter = context_factory, context_admitter
        self.clock, self.actor_provider = clock, actor_provider or getpass.getuser

    def _admitted_draft(self, draft):
        """What a new draft stores of ``draft`` (``PreparedDraft``): its admission in stored form, its rows, the
        validation of its one check, its creation time and name."""
        validation = draft.evaluate().validation
        # 草稿行都属于来源批次（TrialOrigin.batches）；归档留下这些批次、基线版本与有报工工序所在的批次。
        live = draft.live
        origin = live["origin"]
        scoped_facts = live["capture"].scoped_archive(
            origin.batches,
            baseline_version=draft.admission["baseline"]["version"],
            extra_batch_ids=(batch["batch_id"] for batch in origin.batches.values()),
            busy_operation_refs=(
                op_ref for op_ref, snap in live["execution"].items() if snap["execution_state"] != "unreported"
            ),
        )
        return (
            stored_admission(draft.admission, scoped_facts),
            draft.rows,
            validation,
            live["evaluated_at"].isoformat(timespec="seconds"),
            draft.name,
        )

    def _commit_new_draft(self, prepared, request_key):
        """建稿与按现场刷新的回执是新草稿写下的标量头（``{"draft_ref", "revision", "status"}``）。"""
        admission, rows, validation, now, draft_name = prepared
        return WorkbenchCommandOutcome(
            "committed",
            self.repo.create(admission, rows, validation, request_key, self.actor_provider(), now, name=draft_name),
        )

    def preview_create(self, value):
        intent = create_input(value)
        with candidate_read_snapshot(self.conn):
            latest = self.repo.latest_official_head()
            with ledger_read_snapshot(self.conn) as ledger:
                draft = prepare_create_draft(self.conn, intent, latest=latest, ledger=ledger, evaluated_at=self.clock())
                evaluation = draft.evaluate()
                context = self.context_factory(
                    next(iter(intent["base"].values())),
                    [CREATE],
                    StagedWriteSnapshot(
                        head_snapshot=_create_head(latest),
                        full_snapshot=draft.write_snapshot(),
                    ),
                )
                return {
                    "base": intent["base"],
                    "base_identity": public_source_identity(draft.admission["source"]),
                    "derivation": draft.admission["derivation"],
                    "scope": intent["scope"],
                    "task_count": len(draft.rows),
                    "validation": evaluation.validation,
                    "issue_subjects": issue_subjects(
                        evaluation.validation["issues"], draft.rows, origin=draft.live["origin"]
                    ),
                    "write_context": context,
                }

    def create(self, value, write_token, request_key):
        intent = create_input(value)
        base_ref = next(iter(intent["base"].values()))

        def guard(ticket):
            ticket.confirm_live()
            # 预检之后正式计划换了版本，旧票在重建底稿之前就过时。
            latest = self.repo.latest_official_head()
            ticket.confirm_head(_create_head(latest))
            with ledger_read_snapshot(self.conn) as ledger:
                draft = prepare_create_draft(self.conn, intent, latest=latest, ledger=ledger, evaluated_at=self.clock())
                ticket.confirm_snapshot(draft.write_snapshot())
                return self._admitted_draft(draft)

        return WorkbenchCommandService(self.conn).execute(
            request_key=request_key,
            action=CREATE,
            context_ref=base_ref,
            normalized_input=intent,
            admit_ticket=lambda: self.context_admitter(write_token, base_ref, CREATE),
            guard=guard,
            mutate=lambda prepared: self._commit_new_draft(prepared, request_key),
        )

    def preview_refresh(self, draft_ref):
        reference(draft_ref)
        with candidate_read_snapshot(self.conn):
            header, latest = admit_refresh_scalars(self.repo, draft_ref)
            with ledger_read_snapshot(self.conn) as ledger:
                draft = prepare_refresh_from_scalars(
                    self.conn, self.repo, header, latest, ledger=ledger, evaluated_at=self.clock()
                )
                evaluation = draft.evaluate()
                baseline = draft.admission["baseline"]
                context = self.context_factory(
                    draft_ref,
                    [REFRESH],
                    StagedWriteSnapshot(
                        head_snapshot=draft_write_snapshot(
                            header, baseline_ref=latest["plan_ref"], baseline_version=latest["version"]
                        ),
                        full_snapshot=draft.write_snapshot(),
                    ),
                )
                return {
                    "draft_ref": draft_ref,
                    "base": draft.admission["input"]["base"],
                    "base_identity": public_source_identity(draft.admission["source"]),
                    "baseline": {"plan_ref": baseline["plan_ref"], "version": baseline["version"]},
                    "derivation": draft.admission["derivation"],
                    "scope": draft.admission["input"]["scope"],
                    "task_count": len(draft.rows),
                    "validation": evaluation.validation,
                    "issue_subjects": issue_subjects(
                        evaluation.validation["issues"], draft.rows, origin=draft.live["origin"]
                    ),
                    "write_context": context,
                }

    def refresh(self, draft_ref, value, write_token, request_key):
        reference(draft_ref)
        intent = refresh_input(value)

        def guard(ticket):
            ticket.confirm_live()
            header, latest = admit_refresh_scalars(self.repo, draft_ref)
            ticket.confirm_head(
                draft_write_snapshot(header, baseline_ref=latest["plan_ref"], baseline_version=latest["version"])
            )
            with ledger_read_snapshot(self.conn) as ledger:
                draft = prepare_refresh_from_scalars(
                    self.conn, self.repo, header, latest, ledger=ledger, evaluated_at=self.clock()
                )
                ticket.confirm_snapshot(draft.write_snapshot())
                return self._admitted_draft(draft)

        return WorkbenchCommandService(self.conn).execute(
            request_key=request_key,
            action=REFRESH,
            context_ref=draft_ref,
            normalized_input=intent,
            admit_ticket=lambda: self.context_admitter(write_token, draft_ref, REFRESH),
            guard=guard,
            mutate=lambda prepared: self._commit_new_draft(prepared, request_key),
        )

    def require_draft_header(self, draft_ref):
        header = self.repo.draft_scalar_header(draft_ref)
        if header is None:
            reject("entity_not_found", "未找到指定草稿，未改查其他草稿或最新计划。", 404)
        return header

    def require_scenario_scalar_header(self, scenario_ref):
        return require_scenario_scalar_header(self.repo, reference(scenario_ref))

    def get(self, draft_ref, *, header, source_state):
        """The draft's projection, read on in the caller's read transaction, where it already read the draft's
        ``header`` (``require_draft_header``) and the trial source state (``trial_source_state``): the one full view of
        a draft, which every write returns only the receipt of."""
        with ledger_read_snapshot(self.conn) as ledger:
            head, rows, live = load_live_draft(
                self.conn,
                self.repo,
                draft_ref,
                header=header,
                ledger=ledger,
                source_state=source_state,
                latest_version=WorkbenchActiveScopeRepository(self.conn).latest_version(),
                evaluated_at=self.clock(),
            )
            result = draft_projection(
                head, rows, TrialValidator(head["admission"], rows, live).evaluate(), live, self.context_factory
            )
            result["change_history"] = self.repo.public_history(draft_ref)
            return result

    def _execute(self, action, ref, intent, token, key, prepare, mutate):
        reference(ref)

        def guard(ticket):
            header = self.require_draft_header(ref)
            if header["status"] != "editing":
                raise WorkbenchCommandRejected("stale_write", messages.STALE)
            ticket.confirm_live()
            latest = self.repo.latest_official_head()
            latest_version = latest["version"]
            ticket.confirm_snapshot(
                draft_write_snapshot(
                    header,
                    baseline_ref=latest["plan_ref"],
                    baseline_version=latest_version,
                )
            )
            with ledger_read_snapshot(self.conn) as ledger:
                head, rows, live = load_live_draft(
                    self.conn,
                    self.repo,
                    ref,
                    header=header,
                    ledger=ledger,
                    source_state=trial_source_state(self.conn),
                    latest_version=latest_version,
                    evaluated_at=self.clock(),
                )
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
            validator = TrialValidator(head["admission"], rows, live)
            plan = plan_edit(validator, rows, intent)
            # 没有改动的行就不写入，也不必再核对一遍。
            if not plan.changed_rows:
                return head, live, plan, None
            return head, live, plan, validator.evaluate_adjusted(plan).validation

        def mutate(prepared):
            head, live, plan, checked = prepared
            if not plan.changed_rows:
                return WorkbenchCommandOutcome("unchanged", _change_receipt(head, head["revision"], 0))
            now = live["evaluated_at"].isoformat(timespec="seconds")
            revision = self.repo.change(head, plan.changed_rows, checked, request_key, self.actor_provider(), now)
            # 改动行首行是被拖行，其后都是同步顺延的后道。
            return WorkbenchCommandOutcome("committed", _change_receipt(head, revision, len(plan.changed_rows) - 1))

        return self._execute(CHANGE, draft_ref, intent.to_command_input(), write_token, request_key, prepare, mutate)

    def save(self, draft_ref, value, write_token, request_key):
        intent = save_input(value)

        def prepare(head, rows, live):
            # 保存只建方案归档（与保存并采用同一组原语），不建完整页面投影；完整视图由写后读方案取得。
            scenario_rows, evaluation = evaluate_scenario_for_adopt(head, rows, live)
            built = encode_prepared_scenario(prepare_scenario_for_adopt(
                head,
                scenario_rows,
                evaluation,
                live,
                operation_effort=scenario_operation_effort(head, scenario_rows, evaluation, live),
                scenario_ref=new_ref(),
                name=intent["name"],
                saved_at=live["evaluated_at"].isoformat(timespec="seconds"),
            ))
            return head, built

        def mutate(prepared):
            head, built = prepared
            saved = built.scenario.saved
            self.repo.save(
                head,
                saved,
                built.encoded,
                built.resources_json,
                request_key,
                self.actor_provider(),
                saved["saved_at"],
            )
            persist_trial_impacts(
                self.conn,
                head["admission"],
                scenario_ref=saved["scenario_ref"],
                classified_rows=built.impact_rows,
            )
            return WorkbenchCommandOutcome(
                "committed", {"draft_ref": head["draft_ref"], "scenario_ref": saved["scenario_ref"], "name": saved["name"]}
            )

        return self._execute(SAVE, draft_ref, intent, write_token, request_key, prepare, mutate)

    def discard(self, draft_ref, value, write_token, request_key):
        intent = discard_input(value)

        def prepare(head, rows, live):
            return (
                head,
                TrialValidator(head["admission"], rows, live).evaluate().validation,
                live["evaluated_at"].isoformat(timespec="seconds"),
            )

        def mutate(prepared):
            head, checked, now = prepared
            self.repo.transition(head, "discarded", checked, now)
            return WorkbenchCommandOutcome(
                "committed",
                {"draft_ref": draft_ref, "status": "discarded", "validation": checked, "history_retained": True},
            )

        return self._execute(DISCARD, draft_ref, intent, write_token, request_key, prepare, mutate)

    def scenario(self, *, header):
        """The saved scenario's projection, read on in the caller's read transaction, where it already read the
        scenario's scalar ``header`` (``require_scenario_scalar_header``)."""
        scenario = bind_verified_scenario(self.repo, header)
        saved, head, projected, saved_resources, origin = (
            scenario.saved,
            scenario.head,
            scenario.rows,
            scenario.resources,
            scenario.origin,
        )
        admission = head["admission"]
        contexts = origin.contexts(projected)
        # 保存时仍有效的行与成员：资源占用、换型与准备工时的当前侧只算它们，与保存那次核对同一范围。
        active_rows, active_refs, effective_refs = saved_effective_members(saved, projected, origin)
        saved_exec = saved_scenario_execution(saved, projected)
        trial_intervals = build_archived_trial_intervals(
            projected, origin, saved=saved, execution=saved_exec, active_refs=active_refs
        )
        # The scenario and its resources were read for this request only; the result is built on them.
        closed_out = closed_out_actuals(origin)
        persisted_impacts = load_trial_impacts(self.conn, admission, scenario_ref=saved["scenario_ref"])
        result = saved
        # 对比汇总按保存时落盘的持久影响账单重建；换型与资源占用的当前侧按保存时仍有效的成员重算：
        # 没有试调行的结案成员实绩照常占用设备，换型的前序还读当前侧没有行的全部准入完工实绩（occupancy.admission_actuals）。
        result["comparison"] = comparison_from_impacts(persisted_impacts)
        result["impacts"] = [project_trial_impact_row(row) for row in persisted_impacts]
        result["impact_summary"] = impact_color_summary(persisted_impacts)
        member_ids = {ref: ctx["operation"]["id"] for ref, ctx in contexts.items()}
        before_efforts = saved_operation_efforts(
            admission["source"]["operation_effort"], known_identities=member_ids, on_corrupt=invalid_trial_snapshot
        )
        saved_efforts = saved_operation_efforts(
            saved["operation_effort"], identities=member_ids, on_corrupt=invalid_trial_snapshot
        )
        labels = TrialLabels.saved(origin, saved_resources)
        result["tasks"] = scenario_tasks(
            saved, projected, origin, trial_intervals=trial_intervals, active_refs=active_refs,
            effective_refs=effective_refs, saved_efforts=saved_efforts, labels=labels,
        )
        apply_changeovers(
            result["comparison"],
            trial_changeovers(
                projected,
                labels,
                arranged_refs=origin.arranged_refs,
                trial_intervals=trial_intervals,
                active_rows=active_rows,
                active_refs=active_refs,
                actuals=admission_actuals(origin, active_refs),
            ),
        )
        result["resources"] = public_scenario_resources(saved_resources)
        pairs, preparation = preparation_projection(
            admission,
            before_efforts,
            saved_efforts,
            current_execution=saved_exec,
            current_evidence={"kind": "scenario", "scenario_ref": saved["scenario_ref"]},
            contexts=contexts,
            effective_refs=effective_refs,
            exit_reasons=origin.exit_reasons,
            closed_out_unarranged_refs=effective_closed_out_unarranged_refs(contexts, effective_refs, saved_exec),
            trial_rows=trial_intervals.rows,
        )
        # 未安排清单与范围是否完整沿用保存时按当时现场核对的结果（含已删除或被替换的原因），只补回各道工时。
        apply_preparation(result["tasks"], result["unplanned_operations"], pairs)
        result["comparison"]["preparation_common"] = preparation
        capacity = trial_capacity(
            origin.calendar_tables,
            source_ref={"kind": "trial_draft", "draft_ref": head["draft_ref"]},
            trial_intervals=trial_intervals,
            active_rows=active_rows,
            closed_out=closed_out,
        )
        result["capacity"] = capacity
        result["time_scope"] = {
            "start": capacity["start"],
            "end": capacity["end"],
            "time_basis": "factory_local",
            "selection": "complete_base",
        }
        result["change_history"] = self.repo.public_history(
            head["draft_ref"], through_revision=header["revision"]
        )
        result.pop("freeze_policy")
        result.pop("unplanned_execution")
        result.pop("continuation_tails")
        return result
