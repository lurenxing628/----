"""Persistent draft lifecycle. No publish, actual writes, or latest-base fallback.

Every draft write reads its facts in one short read transaction, its live facts one managed read sealed as it ends
(``LivePreflightFacts.open``, Phase 1), checks and prepares the write with no transaction open (Phase 2) and only writes under the write lock (``WorkbenchCommandService.execute_prefetched``).
Every read projects what its read transaction read after that transaction ends; a read-only entry whose computation's
late read at that stamp finds the database moved reads and computes once more (``run_with_stamp_retry``)."""

import getpass
from dataclasses import replace
from datetime import datetime
from functools import partial
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from core.models.workbench_command import SHAPE_REJECTED, WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_trial import (
    CHANGE,
    CREATE,
    DISCARD,
    REFRESH,
    SAVE,
    change_input,
    create_input,
    reference,
    reject,
    save_input,
)
from core.services.workbench import messages
from core.services.workbench.command_prefetch import run_with_stamp_retry
from core.services.workbench.commands import WorkbenchCommandService
from core.services.workbench.facts.production_capture import ArchiveTargets
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.trial_policy import (
    public_source_identity,
    require_scenario_scalar_header,
    stored_admission,
)
from core.services.workbench.facts.trial_scenario_archive import bind_verified_scenario
from core.shared.key_sets import keys_conform
from core.shared.refs import new_ref
from data.repositories.workbench_preflight_facts_repo import WorkbenchActiveScopeRepository
from data.repositories.workbench_trial_repo import (
    ChangeRow,
    EncodedDraft,
    WorkbenchTrialRepository,
    encode_change,
    encode_draft,
    public_change_history,
)

from .arrangements import trial_resource_codes
from .evaluate import plan_edit
from .facts import materialize_trial_checks, open_new_draft_facts, project_live, trial_source_state
from .impacts import load_trial_impacts
from .projection import draft_projection
from .rebase import (
    LoadedBase,
    PreparedDraft,
    admit_refresh_scalars,
    issue_subjects,
    load_create_base,
    load_refresh_base,
    prepare_draft,
)
from .scenario_build import (
    ScenarioWrite,
    encode_prepared_scenario,
    evaluate_scenario_for_adopt,
    load_live_draft,
    prepare_scenario_for_adopt,
    scenario_operation_effort,
    scenario_write,
    write_scenario,
)
from .scenario_view import LoadedScenario
from .validation import TrialValidator

_PREVIEW_STALE = "本页数据已过期，本次操作未生效。请刷新页面后重试。"


def _noop_confirm(_prepared: Any) -> None:
    return None


def _admit_optional_draft_name(raw: Any) -> str:
    if type(raw) is not str or "\x00" in raw:
        reject("invalid_input", "试调草稿名称请填 1 至 120 个字或留空。", 400)
    trimmed = raw.strip()
    if len(trimmed) > 120:
        reject("invalid_input", "试调草稿名称最多 120 个字。", 400)
    return trimmed


def _admit_positive_int(raw: Any) -> int:
    if type(raw) is not int or raw < 1:
        reject("invalid_input", SHAPE_REJECTED, 400)
    return raw


def _extract_draft_edit_baselines(value: Any) -> Tuple[int, Optional[int], Dict[str, Any]]:
    if type(value) is not dict or "expected_draft_revision" not in value or "expected_plan_version" not in value:
        reject("invalid_input", SHAPE_REJECTED, 400)
    expected_draft_revision = _admit_positive_int(value["expected_draft_revision"])
    raw_plan_version = value["expected_plan_version"]
    expected_plan_version: Optional[int] = None if raw_plan_version is None else _admit_positive_int(raw_plan_version)
    rest = {key: val for key, val in value.items() if key not in ("expected_draft_revision", "expected_plan_version")}
    return expected_draft_revision, expected_plan_version, rest


def _change_receipt(head, revision, cascaded_successor_count):
    """改稿的回执：草稿、改后修订号、状态与同步顺延的后道数。完整视图由写后读草稿取得。"""
    return {
        "draft_ref": head["draft_ref"],
        "revision": revision,
        "status": head["status"],
        "cascaded_successor_count": cascaded_successor_count,
    }


