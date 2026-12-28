"""按模板工序永久编号的差异同步：配对、逐道结论、选择与最终路线核对。预检与确认共用这一份规划。

批次工序按出生血缘里的模板工序永久编号配零件现用的模板工序（``TemplateLineageWriter.prepare_templates`` 准备好的行与
外协上下文）。生产里每道批次工序都生于按模板或按实例的复制、都带血缘，同一批里模板工序编号不重复，这里直接按编号索引。
最终路线里每道现用模板工序恰好占一个位置：保留时由批次现有工序占着，替换或新增时由按模板新插入的工序占着；用料的去处
就按这个位置（模板工序永久编号）记，开工前用料的去处为空。模板工序的工序号终身不变（工艺路线按工序号增改、删除只标记，
零件内工序号唯一），批次工序的工序号也只来自出生时的模板，所以每个位置的工序号就是它那道模板工序的工序号，最终路线
不会撞号；替换时新工序与旧工序同号，写入先删后插。"""

from dataclasses import dataclass
from typing import Any, Dict, List, NamedTuple, Optional, Tuple, cast

from core.errors import ValidationError
from core.models.workbench_batch_material import material_row_key
from core.models.workbench_template_lineage import SHARED_COLUMNS

from .materials import repeated_material_positions
from .template_generation import require_template_demand

#: 批次能单独改的工序内容列（逐道改工序的准入与这里判“这道可能被手改过的项”共用）：自制工序改换型、单件工时，外协工序
#: 改供应商、本序周期。合并外协段成员的供应商与周期跟整段走，逐道改时被拒，这里也就一项都不算。
MANUAL_CONTENT = {"internal": ("setup_us", "unit_us"), "external": ("supplier_id", "ext_us")}
#: 待人选工序的两种选择：用新工艺、保留批次现状。
CHOICES = ("use_template", "keep_batch")
#: 确认后每道工序的处置：保留（批次现有工序原样留着）、按新工艺替换、新增、删除。待人选工序还没选时处置待定（``pending``），
#: 不计入其中任何一种。
DISPOSITIONS = ("kept", "replaced", "added", "removed")


class Segment(NamedTuple):
    """一道外协工序所在外协段的内容；批次侧取冻结上下文，模板侧取 ``prepare_templates`` 的同一套投影，字段同名。"""

    group_ref: Optional[str]
    merge_mode: Optional[str]
    total_us: Optional[int]
    start_sequence: Optional[int]
    end_sequence: Optional[int]
    supplier_id: Optional[str]


def segment(context) -> Optional[Segment]:
    """自制工序没有外协上下文，也就没有外协段。"""
    return None if context is None else Segment(*(context[key] for key in Segment._fields))


def _content(row, context):
    """一道工序的有效内容：按模板复制照抄的各列（工序号、工种、工种名、归属、供应商、换型与单件工时、本序周期）加外协段。"""
    return tuple(row[key] for key in SHARED_COLUMNS), segment(context)


def _manual_columns(row, context):
    if row["source"] == "internal":
        return MANUAL_CONTENT["internal"]
    return () if context["merge_mode"] == "merged" else MANUAL_CONTENT["external"]


def _outcome(row, context, origin, template) -> str:
    if template is None:
        return "remove"
    if _content(row, context) == _content(template.row, template.context):
        return "keep"
    if origin["template_revision"] == template.row["template_revision"] and segment(context) == segment(
        template.context
    ):
        # 模板自出生以来没变，差异只能来自批次单独修改。
        return "keep_batch"
    clean = origin["source_eligible"] and not origin["instance_modified"]
    if clean or all(row[key] == template.row[key] for key in _manual_columns(row, context)):
        return "replace"
    return "choose"


