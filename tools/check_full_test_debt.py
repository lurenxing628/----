from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple, cast

if __name__ == "__main__":  # 按文件路径运行时让仓库根下的 tools 包可导入
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.full_test_debt_proof import (
    _format_nodeid_list,
    validate_clean_worktree_proof,
    validate_full_test_proof,
)
from tools.long_gate_paths import GateContext, resolve_repo_root
from tools.quality_gate_shared import (
    FORMAL_FULL_TEST_PYTEST_ARGS,
    QUALITY_GATE_FULL_TEST_DEBT_SUMMARY_REL,
    QualityGateError,
    is_xfail_signal_report,
)

CHECK_SCHEMA_VERSION = 2
COLLECTOR_DISPLAY = "python tools/collect_full_test_debt.py --baseline-kind after_main_style_isolation -- tests -q --tb=short -ra -p no:cacheprovider"
COLLECTOR_ARGS = [
    "tools/collect_full_test_debt.py",
    "--baseline-kind",
    "after_main_style_isolation",
    "--",
    *FORMAL_FULL_TEST_PYTEST_ARGS,
]


def _short_text_summary(text: str, *, max_lines: int = 20, max_chars: int = 2000) -> str:
    if not text:
        return "<空>"
    lines = text.splitlines()
    rendered = "\n".join(lines[:max_lines])
    if len(lines) > max_lines:
        rendered += f"\n... 另外 {len(lines) - max_lines} 行未显示"
    if len(rendered) > max_chars:
        rendered = rendered[:max_chars] + "...<截断>"
    return rendered


def _progress(message: str) -> None:
    print(f"[full-test-debt] {message}", file=sys.stderr, flush=True)


def parse_collector_payload(stdout: str, stderr: str) -> Dict[str, Any]:
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise QualityGateError(
            f"collector stdout 不是 JSON：{exc}；"
            f"stdout 摘要：{_short_text_summary(stdout)}；"
            f"stderr 摘要：{_short_text_summary(stderr)}"
        ) from exc
    if not isinstance(payload, dict):
        raise QualityGateError("collector stdout JSON 顶层必须是对象")
    return cast(Dict[str, Any], payload)


def build_full_test_debt_summary(
    payload: Dict[str, Any],
    *,
    require_clean_worktree_proof: bool,
) -> Dict[str, Any]:
    """payload 由 validate_full_test_proof 一次准入；全量 pytest 不允许任何 xfail 信号，出现即拒绝。"""
    validate_full_test_proof(payload)
    if require_clean_worktree_proof:
        validate_clean_worktree_proof(payload)
    xfail_nodeids = list(
        dict.fromkeys(report["nodeid"] for report in payload["reports"] if is_xfail_signal_report(report))
    )
    if xfail_nodeids:
        raise QualityGateError(
            "full-test-debt proof 失败：全量 pytest 不允许 xfail，请修好测试或删除 xfail 标记："
            + _format_nodeid_list(xfail_nodeids)
        )
    return {
        "schema_version": CHECK_SCHEMA_VERSION,
        "status": "passed",
        "collected_count": len(payload["collected_nodeids"]),
    }


def _resolve_shard_options(
    *,
    sharded: Optional[bool],
    shard_count: Optional[int],
) -> Tuple[bool, str]:
    resolved_sharded = os.environ.get("APS_FULL_TEST_DEBT_SHARDED") == "1" if sharded is None else sharded
    resolved_shard_count = (
        str(shard_count) if shard_count is not None else os.environ.get("APS_FULL_TEST_DEBT_SHARD_COUNT") or "3"
    )
    return resolved_sharded, resolved_shard_count


