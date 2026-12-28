"""Coordinate the saved resource view and summary in one archived read scope."""

from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Dict, Optional, Tuple

from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.local_datetime import LocalWindow

from .decision import decision_summary, materialize_summary
from .decision_queries import parse_page
from .decision_resources import (
    AdmittedResourceFilters,
    admit_resource_filters,
    materialize_resource_details,
    parse_heatmap_size,
    resource_details,
    resource_view,
)
from .decision_session import decision_source
from .decision_source import AdmittedDecisionQuery


def parse_resource_workspace_query(query):
    """Validate and normalize the saved resource-view query parameters before any run lookup."""
    fields = (
        "resource_kind",
        "resource_ref",
        "pressure_filter",
        "sort",
        "order",
        "grain",
        "pressure_threshold",
        "display_start",
        "display_end",
    )
    admitted = admit_resource_filters("resources", **{key: query[key] for key in fields if key in query})
    filters = admitted.filters
    value = {key: filters[key] for key in fields if filters[key] is not None}
    value.update(
        page=parse_page(query.get("page", 1)),
        size=parse_page(query.get("size", 20), size=True),
        heatmap_page=parse_page(query.get("heatmap_page", 1)),
        heatmap_size=parse_heatmap_size(query.get("heatmap_size", 7)),
    )
    return value, admitted


def normalize_saved_resource_view(
    saved_view,
    source,
    *,
    display_window: Optional[LocalWindow],
):
    """Drop only the same expired references and display range as storedQuery."""
    resource_ref = saved_view.get("resource_ref")
    drop_resource = (
        resource_ref is not None and resource_ref not in source.scope["resource_refs"][saved_view["resource_kind"]]
    )
    win_start, win_end = source.window_bounds
    drop_display = display_window is not None and (display_window.start < win_start or display_window.end > win_end)
    if not drop_resource and not drop_display:
        return saved_view, display_window
    value = dict(saved_view)
    effective_display = display_window
    if drop_resource:
        value.pop("resource_ref")
        value["page"] = 1
    if drop_display:
        value.pop("display_start")
        value.pop("display_end")
        value["heatmap_page"] = 1
        effective_display = None
    return value, effective_display


@dataclass(frozen=True)
class ResourceWorkspaceLoad:
    """The summary and its saved resource view read in one snapshot: the effective saved view and the resource
    view's own error (an invalid view stays beside the summary), with their projections over the sealed source."""

    effective: Dict[str, Any]
    error: Optional[WorkbenchCommandRejected]
    _summary: Callable[[], Dict[str, Any]]
    _resource: Optional[Callable[[], Dict[str, Any]]]

    def project(self) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], Optional[WorkbenchCommandRejected]]:
        """The summary, the resource view (None when not shown) and the resource view's error."""
        summary = self._summary()
        if self._resource is None:
            return summary, None, self.error
        try:
            return summary, self._resource(), self.error
        except WorkbenchCommandRejected as exc:
            return summary, None, exc


def load_resource_workspace(
    conn,
    run_ref,
    *,
    saved_view,
    admitted_filters: AdmittedResourceFilters,
    admitted_query: AdmittedDecisionQuery,
) -> ResourceWorkspaceLoad:
    source = decision_source(conn, run_ref, admitted_query=admitted_query)
    source.preload_official()
    effective, effective_display = normalize_saved_resource_view(
        saved_view,
        source,
        display_window=admitted_filters.display_window,
    )
    working_filters = (
        admitted_filters.filters
        if effective is saved_view
        else {
            **admitted_filters.filters,
            "resource_ref": effective.get("resource_ref"),
            "display_start": effective.get("display_start"),
            "display_end": effective.get("display_end"),
        }
    )
    focus_window = (
        (effective_display.start, effective_display.end) if effective_display is not None else source.window_bounds
    )
    view, error = None, None
    if source.selected is not None:
        try:
            working_filters, view = resource_view(
                working_filters,
                focus_window,
                heatmap_page=effective["heatmap_page"],
                heatmap_size=effective["heatmap_size"],
            )
        except WorkbenchCommandRejected as exc:
            error = exc
    materialize_summary(source)
    resource = None
    if view is not None:
        try:
            selected_resource = (
                source.resources.resource(working_filters["resource_ref"], working_filters["resource_kind"])
                if working_filters["resource_ref"] is not None
                else None
            )
            materialize_resource_details(source, working_filters, selected_resource)
            resource = partial(
                resource_details,
                source,
                working_filters,
                view,
                selected_resource=selected_resource,
                page=effective["page"],
                size=effective["size"],
            )
        except WorkbenchCommandRejected as exc:
            error = exc
    source.seal()
    return ResourceWorkspaceLoad(effective, error, partial(decision_summary, source), resource)
