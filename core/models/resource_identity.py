from __future__ import annotations

import re
from typing import Any, Optional

_CODE_PREFIX_TAIL = re.compile(r"^(?:\s*·\s*|\s+)(\S[\s\S]*)$")


def resource_display_label(code: Any, name: Any) -> str:
    """统一资源展示为「编码 · 名称」（与前端 WorkbenchFormat.resourceLabel 同构），两者皆空返回空串。"""
    raw_code = "" if code is None else str(code)
    raw_name = "" if name is None else str(name)
    if not raw_code:
        return raw_name
    if not raw_name or raw_name == raw_code:
        return raw_code
    if raw_name.startswith(raw_code):
        match = _CODE_PREFIX_TAIL.match(raw_name[len(raw_code) :])
        if match:
            return f"{raw_code} · {match.group(1)}"
    return f"{raw_code} · {raw_name}"


def resource_search_text(code: Optional[str], name: Optional[str]) -> str:
    """生成与前端 WorkbenchFormat.resourceLabel 同构的资源搜索文本（编码、原名、规范化「编码 · 名称」去重拼接）。"""
    raw_code = code or ""
    raw_name = name or ""
    display = resource_display_label(raw_code, raw_name)
    terms = []
    for term in (raw_code, raw_name, display):
        if term and term not in terms:
            terms.append(term)
    return " ".join(terms)


__all__ = ["resource_display_label", "resource_search_text"]
