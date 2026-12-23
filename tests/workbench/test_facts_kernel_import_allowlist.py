"""工作台事实层与执行台账共享夹具不导入任何排产内核模块（``KERNEL_PREFIXES``），零豁免。

``core/services/workbench/facts/`` 是只读事实准入层：共享值域、键表与值对象归 ``core/models/``，中立的执行服务归
``core/services/execution/``，需要排产内核的推导归 ``core/services/workbench/run/``。导入语句与目标是常量的动态导入
（``importlib.import_module`` / ``__import__``）同样计入；目标不是常量的动态导入核对不了，直接失败。
"""

import ast
import importlib.util
import subprocess
import sys
from collections import deque
from pathlib import Path
from typing import Dict, Iterator, Optional, Set, Tuple

from tests._support.paths import REPO_ROOT
from tools.import_cycle_analysis import extract_dynamic_imports
from tools.import_cycle_graph import ResolvedNameImport

FACTS_PACKAGE = "core.services.workbench.facts"
FACTS_DIR = REPO_ROOT / "core" / "services" / "workbench" / "facts"
KERNEL_PREFIXES = (
    "core.algorithms",
    "core.algorithm_runtime",
    "core.algorithm_contracts",
    "core.services.scheduler",
    "core.services.capacity",
)
# 已删或删除内核时整包消失的部分：事实层准入链与执行台账夹具都不能再连到它们。
REMOVED_KERNEL_PREFIXES = (
    "core.algorithms",
    "core.algorithm_runtime",
    "core.services.scheduler.run",
    "core.services.scheduler.graph",
    "core.services.scheduler.gantt",
    "core.services.capacity",
)


def _is_under(module: str, prefixes: Tuple[str, ...]) -> bool:
    return any(module == prefix or module.startswith(prefix + ".") for prefix in prefixes)


def _module_file(module: str) -> Optional[Path]:
    path = REPO_ROOT.joinpath(*module.split("."))
    if (path / "__init__.py").is_file():
        return path / "__init__.py"
    file = path.with_suffix(".py")
    return file if file.is_file() else None


def _import_targets(module: str, path: Path) -> Iterator[str]:
    """Every module an import statement or a constant-target dynamic import anywhere in ``path`` names (top level,
    function bodies and TYPE_CHECKING)."""
    package = module.split(".") if path.name == "__init__.py" else module.split(".")[:-1]
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            anchor = package[: len(package) - node.level + 1] if node.level else []
            base = ".".join(anchor + ([node.module] if node.module else []))
            yield base
            for alias in node.names:
                if _module_file(base + "." + alias.name) is not None:
                    yield base + "." + alias.name
    for item in extract_dynamic_imports(tree, source_path=str(path)):
        assert isinstance(item, ResolvedNameImport), (
            f"{module} 第 {item.line} 行的动态导入目标不是常量，导入白名单核对不了：{item.expression}"
        )
        anchor = (
            ".".join(package)
            if item.package == "__package__"
            else module
            if item.package == "__name__"
            else item.package
        )
        yield importlib.util.resolve_name(item.target, anchor)


def _package_modules(root: Path, package: str) -> Dict[str, str]:
    """Every ``.py`` file under ``root`` (``package``'s directory, subpackages and ``__init__.py`` included) by its path
    relative to ``root``, mapped to its module: a package's ``__init__.py`` is the package itself."""
    modules = {}
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        parts = rel.parent.parts if rel.name == "__init__.py" else rel.with_suffix("").parts
        modules[rel.as_posix()] = ".".join((package, *parts))
    return modules


def _kernel_edges(root: Path, package: str) -> Set[Tuple[str, str]]:
    return {
        (rel, target)
        for rel, module in _package_modules(root, package).items()
        for target in _import_targets(module, root / rel)
        if _is_under(target, KERNEL_PREFIXES)
    }


