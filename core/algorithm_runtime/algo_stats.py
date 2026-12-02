from __future__ import annotations

from typing import Dict


def increment_counter(counts: Dict[str, int], key: str) -> None:
    counts[key] = counts.get(key, 0) + 1
