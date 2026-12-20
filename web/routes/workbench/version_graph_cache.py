"""Out-of-slot shared cache for immutable published official version graph artifacts."""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from core.services.workbench.facts.history_documents import (
    OfficialVersionGraphArtifact,
    build_official_version_graph_artifact,
)
from core.services.workbench.plan.queries import (
    open_window_seed_snapshot,
    read_official_version_graph_inputs,
)
from web.read_cache import CachedValue, WorkbenchReadCache

from .read_budget import PLAN_READ_SLOTS, ReadBudget


def _version_graph_key(version: int) -> Tuple[str, int]:
    return ("official_version_graph", int(version))


def peek_official_version_graph(
    cache: WorkbenchReadCache,
    version: int,
) -> Optional[OfficialVersionGraphArtifact]:
    """Return a resident ``OfficialVersionGraphArtifact`` from LRU without acquiring a slot or reading DB."""
    return cache.get_cached(_version_graph_key(version))


def get_official_version_graph(
    cache: WorkbenchReadCache,
    conn: Any,
    version: int,
    *,
    slot_budget: ReadBudget = PLAN_READ_SLOTS,
    logger: Any = None,
) -> OfficialVersionGraphArtifact:
    """Fetch or compute the immutable graph/frozen-segment/reservation artifact for an official plan version.

    MUST be called outside any active ``ReadBudget.slot()`` to prevent nested slot acquisition.
    """
    ver = int(version)
    key = _version_graph_key(ver)

    def load(
        repo: Any,
        _publish_binding: Any,
    ) -> Tuple[Optional[str], Dict[str, Dict[str, Any]]]:
        return read_official_version_graph_inputs(repo, ver)

    def project(
        loaded: Tuple[Optional[str], Dict[str, Dict[str, Any]]],
    ) -> OfficialVersionGraphArtifact:
        raw_graph, reservations = loaded
        return build_official_version_graph_artifact(ver, raw_graph, reservations)

    return cache.get_or_compute(
        key,
        slot_budget=slot_budget,
        open_snapshot=lambda: open_window_seed_snapshot(conn, logger=logger),
        read_actual_key=lambda _repo: key,
        load=load,
        project=project,
        encode=CachedValue,
    )