@dataclass(frozen=True)
class SyncStep:
    """一道工序的同步结论。``outcome`` 是规划器按内容与血缘给的判定：保留（keep）、保留批次修改（keep_batch）、按模板替换
    （replace）、待人选（choose）、删除（remove）、新增（add）；它不含人的选择，确认后的处置看 ``disposition``。``template`` 是
    配上的现用模板工序（准备好的行与外协上下文，删除时为空）；``row``、``operation_ref``、``context`` 是批次现有工序、它的永久
    编号与冻结外协上下文（新增时为空）；``choice`` 是待人选工序这次预检交来的选择，没选为空。"""

    outcome: str
    template: Any
    row: Optional[Dict[str, Any]]
    operation_ref: Optional[str]
    context: Optional[Dict[str, Any]]
    choice: Optional[str]

    @property
    def keeps_batch(self) -> bool:
        """最终路线里这个位置由批次现有工序占着。"""
        return self.outcome in ("keep", "keep_batch") or self.choice == "keep_batch"

    @property
    def uses_template(self) -> bool:
        """最终路线里这个位置由按模板新插入的工序占着（现有工序随之删除）。"""
        return self.outcome in ("replace", "add") or self.choice == "use_template"

    @property
    def disposition(self) -> str:
        """确认后这道工序的处置（``DISPOSITIONS`` 之一）；待人选工序还没选时为 ``pending``。"""
        if self.keeps_batch:
            return "kept"
        if self.outcome == "add":
            return "added"
        if self.uses_template:
            return "replaced"
        return "removed" if self.outcome == "remove" else "pending"

    @property
    def existing(self) -> Dict[str, Any]:
        """批次现有工序行：除新增外每道都有，只在保留、替换、待人选、删除的工序上取。"""
        return cast(Dict[str, Any], self.row)

    @property
    def template_ref(self) -> str:
        return self.template.row["template_operation_ref"]

    @property
    def sequence(self) -> int:
        """配上模板时就是那道模板工序的工序号（保留的批次工序与它同号），删除时是批次现有工序的工序号。"""
        return self.existing["seq"] if self.template is None else self.template.row["seq"]

    @property
    def label(self) -> str:
        return self.template.row["op_type_name"] if self.uses_template else self.existing["op_type_name"]

    @property
    def final_segment(self) -> Optional[Segment]:
        return segment(self.template.context) if self.uses_template else segment(self.context)

    @property
    def has_assignment(self) -> bool:
        """批次现有工序原来指定了设备或人员。"""
        return self.row is not None and (self.row["machine_id"] is not None or self.row["operator_id"] is not None)


def carried_assignment(step: SyncStep, carried: Dict[str, Optional[str]]) -> Tuple[Optional[str], Optional[str]]:
    """按模板插入这道工序时带上的原指定 ``(设备, 人员)``。``carried`` 是按模板替换（含待人选工序选用新工艺时）、原来指定了
    设备或人员的工序的核对结果（按模板工序永久编号，带得上为空，带不上为原因）；带得上时取原工序的指定，否则都为空。预检的
    “更新后”与确认写入都按这一条取。"""
    if step.template_ref in carried and carried[step.template_ref] is None:
        return step.existing["machine_id"], step.existing["operator_id"]
    return None, None


@dataclass(frozen=True)
class MaterialMove:
    """一条要改绑的本批用料需求：``source`` 是它现在用在的那道工序的结论。跟随（``follow``）时去处就是 ``source`` 的位置；
    要选（``choose``，所在工序更新后删除）时 ``target`` 是选中的位置、开工前为空，``chosen`` 说明这次预检交来了有效的去处。"""

    requirement: Dict[str, Any]
    row_key: str
    source: SyncStep
    handling: str
    target: Optional[SyncStep]
    chosen: bool


@dataclass(frozen=True)
class SyncPlan:
    """``steps`` 按显示工序号排好；``problems`` 为空时选择齐全、最终路线核对通过，才能确认；``material_names`` 是本批
    物料需求用到的物料名称。"""

    steps: List[SyncStep]
    moves: List[MaterialMove]
    problems: List[Dict[str, Any]]
    material_names: Dict[str, str]

    @property
    def changed(self) -> bool:
        """有工序要删或要按模板新插入；全部保留时同步不写业务表。"""
        return any(step.uses_template or step.outcome == "remove" for step in self.steps)

    @property
    def deleted_ids(self) -> List[int]:
        return [
            step.row["id"]
            for step in self.steps
            if step.row is not None and (step.uses_template or step.outcome == "remove")
        ]


