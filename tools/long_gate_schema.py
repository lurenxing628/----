from __future__ import annotations

import base64
import json
import math
import os
from typing import Any, Dict, List, Sequence

from tools.long_gate_paths import real_repo_root


def canonical_content(payload: Any) -> str:
    """Return canonical JSON text used by ledger/entry comparisons."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def decode_nul_paths(output: bytes) -> List[str]:
    return [raw.decode("utf-8", errors="replace") for raw in bytes(output or b"").split(b"\0") if raw]


def _validate_json_value(value: Any) -> None:
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ValueError(f"Out of range float values are not JSON compliant: {value!r}")
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _validate_json_value(item)
        return
    if isinstance(value, dict):
        if not all(type(key) is str for key in value):
            canonical_content(value)
            return
        for item in value.values():
            _validate_json_value(item)
        return
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _validated_content_equal(left: Any, right: Any) -> bool:
    if left is right:
        return True
    if left is None or right is None:
        return left is right
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left is right
    if isinstance(left, int):
        return isinstance(right, int) and not isinstance(right, bool) and left == right
    if isinstance(left, float):
        if not isinstance(right, float):
            return False
        if left == 0.0 and right == 0.0:
            return math.copysign(1.0, left) == math.copysign(1.0, right)
        return left == right
    if isinstance(left, str):
        return isinstance(right, str) and left == right
    if isinstance(left, (list, tuple)):
        if not isinstance(right, (list, tuple)) or len(left) != len(right):
            return False
        return all(_validated_content_equal(l_item, r_item) for l_item, r_item in zip(left, right))
    if isinstance(left, dict):
        if not isinstance(right, dict):
            return False
        if not (all(type(key) is str for key in left) and all(type(key) is str for key in right)):
            return canonical_content(left) == canonical_content(right)
        if len(left) != len(right) or left.keys() != right.keys():
            return False
        return all(_validated_content_equal(left[key], right[key]) for key in left)
    return False


def content_equal(left: Any, right: Any) -> bool:
    _validate_json_value(left)
    _validate_json_value(right)
    return _validated_content_equal(left, right)


def _path_version_row(repo_root: str, rel_path: str) -> Dict[str, Any]:
    root = real_repo_root(repo_root)
    normalized = str(rel_path or "").replace("\\", "/")
    abs_path = (
        os.path.abspath(normalized)
        if os.path.isabs(normalized)
        else os.path.join(root, normalized.replace("/", os.sep))
    )
    if not os.path.exists(abs_path):
        return {"path": normalized, "exists": False, "kind": "missing"}
    if os.path.isfile(abs_path):
        with open(abs_path, "rb") as handle:
            encoded = base64.b64encode(handle.read()).decode("ascii")
        return {"path": normalized, "exists": True, "kind": "file", "content_base64": encoded}
    return {"path": normalized, "exists": True, "kind": "directory" if os.path.isdir(abs_path) else "other"}


def version_rows_for_paths(repo_root: str, rel_paths: Sequence[str]) -> List[Dict[str, Any]]:
    return [_path_version_row(repo_root, str(path)) for path in list(rel_paths or [])]
