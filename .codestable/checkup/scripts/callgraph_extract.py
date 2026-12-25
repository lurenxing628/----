#!/usr/bin/env python3
"""函数级调用图 + 关键值数据流追踪。

补足模块级 import 图看不见的：函数粒度的扇入扇出/环/桥接/孤岛 + 危险值源头流向。
嫌疑清单由图算法机械生成（消除 Agent 显著性偏差），Agent 只核验不发现。
调用消解保守+标注：能确定的画实边，不能确定的标 ambiguous，动态调用单列不画假边。
只读源码。产物默认写到 .checkup/callgraph/（可通过 CHECKUP_CALLGRAPH 覆盖）。
"""

from __future__ import annotations

import argparse
import ast
import gc
import glob
import json
import os
import sys
from collections import defaultdict
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL_ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
REPO_ROOT = TOOL_ROOT
OUT_DIR = os.path.abspath(os.environ.get("CHECKUP_CALLGRAPH") or os.path.join(HERE, "..", "latest", "callgraph"))

if HERE not in sys.path:
    sys.path.insert(0, HERE)
if TOOL_ROOT not in sys.path:
    sys.path.insert(0, TOOL_ROOT)
import callgraph_call_sites as _callsites  # 保留 AST 身份的调用点提取与词法绑定
import callgraph_dataflow as _flow  # 敏感值共现与风险数据流 leaf helper
import callgraph_function_index as _findex  # callable AST 索引 leaf helper
import callgraph_type_resolver as _tresolver  # 两档类型消解（Tier 1 AST + Tier 2 SCIP/Runtime）

from tools.dead_code_usage.source_ast import ParsedSource, parse_source

FIRST_PARTY_ROOTS = ("src", "core", "web", "data", "app", "tools", "scripts", "desktop")
EXCLUDE = {
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    "vendor",
    "backups",
    "evidence",
    ".ruff_cache",
    ".pytest_cache",
    "dist",
    "build",
}

FuncInfo = Dict[str, Any]
IndexResult = Tuple[
    Dict[str, FuncInfo],
    Dict[str, List[str]],
    Dict[str, ParsedSource],
    List[str],
]
EdgeResult = Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Dict[str, List[str]]]]


def _rel(p: str) -> str:
    return os.path.relpath(p, REPO_ROOT).replace("\\", "/")


def _iter_py() -> List[str]:
    out: List[str] = list(glob.glob(os.path.join(REPO_ROOT, "*.py")))
    for root in FIRST_PARTY_ROOTS:
        base = os.path.join(REPO_ROOT, root)
        if not os.path.isdir(base):
            continue
        for dp, dns, fns in os.walk(base):
            dns[:] = [d for d in dns if d not in EXCLUDE]
            out.extend(os.path.join(dp, fn) for fn in fns if fn.endswith(".py"))
    return sorted(out)


def _parse_file(fp: str, rel: str) -> Tuple[Optional[ParsedSource], str]:
    try:
        with open(fp, encoding="utf-8") as fh:
            return parse_source(fh.read(), rel), ""
    except (OSError, UnicodeError, SyntaxError) as exc:
        return None, f"{rel}: {exc}"


def _index_codebase() -> IndexResult:
    all_funcs: Dict[str, FuncInfo] = {}
    name_to_quals: Dict[str, List[str]] = defaultdict(list)
    parsed_by_rel: Dict[str, ParsedSource] = {}
    parse_errors: List[str] = []

    for fp in _iter_py():
        rel = _rel(fp)
        parsed, error = _parse_file(fp, rel)
        if parsed is None:
            parse_errors.append(error)
            continue
        parsed_by_rel[rel] = parsed
        for info in _findex.collect(parsed.tree, rel, parsed.tc_ifs):
            qual = info["qual"]
            if qual not in all_funcs:
                name_to_quals[info["name"]].append(qual)
            all_funcs[qual] = info
    return all_funcs, name_to_quals, parsed_by_rel, parse_errors


def _edge(source: str, target: str, kind: str, ambiguous: bool) -> Dict[str, Any]:
    return {"from": source, "to": target, "kind": kind, "ambiguous": ambiguous}


def _edge_key(edge: Dict[str, Any]) -> Tuple[str, str, str, bool]:
    return (str(edge["from"]), str(edge["to"]), str(edge["kind"]), bool(edge["ambiguous"]))


def _append_unique_edge(
    edges: List[Dict[str, Any]],
    seen: Set[Tuple[str, str, str, bool]],
    source: str,
    target: str,
    kind: str,
    ambiguous: bool,
) -> None:
    edge = _edge(source, target, kind, ambiguous)
    key = _edge_key(edge)
    if key not in seen:
        seen.add(key)
        edges.append(edge)


