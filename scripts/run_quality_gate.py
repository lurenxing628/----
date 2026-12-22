#!/usr/bin/env python3
"""Full release quality gate orchestrator.

Wave 1 runs all independent static ratchets, merged import-cycle scan, dead-code-islands scan,
debt-ledger sync, Pyright (gate + tools), and Go full gate concurrently via ThreadPoolExecutor.
Wave 2 runs full pytest directly via `tools/check_full_test_debt.py` (`pytest -n auto --dist loadscope`,
enforcing zero failures and zero xfail/xpass).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence, Tuple

if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.workbench.node_runtime import anchor_node_env
from tools.long_gate_paths import GateContext, resolve_repo_root
from tools.quality_gate_shared import (
    ENTRY_FULL_TEST_DEBT,
    QUALITY_GATE_SUMMARY_REL,
    GateCheckSpec,
    QualityGateError,
    build_quality_gate_check_specs,
    now_shanghai_iso,
)
from web.bootstrap.launcher_contract_result import read_runtime_contract_result
from web.bootstrap.launcher_health import probe_runtime_health_result
from web.bootstrap.launcher_lock_result import read_runtime_lock_result
from web.bootstrap.launcher_paths import resolve_runtime_state_paths
from web.bootstrap.launcher_processes import pid_matches_contract, query_pid_state


class RuntimeProbeState(str, Enum):
    ACTIVE = "active"
    STALE = "stale"
    UNKNOWN = "unknown"
    ABSENT = "absent"


_PROBE_PRIORITY = {
    RuntimeProbeState.ABSENT: 0,
    RuntimeProbeState.STALE: 1,
    RuntimeProbeState.UNKNOWN: 2,
    RuntimeProbeState.ACTIVE: 3,
}


@dataclass(frozen=True)
class StepResult:
    check_id: str
    display: str
    returncode: int
    elapsed_s: float
    output: str


def _load_runtime_state(ctx: GateContext) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Dict[str, str]]:
    paths = resolve_runtime_state_paths(ctx.repo_root)
    contract_exists = os.path.exists(paths["contract_path"])
    lock_exists = os.path.exists(paths["lock_path"])
    contract_result = read_runtime_contract_result(ctx.repo_root)
    contract = contract_result.payload if contract_result.ok else None
    lock_result = read_runtime_lock_result(ctx.repo_root)
    lock = lock_result.payload if lock_result.ok else None
    if contract_exists and contract is None:
        raise QualityGateError("仓库根运行时契约存在但无法解析：{}".format(paths["contract_path"]))
    if lock_exists and lock is None:
        raise QualityGateError("仓库根运行时锁存在但无法解析：{}".format(paths["lock_path"]))
    return contract, lock, paths


def _describe_runtime_endpoint(host: Optional[str], port: Optional[int]) -> str:
    host_text = str(host).strip() if host else "未提供"
    port_text = str(port) if port is not None else "未提供"
    return f"host={host_text} port={port_text}"


def _describe_cleanup_hint(paths: Dict[str, str]) -> str:
    return (
        "请先确认仓库根没有活动 APS 实例；若确认仅为陈旧痕迹，可手动删除后重试："
        f"contract={paths['contract_path']} lock={paths['lock_path']}"
    )


def _describe_uncertain_reason(
    pid_state: RuntimeProbeState, health_state: RuntimeProbeState, exe_path: str
) -> str:
    reasons: List[str] = []
    if pid_state == RuntimeProbeState.UNKNOWN:
        reasons.append("缺少 exe_path 或无法确认 PID 对应可执行文件路径" if not exe_path else "无法确认 PID 对应可执行文件路径")
    if health_state == RuntimeProbeState.ABSENT:
        reasons.append("缺少运行时契约，无法做健康探测")
    return "；".join(reasons)


def _pid_signal(payload: Optional[Dict[str, Any]]) -> Tuple[RuntimeProbeState, Optional[int], Optional[bool], str]:
    if not payload:
        return RuntimeProbeState.ABSENT, None, None, ""
    pid = payload["pid"]
    exe_path = str(payload.get("exe_path") or "").strip()
    pid_state = query_pid_state(pid, state_dir=None)
    if pid_state is False:
        return RuntimeProbeState.STALE, pid, False, exe_path
    if pid_state is None or not exe_path:
        return RuntimeProbeState.UNKNOWN, pid, None, exe_path
    pid_match = pid_matches_contract(pid, exe_path, state_dir=None)
    if pid_match is False:
        return RuntimeProbeState.STALE, pid, False, exe_path
    if pid_match is True:
        return RuntimeProbeState.ACTIVE, pid, True, exe_path
    return RuntimeProbeState.UNKNOWN, pid, None, exe_path


def _effective_pid_signal(
    contract: Optional[Dict[str, Any]],
    lock: Optional[Dict[str, Any]],
) -> Tuple[RuntimeProbeState, Optional[int], Optional[bool], str]:
    contract_sig = _pid_signal(contract)
    if lock is None:
        return contract_sig
    if contract is None:
        return _pid_signal(lock)
    if (lock["pid"], str(lock.get("exe_path") or "").strip()) == (contract_sig[1], contract_sig[3]):
        return contract_sig
    lock_sig = _pid_signal(lock)
    return lock_sig if _PROBE_PRIORITY[lock_sig[0]] > _PROBE_PRIORITY[contract_sig[0]] else contract_sig


def _health_signal(contract: Optional[Dict[str, Any]]) -> Tuple[RuntimeProbeState, Optional[str], Optional[int]]:
    if not contract:
        return RuntimeProbeState.ABSENT, None, None
    host = contract["host"]
    port = contract["port"]
    healthy = probe_runtime_health_result(f"http://{host}:{port}", timeout_s=1.0, log_failures=True).ok
    return (RuntimeProbeState.ACTIVE if healthy else RuntimeProbeState.STALE), host, port


def _assert_no_active_runtime(ctx: GateContext) -> None:
    contract, lock, paths = _load_runtime_state(ctx)
    if contract is None and lock is None:
        return

    contract_pid_state, contract_pid, _contract_match, contract_exe = _pid_signal(contract)
    health_state, host, port = _health_signal(contract)
    endpoint_text = _describe_runtime_endpoint(host, port)
    cleanup_hint = _describe_cleanup_hint(paths)

    if (
        contract_pid_state == RuntimeProbeState.ACTIVE and health_state == RuntimeProbeState.STALE
    ) or (
        contract_pid_state == RuntimeProbeState.STALE and health_state == RuntimeProbeState.ACTIVE
    ):
        raise QualityGateError(
            "活动实例判定出现矛盾："
            f"pid_state={contract_pid_state.value} health_state={health_state.value} "
            f"pid={contract_pid} {endpoint_text} exe_path={contract_exe}。{cleanup_hint}"
        )
    if contract_pid_state == RuntimeProbeState.UNKNOWN and health_state != RuntimeProbeState.ACTIVE:
        reason_text = _describe_uncertain_reason(contract_pid_state, health_state, contract_exe)
        raise QualityGateError(
            "活动实例判定不确定："
            f"pid_state={contract_pid_state.value} health_state={health_state.value} "
            f"pid={contract_pid} {endpoint_text} exe_path={contract_exe}"
            + (f"；原因：{reason_text}" if reason_text else "")
            + f"。{cleanup_hint}"
        )
    if contract_pid_state == RuntimeProbeState.ACTIVE or health_state == RuntimeProbeState.ACTIVE:
        raise QualityGateError(
            f"检测到仓库根存在活动 APS 实例，请先退出后再执行门禁：pid={contract_pid} {endpoint_text} exe_path={contract_exe}"
        )

    if lock is not None and (
        contract is None or (lock["pid"], str(lock.get("exe_path") or "").strip()) != (contract_pid, contract_exe)
    ):
        lock_pid_state, lock_pid, _lock_match, lock_exe = _pid_signal(lock)
        if lock_pid_state == RuntimeProbeState.UNKNOWN:
            reason_text = _describe_uncertain_reason(lock_pid_state, RuntimeProbeState.ABSENT, lock_exe)
            raise QualityGateError(
                "活动实例判定不确定："
                f"pid_state={lock_pid_state.value} health_state={health_state.value} "
                f"pid={lock_pid} {endpoint_text} exe_path={lock_exe}"
                + (f"；原因：{reason_text}" if reason_text else "")
                + f"。{cleanup_hint}"
            )
        if lock_pid_state == RuntimeProbeState.ACTIVE:
            raise QualityGateError(
                f"检测到仓库根存在活动 APS 实例，请先退出后再执行门禁：pid={lock_pid} {endpoint_text} exe_path={lock_exe}"
            )

    print(
        "提示：检测到仓库根存在陈旧运行时痕迹，将继续执行；未自动删除：contract={} lock={}".format(
            paths["contract_path"], paths["lock_path"]
        ),
        flush=True,
    )


def _gate_env() -> Dict[str, str]:
    env = anchor_node_env(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("APS_SKIP_QUALITY_GATE", None)
    return env


def _git_head_sha(ctx: GateContext) -> str:
    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ctx.repo_root,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    if completed.returncode != 0:
        raise QualityGateError("无法读取 HEAD commit：" + (completed.stderr or completed.stdout).strip())
    return completed.stdout.strip()


def _git_status_lines(ctx: GateContext) -> List[str]:
    completed = subprocess.run(
        ["git", "status", "--short"],
        cwd=ctx.repo_root,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    if completed.returncode != 0:
        raise QualityGateError("无法读取 git status --short：" + (completed.stderr or completed.stdout).strip())
    return [line for line in completed.stdout.splitlines() if line.strip()]


def _resolve_args(spec: GateCheckSpec, *, no_xdist: bool = False) -> List[str]:
    args = [sys.executable, *spec.args[1:]] if spec.args and spec.args[0] == "python" else list(spec.args)
    if no_xdist and spec.check_id == ENTRY_FULL_TEST_DEBT:
        args.append("--no-xdist")
    return args


def _run_spec_captured(ctx: GateContext, spec: GateCheckSpec, env: Dict[str, str]) -> StepResult:
    started = time.monotonic()
    completed = subprocess.run(
        _resolve_args(spec),
        cwd=ctx.repo_root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    elapsed = time.monotonic() - started
    return StepResult(
        check_id=spec.check_id,
        display=spec.display,
        returncode=int(completed.returncode),
        elapsed_s=round(elapsed, 3),
        output=completed.stdout or "",
    )


def _run_spec_streaming(
    ctx: GateContext,
    spec: GateCheckSpec,
    env: Dict[str, str],
    *,
    no_xdist: bool = False,
) -> StepResult:
    started = time.monotonic()
    process = subprocess.Popen(
        _resolve_args(spec, no_xdist=no_xdist),
        cwd=ctx.repo_root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    captured: List[str] = []
    assert process.stdout is not None
    for line in process.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        captured.append(line)
    process.stdout.close()
    returncode = int(process.wait())
    elapsed = time.monotonic() - started
    return StepResult(
        check_id=spec.check_id,
        display=spec.display,
        returncode=returncode,
        elapsed_s=round(elapsed, 3),
        output="".join(captured),
    )


def plan_gate_waves(
    repo_root: str,
    *,
    allow_dirty_worktree: bool = False,
    skip_pytest: bool = False,
) -> Tuple[List[GateCheckSpec], Optional[GateCheckSpec]]:
    """将全量门禁分为 Wave 1（并发静态/类型/Go 组）与 Wave 2（全量 pytest）。"""
    all_specs = build_quality_gate_check_specs(repo_root, allow_dirty_worktree=allow_dirty_worktree)
    parallel_specs = [spec for spec in all_specs if spec.check_id != ENTRY_FULL_TEST_DEBT]
    pytest_spec = None if skip_pytest else next((spec for spec in all_specs if spec.check_id == ENTRY_FULL_TEST_DEBT), None)
    return parallel_specs, pytest_spec


def _write_summary(
    ctx: GateContext,
    *,
    head_sha: str,
    worktree_clean: bool,
    status: str,
    steps: Sequence[StepResult],
    wall_elapsed_s: float,
) -> str:
    abs_path = os.path.join(ctx.repo_root, QUALITY_GATE_SUMMARY_REL.replace("\\", "/").replace("/", os.sep))
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    payload: Dict[str, Any] = {
        "schema_version": 8,
        "generated_at": now_shanghai_iso(),
        "head_sha": head_sha,
        "worktree_clean": worktree_clean,
        "proof_mode": "clean_worktree" if worktree_clean else "dirty_diagnostic",
        "status": status,
        "wall_elapsed_s": round(wall_elapsed_s, 3),
        "steps": [
            {
                "check_id": step.check_id,
                "display": step.display,
                "returncode": step.returncode,
                "elapsed_s": step.elapsed_s,
            }
            for step in steps
        ],
    }
    temp_path = f"{abs_path}.tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temp_path, abs_path)
    return QUALITY_GATE_SUMMARY_REL.replace("\\", "/")


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="APS full release quality gate (concurrent static/Go + direct pytest)")
    parser.add_argument(
        "--fast-precheck",
        action="store_true",
        help="run fast static precheck only; this is not a full quality gate proof",
    )
    parser.add_argument("--require-clean-worktree", action="store_true", help="require a clean worktree")
    parser.add_argument(
        "--allow-dirty-worktree",
        action="store_true",
        help="allow a dirty worktree for diagnostic runs (does not claim clean proof)",
    )
    parser.add_argument("--skip-pytest", action="store_true", help="only run Wave 1 (static + pyright + Go gate)")
    parser.add_argument("--no-xdist", action="store_true", help="disable pytest-xdist for full pytest")
    parser.add_argument("--max-workers", type=int, default=0, help="override ThreadPoolExecutor worker count")
    # 兼容旧命令行参数，平滑过渡到 Phase B 文档清理。
    parser.add_argument("--long-gate-cache", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--no-long-gate-cache", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--no-resume", action="store_true", help=argparse.SUPPRESS)

    parsed = parser.parse_args(list(argv) if argv is not None else None)
    if parsed.require_clean_worktree and parsed.allow_dirty_worktree:
        parser.error("--require-clean-worktree and --allow-dirty-worktree are mutually exclusive")
    if parsed.fast_precheck and (parsed.require_clean_worktree or parsed.allow_dirty_worktree or parsed.skip_pytest):
        parser.error("--fast-precheck cannot be combined with full-gate options")
    return parsed


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    if args.fast_precheck:
        from tools import fast_static_precheck

        return int(fast_static_precheck.main([]))

    ctx = GateContext(resolve_repo_root())
    wall_started = time.monotonic()
    allow_dirty = bool(args.allow_dirty_worktree)

    try:
        _assert_no_active_runtime(ctx)
        head_sha = _git_head_sha(ctx)
        status_lines = _git_status_lines(ctx)
    except QualityGateError as exc:
        print(f"[quality-gate] ERROR: {exc}", file=sys.stderr, flush=True)
        return 2

    worktree_clean = len(status_lines) == 0
    if not allow_dirty and not worktree_clean:
        sample = ", ".join(status_lines[:6])
        print(
            "[quality-gate] ERROR: 工作区不干净，禁止声明 clean-worktree proof"
            f"（如需诊断跑请加 --allow-dirty-worktree）：{sample}",
            file=sys.stderr,
            flush=True,
        )
        return 2

    env = _gate_env()
    parallel_specs, pytest_spec = plan_gate_waves(
        ctx.repo_root,
        allow_dirty_worktree=allow_dirty,
        skip_pytest=bool(args.skip_pytest),
    )

    workers = args.max_workers if args.max_workers > 0 else min(len(parallel_specs), max(4, os.cpu_count() or 4))
    print(
        f"[quality-gate] Wave 1: running {len(parallel_specs)} checks concurrently (workers={workers})",
        flush=True,
    )
    wave1_started = time.monotonic()
    wave1_results: Dict[int, StepResult] = {}
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_map = {
            executor.submit(_run_spec_captured, ctx, spec, env): idx
            for idx, spec in enumerate(parallel_specs)
        }
        for future in as_completed(future_map):
            idx = future_map[future]
            res = future.result()
            wave1_results[idx] = res
            tag = "PASS" if res.returncode == 0 else f"FAIL(rc={res.returncode})"
            print(f"  - [{tag}] {res.check_id} ({res.elapsed_s:.2f}s)", flush=True)

    ordered_results: List[StepResult] = [wave1_results[idx] for idx in range(len(parallel_specs))]
    wave1_elapsed = time.monotonic() - wave1_started
    print(f"[quality-gate] Wave 1 finished in {wave1_elapsed:.2f}s", flush=True)

    failed_wave1 = [res for res in ordered_results if res.returncode != 0]
    if failed_wave1:
        for res in failed_wave1:
            print(f"\n[quality-gate] FAILED: {res.check_id} ({res.display})", file=sys.stderr, flush=True)
            if res.output.strip():
                sys.stderr.write(res.output)
                if not res.output.endswith("\n"):
                    sys.stderr.write("\n")
                sys.stderr.flush()
        _write_summary(
            ctx,
            head_sha=head_sha,
            worktree_clean=worktree_clean,
            status="failed",
            steps=ordered_results,
            wall_elapsed_s=time.monotonic() - wall_started,
        )
        return failed_wave1[0].returncode

    if pytest_spec is not None:
        print(f"[quality-gate] Wave 2: {pytest_spec.display}", flush=True)
        pytest_result = _run_spec_streaming(ctx, pytest_spec, env, no_xdist=bool(args.no_xdist))
        ordered_results.append(pytest_result)
        if pytest_result.returncode != 0:
            _write_summary(
                ctx,
                head_sha=head_sha,
                worktree_clean=worktree_clean,
                status="failed",
                steps=ordered_results,
                wall_elapsed_s=time.monotonic() - wall_started,
            )
            print(
                f"[quality-gate] FAILED: {pytest_result.check_id} rc={pytest_result.returncode}",
                file=sys.stderr,
                flush=True,
            )
            return pytest_result.returncode

    wall_elapsed = time.monotonic() - wall_started
    summary_rel = _write_summary(
        ctx,
        head_sha=head_sha,
        worktree_clean=worktree_clean,
        status="passed",
        steps=ordered_results,
        wall_elapsed_s=wall_elapsed,
    )
    proof_note = "clean-worktree proof" if worktree_clean else "dirty-worktree diagnostic (not clean proof)"
    print(f"[quality-gate] PASSED ({proof_note}) in {wall_elapsed:.2f}s; summary={summary_rel}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
