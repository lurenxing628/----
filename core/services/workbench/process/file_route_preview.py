"""Snapshot-only route-file preparation; only parser references need database reads.

A row's route text is admitted once, when the file is read (``admit_route_rows``), and kept with the row for every
preview of that file. Every row that saves a new route is planned with ``plan_route``, exactly as the form plans one,
and the preview of a row hands that plan over with it: the confirmation, which previews the same file again under its
write lock, writes the plans its own preview made."""

from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from core.errors import ValidationError
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_process_actions import admit_decoded_part_header
from core.models.workbench_process_file import COLUMNS
from core.models.workbench_process_route import ProcessRoutePreviewInput, admit_decoded_route_text
from core.models.workbench_resource_action import action_row, reject_action_row
from core.models.workbench_resource_input import PYTHON38_ISSPACE_CHARS, admit_decoded_text

from .route_plan import RoutePlan, plan_route, project_affected_groups, route_references
from .route_preview import ProcessRoutePreviewService

#: A preview row with the plan of the new route it saves, ``None`` for a row that saves none.
PlannedRow = Tuple[Dict[str, Any], Optional[RoutePlan]]


class RouteFileRow(NamedTuple):
    """A decoded route-file row and the route its text admits. ``route`` is ``None`` when the row gives no route text
    (it changes part text alone, or creates a part without a route), clears the text with ``\\N``, or gives text the
    admission rejected, an error the decoded row then carries; ``source["values"]`` tells these apart."""

    source: Dict[str, Any]
    route: Optional[ProcessRoutePreviewInput]


def admit_route_rows(decoded) -> List[RouteFileRow]:
    """Admit each ``decoded`` row's route text once, recording a rejected text as that row's ``route_raw`` error."""
    rows = []
    for item in decoded:
        raw, route = item["values"].get("route_raw"), None
        if type(raw) is str:
            try:
                route = admit_decoded_route_text(raw)
            except WorkbenchCommandRejected as exc:
                item["errors"].append({"row": item["row"], "field": "route_raw", "code": exc.code, "message": str(exc)})
        rows.append(RouteFileRow(item, route))
    return rows


def canonical_part(part):
    return {"business_code": part["part_no"], "label": part["part_name"],
            "route_raw": part["route_raw"], "remark": part["remark"]}


#: What a route summary shows of each operation the route names, on that operation's own difference row.
_SHOWN_OPERATION = ("source_suggestion", "supplier_label", "external_days", "basis")


def _route_summary(plan: RoutePlan):
    """The row's route check: its diagnostics and one row per difference (``RoutePlan.differences``), each carrying
    what is shown of the operation the route names there, ``None`` for a removal."""
    preview = plan.preview
    differences = [{"sequence": seq, "change": change, "before": before,
                    "after": None if operation is None else operation["op_type_name"],
                    "operation": None if operation is None else {key: operation[key] for key in _SHOWN_OPERATION}}
                   for seq, change, before, operation in plan.differences]
    return {"counts": preview["counts"], "diagnostics": preview["diagnostics"],
            "can_confirm_route": preview["can_confirm_route"], "differences": differences}


