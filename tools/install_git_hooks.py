#!/usr/bin/env python3
"""Install pre-commit/commit-msg via pre-commit and a direct native pre-push hook."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

if __name__ == "__main__":  # 按文件路径运行时让仓库根下的 tools 包可导入
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.git_hook_checks import ensure_project_python_runtime, project_python_executable
from tools.long_gate_paths import resolve_repo_root

NATIVE_PRE_PUSH_MARKER = "# APS native pre-push hook v2"
LEGACY_WRAPPER_MARKER = "# APS native pre-push input wrapper v1"
PRE_COMMIT_HOOK_TYPES = ("pre-commit", "commit-msg")


def _pre_push_hook_content(repo_root: Path, executable: str) -> str:
    entry = str(repo_root / "tools" / "git_hook_checks.py")
    return (
        "#!/bin/sh\n"
        + NATIVE_PRE_PUSH_MARKER
        + "\n"
        + f'exec {shlex.quote(executable)} {shlex.quote(entry)} run-quality-gate "$@"\n'
    )


def _is_ours_pre_push(path: Path, is_pre_commit_script) -> bool:
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="replace")
    return NATIVE_PRE_PUSH_MARKER in text or LEGACY_WRAPPER_MARKER in text or bool(is_pre_commit_script(str(path)))


def main() -> int:
    repo_root = Path(resolve_repo_root())
    ensure_project_python_runtime(repo_root)
    from pre_commit.commands.install_uninstall import is_our_script

    custom_paths = subprocess.run(
        ["git", "config", "--get", "core.hooksPath"],
        cwd=str(repo_root),
        capture_output=True,
    )
    if custom_paths.returncode == 0:
        print("当前仓库设置了 core.hooksPath，请先处理该安装位置后再安装项目 hooks。", file=sys.stderr)
        return 1
    common = subprocess.run(
        ["git", "rev-parse", "--git-common-dir"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=True,
    )
    common_dir = Path(common.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = repo_root / common_dir
    hooks_dir = common_dir / "hooks"
    push_hook = hooks_dir / "pre-push"
    legacy_chain = hooks_dir / "pre-push.pre-commit"

    for hook_type in PRE_COMMIT_HOOK_TYPES:
        path = hooks_dir / hook_type
        if os.path.lexists(str(path)) and not is_our_script(str(path)):
            print(f"已有用户 hook，保留原文件，请先处理安装冲突：{path}", file=sys.stderr)
            return 1
    if os.path.lexists(str(push_hook)) and not _is_ours_pre_push(push_hook, is_our_script):
        print(f"已有用户 hook，保留原文件，请先处理安装冲突：{push_hook}", file=sys.stderr)
        return 1

    executable = project_python_executable(repo_root)
    returncode = subprocess.call([executable, "-m", "pre_commit", "install"], cwd=str(repo_root))
    if returncode:
        return int(returncode)

    push_hook.write_text(_pre_push_hook_content(repo_root, executable), encoding="utf-8")
    push_hook.chmod(0o755)
    if legacy_chain.is_file() and is_our_script(str(legacy_chain)):
        legacy_chain.unlink()
    print(f"APS native pre-push hook installed at {push_hook}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
