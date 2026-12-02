"""Explicit feature identities for baseline and successor ordering candidates."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict

BATCH_WORKLOAD_BASIS = "batch_workload_v1"
SUCCESSOR_WORKLOAD_BASIS = "operation_successor_v1"


@dataclass(frozen=True)
class GraphReadyFeatureViews:
    """One prepared run's two feature views over the same operations.

    ``successor`` rows measure each operation's remaining work along its successors; ``baseline`` rows measure its
    whole batch's work, so a baseline profile never consumes a successor value.
    """

    successor: Dict[int, Dict[str, Any]]
    baseline: Dict[int, Dict[str, Any]]
