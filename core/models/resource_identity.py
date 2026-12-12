from __future__ import annotations

import re
from typing import Any, Optional

_CODE_PREFIX_TAIL = re.compile(r"^(?:\s*·\s*|\s+)(\S[\s\S]*)$")


def _text(value: Any) -> str:
    return str(value or "").strip()


def _clean_repeated_id_prefix(rid: str, name: str) -> str:
    if not rid or not name or not name.startswith(rid):
        return name
    remainder = name[len(rid) :]
    if remainder and remainder[0].isspace():
        return remainder.strip()
    return name


def resource_display_label(resource_id: Any, resource_name: Any) -> str:
    """Name first (without a repeated id prefix), else the id; empty when both are missing."""
    rid = _text(resource_id)
    return _clean_repeated_id_prefix(rid, _text(resource_name)) or rid


def _resource_code_label(code: str, name: str) -> str:
    if not code:
        return name
    if not name or name == code:
        return code
    if name.startswith(code):
        match = _CODE_PREFIX_TAIL.match(name[len(code) :])
        if match:
            return f"{code} · {match.group(1)}"
    return f"{code} · {name}"


def resource_search_text(code: Optional[str], name: Optional[str]) -> str:
    """生成与前端 WorkbenchFormat.resourceLabel 同构的资源搜索文本（编码、原名、规范化「编码 · 名称」去重拼接）。"""
    raw_code = code or ""
    raw_name = name or ""
    display = _resource_code_label(raw_code, raw_name)
    terms = []
    for term in (raw_code, raw_name, display):
        if term and term not in terms:
            terms.append(term)
    return " ".join(terms)


__all__ = ["resource_display_label", "resource_search_text"]