def _archive_targets(base: LoadedBase) -> ArchiveTargets:
    """A new draft's run archive targets, read in its managed live read (``LivePreflightFacts.open``) before that read
    seals: everything its run archive keeps, settled and read here (``prepare_scoped_archive``)."""
    live = base.live
    capture = live["capture"]
    origin = live["origin"]
    operations = live["execution_operations"]
    # 草稿行都属于来源批次（TrialOrigin.batches）；归档留下这些批次、基线版本与有报工工序所在的批次（取台账工序行）。
    return capture.prepare_scoped_archive(
        tuple(origin.batches),
        baseline_version=base.admission["baseline"]["version"],
        extra_batch_ids=tuple(batch["batch_id"] for batch in origin.batches.values()),
        busy_operations={
            op_ref: operations[op_ref]["batch_id"]
            for op_ref, snap in live["execution"].items()
            if snap["execution_state"] != "unreported"
        },
    )


class LoadedDraft(NamedTuple):
    """An admitted draft's head, rows and sealed live read (``read_live_context``, one ``LivePreflightFacts.open``),
    its stored changes, and its machine/operator business-code map resolved in the read snapshot."""

    head: Dict[str, Any]
    rows: List[Dict[str, Any]]
    read: Dict[str, Any]
    change_rows: List[ChangeRow]
    resource_codes: Dict[str, str]


