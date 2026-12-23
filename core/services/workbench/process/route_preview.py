"""Read-only route interpretation; the caller owns the reference snapshot transaction.

A route is read against the op types alone. Only an outsourced operation a plan inserts or rebinds reads which
suppliers can take its op type (``suggest_supplier``): a route of internal work reads no supplier catalog."""

from __future__ import annotations

from functools import cached_property

from core.models.duration import us_to_days
from core.models.process_route_text import serialize_route_rows
from core.models.workbench_process_route import ProcessRoutePreviewInput, route_diagnostic
from core.services.process.route_parser_tokens import build_numeric_names, compact_name_ambiguities

#: The issue of a route operation whose name no registered op type has, by whether the route itself can be saved:
#: only a route without errors may promise that it can be saved first.
UNKNOWN_OP_TYPE_MESSAGES = {
    True: "这个工种还没登记，工艺路线可以先保存；归属要先建档，暂时不能据此排产。",
    False: "这个工种还没登记；归属要先建档，暂时不能据此排产。",
}


class ProcessRoutePreviewService:
    def __init__(self, *, facts):
        # The route facts the parser reads its references from, which plans of its routes share.
        self.facts = facts
        self._by_name = {row["name"]: row for row in facts.op_types}

    @cached_property
    def _numeric_names(self):
        return build_numeric_names(self._by_name)

    def preview_normalized(self, request: ProcessRoutePreviewInput):
        """The route ``request`` read against the op types: its operations, each with the op type and source its name
        suggests and the issues of that suggestion, and the route's own diagnostics. ``plan_route`` suggests the
        supplier of each operation it inserts or rebinds, gives each operation the choice it still waits for, reports
        the operations' issues and counts the operations once their choices are final."""
        diagnostics = list(request["diagnostics"])
        rows = request["rows"]
        if request["compact"]:
            diagnostics.extend(
                route_diagnostic("ambiguous_numeric_name", message, sequence=seq)
                for seq, message in compact_name_ambiguities(rows, self._numeric_names)
            )
        # Every error of the route is known here; the operations' issues are warnings that never block it.
        confirmable = bool(rows) and not any(d["severity"] == "error" for d in diagnostics)
        unknown = UNKNOWN_OP_TYPE_MESSAGES[confirmable]
        operations = [self._operation(seq, name, unknown) for seq, name in sorted(rows, key=lambda row: row[0])]
        return {
            "mode": request["mode"],
            "route_raw": request["route_raw"],
            "normalized_input": serialize_route_rows(rows),
            "operations": operations,
            "diagnostics": diagnostics,
            "can_confirm_route": confirmable,
        }

    def preview_stored(self, route_raw: str, rows):
        """Read an already-parsed part's non-empty stored active ``(seq, op_type_name)`` rows (already ordered by seq
        from SQL) directly against current op types without re-tokenizing compact text."""
        operations = [self._operation(seq, name, UNKNOWN_OP_TYPE_MESSAGES[True]) for seq, name in rows]
        return {
            "mode": "text",
            "route_raw": route_raw,
            "normalized_input": serialize_route_rows(rows),
            "operations": operations,
            "diagnostics": [],
            "can_confirm_route": True,
        }

    def _operation(self, seq, name, unknown_message):
        ot = self._by_name.get(name)
        result = {
            "sequence": seq,
            "op_type_name": name,
            "op_type_ref": None,
            "source_suggestion": None,
            "supplier_ref": None,
            "supplier_label": None,
            "external_days": None,
            "basis": "没有匹配到已登记的工种，归属这一步还要先建档再补齐。",
            "issues": [],
        }
        if ot is None:
            result["issues"].append({"code": "unknown_op_type", "message": unknown_message})
            return result
        result["op_type_ref"] = self.facts.op_type_refs[ot["op_type_id"]]
        if ot["category"] == "both":
            result["basis"] = "该工种自制和外协都可，归属先留空，没有套用默认值。"
            return result
        result["source_suggestion"] = ot["category"]
        result["basis"] = "按工种类别匹配；可在归属步骤修改。"
        return result

    def suggest_supplier(self, result):
        """Give ``result``, an operation of this parser's route that a plan inserts or rebinds, the supplier of its
        outsourced op type with that supplier's cycle when exactly one available supplier can take it
        (``SupplierAvailability``); with none or several it stays blank, the choice it then waits for. An operation
        suggested in house, left blank, or naming no registered op type takes no supplier."""
        if result["source_suggestion"] != "external":
            return
        candidates = self.facts.availability.candidates_of(self.facts.op_type_keys[result["op_type_ref"]])
        if len(candidates) != 1:
            return
        [key] = candidates
        outsourcing = self.facts.outsourcing
        supplier = outsourcing.suppliers[key]
        # 供应商默认周期由表约束定为必填且在 (0, 36500] 天，直接作为本序周期建议（``route_plan._suggested`` 写入同一值）。
        result.update(
            supplier_ref=outsourcing.supplier_refs[key],
            supplier_label=supplier["name"],
            external_days=us_to_days(supplier["default_ext_us"]),
        )
