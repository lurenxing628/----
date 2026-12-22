"""solver_go 门禁：按 --mode daily / full 分档核对协议生成物、gatecheck 与 Go 测试。

Go 可执行文件只经 ``core.infrastructure.kernel_session.resolve_go_binary`` 解析一次（``APS_GO_WIN7_BIN`` 优先，
版本必须是 go1.27），子进程环境取 ``go_command_env``（剥离外层的 ``GOFLAGS`` 与交叉编译变量，固定
``GOTOOLCHAIN=local``、``CGO_ENABLED=0``、``GOENV=off``、``GOWORK=off``）。各步输出原样透出，
任一步失败即以它的退出码结束；工具链不可用时退出码为 2。

用法：
- 日常快档：python tools/run_solver_go_gate.py --mode daily [--include-gatecheck-tests]
- 全量封板档（默认）：python tools/run_solver_go_gate.py [--mode full]
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from typing import List, Optional, Sequence, Tuple

if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.infrastructure.kernel_session import KernelToolchainError, go_command_env, resolve_go_binary

SOLVER_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "solver_go")
DAILY_GO_TEST_PACKAGES: Tuple[str, ...] = ("./cmd/aps-solver", "./cmd/wiregen", "./internal/...")


def build_steps(
    go: str,
    *,
    mode: str = "full",
    include_gatecheck_tests: bool = False,
) -> List[Tuple[str, List[str]]]:
    if mode not in ("daily", "full"):
        raise ValueError(f"unsupported mode: {mode}")
    if mode == "daily":
        test_targets = list(DAILY_GO_TEST_PACKAGES)
        if include_gatecheck_tests:
            test_targets.append("./cmd/gatecheck")
        return [
            ("wiregen --check", [go, "run", "./cmd/wiregen", "--check"]),
            ("gatecheck", [go, "run", "./cmd/gatecheck", "-go", go]),
            ("go test -short", [go, "test", "-count=1", "-short", *test_targets]),
        ]
    return [
        ("wiregen --check", [go, "run", "./cmd/wiregen", "--check"]),
        ("gatecheck -mutate", [go, "run", "./cmd/gatecheck", "-mutate", "-go", go]),
        ("go test", [go, "test", "-count=1", "./..."]),
    ]


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="solver_go 门禁：daily 跳过 -mutate 与 gatecheck 自测，full 跑全量含变异测试"
    )
    parser.add_argument(
        "--mode",
        choices=("daily", "full"),
        default="full",
        help="门禁分档：daily（日常快档）或 full（全量封板档，默认）",
    )
    parser.add_argument(
        "--include-gatecheck-tests",
        action="store_true",
        help="仅在 --mode daily 下生效：改了 solver_go/cmd/gatecheck/ 时一并跑 ./cmd/gatecheck 自测",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        go = resolve_go_binary()
    except KernelToolchainError as exc:
        print(f"[solver-go-gate] {exc}", file=sys.stderr, flush=True)
        return 2
    env = go_command_env()
    steps = build_steps(
        go,
        mode=args.mode,
        include_gatecheck_tests=bool(args.include_gatecheck_tests),
    )
    for index, (label, command) in enumerate(steps, start=1):
        print(f"[solver-go-gate:{args.mode}] {index}/{len(steps)} {label}", flush=True)
        returncode = subprocess.run(command, cwd=SOLVER_DIR, env=env).returncode
        if returncode != 0:
            print(
                f"[solver-go-gate:{args.mode}] failed: {label} returncode={returncode}",
                file=sys.stderr,
                flush=True,
            )
            return returncode
    if args.mode == "full":
        print(
            "[solver-go-gate:full] passed（如需加跑模糊语料回归：python -m tools.run_solver_go_fuzz）",
            flush=True,
        )
    else:
        print("[solver-go-gate:daily] passed", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
