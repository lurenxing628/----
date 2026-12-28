"""仓库源码的路径角色：生产、测试、宿主工具三种，全仓只在这里定义一次。

扫描器按角色判断“谁的引用算数”：生产与宿主工具代码里的引用说明函数在用，
测试代码（含 `tools/host_tests/` 宿主测试）里的引用只说明它被测试使用。
`solver_go/` 是随包交付的 Go 计算内核，归生产；其中没有 Python 源码，Python 扫描器按后缀自然跳过它。

根的写法有三种：目录（匹配其下全部文件）、根目录下的单个文件、根目录下的通配（只匹配仓库根下的文件）。
通配判定见 `matches_root_file`，门禁范围的 `./` 写法共用它，并允许带目录（如 `./tools/*.py`）锚定到某一层。
同一路径按 `_ROLE_ROOTS` 的顺序取第一个命中的根：`tools/host_tests` 排在 `tools` 前归测试，
`app.py` 排在 `*.py` 前归生产。不属于任何根的路径没有角色，`role_of` 直接报错。
"""

from __future__ import annotations

import fnmatch
import os
from typing import Iterable, List, Sequence, Tuple

PRODUCTION = "production"
TEST = "test"
TOOL = "tool"
ROLES = (PRODUCTION, TEST, TOOL)

_ROLE_ROOTS: Tuple[Tuple[str, str], ...] = (
    ("tests", TEST),
    ("tools/host_tests", TEST),
    ("core", PRODUCTION),
    ("data", PRODUCTION),
    ("web", PRODUCTION),
    ("solver_go", PRODUCTION),
    ("app.py", PRODUCTION),
    ("tools", TOOL),
    ("scripts", TOOL),
    ("*.py", TOOL),
)
SKIP_DIRS = frozenset({"__pycache__", "node_modules", "vendor", ".venv"})
#: 门禁范围里从仓库根锚定、通配不跨目录的前缀（如 `./*.json`、`./tools/*.py`），
#: 由 `scope_matches_path` 解释。
ROOT_FILE_SCOPE_PREFIX = "./"


def _is_glob(root: str) -> bool:
    return any(char in root for char in "*?[")


def matches_root_file(rel_path: str, name_pattern: str) -> bool:
    """仓库相对路径（`/` 分隔）与从仓库根锚定的通配匹配：目录部分逐字相等，文件名按通配匹配（区分大小写）。

    `*.json` 的目录部分为空，只匹配仓库根下的文件；`tools/*.py` 只匹配 tools/ 下一层的文件，不进子目录。
    """
    path_dir, _, file_name = rel_path.rpartition("/")
    pattern_dir, _, file_pattern = name_pattern.rpartition("/")
    return path_dir == pattern_dir and fnmatch.fnmatchcase(file_name, file_pattern)


def scope_matches_path(path: str, scope: str) -> bool:
    """门禁范围匹配仓库相对路径的唯一实现（支持 `./` 根锚定与 `**/` 零级目录匹配）。"""
    if scope.startswith(ROOT_FILE_SCOPE_PREFIX):
        return matches_root_file(path, scope[len(ROOT_FILE_SCOPE_PREFIX) :])
    return fnmatch.fnmatch(path, scope) or ("**/" in scope and fnmatch.fnmatch(path, scope.replace("**/", "")))


def _under_root(rel_path: str, root: str) -> bool:
    if _is_glob(root):
        return matches_root_file(rel_path, root)
    return rel_path == root or rel_path.startswith(root + "/")


def role_of(rel_path: str) -> str:
    """返回仓库相对路径（`/` 分隔）的角色。"""
    for root, role in _ROLE_ROOTS:
        if _under_root(rel_path, root):
            return role
    raise ValueError(f"路径不属于任何角色：{rel_path}")


def role_roots(roles: Iterable[str]) -> Tuple[str, ...]:
    wanted = set(roles)
    return tuple(root for root, role in _ROLE_ROOTS if role in wanted)


def _python_file_scope(root: str) -> str:
    if _is_glob(root):
        return ROOT_FILE_SCOPE_PREFIX + root
    return root if root.endswith(".py") else f"{root}/**/*.py"


def python_file_scopes(roots: Sequence[str]) -> Tuple[str, ...]:
    """把扫描根换成门禁范围：目录根取其下全部 `.py`，单个文件原样，根目录通配写成只匹配仓库根下文件的 `./` 范围。"""
    return tuple(_python_file_scope(root) for root in roots)


def role_python_file_scopes(repo_root: str, roles: Sequence[str]) -> Tuple[str, ...]:
    """把路径角色的 Python 源码写成门禁范围，所指文件与 `iter_role_files` 列出的一致。

    目录根下嵌着别的角色的根时（`tools/` 下的 `tools/host_tests/` 归测试），`tools/**/*.py` 会把它一起卷进来；
    这样的目录只取本层文件（`./tools/*.py`），子目录逐个按同一规则展开、跳过别的角色的根。
    """
    other_roots = role_roots(role for role in ROLES if role not in roles)
    scopes: List[str] = []
    for root in role_roots(roles):
        scopes.extend(_root_python_file_scopes(repo_root, root, other_roots))
    return tuple(scopes)


def _root_python_file_scopes(repo_root: str, root: str, other_roots: Sequence[str]) -> List[str]:
    if not any(other.startswith(root + "/") for other in other_roots):
        return list(python_file_scopes((root,)))
    scopes = [f"{ROOT_FILE_SCOPE_PREFIX}{root}/*.py"]
    root_dir = os.path.join(repo_root, root)
    # 根目录不存在时其下没有文件，与 iter_files 一致。
    if not os.path.isdir(root_dir):
        return scopes
    for name in sorted(os.listdir(root_dir)):
        child = f"{root}/{name}"
        if name in SKIP_DIRS or child in other_roots or not os.path.isdir(os.path.join(root_dir, name)):
            continue
        scopes.extend(_root_python_file_scopes(repo_root, child, other_roots))
    return scopes


def iter_files(repo_root: str, roots: Sequence[str], suffixes: Tuple[str, ...]) -> List[str]:
    """列出各根下后缀匹配的文件（仓库相对路径、`/` 分隔、去重排序），跳过依赖与缓存目录。"""
    files: List[str] = []
    for root in roots:
        if _is_glob(root):
            files.extend(
                name
                for name in os.listdir(repo_root)
                if matches_root_file(name, root)
                and name.endswith(suffixes)
                and os.path.isfile(os.path.join(repo_root, name))
            )
            continue
        base = os.path.join(repo_root, root)
        if os.path.isfile(base):
            if root.endswith(suffixes):
                files.append(root)
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
            files.extend(
                os.path.relpath(os.path.join(dirpath, name), repo_root).replace("\\", "/")
                for name in filenames
                if name.endswith(suffixes)
            )
    return sorted(set(files))


def iter_role_files(repo_root: str, roles: Sequence[str], suffixes: Tuple[str, ...]) -> List[str]:
    """列出属于指定角色的文件；目录根里归别的角色的子树（如 `tools/` 下的宿主测试）不计入。"""
    wanted = set(roles)
    return [path for path in iter_files(repo_root, role_roots(wanted), suffixes) if role_of(path) in wanted]