def collect_current_payload(
    repo_root: str,
    *,
    sharded: Optional[bool],
    shard_count: Optional[int],
) -> Dict[str, Any]:
    collector_args = list(COLLECTOR_ARGS)
    collector_display = COLLECTOR_DISPLAY
    resolved_sharded, resolved_shard_count = _resolve_shard_options(sharded=sharded, shard_count=shard_count)
    if resolved_sharded:
        collector_args = [
            "tools/collect_full_test_debt.py",
            "--baseline-kind",
            "after_main_style_isolation",
            "--sharded",
            "--shard-count",
            resolved_shard_count,
            "--",
            *FORMAL_FULL_TEST_PYTEST_ARGS,
        ]
        collector_display = (
            "python tools/collect_full_test_debt.py --baseline-kind after_main_style_isolation "
            f"--sharded --shard-count {resolved_shard_count} -- tests -q --tb=short -ra -p no:cacheprovider"
        )
    _progress(f"开始收集 full pytest 结果：{collector_display}")
    stderr_chunks: List[str] = []

    def pump_stderr(stream) -> None:
        try:
            for chunk in iter(stream.readline, ""):
                stderr_chunks.append(chunk)
                print(chunk, end="", file=sys.stderr, flush=True)
        finally:
            stream.close()

    process = subprocess.Popen(
        [sys.executable, *collector_args],
        cwd=repo_root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert process.stdout is not None
    stderr_thread = threading.Thread(target=pump_stderr, args=(process.stderr,), daemon=True)
    stderr_thread.start()
    stdout = process.stdout.read()
    returncode = process.wait()
    stderr_thread.join()
    stderr = "".join(stderr_chunks)
    _progress("collector 已结束，正在解析 current payload JSON")

    payload = parse_collector_payload(stdout, stderr)
    # exitstatus 的类型准入归紧随其后的 validate_full_test_proof；这里只比对进程返回码。
    payload_exitstatus = payload.get("exitstatus")
    if payload_exitstatus != returncode:
        raise QualityGateError(
            f"collector returncode 与 payload.exitstatus 不一致：returncode={returncode} exitstatus={payload_exitstatus}；"
            f"stdout 摘要：{_short_text_summary(stdout)}；"
            f"stderr 摘要：{_short_text_summary(stderr)}"
        )
    _progress("collector payload 已解析，开始校验 full pytest 证明")
    return payload


def run_check(
    ctx: GateContext,
    *,
    require_clean_worktree_proof: bool,
    sharded: Optional[bool],
    shard_count: Optional[int],
) -> Dict[str, Any]:
    payload = collect_current_payload(ctx.repo_root, sharded=sharded, shard_count=shard_count)
    summary = build_full_test_debt_summary(payload, require_clean_worktree_proof=require_clean_worktree_proof)
    _progress("full-test-debt proof 校验完成")
    return summary


def write_full_test_debt_summary(repo_root: str, summary: Dict[str, Any]) -> None:
    _write_json_atomically(repo_root, QUALITY_GATE_FULL_TEST_DEBT_SUMMARY_REL, summary)


def _write_json_atomically(repo_root: str, rel_path: str, payload: Dict[str, Any]) -> None:
    abs_path = os.path.join(repo_root, rel_path.replace("\\", "/").replace("/", os.sep))
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    temp_path = f"{abs_path}.tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temp_path, abs_path)


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="APS full pytest 测试债务 proof")
    parser.add_argument(
        "--allow-dirty-worktree-proof",
        action="store_true",
        help="仅供 run_quality_gate.py --allow-dirty-worktree 诊断跑使用；不声明 clean worktree proof",
    )
    parser.add_argument(
        "--sharded",
        action="store_const",
        const=True,
        default=None,
        help="正式 full pytest 收集改用分片模式；未传时仍兼容 APS_FULL_TEST_DEBT_SHARDED",
    )
    parser.add_argument(
        "--shard-count",
        type=int,
        default=None,
        help="分片总数；未传时仍兼容 APS_FULL_TEST_DEBT_SHARD_COUNT，默认 3",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    ctx = GateContext(resolve_repo_root())
    try:
        summary = run_check(
            ctx,
            require_clean_worktree_proof=not args.allow_dirty_worktree_proof,
            sharded=args.sharded,
            shard_count=args.shard_count,
        )
    except QualityGateError as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        return 2
    write_full_test_debt_summary(ctx.repo_root, summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
