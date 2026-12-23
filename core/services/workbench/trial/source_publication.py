"""The source archive an official version was published from: the run of the candidate it adopted, or the draft of
the trial scenario it adopted (``version_publication``), and the external grouping both kinds of archive froze."""

from functools import cached_property, partial

from core.models.workbench_trial import reject
from core.models.workbench_trial_codec import load_object
from core.services.workbench.facts.candidate_facts import admit_generation_facts
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.trial_origin import TrialOrigin, invalid_trial_snapshot
from core.services.workbench.facts.trial_policy import load_draft_admission_head, load_draft_source
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository


def archived_external_judge(facts):
    """一份运行归档按它冻结的外协周期记录核对外协工序（``GenerationFacts.context_verdicts``，含合并外协段的供应商），
    成员索引按组建一次；成立返回 ``(已核对的记录行, None)``，不成立返回 ``(None, 问题)``。"""
    verdicts = facts.context_verdicts
    members = verdicts.merged_members(
        facts.tables["BatchOperations"].values(),
        {batch_id: row["part_no"] for batch_id, row in facts.tables["Batches"].items()},
    )
    return partial(verdicts.supplier_verdict, members)


def external_group(judge, op, part_no):
    """一道外协工序按 ``judge`` 核对出的原外协分组（未分组为 None）；记录不成立时整稿不能建，报 trial_base_incomplete。"""
    context, problem = judge(
        op["id"],
        part_no=part_no,
        sequence=op["seq"],
        supplier_id=op["supplier_id"],
        batch_id=op["batch_id"],
        piece_id=op["piece_id"],
    )
    if context is None:
        reject("trial_base_incomplete", problem)
    return context if context["group_id"] is not None else None


class _CandidatePublication:
    """正式版本采用的候选的运行归档（永久保留），第一次用到时才读。"""

    def __init__(self, conn, run_ref):
        self._conn, self._run_ref = conn, run_ref

    @cached_property
    def _facts(self):
        return admit_generation_facts(CandidateStore(self._conn).capture(self._run_ref))

    def members(self, operation_refs):
        if not operation_refs:
            return {}
        facts = self._facts
        result = {}
        for op_ref in operation_refs:
            op = facts.operation(op_ref)
            batch = facts.related("Batches", op["batch_id"])
            result[op_ref] = (op, batch, facts.related("Parts", batch["part_no"]))
        return result

    def external_groups(self, operation_refs):
        """这些外协工序在运行归档里冻结的原外协分组：与候选来源的试调同一套核对（``archived_external_judge``）。"""
        if not operation_refs:
            return {}
        facts = self._facts
        judge = archived_external_judge(facts)
        result = {}
        for op_ref in operation_refs:
            op = facts.operation(op_ref)
            result[op_ref] = external_group(judge, op, facts.related("Batches", op["batch_id"])["part_no"])
        return result


class _ScenarioPublication:
    """正式版本采用的试调方案的草稿（永久保留）：草稿行第一次用到时才读；外协原分组只读草稿行，要恢复已删除的成员时
    才另读草稿准入与来源，同一批草稿行只读一次。"""

    def __init__(self, conn, draft_ref):
        self._repo, self._draft_ref = WorkbenchTrialRepository(conn), draft_ref

    @cached_property
    def _rows(self):
        """草稿各行的永久工序编号与原工作（``original_json`` 解码一次）。"""
        return [
            {"operation_ref": row["operation_ref"], "original": load_object(row["original_json"])}
            for row in self._repo.draft_rows(self._draft_ref)
        ]

    @cached_property
    def _origin(self):
        """草稿来源的成员（只恢复成员，不结算任何一行，不读来源版本的标签与甘特图）。"""
        head = load_draft_admission_head(self._repo, self._draft_ref)
        source = load_draft_source(CandidateStore(self._repo.conn), head, (), names=False)
        return TrialOrigin.saved(head["admission"], self._rows, source)

    def members(self, operation_refs):
        if not operation_refs:
            return {}
        origin = self._origin
        members = {
            origin.refs_by_op_id[op["id"]]: (op, batch)
            for batch in origin.batches.values()
            for op in origin.operations[batch["batch_id"]]
        }
        if not set(operation_refs) <= members.keys():
            invalid_trial_snapshot()
        parts = origin.capture.index("Parts", "part_no")
        return {op_ref: (*members[op_ref], parts[members[op_ref][1]["part_no"]]) for op_ref in operation_refs}

    def external_groups(self, operation_refs):
        """这些外协工序在草稿行里记下的原外协分组（``original.external_group``）：这一版的排程行都出自这份草稿的行。"""
        if not operation_refs:
            return {}
        groups = {row["operation_ref"]: row["original"]["external_group"] for row in self._rows}
        if not set(operation_refs) <= groups.keys():
            invalid_trial_snapshot()
        return {op_ref: groups[op_ref] for op_ref in operation_refs}


def version_publication(conn, history):
    """这一版正式计划的发布来源归档：采用的候选的运行，或采用的试调方案的草稿。两份归档都永久保留，建稿前已从活表删除
    的成员（工序、批次、零件）与已退出本次试调的外协工序的原分组都从它恢复（``members`` / ``external_groups``），不读当前
    活表。

    在当前正式计划里的批次过不了结构门（``batch.facts.require_structure_editable``），不能删除、改数量或重建工序；
    未开工的批次撤出当前计划或已不在当前计划后才可以，它们在旧版里的排程行与待料工序都从这里恢复。这些已退出成员如何
    读取见 Batch 6 T1～T3。"""
    if history["source_kind"] == "candidate_adoption":
        return _CandidatePublication(conn, history["run_ref"])
    return _ScenarioPublication(conn, history["draft_ref"])
