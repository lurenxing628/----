"""Snapshot-only route-file preparation; only parser references need database reads.

Each row resolves its route source once per snapshot (``RouteFileRow.resolve_route``) into a typed outcome:
omitted/no-op (``None``), explicit ``\\N`` clear of a stored route (``_ClearRoute``), unchanged stored route
(``_StoredRoute``), or lazily admitted route text (``_TextRoute``) cached on the retained row across preview and
confirmation. When a row repeats an existing parsed part's stored route verbatim (ignoring surrounding whitespace on
both sides within ``MAX_ROUTE_TEXT_BYTES``), ``RouteFilePreview`` bypasses tokenization entirely and plans directly
from the stored active operations via ``plan_route(..., None, ...)`` (with ``rewrite_synonymous_raw=False``),
retaining already-bound operations and stored ``route_raw`` bytes while binding previously unbound operations when a
matching op type is now registered. The preview of a row hands over the plan of the new route it saves: the
confirmation, which previews the same file again under its write lock, writes the plans its own preview made. A route
summary is display alone (``DISPLAY_KEYS``): a row saving a route binds the plan's reading the summary is read off
(``related``), and a row saving none binds no reading, so renaming a supplier it shows leaves its ticket current."""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple, Union

from core.errors import ValidationError
from core.models.process_route_text import MAX_ROUTE_TEXT_BYTES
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
#: The row keys a route-file preview shows that its document, and so its ticket, does not bind.
DISPLAY_KEYS = ("route_summary",)


@dataclass(frozen=True)
class _StoredRoute:
    """Reuse an existing parsed part's stored active operations without re-tokenizing."""


@dataclass(frozen=True)
class _TextRoute:
    """Plan a newly admitted route text."""

    admitted: ProcessRoutePreviewInput


@dataclass(frozen=True)
class _ClearRoute:
    """Explicit ``\\N`` attempting to clear an existing stored route."""


_STORED_ROUTE = _StoredRoute()
_CLEAR_ROUTE = _ClearRoute()
_ActiveRouteSource = Union[_StoredRoute, _TextRoute, _ClearRoute]
RouteSource = Optional[_ActiveRouteSource]


class RouteFileRow:
    """A decoded route-file row whose route source is resolved once per snapshot against the part's current state.
    Non-verbatim route texts are admitted on demand at most once and cached across preview and confirmation."""

    __slots__ = ("source", "_admitted", "_route", "_route_error")

    def __init__(self, source: Dict[str, Any]):
        self.source = source
        self._admitted = False
        self._route: Optional[ProcessRoutePreviewInput] = None
        self._route_error: Optional[Dict[str, Any]] = None

    def _admit_text(self, raw: str) -> Tuple[Optional[_TextRoute], Optional[Dict[str, Any]]]:
        if not self._admitted:
            try:
                self._route = admit_decoded_route_text(raw)
            except WorkbenchCommandRejected as exc:
                self._route_error = {
                    "row": self.source["row"],
                    "field": "route_raw",
                    "code": exc.code,
                    "message": str(exc),
                }
            self._admitted = True
        return (None if self._route is None else _TextRoute(self._route)), self._route_error

    def resolve_route(
        self, part: Optional[Dict[str, Any]], *, has_active_ops: bool
    ) -> Tuple[RouteSource, Optional[Dict[str, Any]]]:
        """Resolve this row's route source once against ``part``: omitted/no-op (``None``), explicit ``\\N`` clear
        of an existing route (``_ClearRoute``), unchanged stored route bypassing tokenization (``_StoredRoute``), or
        lazily admitted route text (``_TextRoute``)."""
        values = self.source["values"]
        if "route_raw" not in values:
            return None, None
        raw = values["route_raw"]
        if raw is None:
            if part is not None and part["route_raw"] is not None:
                return _CLEAR_ROUTE, None
            return None, None
        if (
            part is not None
            and part["route_parsed"] == "yes"
            and has_active_ops
            and len(raw.encode("utf-8")) <= MAX_ROUTE_TEXT_BYTES
        ):
            stored_raw = part["route_raw"]
            if stored_raw is not None and (
                raw == stored_raw or raw.strip(PYTHON38_ISSPACE_CHARS) == stored_raw.strip(PYTHON38_ISSPACE_CHARS)
            ):
                return _STORED_ROUTE, None
        return self._admit_text(raw)