def _add_bare_edges(
    edges: List[Dict[str, Any]],
    seen_edges: Set[Tuple[str, str, str, bool]],
    qual: str,
    rel: str,
    bare_calls: Sequence[Tuple[ast.Name, _callsites.LexicalScope]],
    binding_index: _callsites.ModuleBindingIndex,
) -> None:
    for name_node, scope in bare_calls:
        raw_atoms = binding_index.raw_name_bindings(rel, name_node, scope)
        if not raw_atoms:
            continue
        resolved = binding_index.resolve_atoms(raw_atoms)
        func_targets = sorted({atom.target for atom in resolved if atom.kind == "func"})
        if not func_targets:
            continue
        kind = "import" if all(atom.kind == "import_attr" for atom in raw_atoms) else "local"
        amb = len(func_targets) > 1 or any(atom.kind != "func" for atom in resolved)
        for target in func_targets:
            _append_unique_edge(edges, seen_edges, qual, target, kind, amb)


def _add_attr_edges(
    edges: List[Dict[str, Any]],
    seen_edges: Set[Tuple[str, str, str, bool]],
    qual: str,
    info: FuncInfo,
    unresolved_calls: Sequence[Tuple[ast.Call, _callsites.LexicalScope]],
    name_to_quals: Dict[str, List[str]],
    all_funcs: Dict[str, FuncInfo],
    visible_imports: Dict[str, str],
) -> None:
    unresolved_names: Set[str] = set()
    for call_node, _scope in unresolved_calls:
        assert isinstance(call_node.func, ast.Attribute)
        unresolved_names.add(call_node.func.attr)
    for name in sorted(unresolved_names):
        raw_cands = [c for c in name_to_quals.get(name, []) if c != qual]
        candidates = sorted(_tresolver.filter_attr_candidates(info["rel"], name, raw_cands, all_funcs, visible_imports))
        if 1 <= len(candidates) <= 6:
            for candidate in candidates:
                _append_unique_edge(edges, seen_edges, qual, candidate, "attr", True)


def _add_imported_module_attr_edges(
    edges: List[Dict[str, Any]],
    seen_edges: Set[Tuple[str, str, str, bool]],
    qual: str,
    rel: str,
    attr_calls: Sequence[Tuple[ast.Call, _callsites.LexicalScope]],
    binding_index: _callsites.ModuleBindingIndex,
) -> Set[int]:
    resolved_ids: Set[int] = set()
    for call_node, scope in attr_calls:
        attr_node = call_node.func
        assert isinstance(attr_node, ast.Attribute)
        base_atoms = binding_index.resolve_expr_atoms(rel, attr_node.value, scope)
        if not base_atoms or not all(atom.kind == "import_module" for atom in base_atoms):
            continue
        target_atoms: Set[_callsites.BindingAtom] = set()
        for atom in base_atoms:
            target_atoms.update(binding_index.resolve_module_attr(atom.target, attr_node.attr))
        func_targets = sorted({atom.target for atom in target_atoms if atom.kind == "func"})
        amb = len(func_targets) > 1 or any(atom.kind != "func" for atom in target_atoms)
        for target in func_targets:
            _append_unique_edge(edges, seen_edges, qual, target, "module_import_attr", amb)
        resolved_ids.add(id(call_node))
    return resolved_ids


def _add_function_reference_edges(
    edges: List[Dict[str, Any]],
    seen_edges: Set[Tuple[str, str, str, bool]],
    qual: str,
    rel: str,
    references: Sequence[Tuple[ast.Name, _callsites.LexicalScope]],
    decorated_defs: Sequence[ast.AST],
    node_to_qual: Dict[int, str],
    binding_index: _callsites.ModuleBindingIndex,
) -> None:
    for name_node, scope in references:
        resolved = binding_index.resolve_name_node(rel, name_node, scope)
        func_targets = sorted({atom.target for atom in resolved if atom.kind == "func"})
        if not func_targets:
            continue
        amb = len(func_targets) > 1 or any(atom.kind != "func" for atom in resolved)
        for target in func_targets:
            _append_unique_edge(edges, seen_edges, qual, target, "function_reference", amb)
    for def_node in decorated_defs:
        target = node_to_qual.get(id(def_node))
        if target:
            _append_unique_edge(edges, seen_edges, qual, target, "function_reference", False)