def test_facts_import_no_kernel_module():
    modules = _package_modules(FACTS_DIR, FACTS_PACKAGE)
    assert modules["__init__.py"] == FACTS_PACKAGE
    assert {
        name: modules[name] for name in ("archived_ledger_reader.py", "preflight_checks.py", "decision_read_model.py")
    } == {
        name: FACTS_PACKAGE + "." + name[:-3]
        for name in ("archived_ledger_reader.py", "preflight_checks.py", "decision_read_model.py")
    }
    edges = sorted(_kernel_edges(FACTS_DIR, FACTS_PACKAGE))
    assert not edges, (
        "工作台事实层导入了排产内核：\n"
        + "\n".join(f"  facts/{name} -> {target}" for name, target in edges)
        + "\n事实层只做只读准入：共享值域、键表与值对象下沉到 core/models/，中立执行服务归 core/services/execution/，"
        "需要内核的推导上移到 core/services/workbench/run/。"
    )


def test_kernel_edges_reach_subpackage_init_and_module_imports(tmp_path):
    """子包也扫：子包 ``__init__.py`` 就是子包模块本身，相对导入按它定锚；绝对导入照样计入。"""
    probe = tmp_path / "probe"
    (probe / "deep").mkdir(parents=True)
    (tmp_path / "__init__.py").write_text("from . import probe\n", encoding="utf-8")
    (probe / "__init__.py").write_text("from ....scheduler import probe_name\n", encoding="utf-8")
    (probe / "leaf.py").write_text("from ....capacity import probe_name\n", encoding="utf-8")
    (probe / "deep" / "__init__.py").write_text("import core.algorithm_contracts.types\n", encoding="utf-8")
    assert _kernel_edges(tmp_path, FACTS_PACKAGE) == {
        ("probe/__init__.py", "core.services.scheduler"),
        ("probe/leaf.py", "core.services.capacity"),
        ("probe/deep/__init__.py", "core.algorithm_contracts.types"),
    }


def _static_closure(start: str) -> Dict[str, Optional[str]]:
    """``start``'s project import closure, each module mapped to the module that first imports it."""
    importer: Dict[str, Optional[str]] = {start: None}
    queue = deque([start])
    while queue:
        module = queue.popleft()
        path = _module_file(module)
        if path is None:
            continue
        for target in _import_targets(module, path):
            if target.split(".")[0] not in ("core", "data", "web", "tests"):
                continue
            parts = target.split(".")
            for depth in range(1, len(parts) + 1):
                loaded = ".".join(parts[:depth])
                if loaded not in importer and _module_file(loaded) is not None:
                    importer[loaded] = module
                    queue.append(loaded)
    return importer


def _chain(importer: Dict[str, Optional[str]], module: str) -> str:
    links = []
    current: Optional[str] = module
    while current is not None:
        links.append(current)
        current = importer[current]
    return " <- ".join(links)


def test_execution_ledger_fixture_closure_reaches_no_kernel_module():
    importer = _static_closure("tests.workbench.wb_catalog_support")
    assert "core.services.workbench.execution.production_report" in importer
    assert "core.services.execution.plan_identity" in importer
    assert FACTS_PACKAGE + ".gantt_graph" in importer
    reached = sorted(module for module in importer if _is_under(module, KERNEL_PREFIXES))
    assert not reached, (
        "执行台账共享夹具的导入闭包连到了排产内核：\n"
        + "\n".join("  " + _chain(importer, module) for module in reached)
        + "\n夹具只经正式服务造数；内核值对象下沉到 core/models/，中立执行服务归 core/services/execution/。"
    )


_BLOCKED_IMPORT_PROBE = """
import importlib.abc
import sys

BLOCKED = tuple(sys.argv[1:])


class BlockRemovedKernel(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if any(name == prefix or name.startswith(prefix + ".") for prefix in BLOCKED):
            raise ImportError("blocked kernel module " + name)
        return None


sys.meta_path.insert(0, BlockRemovedKernel())
for probe in (
    "core.algorithms.evaluation",
    "core.services.scheduler.run.schedule_candidate_plan",
    "core.services.scheduler.gantt.critical_chain",
    "core.services.capacity.plan_calendar_windows",
):
    try:
        __import__(probe)
    except ImportError as exc:
        assert "blocked kernel module" in str(exc), exc
    else:
        raise SystemExit("kernel block inactive for " + probe)
import core.services.workbench.facts.plan_closeout
"""


def test_plan_closeout_imports_with_removed_kernel_packages_blocked():
    completed = subprocess.run(
        [sys.executable, "-c", _BLOCKED_IMPORT_PROBE, *REMOVED_KERNEL_PREFIXES],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