def canonical_part(part):
    return {
        "business_code": part["part_no"],
        "label": part["part_name"],
        "route_raw": part["route_raw"],
        "remark": part["remark"],
    }


#: What a route summary shows of each operation the route names, on that operation's own difference row.
_SHOWN_OPERATION = ("source_suggestion", "supplier_label", "external_days", "basis", "pending", "issues")


def _route_summary(check, differences):
    """The row's route check: the ``counts``, ``diagnostics`` and ``can_confirm_route`` of ``check`` (a plan's preview)
    and one row per difference (``RoutePlan.differences``), each carrying what is shown of the operation the route names
    there, ``None`` for a removal."""
    shown = [
        {
            "sequence": seq,
            "change": change,
            "before": before,
            "after": None if operation is None else operation["op_type_name"],
            "operation": None if operation is None else {key: operation[key] for key in _SHOWN_OPERATION},
        }
        for seq, change, before, operation in differences
    ]
    return {
        "counts": check["counts"],
        "diagnostics": check["diagnostics"],
        "can_confirm_route": check["can_confirm_route"],
        "differences": shown,
    }


#: 已有零件的名称或备注一格只填了空格：名称不能清除，留空就是保留；备注可以用 \N 清除。
_WHITESPACE_MESSAGES = {
    "label": "只填了空格。已有名称留空表示保留，要修改请填写有效名称。",
    "remark": "留空格不算清除，要清除请在格子里填 \\N（大写）。",
}

#: The shared action row's keys a route-file row leaves out: it tells whether batches use its part
#: (``has_batch_reference``), not how many, and asks for no acknowledgement of its own.
_UNSHOWN_KEYS = ("reference_count", "requires_confirmation")


def _route_file_row(row):
    """Route-file row ``row`` as its preview shows and binds it, without ``_UNSHOWN_KEYS``, which the shared row
    builders (``action_row``, ``reject_action_row``) give every action row."""
    return {key: value for key, value in row.items() if key not in _UNSHOWN_KEYS}


