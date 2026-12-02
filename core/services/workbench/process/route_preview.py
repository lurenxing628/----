"""Read-only route interpretation; the caller owns the reference snapshot transaction.

A route is read against the op types alone. Only an outsourced operation a plan inserts or rebinds reads the supplier
capabilities its suggestion comes from (``suggest_supplier``): a route of internal work, or one that keeps its stored
operations' choices, reads no supplier capability."""

from __future__ import annotations

from dataclasses import fields
from functools import cached_property

from core.models.op_type import OpType
from core.models.process_route_text import serialize_route_rows
from core.models.workbench_process_route import ProcessRoutePreviewInput, route_diagnostic
from core.services.process.route_parser_constraints import SupplierSuggestions, supplier_suggestions
from core.services.process.route_parser_tokens import build_numeric_names, compact_name_ambiguities

#: The issue of an operation whose name no registered op type has, and of a retained one bound to no op type.
UNKNOWN_OP_TYPE_MESSAGE = "这个工种还没登记，工艺路线可以先确认；归属要先建档，暂时不能据此排产。"


class ProcessRoutePreviewService:
    def __init__(self, *, facts):
        # The route facts the parser reads its references from, which plans of its routes share.
        self.facts = facts
        self._types = {row["op_type_id"]: OpType(**{item.name: row[item.name] for item in fields(OpType)})
                       for row in facts.op_types}
        self._by_name = {ot.name: ot for ot in self._types.values()}
        self._numeric_names = build_numeric_names(self._by_name)

    @cached_property
    def _suppliers(self) -> SupplierSuggestions:
        """The supplier suggestions, built from the active suppliers' capability pairs the first time a plan suggests
        a supplier (``suggest_supplier``)."""
        return supplier_suggestions(self._types, self.facts.capability_pairs)

    def preview_normalized(self, request: ProcessRoutePreviewInput):
        """The route ``request`` read against the op types: its operations, each with the op type and source its name
        suggests and the issues of that suggestion, and the route's own diagnostics. ``plan_route`` suggests the
        supplier of each operation it inserts or rebinds, reports the operations' issues and counts the operations
        once their choices are final."""
        diagnostics = list(request["diagnostics"])
        rows = request["rows"]
        operations = self._interpret_operations(rows, diagnostics, compact=request["compact"])
        return {"mode": request["mode"], "route_raw": request["route_raw"],
                "normalized_input": serialize_route_rows(rows),
                "operations": operations, "diagnostics": diagnostics,
                "can_confirm_route": bool(operations) and not any(d["severity"] == "error" for d in diagnostics)}

    def _interpret_operations(self, rows, diagnostics, compact):
        if compact:
            diagnostics.extend(route_diagnostic("ambiguous_numeric_name", message, sequence=seq)
                               for seq, message in compact_name_ambiguities(rows, self._numeric_names))
        return [self._operation(seq, name) for seq, name in sorted(rows, key=lambda row: row[0])]

    def _operation(self, seq, name):
        ot = self._by_name.get(name)
        result = {"sequence": seq, "op_type_name": name, "op_type_ref": None, "source_suggestion": None,
                  "supplier_ref": None, "supplier_label": None, "external_days": None,
                  "basis": "没有匹配到已登记的工种，归属这一步还要先建档再确认。", "issues": []}
        if ot is None:
            result["issues"].append({"code": "unknown_op_type", "message": UNKNOWN_OP_TYPE_MESSAGE})
            return result
        result["op_type_ref"] = self.facts.op_type_refs[ot.op_type_id]
        result["source_suggestion"] = "internal" if ot.category == "both" else ot.category
        result["basis"] = "该工种自制和外协都可，当前建议自制，请在归属步骤确认。" if ot.category == "both" else "按工种类别匹配；可在归属步骤修改。"
        return result

    def suggest_supplier(self, result):
        """Give ``result``, an operation of this parser's route that a plan inserts or rebinds, the supplier its
        name's outsourced op type defaults to with that supplier's cycle, or the issue that no supplier takes it; an
        operation suggested in house, or naming no registered op type, takes no supplier."""
        if result["source_suggestion"] != "external":
            return
        name, suggestions = result["op_type_name"], self._suppliers
        key = suggestions.defaults.get(name)
        if key is None:
            result["issues"].append({"code": "supplier_missing", "message": "没有能承接这个工种的供应商，供应商和外协周期还要确认。"})
            return
        outsourcing, count = self.facts.outsourcing, suggestions.counts[name]
        supplier = outsourcing.suppliers[key]
        # 供应商默认周期由表约束定为必填且在 (0, 36500] 天，直接作为本序周期建议。
        result.update(supplier_ref=outsourcing.supplier_refs[key], supplier_label=supplier["name"],
                      external_days=supplier["default_days"])
        if count > 1:
            result["basis"] += "供应商按编号排序选择最后一家。"
            result["issues"].append({"code": "multiple_supplier_candidates",
                                     "message": f"有 {count} 家供应商可承接，可在归属步骤改选。"})
