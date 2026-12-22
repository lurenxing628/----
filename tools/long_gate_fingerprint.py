"""Lightweight process-level cache for Node / esbuild runtime discovery.

Kept minimal for existing callers in tests/ and tools/git_hook_checks.py after
removing the legacy long-gate fingerprinting subsystem.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Mapping, Optional, Tuple

from scripts.workbench.node_runtime import (
    SelectedNodeRuntime,
    anchor_node_env,
    effective_path,
    select_node_runtime,
)

_RUNTIME_CACHE: Dict[Tuple[str, str, Tuple[Tuple[str, str], ...]], Any] = {}


def _effective_node_env(environment: Optional[Mapping[str, str]]) -> Dict[str, str]:
    raw = os.environ if environment is None else environment
    return anchor_node_env(raw)


def _cache_key(kind: str, subject: str, env: Mapping[str, str]) -> Tuple[str, str, Tuple[Tuple[str, str], ...]]:
    relevant = (
        ("PATH", effective_path(env)),
        ("WORKBENCH_NODE", str(env.get("WORKBENCH_NODE") or "").strip()),
        ("NODE_OPTIONS", str(env.get("NODE_OPTIONS") or "").strip()),
    )
    return (kind, subject, relevant)


def resolve_cached_node_runtime(
    environment: Optional[Mapping[str, str]] = None,
) -> SelectedNodeRuntime:
    env = _effective_node_env(environment)
    key = _cache_key("node_resolution", os.path.realpath(os.getcwd()), env)
    cached = _RUNTIME_CACHE.get(key)
    if cached is not None:
        return cached
    runtime = select_node_runtime(env)
    _RUNTIME_CACHE[key] = runtime
    return runtime


def resolve_cached_esbuild_platform(
    runtime: Optional[SelectedNodeRuntime],
    environment: Mapping[str, str],
) -> str:
    from scripts.workbench.vendor_react import esbuild_platform_for_runtime

    if runtime is None:
        return esbuild_platform_for_runtime(None, environment)
    env = _effective_node_env(environment)
    key = _cache_key("esbuild_platform", runtime.realpath, env)
    cached = _RUNTIME_CACHE.get(key)
    if cached is not None:
        return cached
    platform_key = esbuild_platform_for_runtime(runtime, env)
    _RUNTIME_CACHE[key] = platform_key
    return platform_key
