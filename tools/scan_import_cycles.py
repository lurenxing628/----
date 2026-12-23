#!/usr/bin/env python3
"""包级 / 文件级循环依赖扫描器(import-cycle scanner)。

补 checkup 函数调用图的盲区：其 cycle_count 是确信边上长度 2-8、最多 200 条的
simple-cycle 记录数，不是 import SCC。本工具按目录(包)与文件(模块)两种粒度，用 Tarjan 求强连通
分量,定位加载期可能 ImportError 的硬环,以及靠函数体内导入推迟、运行时仍闭合的延迟环。

import 四分类(决定一条 import 边进哪张图):
  hard      无条件顶层 import(模块加载期必执行)—— 真正可能 ImportError 的环
  cond      顶层 try / 非 TYPE_CHECKING 的 if 块内(条件加载)
  lazy      函数体内(只推迟加载,不拆环;闭合的延迟环同样计入基线、只减不增)
  typeonly  TYPE_CHECKING 块体(运行时不执行,不计入耦合)

四类环分开报,正式门禁(--fail-on-new-cycle)按 scope 基线全部只减不增(成员按超集匹配):
  ① 硬加载期目录环(只 hard 边)                    锁全部圈内边
  ② 硬加载期文件环(hard 显式边 + 父包初始化边)     锁全部圈内边
  ③ 延迟目录环(运行时图相对硬加载期图新增的目录环) 只锁圈内 lazy/cond 边
  ④ 运行时文件环(运行时图上的文件环)               只锁圈内 lazy/cond 边
  ③④ 是靠 lazy/cond 边闭合的;圈内新增普通顶层导入不锁,它若闭合成环由 ①② 拦下。

--update-baseline 默认拒绝增长(新增环 / 新增成员 / 圈内新增锁定边 / 未解析动态导入计数增加),
人工核对差异后加 --allow-growth 才写入。

退出码:
  0  正常(相对基线无新增,或未加正式门禁参数);基线已刷新
  1  --fail-on-new-cycle 检出基线外新增环 / 圈内锁定边 / 未解析动态导入;--fail-on-hard-cycle 检出硬加载期环;
     --update-baseline 未加 --allow-growth 时遇到增长
  2  工具自身错误、基线缺失或异常、正式模式下源码解析失败
  --all-scopes 两档各自照常判定并报告，退出码取两档中最大的一个。

口径要点：
  - `from . import 兄弟模块` 不连"包根"假边:仅当确有 name 来自 __init__/包符号时才连包根。
  - TYPE_CHECKING 的 else 归运行时(此前整块跳过会漏 else 边)。
  - 动态 importlib.import_module("字面量") 按顶层/函数内定 hard/lazy。
  - 运行时图 = hard + cond + lazy(排除 typeonly,运行时不执行)。

扫描范围按 tools/path_roles.py 的路径角色：默认扫生产与宿主工具代码；测试角色(tests/ 与 tools/host_tests/)
只在 --include-tests 时纳入。--all-scopes 在同一进程里依次跑生产档与含测试档，各按自己的默认基线判定。
每个文件的语法导入项只取决于它的源码与路径，与扫描范围和文件系统状态无关：单次 --all-scopes 调用周期内，
两档按规范化路径共享成功解析出的导入提取结果（不设跨调用的模块级缓存），再各自按当次的文件系统与模块索引解析成边。
Py3.8 兼容、纯标准库。
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
import posixpath
import sys
from collections import defaultdict
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

from tools import import_cycle_graph as _graph
from tools.import_cycle_analysis import (
    ClassifiedImports,
    DynamicImportItem,
    classify,
    expand_parent_packages,
    extract_dynamic_imports,
    resolve_dynamic_imports,
    resolve_targets,
)
from tools.import_cycle_baseline import (
    CycleBaselineComparison,
    CycleBaselineError,
    baseline_scope,
    compare_with_baseline,
    cycle_count_summary,
    default_baseline_path,
    print_new_cycles,
    write_baseline,
)
from tools.long_gate_paths import resolve_repo_root
from tools.path_roles import PRODUCTION, ROLES, TEST, TOOL, iter_role_files, role_of, role_roots

PRODUCTION_SCOPE_ROLES = (PRODUCTION, TOOL)
WITH_TESTS_SCOPE_ROLES = ROLES
FILE_CYCLE_SEMANTICS = "explicit import edges plus implicit parent-package __init__ loading edges"


path_to_mod = _graph.module_from_path
cur_pkg_parts = _graph.current_package_parts
render_text = _graph.render_text


_adj = _graph.adjacency
_merge = _graph.merge_edges
_dir_cycle_records = _graph.dir_cycle_records
_file_cycle_records = _graph.file_cycle_records
_delayed_dir_cycle_records = _graph.delayed_dir_cycle_records


class _ModuleFile(NamedTuple):
    path: str
    module: str
    rel_path: str
    directory: str


class _ModuleIndex(NamedTuple):
    """一次扫描的模块索引：每个源文件的模块名、仓库相对路径（`/` 分隔）与所在目录（仓库根记作 "."）只换算一次。"""

    files: Tuple[_ModuleFile, ...]
    file_to_mod: Dict[str, str]
    mod_to_file: Dict[str, str]
    #: 模块 → 所在目录，与 mod_to_file 指向同一个文件；目录边按它取目标目录。
    directories: Dict[str, str]


def _index_modules(roles: Sequence[str], repo_root: str) -> _ModuleIndex:
    files: List[_ModuleFile] = []
    file_to_mod: Dict[str, str] = {}
    mod_to_file: Dict[str, str] = {}
    directories: Dict[str, str] = {}
    for rel in iter_role_files(repo_root, roles, (".py",)):
        module_file = _ModuleFile(
            os.path.abspath(os.path.join(repo_root, rel)), path_to_mod(rel), rel, posixpath.dirname(rel) or "."
        )
        files.append(module_file)
        file_to_mod[module_file.path] = module_file.module
        mod_to_file[module_file.module] = module_file.path
        directories[module_file.module] = module_file.directory
    return _ModuleIndex(tuple(files), file_to_mod, mod_to_file, directories)


class _ModuleImports(NamedTuple):
    """一个源文件语法上的全部导入项，与扫描范围无关；每次扫描再按当次的模块索引解析成边。"""

    statements: ClassifiedImports
    dynamic: Tuple[DynamicImportItem, ...]


def _parse_module_imports(path: str) -> _ModuleImports:
    """读源码并提取语法上的导入项；读取、解码或解析失败照常抛出。"""
    with open(path, "rb") as handle:
        data = handle.read()
    tree = ast.parse(data.decode("utf-8"))
    return _ModuleImports(classify(tree), extract_dynamic_imports(tree, source_path=path))


def _module_imports(path: str, parsed_imports: Optional[Dict[str, _ModuleImports]]) -> _ModuleImports:
    key = os.path.normpath(os.path.abspath(path))
    if parsed_imports is not None and key in parsed_imports:
        return parsed_imports[key]
    imports = _parse_module_imports(path)
    if parsed_imports is not None:
        parsed_imports[key] = imports
    return imports


def _add_edge(
    edges_file: dict,
    edges_dir: dict,
    *,
    kind: str,
    source_mod: str,
    target_mod: str,
    source_dir: str,
    rel_path: str,
    line: int,
    directories: Dict[str, str],
    include_directory_edge: bool,
) -> None:
    if target_mod == source_mod:
        return
    edges_file[kind][(source_mod, target_mod)].append((rel_path, line))
    # 父包初始化的隐式边只进文件图；目标目录只给要进目录图的边查。
    if not include_directory_edge:
        return
    target_dir = directories[target_mod]
    if target_dir != source_dir:
        edges_dir[kind][(source_dir, target_dir)].append((rel_path, line, target_mod))


def _resolved_dynamic_target(
    target: str,
    package: Optional[str],
    pkg: List[str],
    source_mod: str,
) -> Optional[str]:
    if not target.startswith("."):
        return target
    if package == "__package__":
        package_name = ".".join(pkg)
    elif package == "__name__":
        package_name = source_mod
    else:
        package_name = str(package or "").strip()
    if not package_name:
        return None
    try:
        return importlib.util.resolve_name(target, package_name)
    except (ImportError, ValueError):
        return None


def _collect_module_edges(
    module_file: _ModuleFile,
    imports: _ModuleImports,
    index: _ModuleIndex,
    edges_file: dict,
    explicit_edges_file: dict,
    edges_dir: dict,
    unresolved_dynamic_imports: List[dict],
    parent_package_init_edges: List[dict],
) -> None:
    mod, rel, source_dir = module_file.module, module_file.rel_path, module_file.directory
    mod_to_file = index.mod_to_file
    pkg = cur_pkg_parts(module_file.path, mod)
    for node, kind in imports.statements:
        direct_targets = resolve_targets(node, pkg, mod_to_file)
        for target_mod in expand_parent_packages(direct_targets, mod_to_file):
            parent_init = target_mod not in direct_targets
            _add_edge(
                edges_file,
                edges_dir,
                kind=kind,
                source_mod=mod,
                target_mod=target_mod,
                source_dir=source_dir,
                rel_path=rel,
                line=node.lineno,
                directories=index.directories,
                include_directory_edge=not parent_init,
            )
            if not parent_init:
                explicit_edges_file[kind][(mod, target_mod)].append((rel, node.lineno))
            if parent_init:
                parent_package_init_edges.append(
                    {"source": mod, "target": target_mod, "file": rel, "line": node.lineno, "context": kind}
                )
    resolved_dynamic, unresolved_dynamic = resolve_dynamic_imports(imports.dynamic, index.file_to_mod)
    for dynamic_import in resolved_dynamic:
        raw_target, package = dynamic_import.target, dynamic_import.package
        kind, line = dynamic_import.context, dynamic_import.line
        target_mod = _resolved_dynamic_target(raw_target, package, pkg, mod)
        dynamic_targets = _dynamic_targets(dynamic_import, target_mod, mod_to_file)
        for dynamic_target in dynamic_targets:
            if dynamic_target not in mod_to_file:
                continue
            parent_init = dynamic_target != target_mod
            _add_edge(
                edges_file,
                edges_dir,
                kind=kind,
                source_mod=mod,
                target_mod=dynamic_target,
                source_dir=source_dir,
                rel_path=rel,
                line=line,
                directories=index.directories,
                include_directory_edge=not parent_init,
            )
            if not parent_init:
                explicit_edges_file[kind][(mod, dynamic_target)].append((rel, line))
            if parent_init:
                parent_package_init_edges.append(
                    {"source": mod, "target": dynamic_target, "file": rel, "line": line, "context": kind}
                )
        if (
            isinstance(dynamic_import, _graph.ResolvedNameImport)
            and target_mod not in mod_to_file
            and raw_target.startswith(".")
        ):
            expr = f"relative target {raw_target!a} could not resolve in package {package!a}"
            unresolved_dynamic_imports.append(
                _graph.UnresolvedDynamicImport(
                    kind, line, dynamic_import.scope, dynamic_import.loader_kind, expr, dynamic_import.call_ast
                ).to_record(rel)
            )
    for item in unresolved_dynamic:
        unresolved_dynamic_imports.append(item.to_record(rel))


def _dynamic_targets(dynamic_import: tuple, target_mod: Optional[str], mod_to_file: Dict[str, str]) -> List[str]:
    # A file spec loads its source directly, not the source's package initializers.
    if isinstance(dynamic_import, _graph.ResolvedFileImport):
        return [dynamic_import.target]
    return expand_parent_packages([target_mod], mod_to_file) if target_mod else []


def scan(
    roles: Sequence[str],
    repo_root: str,
    *,
    parsed_imports: Optional[Dict[str, _ModuleImports]] = None,
) -> dict:
    """扫描属于给定路径角色的 Python 文件,返回四类环 + 边计数 + 解析失败的结构化结果。"""
    index = _index_modules(roles, repo_root)
    edges_file = {k: defaultdict(list) for k in _graph.IMPORT_KINDS}
    explicit_edges_file = {k: defaultdict(list) for k in _graph.IMPORT_KINDS}
    edges_dir = {k: defaultdict(list) for k in _graph.IMPORT_KINDS}
    parse_errors: List[dict] = []
    unresolved_dynamic_imports: List[dict] = []
    parent_package_init_edges: List[dict] = []

    for module_file in index.files:
        try:
            imports = _module_imports(module_file.path, parsed_imports)
        except (OSError, SyntaxError, UnicodeError) as exc:
            parse_errors.append({"file": module_file.rel_path, "error": str(exc)})
            continue
        _collect_module_edges(
            module_file,
            imports,
            index,
            edges_file,
            explicit_edges_file,
            edges_dir,
            unresolved_dynamic_imports,
            parent_package_init_edges,
        )

    hard_dir = _merge(edges_dir, ("hard",))
    hard_file = _merge(edges_file, ("hard",))
    explicit_hard_file = _merge(explicit_edges_file, ("hard",))
    rt_dir = _merge(edges_dir, _graph.RUNTIME_KINDS)
    rt_file = _merge(edges_file, _graph.RUNTIME_KINDS)
    explicit_rt_file = _merge(explicit_edges_file, _graph.RUNTIME_KINDS)

    hard_dir_sccs = _graph.tarjan(_adj(hard_dir))
    hard_file_sccs = _graph.tarjan(_adj(hard_file))
    explicit_hard_file_sccs = _graph.tarjan(_adj(explicit_hard_file))
    rt_dir_sccs = _graph.tarjan(_adj(rt_dir))
    rt_file_sccs = _graph.tarjan(_adj(rt_file))
    explicit_rt_file_sccs = _graph.tarjan(_adj(explicit_rt_file))

    # 只报告线索。类型导入和已解析的动态导入也算，外部入口无法由导入图判死。
    imported = set()
    used_by_tests = set()
    tests = {f.module for f in index.files if role_of(f.rel_path) == TEST}
    for edges in edges_file.values():
        for source, target in edges:
            (used_by_tests if source in tests else imported).add(target)
    candidates = {
        f.module: f.rel_path
        for f in index.files
        if f.directory != "."
        and not f.rel_path.endswith(("/__init__.py", "/__main__.py"))
        and role_of(f.rel_path) == PRODUCTION
        and f.module not in imported
    }
    return {
        "no_incoming_import": sorted(path for mod, path in candidates.items() if mod not in used_by_tests),
        "test_only_import": sorted(path for mod, path in candidates.items() if mod in used_by_tests),
        "module_count": len(index.files),
        "scan_roots": list(role_roots(roles)),
        "file_cycle_semantics": FILE_CYCLE_SEMANTICS,
        "parse_errors": parse_errors,
        "edge_counts": {k: sum(len(v) for v in edges_file[k].values()) for k in _graph.IMPORT_KINDS},
        "hard_dir_cycles": _dir_cycle_records(hard_dir_sccs, hard_dir),
        "hard_file_cycles": [sorted(c) for c in sorted(hard_file_sccs, key=len, reverse=True)],
        "hard_file_cycle_records": _file_cycle_records(hard_file_sccs, hard_file),
        "explicit_hard_file_cycles": _file_cycle_records(explicit_hard_file_sccs, explicit_hard_file),
        "delayed_dir_cycles": _delayed_dir_cycle_records(rt_dir_sccs, hard_dir_sccs, rt_dir),
        "runtime_file_cycle_count": len(rt_file_sccs),
        "runtime_file_cycles": _file_cycle_records(rt_file_sccs, rt_file),
        "explicit_runtime_file_cycles": _file_cycle_records(explicit_rt_file_sccs, explicit_rt_file),
        "parent_package_init_edges": sorted(
            parent_package_init_edges,
            key=lambda item: (item["source"], item["target"], item["line"]),
        ),
        "unresolved_dynamic_imports": sorted(
            unresolved_dynamic_imports,
            key=lambda item: (item["file"], item["line"], item["expression"]),
        ),
    }


def _parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="包级/文件级循环依赖扫描器")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON(供门禁/checkup 消费)")
    parser.add_argument(
        "--include-tests",
        action="store_true",
        help="把测试角色(tests/ 与 tools/host_tests/)也纳入扫描(默认只扫生产与宿主工具代码)",
    )
    parser.add_argument(
        "--all-scopes",
        action="store_true",
        help="同一进程内依次跑生产档与含测试档，含测试档复用生产档已提取的源码导入项；"
        "各档按自己的默认基线判定，退出码取两档中最严重的",
    )
    parser.add_argument(
        "--fail-on-hard-cycle",
        action="store_true",
        help="检出任何硬加载期目录环/文件环即退出码 1(治理完成后用,严格禁环)",
    )
    parser.add_argument(
        "--fail-on-new-cycle",
        action="store_true",
        help="按 scope 匹配的 v4 基线阻断四类环的新增环、新增成员或圈内新增锁定边；基线/解析异常 fail closed",
    )
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="把当前四类环及圈内锁定边写入 scope 对应基线；默认拒绝任何增长",
    )
    parser.add_argument(
        "--allow-growth",
        action="store_true",
        help="与 --update-baseline 合用：人工核对差异后允许把增长写入基线",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        help="显式基线路径；默认按是否 --include-tests 选择生产或含测试基线",
    )
    parser.add_argument(
        "--quiet-when-clean",
        action="store_true",
        help="无需报告时完全不输出(clean 含义随模式:相对基线无新增 / 无任何硬环);--fail-on-hard-cycle 阻断时照常输出",
    )
    parser.add_argument("--repo-root", default=resolve_repo_root(), help=argparse.SUPPRESS)
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.all_scopes and (args.include_tests or args.baseline is not None or args.update_baseline or args.json):
        parser.error(
            "--all-scopes 两档各用自己的默认基线，不能与 --include-tests、--baseline、--update-baseline、--json 合用"
        )
    return args


def _error(message: str) -> None:
    print(f"[import-cycles] {message}", file=sys.stderr, flush=True)


def _print_parse_errors(result: dict) -> None:
    errors = result["parse_errors"]
    _error(f"源码解析失败 {len(errors)} 个，正式循环门禁已阻断；请先修复下列文件：")
    for row in errors[:20]:
        _error(f"  - {row['file']}: {row['error']}")
    if len(errors) > 20:
        _error(f"  - 另有 {len(errors) - 20} 个解析失败")


def _print_result(
    result: dict,
    args: argparse.Namespace,
    scope: str,
    comparison: Optional[CycleBaselineComparison],
) -> None:
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.all_scopes:
        print(f"[import-cycles] ===== 扫描范围：{scope} =====", flush=True)
    print(render_text(result), flush=True)
    if not args.fail_on_new_cycle or comparison is None:
        return
    if comparison.has_new:
        print_new_cycles(result, comparison)
    else:
        print(f"[import-cycles] 相对基线无新增环或圈内锁定边(现存:{cycle_count_summary(result)})。", flush=True)


def _baseline_comparison(
    baseline: str,
    result: dict,
    scope: str,
) -> Tuple[Optional[CycleBaselineComparison], int]:
    try:
        comparison = compare_with_baseline(baseline, result, expected_scope=scope)
    except CycleBaselineError as exc:
        _error(str(exc))
        return None, 2
    if comparison.baseline_missing:
        _error(
            f"正式循环门禁缺少 {scope!r} 基线：{baseline}；"
            "请先查看完整扫描差异，确认无新增债务后再受控执行 --update-baseline"
        )
        return None, 2
    return comparison, 0


def _update_baseline(args: argparse.Namespace, baseline: str, result: dict, scope: str) -> int:
    if not args.allow_growth:
        try:
            comparison = compare_with_baseline(baseline, result, expected_scope=scope)
        except CycleBaselineError as exc:
            _error(str(exc))
            return 2
        if comparison.has_new:
            print_new_cycles(result, comparison)
            _error("基线刷新被拒绝：存在上面列出的增长；请先断开新增依赖，或人工核对后加 --allow-growth")
            return 1
    try:
        write_baseline(baseline, result, scope=scope)
    except OSError as exc:
        _error(f"无法写入循环依赖基线 {baseline}：{exc}")
        return 2
    rel = os.path.relpath(baseline, args.repo_root)
    print(f"[import-cycles] {scope} 基线已刷新：{cycle_count_summary(result)} -> {rel}", flush=True)
    return 0


def _run_scope(
    args: argparse.Namespace,
    *,
    include_tests: bool,
    parsed_imports: Optional[Dict[str, _ModuleImports]] = None,
) -> int:
    """扫一档并按本次的模式判定，返回这一档的退出码。"""
    roles = WITH_TESTS_SCOPE_ROLES if include_tests else PRODUCTION_SCOPE_ROLES
    try:
        result = scan(roles, args.repo_root, parsed_imports=parsed_imports)
    except Exception as exc:
        _error(f"扫描自身异常，无法产出可信结果：{exc}")
        return 2
    scope = baseline_scope(include_tests)
    formal_mode = bool(args.fail_on_new_cycle or args.fail_on_hard_cycle or args.update_baseline)
    if formal_mode and result["parse_errors"]:
        _print_result(result, args, scope, None)
        _print_parse_errors(result)
        return 2

    baseline = (
        args.baseline
        if args.baseline is not None
        else default_baseline_path(args.repo_root, include_tests=include_tests)
    )
    if args.update_baseline:
        return _update_baseline(args, baseline, result, scope)

    has_hard = bool(result["hard_dir_cycles"]) or bool(result["hard_file_cycles"])
    comparison: Optional[CycleBaselineComparison] = None
    if args.fail_on_new_cycle:
        comparison, error_code = _baseline_comparison(baseline, result, scope)
        if comparison is None:
            _print_result(result, args, scope, None)
            return error_code

    clean = comparison.clean if comparison is not None else not has_hard
    blocked_by_hard_cycle = args.fail_on_hard_cycle and has_hard
    # 静默只给无需报告的结果；--fail-on-hard-cycle 阻断时，即使相对基线无新增也要输出并以 1 退出。
    if args.quiet_when_clean and clean and not blocked_by_hard_cycle and not args.json:
        return 0

    _print_result(result, args, scope, comparison)

    if blocked_by_hard_cycle:
        if not args.json:
            print(
                f"[import-cycles] ⚠️ 检出硬加载期环(目录 {len(result['hard_dir_cycles'])} / "
                f"文件 {len(result['hard_file_cycles'])}),按 --fail-on-hard-cycle 阻断。",
                flush=True,
            )
        return 1
    if comparison is not None and comparison.has_new:
        return 1
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    scopes = (False, True) if args.all_scopes else (bool(args.include_tests),)
    shared_imports: Optional[Dict[str, _ModuleImports]] = {} if args.all_scopes else None
    # 退出码 2（工具错误）比 1（检出增长或硬环）更严重，取各档最大值；每一档都照常跑完并报告。
    return max(_run_scope(args, include_tests=include_tests, parsed_imports=shared_imports) for include_tests in scopes)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