class RouteFilePreview:
    def __init__(self, scope, target_ref):
        self.scope = scope
        # Rows that change part text alone need only the closure's parts. The first row whose route is checked
        # builds the parser over the scope's route facts, which read the op types then and the outsourcing catalogs
        # only for a route or a stored choice that needs them; ``parser`` stays None, and no catalog is read, until then.
        self.parts = {row["part_no"]: row for row in scope.raw_facts().parts}
        self.parser: Optional[ProcessRoutePreviewService] = None
        self.target_ref = target_ref

    def _parser(self) -> ProcessRoutePreviewService:
        """The parser over the scope's route facts, built once, by the first row whose route is checked."""
        if self.parser is None:
            self.parser = ProcessRoutePreviewService(facts=self.scope.route_facts())
        return self.parser

    def row(self, prepared: RouteFileRow) -> PlannedRow:
        """The preview row of file row ``prepared`` with the plan of the new route it saves; a row that changes part
        text alone, spells its stored route another way or is rejected saves none."""
        source = prepared.source
        row = action_row(source["row"])
        row.update(errors=list(source["errors"]), related={"route": None}, route_summary=None)
        values = source["values"]
        if "business_code" not in values:
            # 解码层已报过图号这一格的错，认不出是哪个零件。
            return row, None
        plan = None
        try:
            row["business_code"] = values["business_code"]
            part = self._resolve(row)
            if not row["errors"]:
                plan = self._propose(row, values, part, prepared.route)
        except ValidationError as exc:
            reject_action_row(row, exc.message, field=exc.field)
        except WorkbenchCommandRejected as exc:
            reject_action_row(row, str(exc), field="route_raw", code=exc.code)
        return row, plan

    def _resolve(self, row):
        part = self.parts.get(row["business_code"])
        self._check_target(part)
        row["action"] = "create" if part is None else "update"
        if part is not None:
            row.update(entity_ref=part["ref"], before=canonical_part(part), reference_count=part["batch_count"])
        return part

    def _check_target(self, part):
        # The coordinator resolved target_ref as an active part and scoped these facts to it.
        if self.target_ref is not None and part is None:
            raise ValidationError("详情导入的每一行都必须属于当前零件，不能替换为其他图号。", field="business_code")

    def _propose(self, row, values, part, admitted_route: Optional[ProcessRoutePreviewInput]) -> Optional[RoutePlan]:
        before = row["before"]
        after = self._proposed_fields(row, values, part)
        row.update(input=after, after=after)
        if part is None:
            route_changed = after["route_raw"] is not None
        elif part["route_parsed"] == "no":
            route_changed = ("route_raw" in values and after["route_raw"] is not None) or (
                after["route_raw"] != before["route_raw"]
            )
        else:
            route_changed = after["route_raw"] != before["route_raw"]
        plan = self._route(row, part, admitted_route) if route_changed else None
        row["changes"] = {} if before is None else {
            key: {"before": before[key], "after": after[key]} for key in COLUMNS["route"] if before[key] != after[key]}
        row["result"] = "new" if part is None else "update" if (row["changes"] or plan is not None) else "unchanged"
        row["requires_confirmation"] = bool(plan is not None or row["changes"] and row["reference_count"])
        return plan

    @staticmethod
    def _proposed_fields(row, values, part):
        before = row["before"]
        supplied = {key: value for key, value in values.items() if key != "business_code"}
        if part is None:
            header = admit_decoded_part_header(row["business_code"], supplied.get("label"), supplied.get("remark"))
            after = {**header, "route_raw": supplied.get("route_raw")}
        else:
            after = dict(before)
            for key, value in supplied.items():
                if value == before[key]:
                    continue
                if key != "route_raw":
                    if value is not None:
                        value = value.strip(PYTHON38_ISSPACE_CHARS)
                        if not value:
                            raise ValidationError("留空格不算清除，要清除请在格子里填 \\N（大写）。", field=key)
                    else:
                        value = admit_decoded_text(None, key, nullable=key == "remark")
                after[key] = value
        return after

    def _route(self, row, part, admitted_route: Optional[ProcessRoutePreviewInput]) -> Optional[RoutePlan]:
        """The plan of the new route ``row`` saves, ``None`` for another spelling of the stored route."""
        if admitted_route is None:
            raise ValidationError("已有工艺路线不能用 \\N 清除；文件导入不会据此删掉原模板。请到基础资料操作。", field="route_raw")
        code = row["business_code"]
        parser = self._parser()
        # 与表单入口同一取法：拿这个零件的原模板比对新路线。
        operations, groups = parser.facts.template(code) if part is not None else ([], [])
        plan = plan_route(parser, admitted_route, part=part, operations=operations, groups=groups)
        if not plan.can_confirm:
            row["route_summary"] = _route_summary(plan)
            raise WorkbenchCommandRejected("route_invalid", "工艺路线无效，这批不能导入。请按下面的逐条提示改好后重新预检。", 422)
        if plan.synonymous:
            # The readable export may spell the same route differently: the stored text and every confirmation stay.
            row["after"]["route_raw"] = row["before"]["route_raw"]
            return None
        row["route_summary"] = _route_summary(plan)
        row["related"] = {"route": plan.binding}
        return plan

    def affected_groups(self, plans: List[RoutePlan]):
        """The external groups the saved routes' ``plans`` discard, each with its part."""
        return [{**projected, "part_ref": self.parts[group["part_no"]]["ref"], "business_code": group["part_no"]}
                for plan in plans
                for group, projected in zip(plan.affected_groups, project_affected_groups(plan))]

    def shared_references(self, plans: List[RoutePlan]) -> Optional[Dict[str, Any]]:
        """The dictionary rows the saved routes' ``plans`` read (``route_references``); ``None`` when no row saves a
        new route."""
        return route_references(self._parser().facts, plans) if plans else None