def _problem(code, message):
    return {"code": code, "message": message}


def _describe(step: SyncStep) -> str:
    owner = "新工艺的" if step.uses_template else "批次现有的"
    return owner + "第 " + str(step.sequence) + " 道（" + step.label + "）"


@dataclass(frozen=True)
class _Index:
    by_operation: Dict[int, SyncStep]
    positions: Dict[str, SyncStep]
    material_names: Dict[str, str]


def plan_sync(facts, relations, batch_ref, prepared, selection, *, quantity, collect_problems: bool) -> SyncPlan:
    """``relations`` 是这一批的 ``index_relations``；``prepared`` 是零件现用模板工序准备好的行；``selection`` 是路由准入后的
    ``{"choices", "materials"}``；``quantity`` 是批次数量。``collect_problems=False`` 供确认写入跳过无人消费的预检文案构造。"""
    operation_refs = facts["operation_refs"]
    origins = {row["operation_ref"]: row for row in facts["WorkbenchTemplateLineageOrigins"]}
    contexts = {row["operation_id"]: row for row in facts["BatchExternalContexts"]}
    unpaired = {item.row["template_operation_ref"]: item for item in prepared}
    choices = selection["choices"]
    steps = []
    for row in relations["operations"]:
        ref = operation_refs[row["id"]]
        origin = origins[ref]
        template = unpaired.pop(origin["template_operation_ref"], None)
        context = contexts.get(row["id"])
        outcome = _outcome(row, context, origin, template)
        steps.append(SyncStep(outcome, template, row, ref, context, choices.get(ref) if outcome == "choose" else None))
    steps.extend(SyncStep("add", template, None, None, None, None) for template in unpaired.values())
    steps.sort(key=lambda step: step.sequence)
    index = _Index(
        {step.row["id"]: step for step in steps if step.row is not None},
        {step.template_ref: step for step in steps if step.template is not None},
        {row["material_id"]: row["name"] for row in facts["Materials"]} if collect_problems else {},
    )
    if not collect_problems:
        moves = _material_moves(relations, batch_ref, index, selection["materials"], None)
        return SyncPlan(steps, moves, [], {})
    problems = _choice_problems(steps, choices)
    moves = _material_moves(relations, batch_ref, index, selection["materials"], problems)
    problems.extend(_merged_segment_problems(steps))
    problems.extend(_material_position_problems(relations, index, moves))
    problems.extend(_demand_problems(steps, quantity))
    return SyncPlan(steps, moves, problems, index.material_names)


def _choice_problems(steps, choices):
    pending = {step.operation_ref for step in steps if step.outcome == "choose"}
    problems = [
        _problem(
            "choice_missing",
            "第 " + str(step.sequence) + " 道（" + step.label + "）工艺改了，批次也改过这道工序或改过数量，"
            "请选择采用新工艺还是保留批次现状。",
        )
        for step in steps
        if step.outcome == "choose" and step.choice is None
    ]
    if set(choices) - pending:
        problems.append(
            _problem("choice_unexpected", "提交的工序选择里有不需要选的工序，资料可能已变化。请按这次预检重新选择。")
        )
    return problems