def _resolve_edges(
    all_funcs: Dict[str, FuncInfo],
    name_to_quals: Dict[str, List[str]],
    parsed_by_rel: Dict[str, ParsedSource],
    *,
    index_only: bool,
) -> EdgeResult:
    edges: List[Dict[str, Any]] = []
    seen_edges: Set[Tuple[str, str, str, bool]] = set()
    dynamic_unresolved: List[Dict[str, Any]] = []
    dataflow_nodes: Dict[str, Dict[str, List[str]]] = {}
    node_to_qual = {id(info["node"]): qual for qual, info in all_funcs.items()}
    binding_index = _callsites.build_module_binding_index(parsed_by_rel, node_to_qual)
    scoped_sites = {
        qual: _callsites.collect_scoped_sites(
            info["node"],
            binding_index.module_scopes[info["rel"]],
            parsed_by_rel[info["rel"]].tc_ifs,
        )
        for qual, info in all_funcs.items()
    }
    resolver = _tresolver.TypeResolver(
        parsed_by_rel,
        all_funcs,
        binding_index=binding_index,
        node_to_qual=node_to_qual,
        scoped_sites=scoped_sites,
    )
    for qual, info in sorted(all_funcs.items()):
        if info["nested"] and isinstance(info["node"], ast.Lambda) and info["parent"] in all_funcs:
            _append_unique_edge(edges, seen_edges, str(info["parent"]), qual, "lambda_definition", False)
        body = info["body"]
        rel = info["rel"]
        sites = scoped_sites[qual]
        if not index_only:
            dataflow = _flow.collect(body)
            if any(dataflow.values()):
                dataflow_nodes[qual] = dataflow
            if sites.dynamic:
                dynamic_unresolved.append(
                    {"func": qual, "rel": rel, "line": info["line"], "hints": sorted(sites.dynamic)}
                )
        _add_bare_edges(edges, seen_edges, qual, rel, sites.bare_calls, binding_index)
        _add_function_reference_edges(
            edges, seen_edges, qual, rel, sites.references, sites.decorated_defs, node_to_qual, binding_index
        )
        resolved_module_attr = _add_imported_module_attr_edges(
            edges, seen_edges, qual, rel, sites.attr_calls, binding_index
        )
        remaining_attr = [(call, scope) for call, scope in sites.attr_calls if id(call) not in resolved_module_attr]
        typed_edges, resolved_typed = resolver.resolve_attr_calls(qual, info, remaining_attr)
        for edge in typed_edges:
            _append_unique_edge(edges, seen_edges, edge["from"], edge["to"], edge["kind"], bool(edge["ambiguous"]))
        unresolved_attr = [(call, scope) for call, scope in remaining_attr if id(call) not in resolved_typed]
        _add_attr_edges(
            edges,
            seen_edges,
            qual,
            info,
            unresolved_attr,
            name_to_quals,
            all_funcs,
            resolver.visible_imports(rel, qual),
        )
    return edges, dynamic_unresolved, dataflow_nodes


def _fan_counts(edges: List[Dict[str, Any]]) -> Tuple[Dict[str, int], Dict[str, int], Dict[str, int], Dict[str, int]]:
    fan_out: Dict[str, int] = defaultdict(int)
    fan_in: Dict[str, int] = defaultdict(int)
    ambiguous_fan_out: Dict[str, int] = defaultdict(int)
    ambiguous_fan_in: Dict[str, int] = defaultdict(int)
    for edge in edges:
        if edge["ambiguous"]:
            ambiguous_fan_out[edge["from"]] += 1
            ambiguous_fan_in[edge["to"]] += 1
            continue
        fan_out[edge["from"]] += 1
        fan_in[edge["to"]] += 1
    return fan_in, fan_out, ambiguous_fan_in, ambiguous_fan_out