class RouteFilePreview:
    def __init__(self, scope, target_ref):
        self.scope = scope
        # Rows that change part text alone need only the closure's parts. The first row that gives a route reads the
        # scope's route facts, which read the op types then and the outsourcing catalogs only for a route or a stored
        # choice that needs them; the first row whose route is planned builds the parser over them. No catalog is read
        # until then.
        raw_facts = scope.raw_facts()
        self.parts = {row["part_no"]: row for row in raw_facts.parts}
        self.parts_with_active_ops = {row["part_no"] for row in raw_facts.operations if row["status"] == "active"}
        # Whether batches use a part is the one batch fact a row shows and binds; how many is not.
        self.referenced = set(scope.repo.batch_counts(list(self.parts)))
        self.parser: Optional[ProcessRoutePreviewService] = None
        self.target_ref = target_ref

    def _parser(self) -> ProcessRoutePreviewService:
        """The parser over the scope's route facts, built once, by the first row whose route is planned."""
        if self.parser is None:
            self.parser = ProcessRoutePreviewService(facts=self.scope.route_facts())
        return self.parser

    def row(self, prepared: RouteFileRow) -> PlannedRow:
        """The preview row of file row ``prepared`` with the plan of the new route it saves; a row that changes part
        text alone, repeats or respells its stored route, or is rejected saves none."""
        source = prepared.source
        row = action_row(source["row"])
        # 认不出图号的行说不上有没有批次引用。
        row.update(errors=list(source["errors"]), related={"route": None}, route_summary=None, has_batch_reference=None)
        values = source["values"]
        if "business_code" not in values:
            _, route_error = prepared.resolve_route(None, has_active_ops=False)
            if route_error is not None:
                row["errors"].append(route_error)
            # 解码层已报过图号这一格的错，认不出是哪个零件。
            return _route_file_row(row), None
        plan = None
        try:
            code = values["business_code"]
            row["business_code"] = code
            part = self.parts.get(code)
            route_source, route_error = prepared.resolve_route(part, has_active_ops=code in self.parts_with_active_ops)
            if route_error is not None:
                row["errors"].append(route_error)
            self._resolve(row, part)
            if not row["errors"]:
                plan = self._propose(row, values, part, route_source)
        except ValidationError as exc:
            reject_action_row(row, exc.message, field=exc.field)
        except WorkbenchCommandRejected as exc:
            reject_action_row(row, str(exc), field="route_raw", code=exc.code)
        return _route_file_row(row), plan

    def _resolve(self, row, part):
        self._check_target(part)
        # 批次只能引用已有零件：新零件不在被引用之列。
        row.update(
            action="create" if part is None else "update", has_batch_reference=row["business_code"] in self.referenced
        )
        if part is not None:
            row.update(entity_ref=part["ref"], before=canonical_part(part))

    def _check_target(self, part):
        # The coordinator resolved target_ref as an active part and scoped these facts to it.
        if self.target_ref is not None and part is None:
            raise ValidationError("详情导入的每一行都必须属于当前零件，不能替换为其他图号。", field="business_code")

    def _propose(self, row, values, part, route_source: RouteSource) -> Optional[RoutePlan]:
        before = row["before"]
        after = self._proposed_fields(row, values, part)
        row.update(input=after, after=after)
        plan = self._route(row, part, route_source) if route_source is not None else None
        row["changes"] = (
            {}
            if before is None
            else {
                key: {"before": before[key], "after": after[key]}
                for key in COLUMNS["route"]
                if before[key] != after[key]
            }
        )
        row["result"] = "new" if part is None else "update" if (row["changes"] or plan is not None) else "unchanged"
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
                            raise ValidationError(_WHITESPACE_MESSAGES[key], field=key)
                    else:
                        value = admit_decoded_text(None, key, nullable=key == "remark")
                after[key] = value
        return after

    def _route(self, row, part, route_source: _ActiveRouteSource) -> Optional[RoutePlan]:
        """The plan of the new route ``row`` saves, ``None`` for another spelling of the stored route."""
        if isinstance(route_source, _ClearRoute):
            raise ValidationError(
                "已有工艺路线不能用 \\N 清除；文件导入不会据此删掉原模板。请到基础资料操作。", field="route_raw"
            )
        code = row["business_code"]
        parser = self._parser()
        # 与表单入口同一取法：拿这个零件的原模板比对新路线。
        operations, groups = parser.facts.template(code) if part is not None else ([], [])
        request = None if isinstance(route_source, _StoredRoute) else route_source.admitted
        plan = plan_route(
            parser, request, part=part, operations=operations, groups=groups, rewrite_synonymous_raw=False
        )
        row["route_summary"] = _route_summary(plan.preview, plan.differences)
        if not plan.can_confirm:
            raise WorkbenchCommandRejected(
                "route_invalid", "工艺路线无效，这批不能导入。请按下面的逐条提示改好后重新预检。", 422
            )
        if plan.synonymous:
            # Readable export or identical text never rewrites stored route_raw; only unbound operations bind in place.
            row["after"]["route_raw"] = row["before"]["route_raw"]
            if not plan.binds_unbound:
                return None
        row["related"] = {"route": plan.binding}
        return plan

    def affected_groups(self, plans: List[RoutePlan]):
        """The external groups the saved routes' ``plans`` discard, each with its part."""
        return [
            {**projected, "part_ref": self.parts[group["part_no"]]["ref"], "business_code": group["part_no"]}
            for plan in plans
            for group, projected in zip(plan.affected_groups, project_affected_groups(plan))
        ]

    def shared_references(self, plans: List[RoutePlan]) -> Optional[Dict[str, Any]]:
        """The dictionary rows the saved routes' ``plans`` read (``route_references``); ``None`` when no row saves a
        new route."""
        return route_references(self._parser().facts, plans) if plans else None
