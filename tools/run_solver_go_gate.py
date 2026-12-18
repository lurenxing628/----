"""solver_go 门禁：在 solver_go 目录依次核对协议生成物、跑 gatecheck（含单点变异）与全部 Go 测试。

Go 可执行文件只经 ``core.infrastructure.kernel_session.resolve_go_binary`` 解析一次（``APS_GO_WIN7_BIN`` 优先，
版本必须是 go1.27），子进程环境取 ``go_command_env``（剥离外层的 ``GOFLAGS`` 与交叉编译变量，固定
``GOTOOLCHAIN=local``、``CGO_ENABLED=0``、``GOENV=off``、``GOWORK=off``）。三步的输出原样透出，
任一步失败即以它的退出码结束；工具链不可用时退出码为 2。

用法：python tools/run_solver_go_gate.py
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys

if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.infrastructure.kernel_session import KernelToolchainError, go_command_env, resolve_go_binary

SOLVER_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "solver_go")


def main() -> int:
    argparse.ArgumentParser(description="solver_go 门禁：wiregen --check、gatecheck -mutate、go test").parse_args()
    try:
        go = resolve_go_binary()
    except KernelToolchainError as exc:
        print(f"[solver-go-gate] {exc}", file=sys.stderr, flush=True)
        return 2
    env = go_command_env()
    steps = [
        ("wiregen --check", [go, "run", "./cmd/wiregen", "--check"]),
        ("gatecheck -mutate", [go, "run", "./cmd/gatecheck", "-mutate", "-go", go]),
        ("go test", [go, "test", "-count=1", "./..."]),
    ]
    for index, (label, command) in enumerate(steps, start=1):
        print(f"[solver-go-gate] {index}/{len(steps)} {label}", flush=True)
        returncode = subprocess.run(command, cwd=SOLVER_DIR, env=env).returncode
        if returncode != 0:
            print(f"[solver-go-gate] failed: {label} returncode={returncode}", file=sys.stderr, flush=True)
            return returncode
    print("[solver-go-gate] passed", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