class WorkbenchTrialService:
    def __init__(
        self,
        conn,
        *,
        preview_retainer=None,
        preview_admitter=None,
        clock: Callable[[], datetime],
        actor_provider=None,
    ):
        self.conn = conn
        self.commands = WorkbenchCommandService(conn)
        self.repo = WorkbenchTrialRepository(conn)
        self.active_scope = WorkbenchActiveScopeRepository(conn)
        self.preview_retainer, self.preview_admitter = preview_retainer, preview_admitter
        self.clock, self.actor_provider = clock, actor_provider or getpass.getuser

    def _execute(self, action, *, prefetch, mutate):
        """One draft write: ``prefetch()`` returns ``(prepared, write stamp)`` with no transaction open and
        ``mutate(prepared)`` only writes under the write lock."""
        return self.commands.execute_prefetched(
            action=action,
            prefetch=prefetch,
            confirm_in_lock=_noop_confirm,
            mutate=mutate,
        )

    def _new_draft(self, draft: PreparedDraft, targets: ArchiveTargets, *, expected_digest: Optional[str]):
        """Verify the deterministic preview digest (when bound to a preview), then encode what a new draft stores: its
        admission in stored form with its run archive, its rows, its creation time and name. Returns it with the write
        stamp of the read transaction it was read in."""
        evaluation = draft.evaluate()
        if expected_digest is not None and draft.preview_digest(evaluation) != expected_digest:
            raise WorkbenchCommandRejected("stale_write", _PREVIEW_STALE)
        live = draft.live
        encoded = encode_draft(
            stored_admission(draft.admission, live["capture"].scoped_archive(targets)),
            draft.rows,
            name=draft.name,
            created_at=live["evaluated_at"].isoformat(timespec="seconds"),
        )
        return encoded, live["preflight_facts"].stamp

    def _write_new_draft(self, request_key, draft: EncodedDraft):
        """建稿与按现场刷新的回执是新草稿写下的标量头（``{"draft_ref", "revision", "status"}``）。"""
        return WorkbenchCommandOutcome("committed", self.repo.create(draft, request_key, self.actor_provider()))

    def preview_create(self, value):
        intent = create_input(value)

        def check_once():
            with candidate_read_snapshot(self.conn):
                latest = self.active_scope.latest_official_head()
                with open_new_draft_facts(self.conn) as facts:
                    base = load_create_base(facts, intent, latest=latest, evaluated_at=self.clock())
                    materialize_trial_checks(facts.capture, base.rows)
            draft = prepare_draft(base)
            return latest, draft, draft.evaluate()

        latest, draft, evaluation = run_with_stamp_retry(check_once)
        base_kind, base_ref = next(iter(intent["base"].items()))
        preview_ref = (
            self.preview_retainer(
                CREATE,
                target_identity=("trial_create", base_kind, base_ref, latest["plan_ref"], latest["version"]),
                normalized_input={"base": intent["base"], "scope": intent["scope"]},
                preview_output_digest=draft.preview_digest(evaluation),
            )
            if self.preview_retainer is not None
            else None
        )
        return {
            "base": intent["base"],
            "base_identity": public_source_identity(draft.admission["source"]),
            "derivation": draft.admission["derivation"],
            "scope": intent["scope"],
            "task_count": len(draft.rows),
            "validation": evaluation.validation,
            "issue_subjects": issue_subjects(evaluation.validation["issues"], draft.rows, origin=draft.live["origin"]),
            "preview_ref": preview_ref,
            "capabilities": {CREATE: True},
            "blocked_reasons": [],
        }

    def create(self, value, request_key):
        expected_baseline: Optional[Tuple[Any, Any]] = None
        expected_digest: Optional[str] = None
        if self.preview_admitter is not None:
            if not keys_conform(value, ("preview_ref",), ("name",)):
                reject("invalid_input", SHAPE_REJECTED, 400)
            record = self.preview_admitter(CREATE, value["preview_ref"], stale_message=_PREVIEW_STALE)
            if (
                type(record.target_identity) is not tuple
                or len(record.target_identity) != 5
                or record.target_identity[0] != "trial_create"
            ):
                raise WorkbenchCommandRejected("stale_write", _PREVIEW_STALE)
            expected_baseline = (record.target_identity[3], record.target_identity[4])
            expected_digest = record.preview_output_digest
            merged = {**record.normalized_input, **({"name": value["name"]} if "name" in value else {})}
            intent = create_input(merged)
        else:
            intent = create_input(value)

        def prefetch():
            with candidate_read_snapshot(self.conn):
                # 预检之后正式计划换了版本，旧预检在重建底稿之前就过时。
                latest = self.active_scope.latest_official_head()
                if expected_baseline is not None and (latest["plan_ref"], latest["version"]) != expected_baseline:
                    raise WorkbenchCommandRejected("stale_write", _PREVIEW_STALE)
                with open_new_draft_facts(self.conn) as facts:
                    base = load_create_base(facts, intent, latest=latest, evaluated_at=self.clock())
                    targets = _archive_targets(base)
                    materialize_trial_checks(facts.capture, base.rows)
            return self._new_draft(prepare_draft(base), targets, expected_digest=expected_digest)

        return self._execute(
            CREATE,
            prefetch=prefetch,
            mutate=partial(self._write_new_draft, request_key),
        )

    def preview_refresh(self, draft_ref):
        reference(draft_ref)

        def check_once():
            with candidate_read_snapshot(self.conn):
                header, latest = admit_refresh_scalars(self.repo, self.active_scope, draft_ref)
                with open_new_draft_facts(self.conn) as facts:
                    base = load_refresh_base(facts, self.repo, header, latest, evaluated_at=self.clock())
                    materialize_trial_checks(facts.capture, base.rows)
            draft = prepare_draft(base)
            return header, latest, draft, draft.evaluate()

        header, latest, draft, evaluation = run_with_stamp_retry(check_once)
        baseline = draft.admission["baseline"]
        preview_ref = (
            self.preview_retainer(
                REFRESH,
                target_identity=("trial_draft", draft_ref, header["revision"], latest["plan_ref"], latest["version"]),
                normalized_input={"draft_ref": draft_ref, "revision": header["revision"], "status": header["status"]},
                preview_output_digest=draft.preview_digest(evaluation),
            )
            if self.preview_retainer is not None
            else None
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
            "issue_subjects": issue_subjects(evaluation.validation["issues"], draft.rows, origin=draft.live["origin"]),
            "preview_ref": preview_ref,
            "capabilities": {REFRESH: True},
            "blocked_reasons": [],
        }

    def refresh(self, draft_ref, value, request_key):
        reference(draft_ref)
        expected_revision: Optional[int] = None
        expected_status: Optional[str] = None
        expected_baseline: Optional[Tuple[Any, Any]] = None
        expected_digest: Optional[str] = None
        if self.preview_admitter is not None:
            if not keys_conform(value, ("preview_ref",), ("name",)):
                reject("invalid_input", SHAPE_REJECTED, 400)
            record = self.preview_admitter(REFRESH, value["preview_ref"], stale_message=_PREVIEW_STALE)
            if (
                type(record.target_identity) is not tuple
                or len(record.target_identity) != 5
                or record.target_identity[:2] != ("trial_draft", draft_ref)
            ):
                raise WorkbenchCommandRejected("stale_write", _PREVIEW_STALE)
            expected_revision = record.target_identity[2]
            expected_status = record.normalized_input["status"]
            expected_baseline = (record.target_identity[3], record.target_identity[4])
            expected_digest = record.preview_output_digest
        elif not keys_conform(value, (), ("name",)):
            reject("invalid_input", SHAPE_REJECTED, 400)
        custom_name = _admit_optional_draft_name(value["name"]) if "name" in value else None

        def prefetch():
            with candidate_read_snapshot(self.conn):
                header, latest = admit_refresh_scalars(self.repo, self.active_scope, draft_ref)
                if expected_revision is not None and (
                    header["revision"] != expected_revision
                    or header["status"] != expected_status
                    or (latest["plan_ref"], latest["version"]) != expected_baseline
                ):
                    raise WorkbenchCommandRejected("stale_write", _PREVIEW_STALE)
                with open_new_draft_facts(self.conn) as facts:
                    base = load_refresh_base(facts, self.repo, header, latest, evaluated_at=self.clock())
                    targets = _archive_targets(base)
                    materialize_trial_checks(facts.capture, base.rows)
            if custom_name is not None:
                base = replace(base, name=custom_name)
            return self._new_draft(prepare_draft(base), targets, expected_digest=expected_digest)

        return self._execute(
            REFRESH,
            prefetch=prefetch,
            mutate=partial(self._write_new_draft, request_key),
        )

    def require_draft_header(self, draft_ref):
        header = self.repo.draft_scalar_header(draft_ref)
        if header is None:
            reject("entity_not_found", "未找到该试调草稿，请刷新列表后重新选择。", 404)
        return header

    def require_scenario_scalar_header(self, scenario_ref):
        return require_scenario_scalar_header(self.repo, reference(scenario_ref))

    def load_draft(self, draft_ref, *, header, source_state) -> LoadedDraft:
        """Read the draft on in the caller's read transaction, where it already read the draft's ``header``
        (``require_draft_header``) and the trial source state (``trial_source_state``), its live read one sealed managed
        read (``load_live_draft``); the draft's one full view (``draft``), which every write returns only the receipt
        of, is built after it ends."""
        head, rows, read = load_live_draft(
            self.conn,
            self.repo,
            draft_ref,
            header=header,
            source_state=source_state,
            latest=self.active_scope.latest_official_head(),
            evaluated_at=self.clock(),
            names=True,
        )
        resource_codes = trial_resource_codes(
            self.conn,
            read["origin"],
            rows,
            live_capture=read["capture"],
            live_loaded=read["execution_facts"].loaded,
        )
        return LoadedDraft(head, rows, read, self.repo.change_rows(draft_ref, through_revision=None), resource_codes)

    def draft(self, loaded: LoadedDraft):
        """The draft's projection, checked and built with no transaction open from what ``load_draft`` read."""
        head, rows, read, change_rows, resource_codes = loaded
        live = project_live(read)
        result = draft_projection(
            head,
            rows,
            TrialValidator(head["admission"], rows, live).evaluate(),
            live,
            resource_codes=resource_codes,
        )
        result["change_history"] = public_change_history(change_rows)
        return result

    def load_scenario(self, *, header) -> LoadedScenario:
        """Read the saved scenario on in the caller's read transaction, where it already read the scenario's scalar
        ``header`` (``require_scenario_scalar_header``): the scenario with its save-time resources, its persisted
        impacts and its draft's stored changes; ``scenario_view`` projects them after that transaction ends."""
        scenario = bind_verified_scenario(self.repo, header)
        resource_codes = trial_resource_codes(
            self.conn,
            scenario.origin,
            scenario.rows,
            saved_resources=scenario.resources,
            saved_scenario=scenario.saved,
        )
        return LoadedScenario(
            scenario,
            load_trial_impacts(self.conn, scenario.head["admission"], scenario_ref=scenario.saved["scenario_ref"]),
            self.repo.change_rows(scenario.head["draft_ref"], through_revision=header["revision"]),
            resource_codes,
        )

    def _edit(
        self,
        action,
        ref,
        *,
        expected_draft_revision: int,
        expected_plan_version: Optional[int],
        prepare,
        mutate,
        names: bool = False,
    ):
        """A write to an editing draft: its scalar head and current official version are checked before the draft's
        archives or the execution ledger are read, then ``prepare(head, rows, live)`` computes the write with no
        transaction open."""
        reference(ref)

        def prefetch():
            with candidate_read_snapshot(self.conn):
                header = self.require_draft_header(ref)
                if header["status"] != "editing":
                    raise WorkbenchCommandRejected("stale_write", messages.STALE)
                latest = self.active_scope.latest_official_head()
                if header["revision"] != expected_draft_revision or latest["version"] != expected_plan_version:
                    raise WorkbenchCommandRejected("stale_write", messages.STALE)
                head, rows, read = load_live_draft(
                    self.conn,
                    self.repo,
                    ref,
                    header=header,
                    source_state=trial_source_state(self.conn),
                    latest=latest,
                    evaluated_at=self.clock(),
                    names=names,
                )
            live = project_live(read)
            return prepare(head, rows, live), live["preflight_facts"].stamp

        return self._execute(action, prefetch=prefetch, mutate=mutate)

    def change(self, draft_ref, value, request_key):
        expected_draft_revision, expected_plan_version, body = _extract_draft_edit_baselines(value)
        intent = change_input(body)

        def prepare(head, rows, live):
            validator = TrialValidator(head["admission"], rows, live)
            plan = plan_edit(validator, rows, intent)
            # 没有改动的行就不写入，也不必再核对一遍。
            if not plan.changed_rows:
                return head, None, None
            checked = validator.evaluate_adjusted(plan).validation
            return head, encode_change(plan.changed_rows, checked), live["evaluated_at"].isoformat(timespec="seconds")

        def mutate(prepared):
            head, change, now = prepared
            if change is None:
                return WorkbenchCommandOutcome("unchanged", _change_receipt(head, head["revision"], 0))
            revision = self.repo.change(head, change, request_key, self.actor_provider(), now)
            # 改动行首行是被拖行，其后都是同步顺延的后道。
            return WorkbenchCommandOutcome("committed", _change_receipt(head, revision, len(change.rows) - 1))

        return self._edit(
            CHANGE,
            draft_ref,
            expected_draft_revision=expected_draft_revision,
            expected_plan_version=expected_plan_version,
            prepare=prepare,
            mutate=mutate,
        )

    def save(self, draft_ref, value, request_key):
        expected_draft_revision, expected_plan_version, body = _extract_draft_edit_baselines(value)
        intent = save_input(body)

        def prepare(head, rows, live):
            # 保存只建方案归档（与保存并采用同一组原语），不建完整页面投影；完整视图由写后读方案取得。
            scenario_rows, evaluation = evaluate_scenario_for_adopt(head, rows, live)
            return scenario_write(
                encode_prepared_scenario(
                    prepare_scenario_for_adopt(
                        head,
                        scenario_rows,
                        evaluation,
                        live,
                        operation_effort=scenario_operation_effort(head, scenario_rows, evaluation, live),
                        scenario_ref=new_ref(),
                        name=intent["name"],
                        saved_at=live["evaluated_at"].isoformat(timespec="seconds"),
                    )
                )
            )

        def mutate(write: ScenarioWrite):
            write_scenario(self.conn, write, request_key=request_key, actor=self.actor_provider())
            return WorkbenchCommandOutcome(
                "committed", {"draft_ref": write.draft_ref, "scenario_ref": write.scenario_ref, "name": write.name}
            )

        return self._edit(
            SAVE,
            draft_ref,
            expected_draft_revision=expected_draft_revision,
            expected_plan_version=expected_plan_version,
            prepare=prepare,
            mutate=mutate,
            names=True,
        )

    def discard(self, draft_ref, value, request_key):
        reference(draft_ref)
        if not keys_conform(value, ("expected_draft_revision",)):
            reject("invalid_input", SHAPE_REJECTED, 400)
        expected_draft_revision = _admit_positive_int(value["expected_draft_revision"])

        def guard():
            header = self.require_draft_header(draft_ref)
            if header["status"] != "editing" or header["revision"] != expected_draft_revision:
                raise WorkbenchCommandRejected("stale_write", messages.STALE)
            return self.clock().isoformat(timespec="seconds")

        def mutate(now):
            revision = self.repo.discard(draft_ref, now)
            return WorkbenchCommandOutcome(
                "committed",
                {
                    "draft_ref": draft_ref,
                    "status": "discarded",
                    "revision": revision,
                    "history_retained": True,
                },
            )

        return self.commands.execute(
            action=DISCARD,
            guard=guard,
            mutate=mutate,
        )
