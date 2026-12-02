"""Shared pagination primitives for workbench read models."""

from typing import Any, Dict, Optional


def page_count(total: int, size: int) -> int:
    return max(1, (total + size - 1) // size)


def page_dict(
    number: int,
    size: int,
    total: int,
    *,
    has_more: Optional[bool] = None,
) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "number": number,
        "size": size,
        "total": total,
        "pages": page_count(total, size),
    }
    if has_more is not None:
        result["has_more"] = has_more
    return result
