"""全量 pytest 零失败零 xfail 校验入口。

直接调用 pytest（装有 pytest-xdist 时自动开启 `-n auto --dist loadscope`），
任何失败、错误、xfailed 或 xpassed 一律拒绝。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence

if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.long_gate_paths import GateContext, resolve_repo_root
from tools.quality_gate_shared import (
    FORMAL_FULL_TEST_PYTEST_ARGS,
    QUALITY_GATE_FULL_TEST_DEBT_SUMMARY_REL,
    QualityGateError,
)

CHECK_SCHEMA_VERSION = 3
_XFAIL_SUMMARY_RE = re.compile(r"\b(\d+)\s+(xfailed|xpassed)\b", re.IGNORECASE)
_XFAIL_LINE_RE = re.compile(r"^(XFAIL|XPASS)\s+(\S+)")


def xdist_available() -> bool:
    return importlib.util.find_spec("xdist") is not None


def build_full_pytest_command(
    executable: str,
    *,
    use_xdist: Optional[bool] = None,
    extra_args: Sequence[str] = (),
) -> List[str]:
    enable_xdist = xdist_available() if use_xdist is None else bool(use_xdist)
    command = [executable, "-m", "pytest", *FORMAL_FULL_TEST_PYTEST_ARGS]
    if enable_xdist:
        command.extend(["-n", "auto", "--dist", "loadscope"])
    command.extend(extra_args)
    return command


def detect_xfail_violations(output: str) -> List[str]:
    """从 pytest -ra 输出中检出任何 XFAIL/XPASS 行或汇总计数。"""
    violations: List[str] = []
    for raw_line in str(output or "").splitlines():
        line = raw_line.strip()
        match = _XFAIL_LINE_RE.match(line)
        if match:
            entry = f"{match.group(1)} {match.group(2)}"
            if entry not in violations:
                violations.append(entry)
    if violations:
        return violations
    tail = "\n".join(str(output or "").splitlines()[-10:])
    for count_text, kind in _XFAIL_SUMMARY_RE.findall(tail):
        if int(count_text) > 0:
            violations.append(f"{count_text} {kind}")
    return violations


def _git_status_short(repo_root: str) -> List[str]:
    proc = subprocess.run(
        ["git", "status", "--short"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise QualityGateError("无法读取 git status --short：" + (proc.stderr or proc.stdout).strip())
    return [line for line in proc.stdout.splitlines() if line.strip()]


def write_full_test_debt_summary(repo_root: str, summary: Dict[str, Any]) -> None:
    abs_path = os.path.join(repo_root, QUALITY_GATE_FULL_TEST_DEBT_SUMMARY_REL.replace("\\", "/").replace("/", os.sep))
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    temp_path = f"{abs_path}.tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(summary, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temp_path, abs_path)


def run_check(
    ctx: GateContext,
    *,
    require_clean_worktree_proof: bool,
    use_xdist: Optional[bool] = None,
) -> Dict[str, Any]:
    if require_clean_worktree_proof:
        dirty_lines = _git_status_short(ctx.repo_root)
        if dirty_lines:
            raise QualityGateError(
                "full-test-debt proof 失败：工作区存在未提交改动（如需诊断跑请传 --allow-dirty-worktree-proof）："
                + ", ".join(dirty_lines[:5])
            )
    command = build_full_pytest_command(sys.executable, use_xdist=use_xdist)
    print(f"[full-test-debt] running: {' '.join(command)}", file=sys.stderr, flush=True)
    process = subprocess.Popen(
        command,
        cwd=ctx.repo_root,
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
    output = "".join(captured)
    if returncode != 0:
        raise QualityGateError(f"full pytest 失败：exitstatus={returncode}")
    xfails = detect_xfail_violations(output)
    if xfails:
        raise QualityGateError(
            "full-test-debt proof 失败：全量 pytest 不允许 xfail，请修好测试或删除 xfail 标记："
            + ", ".join(xfails)
        )
    return {
        "schema_version": CHECK_SCHEMA_VERSION,
        "status": "passed",
        "worktree_clean": require_clean_worktree_proof,
        "xdist": "-n" in command,
    }


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="APS full pytest 零失败零 xfail 校验")
    parser.add_argument(
        "--allow-dirty-worktree-proof",
        action="store_true",
        help="允许脏工作区诊断跑；不声明 clean worktree proof",
    )
    parser.add_argument(
        "--no-xdist",
        action="store_true",
        help="禁用 pytest-xdist，改为单进程执行",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    ctx = GateContext(resolve_repo_root())
    try:
        summary = run_check(
            ctx,
            require_clean_worktree_proof=not args.allow_dirty_worktree_proof,
            use_xdist=False if args.no_xdist else None,
        )
    except QualityGateError as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        return 2
    write_full_test_debt_summary(ctx.repo_root, summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