def _write_json(name: str, obj: Any) -> None:
    with open(os.path.join(OUT_DIR, name), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(obj, fh, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        fh.write("\n")


def _cycle_key(cycle: List[str]) -> List[str]:
    if not cycle:
        return []
    smallest = min(range(len(cycle)), key=lambda idx: cycle[idx])
    return cycle[smallest:] + cycle[:smallest]


def _bounded_cycles(nx: Any, graph: Any) -> List[List[str]]:
    cycles: List[List[str]] = []
    for cycle in nx.simple_cycles(graph):
        if 2 <= len(cycle) <= 8:
            cycles.append(_cycle_key(list(cycle)))
        if len(cycles) >= 200:
            break
    return sorted(cycles)


def _articulation_points(nx: Any, graph: Any) -> List[str]:
    undirected = graph.to_undirected()
    if not undirected.number_of_nodes():
        return []
    largest = max(nx.connected_components(undirected), key=len)
    return list(nx.articulation_points(undirected.subgraph(largest)))


def _graph_metrics(all_funcs: Dict[str, FuncInfo], edges: List[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        import networkx as nx
    except ImportError as exc:
        raise RuntimeError("缺少 networkx，不能生成可信的调用图指标。") from exc

    graph = nx.DiGraph()
    total_graph = nx.DiGraph()
    graph.add_nodes_from(all_funcs.keys())
    total_graph.add_nodes_from(all_funcs.keys())
    graph.add_edges_from((edge["from"], edge["to"]) for edge in edges if not edge["ambiguous"])
    total_graph.add_edges_from((edge["from"], edge["to"]) for edge in edges)
    cycles = _bounded_cycles(nx, graph)
    islands = [
        node for node in total_graph.nodes if total_graph.in_degree(node) == 0 and total_graph.out_degree(node) == 0
    ]
    articulation = _articulation_points(nx, graph)
    _write_json("cycles.json", cycles)
    _write_json("islands.json", sorted(islands))
    _write_json("articulation_points.json", sorted(articulation))
    return {
        "node_count": graph.number_of_nodes(),
        "edge_count": graph.number_of_edges(),
        "edge_count_confident": graph.number_of_edges(),
        "edge_count_total": total_graph.number_of_edges(),
        "cycle_count": len(cycles),
        "cycle_count_semantics": "confident-edge simple cycles of length 2..8, capped at 200",
        "island_count": len(islands),
        "articulation_count": len(articulation),
    }


def _high_fan_in(all_funcs: Dict[str, FuncInfo], fan_in: Dict[str, int]) -> List[Dict[str, Any]]:
    rows = (
        {"func": qual, "rel": all_funcs[qual]["rel"], "line": all_funcs[qual]["line"], "fan_in": count}
        for qual, count in fan_in.items()
        if count >= 5
    )
    return sorted(rows, key=lambda item: (-item["fan_in"], item["rel"], item["line"], item["func"]))[:60]


def _functions_payload(
    all_funcs: Dict[str, FuncInfo],
    fan_in: Dict[str, int],
    fan_out: Dict[str, int],
    ambiguous_fan_in: Dict[str, int],
    ambiguous_fan_out: Dict[str, int],
) -> Dict[str, Dict[str, Any]]:
    return {
        qual: {
            "rel": info["rel"],
            "line": info["line"],
            "end": info["end"],
            "cls": info["cls"],
            "name": info["name"],
            "fan_in": fan_in.get(qual, 0) + ambiguous_fan_in.get(qual, 0),
            "fan_out": fan_out.get(qual, 0) + ambiguous_fan_out.get(qual, 0),
            "fan_in_confident": fan_in.get(qual, 0),
            "fan_out_confident": fan_out.get(qual, 0),
            "fan_in_ambiguous": ambiguous_fan_in.get(qual, 0),
            "fan_out_ambiguous": ambiguous_fan_out.get(qual, 0),
        }
        for qual, info in all_funcs.items()
    }


def _summary(
    all_funcs: Dict[str, FuncInfo],
    edges: List[Dict[str, Any]],
    dynamic_unresolved: List[Dict[str, Any]],
    dataflow_nodes: Dict[str, Dict[str, List[str]]],
    risk: List[Dict[str, Any]],
    high_fan_in: List[Dict[str, Any]],
    graph_metrics: Dict[str, Any],
    parse_errors: List[str],
) -> Dict[str, Any]:
    return {
        "total_functions": len(all_funcs),
        "total_edges": len(edges),
        "confident_edges": sum(1 for edge in edges if not edge["ambiguous"]),
        "ambiguous_edges": sum(1 for edge in edges if edge["ambiguous"]),
        "typed_edges": sum(1 for edge in edges if edge["kind"] == "typed"),
        "dynamic_unresolved_sites": len(dynamic_unresolved),
        "dataflow_flagged_funcs": len(dataflow_nodes),
        "risk_dataflow_count": len(risk),
        "high_fan_in_count": len(high_fan_in),
        "graph_metrics": graph_metrics,
        "parse_errors": parse_errors,
    }


def _write_outputs(
    all_funcs: Dict[str, FuncInfo],
    edges: List[Dict[str, Any]],
    dynamic_unresolved: List[Dict[str, Any]],
    dataflow_nodes: Dict[str, Dict[str, List[str]]],
    parse_errors: List[str],
    *,
    index_only: bool,
) -> None:
    fan_in, fan_out, ambiguous_fan_in, ambiguous_fan_out = _fan_counts(edges)
    edges = sorted(edges, key=_edge_key)
    _write_json("functions.json", _functions_payload(all_funcs, fan_in, fan_out, ambiguous_fan_in, ambiguous_fan_out))
    _write_json("edges.json", edges)
    if index_only:
        return
    dynamic_unresolved = sorted(dynamic_unresolved, key=lambda item: (item["rel"], item["line"], item["func"]))
    graph_metrics = _graph_metrics(all_funcs, edges)
    risk = _flow.risk_rows(dataflow_nodes, all_funcs, fan_in, fan_out)
    high_fan_in = _high_fan_in(all_funcs, fan_in)
    summary = _summary(
        all_funcs, edges, dynamic_unresolved, dataflow_nodes, risk, high_fan_in, graph_metrics, parse_errors
    )
    _write_json("dynamic_unresolved.json", dynamic_unresolved)
    _write_json("dataflow_nodes.json", dataflow_nodes)
    _write_json("risk_dataflow.json", risk)
    _write_json("high_fan_in.json", high_fan_in)
    _write_json("summary.json", summary)
    _print_summary(summary, risk)


def _raise_parse_errors(parse_errors: List[str]) -> None:
    if not parse_errors:
        return
    details = "\n".join(f"- {error}" for error in parse_errors[:20])
    if len(parse_errors) > 20:
        details += f"\n- 还有 {len(parse_errors) - 20} 个文件解析失败"
    raise RuntimeError(f"调用图扫描解析源码失败，不能产出可信调用图：\n{details}")


def _print_summary(summary: Dict[str, Any], risk: List[Dict[str, Any]]) -> None:
    print("=== 函数级调用图 + 数据流提取完成 ===")
    print(
        f"函数数: {summary['total_functions']}  边: {summary['total_edges']} "
        f"(确信 {summary['confident_edges']} / 模糊 {summary['ambiguous_edges']})"
    )
    print(f"动态未消解: {summary['dynamic_unresolved_sites']}  数据流命中: {summary['dataflow_flagged_funcs']}")
    print(f"图指标: {summary['graph_metrics']}")
    print("cycle_count 口径: 确信边上的长度 2..8 简单循环记录数，最多 200 条；不是强连通组数量。")
    print(f"高风险数据流路径: {summary['risk_dataflow_count']}  高扇入咽喉: {summary['high_fan_in_count']}")
    print("\n--- 高风险数据流路径 Top 15 ---")
    for row in risk[:15]:
        print(f"  fan_in={row['fan_in']:3d}  {row['rel']}:{row['line']}  {'/'.join(row['co_occurrence'])}")
    print("\n产物目录: " + OUT_DIR)


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(
        description="函数级调用图提取器（支持 light 轻量 AST 档与 deep 重型 SCIP/Runtime 档）"
    )
    parser.add_argument(
        "--mode",
        choices=("light", "deep"),
        default=os.environ.get("CALLGRAPH_MODE", "light"),
        help="light=默认轻量 AST 类型消解(秒级)；deep=额外融合 SCIP 索引与运行时调用边",
    )
    parser.add_argument("--index-only", action="store_true", help="只输出函数和调用边，供死代码门禁读取")
    parser.add_argument("--scip-index", default=None, help="deep 模式下指定 index.scip 路径")
    parser.add_argument("--runtime-edges", default=None, help="deep 模式下指定 runtime_edges.json 路径")
    parser.add_argument("--repo-root", default=None, help="指定待扫描仓库根目录（默认当前仓库根）")
    args = parser.parse_args(argv)
    if args.repo_root:
        global REPO_ROOT
        REPO_ROOT = os.path.abspath(args.repo_root)

    os.makedirs(OUT_DIR, exist_ok=True)
    all_funcs, name_to_quals, parsed_by_rel, parse_errors = _index_codebase()
    _raise_parse_errors(parse_errors)
    edges, dynamic_unresolved, dataflow_nodes = _resolve_edges(
        all_funcs,
        name_to_quals,
        parsed_by_rel,
        index_only=args.index_only,
    )
    if args.mode == "deep":
        scip_path = args.scip_index or os.path.join(HERE, "..", "latest", "scip", "index.scip")
        rt_path = args.runtime_edges or os.path.join(HERE, "..", "latest", "callgraph_runtime", "runtime_edges.json")
        edges, deep_stats = _tresolver.apply_deep_resolution(
            REPO_ROOT,
            edges,
            all_funcs,
            scip_index_path=scip_path,
            runtime_edges_path=rt_path,
        )
        print(f"[deep 模式融合] {deep_stats}")
    _write_outputs(all_funcs, edges, dynamic_unresolved, dataflow_nodes, parse_errors, index_only=args.index_only)


if __name__ == "__main__":
    # 短命子进程在输出前一直持有整仓 AST，无需周期性扫描存活节点。
    gc.disable()
    main()
