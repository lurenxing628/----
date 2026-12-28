#!/usr/bin/env python3
"""Run the fast local development gate.

This script is intentionally smaller than scripts/run_quality_gate.py:
- Runs the fast static ratchets (`DAILY_FAST_RATCHET_CHECK_IDS`) concurrently via ThreadPoolExecutor (~10s wall clock).
- Keeps slow scans (scan_dead_code_islands, scan_import_cycles --all-scopes) in run_quality_gate.py.
- Uses `tools/run_solver_go_gate.py --mode daily` when Go files change.
- Runs the two smoke checks in one process and parallelizes impact tests with pytest-xdist.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Sequence, Tuple

if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.daily_gate_scope import (
    ChangedPathSet,
    DailyGateScope,
    plan_daily_gate_scope,
    pre_push_diff_paths,
    with_local_changes,
)
from tools.long_gate_paths import GateContext, resolve_repo_root
from tools.quality_gate_shared import (
    PYTEST_XDIST_ARGS,
    GateCheckSpec,
    build_gate_env,
    daily_fast_ratchet_specs,
    debt_ledger_sync_spec,
    extract_passed_test_count,
    solver_go_gate_spec,
    xdist_available,
)

# 改动生产代码、前端或配置时默认合并这两项真实应用冒烟（纯文档、*_test.go、cmd/gatecheck/** 与单改测试文件不追加）。
FOCUSED_PYTEST_NODEIDS: Tuple[str, ...] = (
    "tests/app_runtime/test_runtime_delivery_contracts.py::test_app_create_app_smoke",
    "tests/app_runtime/test_frontend_offline_static_assets.py::test_frontend_static_assets_are_offline_local",
)


def build_fast_static_commands(scope: DailyGateScope, specs: Sequence[GateCheckSpec]) -> List[Tuple[str, List[str]]]:
    """构造可并发执行的快静态检查批（staged artifacts + ruff + 快棘轮集合 + debt ledger sync）。"""
    ruff_plan = scope.ruff_plan
    commands: List[Tuple[str, List[str]]] = [
        (
            "block staged runtime artifacts",
            [sys.executable, "tools/git_hook_checks.py", "check-staged-artifacts"],
        )
    ]
    changed = scope.changed
    paths = [
        p
        for p in changed.paths
        if p.endswith((".py", ".pyi", ".go", ".js", ".jsx", ".css"))
        or p
        in (
            "biome.json",
            "scripts/workbench/package.json",
            "pyproject.toml",
            "ruff.toml",
            ".ruff.toml",
            "requirements-dev.txt",
        )
    ]
    if not changed.scope_known or paths:
        # 大规模迁移按全仓检查，避免超过 Windows 命令行长度。
        if not changed.scope_known or len(subprocess.list2cmdline(paths)) > 30000:
            paths = []
        commands.append(("source_format", [sys.executable, "tools/git_hook_checks.py", "check-format", "--", *paths]))
    if ruff_plan.all_files:
        commands.append(("ruff check full", [sys.executable, "-m", "ruff", "check"]))
    elif ruff_plan.target_paths:
        commands.append(
            (
                "ruff check changed files",
                [sys.executable, "-m", "ruff", "check", "--force-exclude", "--", *ruff_plan.target_paths],
            )
        )
    selected_scanners = set(ruff_plan.boundary_scanners)
    commands.extend(
        (spec.check_id, [sys.executable, *spec.args[1:]]) for spec in specs if spec.check_id in selected_scanners
    )
    if scope.debt_ledger_sync:
        ledger_check = debt_ledger_sync_spec()
        commands.append((ledger_check.check_id, [sys.executable, *ledger_check.args[1:]]))
    return commands


def build_pytest_command(
    required_targets: Sequence[str],
    *,
    use_xdist: Optional[bool] = None,
    include_focused: bool = True,
) -> Tuple[str, List[str]]:
    covered_files = {target for target in required_targets if "::" not in target}
    pytest_targets = list(required_targets)
    if include_focused:
        for nodeid in FOCUSED_PYTEST_NODEIDS:
            if nodeid not in pytest_targets and nodeid.split("::", 1)[0] not in covered_files:
                pytest_targets.append(nodeid)

    enable_xdist = xdist_available() if use_xdist is None else bool(use_xdist)
    command = [sys.executable, "-m", "pytest", "-q", "-rfE", "--color=no"]
    if enable_xdist and required_targets and len(pytest_targets) >= 2:
        command.extend(PYTEST_XDIST_ARGS)
    command.extend(pytest_targets)
    if required_targets and include_focused:
        label = "impact and focused pytest"
    elif required_targets:
        label = "direct pytest"
    else:
        label = "focused pytest"
    return label, command


def _commands(
    scope: DailyGateScope,
    specs: Sequence[GateCheckSpec],
    *,
    use_xdist: Optional[bool] = None,
) -> Tuple[List[Tuple[str, List[str]]], List[Tuple[str, List[str]]]]:
    fast_static = build_fast_static_commands(scope, specs)
    sequential: List[Tuple[str, List[str]]] = []
    if scope.solver_go_gate:
        go_gate = solver_go_gate_spec(
            mode="daily",
            include_gatecheck_tests=scope.solver_go_gatecheck_tests,
        )
        sequential.append((go_gate.check_id, [sys.executable, *go_gate.args[1:]]))
    # 纯文档、*_test.go 或 solver_go/cmd/gatecheck/**（target_paths == [] 且范围已知）不追加 pytest，真正 0 pytest。
    if scope.impact_plan.target_paths:
        include_focused = scope.impact_plan.selected_group_ids != ["direct_test"]
        sequential.append(
            build_pytest_command(
                scope.impact_plan.target_paths,
                use_xdist=use_xdist,
                include_focused=include_focused,
            )
        )
    elif not scope.changed.scope_known:
        sequential.append(build_pytest_command((), use_xdist=use_xdist, include_focused=True))
    return fast_static, sequential


_FAILED_SUMMARY_RE = re.compile(r"^(FAILED|ERROR)\s+(\S+)")


def _extract_failed_nodeids(output: str) -> List[str]:
    found: List[str] = []
    for raw_line in str(output or "").splitlines():
        match = _FAILED_SUMMARY_RE.match(raw_line.strip())
        if not match:
            continue
        target = match.group(2)
        if "::" not in target and not target.endswith(".py"):
            continue
        entry = f"{match.group(1)} {target}"
        if entry not in found:
            found.append(entry)
    return found


def _failure_log_path(repo_root: str) -> Optional[str]:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        common_dir = completed.stdout.strip()
        if completed.returncode != 0 or not common_dir:
            return None
        if not os.path.isabs(common_dir):
            common_dir = os.path.join(repo_root, common_dir)
        cache_dir = os.path.join(os.path.abspath(common_dir), "aps-hook-cache")
        os.makedirs(cache_dir, exist_ok=True)
        return os.path.join(cache_dir, "daily-gate-last-failure.log")
    except Exception:
        return None


def _persist_failure_log(log_path: Optional[str], chunks: Sequence[str]) -> Optional[str]:
    if not log_path:
        return None
    try:
        with open(log_path, "w", encoding="utf-8", errors="replace") as handle:
            handle.write("".join(chunks))
    except OSError:
        return None
    return log_path


def _remove_failure_log(log_path: Optional[str]) -> None:
    if not log_path:
        return
    try:
        if os.path.isfile(log_path):
            os.remove(log_path)
    except OSError:
        pass


def _run_step_captured(
    repo_root: str,
    label: str,
    command: Sequence[str],
    env: Dict[str, str],
) -> Tuple[str, int, str, float]:
    started = time.monotonic()
    completed = subprocess.run(
        list(command),
        cwd=repo_root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    elapsed = time.monotonic() - started
    return label, int(completed.returncode), completed.stdout or "", elapsed


def run_parallel_static_batch(
    repo_root: str,
    commands: Sequence[Tuple[str, Sequence[str]]],
    env: Dict[str, str],
    *,
    max_workers: Optional[int] = None,
) -> Tuple[int, List[Tuple[str, int, str, float]], float]:
    if not commands:
        return 0, [], 0.0
    workers = max_workers if max_workers is not None else min(len(commands), max(4, os.cpu_count() or 4))
    batch_started = time.monotonic()
    results_by_index: Dict[int, Tuple[str, int, str, float]] = {}
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_map = {
            executor.submit(_run_step_captured, repo_root, label, cmd, env): idx
            for idx, (label, cmd) in enumerate(commands)
        }
        for future in as_completed(future_map):
            idx = future_map[future]
            results_by_index[idx] = future.result()
    ordered = [results_by_index[idx] for idx in range(len(commands))]
    wall_elapsed = time.monotonic() - batch_started
    first_rc = next((rc for _label, rc, _out, _sec in ordered if rc != 0), 0)
    return first_rc, ordered, wall_elapsed


def _run_step_streaming(repo_root: str, command: Sequence[str], env: Dict[str, str]) -> Tuple[int, str]:
    if (
        sys.platform == "win32"
        and list(command[1:3]) == ["-m", "pytest"]
        and len(subprocess.list2cmdline(command)) >= 32767
    ):
        with tempfile.TemporaryDirectory(prefix="aps-pytest-args-") as argument_dir:
            argument_file = os.path.join(argument_dir, "pytest.args")
            with open(argument_file, "w", encoding="utf-8") as handle:
                handle.write("\n".join(command[3:]) + "\n")
            return _run_step_streaming(repo_root, [*command[:3], "@" + argument_file], env)
    process = subprocess.Popen(
        list(command),
        cwd=repo_root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    captured: List[str] = []
    stream = process.stdout
    assert stream is not None
    for line in stream:
        sys.stdout.write(line)
        sys.stdout.flush()
        captured.append(line)
    stream.close()
    return int(process.wait()), "".join(captured)


def _read_pre_push_scope(path: str) -> ChangedPathSet:
    with open(path, encoding="utf-8") as handle:
        scope = json.load(handle)
    if not isinstance(scope, dict) or type(scope.get("scope_known")) is not bool:
        raise ValueError("scope_known must be a boolean")
    paths = scope.get("changed_paths")
    if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
        raise ValueError("changed_paths must be a list of strings")
    if not isinstance(scope.get("reason"), str):
        raise ValueError("reason must be a string")
    return ChangedPathSet(paths, scope["scope_known"], scope["reason"])


def _parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the fast local development gate.")
    parser.add_argument("--pre-push-from-ref", default="")
    parser.add_argument("--pre-push-to-ref", default="")
    parser.add_argument("--pre-push-remote-name", default="")
    parser.add_argument("--pre-push-scope-file", default="", help=argparse.SUPPRESS)
    parser.add_argument(
        "--static-only",
        action="store_true",
        help="only run the concurrent fast static ratchets without Go gate or pytest",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    args.pre_push_scope = None
    if args.pre_push_scope_file:
        try:
            args.pre_push_scope = _read_pre_push_scope(args.pre_push_scope_file)
        except (OSError, ValueError) as exc:
            parser.error("cannot read --pre-push-scope-file: " + str(exc))
    return args


def daily_gate_scope_for_args(
    repo_root: str, args: argparse.Namespace, specs: Sequence[GateCheckSpec]
) -> DailyGateScope:
    target = (
        args.pre_push_scope
        if args.pre_push_scope is not None
        else pre_push_diff_paths(repo_root, args.pre_push_from_ref, args.pre_push_to_ref, args.pre_push_remote_name)
    )
    return plan_daily_gate_scope(repo_root, with_local_changes(repo_root, target), specs)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    print("FAST DAILY GATE ONLY: not final clean proof", flush=True)
    print("快速日常门禁并发执行快棘轮与细粒度测试，不声明全量封板证明。", flush=True)
    print(
        "最终收口必须运行：PYTHONDONTWRITEBYTECODE=1 PYTHONUTF8=1 PYTHONIOENCODING=utf-8 "
        ".venv/bin/python scripts/run_quality_gate.py --require-clean-worktree",
        flush=True,
    )

    env = build_gate_env()
    ctx = GateContext(resolve_repo_root())
    specs = daily_fast_ratchet_specs()
    scope = daily_gate_scope_for_args(ctx.repo_root, args, specs)
    impact_plan = scope.impact_plan
    ruff_plan = scope.ruff_plan

    if impact_plan.target_paths:
        mode = "all required groups" if impact_plan.all_required_groups else "matched groups"
        print(
            f"[daily-fast-gate] impact pytest: {mode}; "
            f"groups={','.join(impact_plan.selected_group_ids)}; "
            f"targets={len(impact_plan.target_paths)}; reason={impact_plan.reason}",
            flush=True,
        )
    else:
        print("[daily-fast-gate] impact pytest: skipped; reason=" + impact_plan.reason, flush=True)
    if ruff_plan.all_files:
        print("[daily-fast-gate] ruff: full; reason=" + ruff_plan.reason, flush=True)
    elif ruff_plan.target_paths:
        print(
            f"[daily-fast-gate] ruff: changed files; targets={len(ruff_plan.target_paths)}; reason={ruff_plan.reason}",
            flush=True,
        )
    else:
        print("[daily-fast-gate] ruff: skipped; reason=" + ruff_plan.reason, flush=True)
    print("[daily-fast-gate] solver_go gate: " + ("run (daily)" if scope.solver_go_gate else "skipped"), flush=True)
    print("[daily-fast-gate] debt ledger sync: " + ("run" if scope.debt_ledger_sync else "skipped"), flush=True)

    failure_log = _failure_log_path(ctx.repo_root)
    run_log: List[str] = []

    def _announce_failure_log() -> None:
        saved = _persist_failure_log(failure_log, run_log)
        if saved:
            print(f"[daily-fast-gate] 完整输出已留存：{saved}", file=sys.stderr, flush=True)

    fast_static_commands, sequential_commands = _commands(scope, specs)
    if fast_static_commands:
        labels = ", ".join(label for label, _cmd in fast_static_commands)
        print(
            f"[daily-fast-gate] parallel fast static ({len(fast_static_commands)} checks): {labels}",
            flush=True,
        )
        batch_rc, results, wall_elapsed = run_parallel_static_batch(ctx.repo_root, fast_static_commands, env)
        for label, rc, step_output, elapsed in results:
            status = "PASS" if rc == 0 else f"FAIL(rc={rc})"
            print(f"  - [{status}] {label} ({elapsed:.2f}s)", flush=True)
            run_log.append(f"\n# [parallel] {label} ({elapsed:.2f}s, rc={rc})\n")
            run_log.append(step_output)
            if rc != 0 and step_output.strip():
                sys.stderr.write(step_output)
                if not step_output.endswith("\n"):
                    sys.stderr.write("\n")
                sys.stderr.flush()
        print(f"[daily-fast-gate] parallel fast static finished in {wall_elapsed:.2f}s", flush=True)
        if batch_rc != 0:
            _announce_failure_log()
            return batch_rc

    if args.static_only:
        _remove_failure_log(failure_log)
        print("[daily-fast-gate] static-only passed", flush=True)
        return 0

    for index, (label, command) in enumerate(sequential_commands, start=1):
        print(f"[daily-fast-gate] {index}/{len(sequential_commands)} {label}", flush=True)
        returncode, step_output = _run_step_streaming(ctx.repo_root, command, env)
        run_log.append(f"\n# [{index}/{len(sequential_commands)}] {label}\n")
        run_log.append(step_output)
        if returncode != 0:
            print(f"[daily-fast-gate] failed: {label} returncode={returncode}", file=sys.stderr, flush=True)
            failed_nodeids = _extract_failed_nodeids(step_output)
            if failed_nodeids:
                print("[daily-fast-gate] 失败用例（照这几个直接复跑即可定位）：", file=sys.stderr, flush=True)
                for entry in failed_nodeids:
                    print(f"  - {entry}", file=sys.stderr, flush=True)
            _announce_failure_log()
            return returncode
        if list(command[1:3]) == ["-m", "pytest"] and extract_passed_test_count(step_output) <= 0:
            print(
                f"[daily-fast-gate] failed: {label} 未检测到通过用例（passed=0），疑似空跑或被过滤",
                file=sys.stderr,
                flush=True,
            )
            _announce_failure_log()
            return 2

    _remove_failure_log(failure_log)
    print("[daily-fast-gate] passed", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
