"""One saved requirement ledger, allocated by each candidate's actual task rows."""

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING

from core.services.workbench.facts.decision_metrics import METRIC_DEFINITIONS_BY_KEY, metric_delta
from core.services.workbench.facts.decision_preparation import (
    admission_operation_standards,
    admission_standard_efforts,
    project_decision_preparation_row,
)
from core.services.workbench.facts.preparation_projection import public_preparation_metrics, public_preparation_roles

if TYPE_CHECKING:
    from .decision_source import DecisionSource


class DecisionPreparation:
    def __init__(self, source: DecisionSource):
        self.source = source
        self._rows, self._rows_by_ref, self._summaries = {}, {}, {}

    @cached_property
    def current_standards(self):
        source = self.source
        return admission_operation_standards(
            admission_standard_efforts(source.facts, source.admitted_operation_refs), source.run["run_ref"]
        )

    def rows(self, key):
        """This side's row of every admitted operation (the full-admission scope its saved summary covers)."""
        key = self.source.computation_key(key)
        if key not in self._rows:
            arrangements = self.source.operation_arrangements(key)
            rows = [self._row(key, ref, arrangements.get(ref)) for ref in self.source.admitted_operation_refs]
            self._rows[key] = rows
            self._rows_by_ref[key] = {row["operation_ref"]: row for row in rows}
        return self._rows[key]

    def _row(self, key, ref, task):
        """``ref``'s row on side ``key``: on the admission official plan's side it reads that plan's own evidence and
        every operation its version deferred (``reference_deferred_refs``), on a candidate's side that candidate's."""
        source = self.source
        formal = key == "reference" and source.comparison_mode == "admission_official"
        efforts = {} if key == "reference" else source.operation_efforts(key)
        return project_decision_preparation_row(
            source.facts,
            ref,
            task,
            efforts,
            run_ref=source.run["run_ref"],
            available=source.arrangement_available(key),
            deferred_refs=source.reference_deferred_refs if key == "reference" else source.deferred_refs,
            official=source.official_details if formal else None,
            standards=None if formal else self.current_standards,
            external_group_labels=source.external_group_labels,
            closed_out=ref in source.closed_out_operation_refs,
        )

    def summary(self, key):
        key = self.source.computation_key(key)
        if key not in self._summaries:
            self._summaries[key] = self.source.saved_projection(key, "preparation")
        return self._summaries[key]

    def metrics(self, key):
        """This side's saved preparation metrics, their values whole microseconds (``metric_summary``)."""
        return self.summary(key)["metrics"]

    def demand_us(self, key):
        """This side's work still to arrange in whole microseconds (``preparation_demand``), None while unknown."""
        return self.summary(key)["demand"]["value"]

    def compact(self, key, ref):
        key = self.source.computation_key(key)
        self.rows(key)
        if (
            ref not in self._rows_by_ref[key]
            and key == "reference"
            and self.source.comparison_mode == "admission_official"
        ):
            self._rows_by_ref[key][ref] = self._row(key, ref, self.source.operation_arrangements("reference").get(ref))
        return {
            field: value
            for field, value in self._rows_by_ref[key][ref].items()
            if field not in ("operation_ref", "arranged")
        }

    def public_summary(self):
        """The eight preparation differences are the overview's own (``metric_delta``): each keeps the reason of the
        side missing its value, as the candidates' ``deltas`` and the recommendation's differences do."""
        before, after = (self.summary(key) for key in ("reference", self.source.selected_ref))
        return {
            "scope": "full_admission",
            "before": public_preparation_metrics(before["metrics"]),
            "after": public_preparation_metrics(after["metrics"]),
            "deltas": {
                key: metric_delta(METRIC_DEFINITIONS_BY_KEY[key], value, before["metrics"][key])
                for key, value in after["metrics"].items()
            },
            "role_totals": {
                "before": public_preparation_roles(before["role_totals"]),
                "after": public_preparation_roles(after["role_totals"]),
            },
        }

    def public_coverage(self, key):
        summary = self.summary(key)
        return {"scope": "full_admission", "role_totals": public_preparation_roles(summary["role_totals"])}