def _material_moves(relations, batch_ref, index: _Index, selected, problems) -> List[MaterialMove]:
    """绑在按模板替换的工序上的用料跟到替换它的新工序；绑在要删除的工序上的用料逐条按选择改绑；其余不动。"""
    moves = []
    for requirement in relations["materials"]:
        bound = relations["stage_by_req"].get(requirement["id"])
        if bound is None:
            continue
        source = index.by_operation[bound["id"]]
        row_key = material_row_key(batch_ref, requirement["id"])
        if source.uses_template:
            moves.append(MaterialMove(requirement, row_key, source, "follow", source, True))
            continue
        if source.outcome != "remove":
            continue
        if problems is not None:
            name = index.material_names[requirement["material_id"]]
            if row_key not in selected:
                problems.append(
                    _problem(
                        "material_choice_missing",
                        "物料“"
                        + name
                        + "”用在第 "
                        + str(source.sequence)
                        + " 道，这道工序更新后会删除。请选它改用在哪道工序，或改为开工前用料。",
                    )
                )
                moves.append(MaterialMove(requirement, row_key, source, "choose", None, False))
                continue
            key = selected[row_key]
            if key is not None and key not in index.positions:
                problems.append(
                    _problem("material_target_invalid", "物料“" + name + "”选的去处不在更新后的工序里，请重新选择。")
                )
                moves.append(MaterialMove(requirement, row_key, source, "choose", None, False))
                continue
        else:
            key = selected[row_key]
        moves.append(
            MaterialMove(requirement, row_key, source, "choose", None if key is None else index.positions[key], True)
        )
    if problems is not None:
        expected = {move.row_key for move in moves if move.handling == "choose"}
        if set(selected) - expected:
            problems.append(
                _problem(
                    "material_choice_unexpected",
                    "提交的用料去处里有不需要改的物料需求，资料可能已变化。请按这次预检重新选择。",
                )
            )
    return moves


def _merged_segment_problems(steps):
    """最终路线（已定下的位置）里合并外协段起止范围内每道工序都在同一段里：保留批次现状的工序会带着旧外协段留在新段的
    范围里。"""
    placed = [step for step in steps if step.keeps_batch or step.uses_template]
    problems = []
    checked = set()
    for step in placed:
        merged = step.final_segment
        if merged is None or merged.merge_mode != "merged" or merged in checked:
            continue
        checked.add(merged)
        outside = [
            other
            for other in placed
            if merged.start_sequence <= other.sequence <= merged.end_sequence and other.final_segment != merged
        ]
        if outside:
            problems.append(
                _problem(
                    "merged_segment_split",
                    "第 "
                    + str(merged.start_sequence)
                    + "～"
                    + str(merged.end_sequence)
                    + " 道是一个合并外协组，"
                    + "、".join(map(_describe, outside))
                    + "不在这一组里，会把这一组拆开。"
                    "请对这些工序改用新工艺。",
                )
            )
    return problems


def _demand_problems(steps, quantity):
    """按模板新插入的工序（替换、新增与选用新工艺）按批次数量核对自制工序的总工时上限；保留、删除与还没选的工序不变，
    不在这里核对。"""
    problems = []
    for step in steps:
        if not step.uses_template:
            continue
        try:
            require_template_demand([step.template.row], quantity)
        except ValidationError as exc:
            problems.append(_problem("hours_exceeded", exc.message))
    return problems


def _material_position_problems(relations, index: _Index, moves):
    """同一物料在同一道用料工序只能有一条需求，按最终位置核对（还没选出有效去处的不计）。"""
    moved = {move.requirement["id"]: move for move in moves}
    placed = []
    for requirement in relations["materials"]:
        move = moved.get(requirement["id"])
        if move is None:
            bound = relations["stage_by_req"].get(requirement["id"])
            target = None if bound is None else index.by_operation[bound["id"]]
        elif move.chosen:
            target = move.target
        else:
            continue
        placed.append(
            (requirement, target, (requirement["material_id"], None if target is None else target.template_ref))
        )
    repeated = repeated_material_positions(position for _requirement, _target, position in placed)
    problems, reported = [], set()
    for requirement, target, position in placed:
        if position not in repeated or position in reported:
            continue
        reported.add(position)
        where = "开工前" if target is None else _describe(target)
        problems.append(
            _problem(
                "material_position_conflict",
                "物料“"
                + index.material_names[requirement["material_id"]]
                + "”更新后有多条需求都用在"
                + where
                + "，同一物料在同一处只能有一条需求。请改选其中一条的去处。",
            )
        )
    return problems
