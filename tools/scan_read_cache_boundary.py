"""读缓存准入边界处方式静态门禁（CACHE-01 / CACHE-02）。

扫描 web/ 与 core/ 下全部 .py 文件，输出四段处方式报错：
`[规则ID] 位置｜事实｜源头修法｜禁止搬家修法`

- CACHE-01：封禁直接实例化 CachedValue(...)（web/read_cache.py 内部私有构造除外）、
  向 get_or_compute 传入 encode=CachedValue、向 CachedValue.* / get_or_compute
  传入手填字节大小参数（size_bytes / estimated_bytes / resident_bytes / byte_length），
  以及向 CachedValue.encoded_bytes / CachedValue.structured_snapshot
  直接传入裸 dict / list / set 字面量、推导式或构造调用。
- CACHE-02：封禁导入已废弃的 read_cache_sizing / resident_size_bytes，
  以及在 web/ 与 core/ 生产路径中使用 gc.get_referents 或 sys.getsizeof
  估算对象内存大小。

用法：
    python -m tools.scan_read_cache_boundary [--root <path>] [--json] [--quiet-when-clean]
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import sys
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Set, Tuple

if __name__ == "__main__":  # 按文件路径运行时让仓库根下的 tools 包可导入
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.long_gate_paths import resolve_repo_root
from tools.path_roles import iter_files

RULE_NAME = "read_cache_boundary"
RULE_CACHE_01 = "CACHE-01"
RULE_CACHE_02 = "CACHE-02"
SCAN_ROOTS: Tuple[str, ...] = ("web", "core")
READ_CACHE_REL_PATH = "web/read_cache.py"

FORBIDDEN_SIZE_KWARGS: Tuple[str, ...] = ("size_bytes", "estimated_bytes", "resident_bytes", "byte_length")
FORBIDDEN_SIZE_KWARG_SET = frozenset(FORBIDDEN_SIZE_KWARGS)
STRICT_PAYLOAD_FACTORIES = frozenset({"encoded_bytes", "structured_snapshot"})
BARE_CONTAINER_BUILTINS = frozenset({"dict", "list", "set"})
DEPRECATED_SIZING_SYMBOLS = frozenset({"read_cache_sizing", "resident_size_bytes"})

_PRESCRIPTION_SUFFIX: Dict[str, Tuple[str, str]] = {
    RULE_CACHE_01: (
        "改用 CachedValue.encoded_bytes（已编码字节信封）、"
        "CachedValue.structured_snapshot（受控不可变快照类）或 CachedValue.wave_only",
        "禁止手填字节估算常数、用包装函数绕过或将裸 dict/list 塞入长期缓存",
    ),
    RULE_CACHE_02: (
        "已编码响应直接用 len(bytes)，结构化读模型走有界快照槽 "
        "CachedValue.structured_snapshot 或 wave_only",
        "禁止在路由、读模型构造器或辅助函数中反射遍历对象图或手搓内存会计",
    ),
}


class Finding(NamedTuple):
    rule: str
    kind: str
    path: str
    line: int
    symbol: str
    fact: str


class _FileBindings(NamedTuple):
    cached_value_names: Set[str]
    gc_module_names: Set[str]
    sys_module_names: Set[str]
    partial_names: Set[str]
    direct_probe_aliases: Dict[str, str]


def render_prescription(finding: Finding) -> str:
    fix, forbid = _PRESCRIPTION_SUFFIX[finding.rule]
    return f"[{finding.rule}] {finding.path}:{finding.line}｜{finding.fact}｜{fix}｜{forbid}"


def _is_cached_value_ref(node: ast.AST, cached_value_names: Set[str]) -> bool:
    while isinstance(node, ast.Subscript):
        node = node.value
    if isinstance(node, ast.Name):
        return node.id in cached_value_names
    return isinstance(node, ast.Attribute) and node.attr == "CachedValue"


def _cached_value_factory_name(node: ast.AST, cached_value_names: Set[str]) -> Optional[str]:
    if isinstance(node, ast.Attribute) and _is_cached_value_ref(node.value, cached_value_names):
        return node.attr
    return None


def _is_get_or_compute_call(call: ast.Call) -> bool:
    if isinstance(call.func, ast.Name):
        return call.func.id == "get_or_compute"
    return isinstance(call.func, ast.Attribute) and call.func.attr == "get_or_compute"


def _is_partial_call(call: ast.Call, partial_names: Set[str]) -> bool:
    if isinstance(call.func, ast.Name):
        return call.func.id in partial_names
    return isinstance(call.func, ast.Attribute) and call.func.attr == "partial"


def _bare_container_kind(expr: ast.AST) -> Optional[str]:
    if isinstance(expr, ast.Dict):
        return "裸 dict 字面量"
    if isinstance(expr, ast.List):
        return "裸 list 字面量"
    if isinstance(expr, ast.Set):
        return "裸 set 字面量"
    if isinstance(expr, ast.DictComp):
        return "裸 dict 推导式"
    if isinstance(expr, ast.ListComp):
        return "裸 list 推导式"
    if isinstance(expr, ast.SetComp):
        return "裸 set 推导式"
    if isinstance(expr, ast.Call):
        return _bare_container_call_kind(expr)
    if isinstance(expr, ast.IfExp):
        return _bare_container_kind(expr.body) or _bare_container_kind(expr.orelse)
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
        for value in expr.values:
            found = _bare_container_kind(value)
            if found is not None:
                return found
    return None


def _bare_container_call_kind(call: ast.Call) -> Optional[str]:
    func = call.func
    if isinstance(func, ast.Name) and func.id in BARE_CONTAINER_BUILTINS:
        return f"裸 {func.id}(...) 构造调用"
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id == "builtins" and func.attr in BARE_CONTAINER_BUILTINS:
            return f"裸 builtins.{func.attr}(...) 构造调用"
        if func.value.id == "dict" and func.attr == "fromkeys":
            return "裸 dict.fromkeys(...) 构造调用"
    return None


def _forbidden_size_kwargs(call: ast.Call) -> List[str]:
    found: List[str] = []
    seen: Set[str] = set()
    for kw in call.keywords:
        if kw.arg is not None:
            if kw.arg in FORBIDDEN_SIZE_KWARG_SET and kw.arg not in seen:
                seen.add(kw.arg)
                found.append(kw.arg)
            continue
        if isinstance(kw.value, ast.Dict):
            for key in kw.value.keys:
                if (
                    isinstance(key, ast.Constant)
                    and isinstance(key.value, str)
                    and key.value in FORBIDDEN_SIZE_KWARG_SET
                    and key.value not in seen
                ):
                    seen.add(key.value)
                    found.append(key.value)
    return found


def _payload_arg(call: ast.Call) -> Optional[ast.AST]:
    if call.args:
        return call.args[0]
    for kw in call.keywords:
        if kw.arg == "payload":
            return kw.value
    return None


def _collect_bindings_and_import_hits(rel_path: str, tree: ast.Module) -> Tuple[_FileBindings, List[Finding]]:
    cached_value_names: Set[str] = {"CachedValue"}
    gc_module_names: Set[str] = {"gc"}
    sys_module_names: Set[str] = {"sys"}
    partial_names: Set[str] = {"partial"}
    direct_probe_aliases: Dict[str, str] = {}
    hits: List[Finding] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            _record_import(rel_path, node, gc_module_names, sys_module_names, hits)
        elif isinstance(node, ast.ImportFrom):
            _record_import_from(
                rel_path,
                node,
                cached_value_names,
                partial_names,
                direct_probe_aliases,
                hits,
            )

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_cached_value_ref(node.value, cached_value_names):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    cached_value_names.add(target.id)

    bindings = _FileBindings(
        cached_value_names=cached_value_names,
        gc_module_names=gc_module_names,
        sys_module_names=sys_module_names,
        partial_names=partial_names,
        direct_probe_aliases=direct_probe_aliases,
    )
    return bindings, hits


def _record_import(
    rel_path: str,
    node: ast.Import,
    gc_module_names: Set[str],
    sys_module_names: Set[str],
    hits: List[Finding],
) -> None:
    for alias in node.names:
        parts = alias.name.split(".")
        if "read_cache_sizing" in parts:
            hits.append(
                Finding(
                    rule=RULE_CACHE_02,
                    kind="deprecated_sizing_import",
                    path=rel_path,
                    line=node.lineno,
                    symbol=alias.name,
                    fact=f"生产路径导入已废弃的 {alias.name} 进行运行时对象内存探测",
                )
            )
        if alias.name == "gc":
            gc_module_names.add(alias.asname or "gc")
        elif alias.name == "sys":
            sys_module_names.add(alias.asname or "sys")


def _record_import_from(
    rel_path: str,
    node: ast.ImportFrom,
    cached_value_names: Set[str],
    partial_names: Set[str],
    direct_probe_aliases: Dict[str, str],
    hits: List[Finding],
) -> None:
    module = node.module or ""
    module_parts = module.split(".") if module else []
    is_read_cache_mod = bool(module_parts) and module_parts[-1] == "read_cache"
    is_sizing_mod = "read_cache_sizing" in module_parts

    for alias in node.names:
        bound = alias.asname or alias.name
        if is_read_cache_mod and alias.name == "CachedValue":
            cached_value_names.add(bound)
        if module == "functools" and alias.name == "partial":
            partial_names.add(bound)
        if is_sizing_mod or alias.name in DEPRECATED_SIZING_SYMBOLS:
            symbol = f"{module}.{alias.name}" if module else alias.name
            hits.append(
                Finding(
                    rule=RULE_CACHE_02,
                    kind="deprecated_sizing_import",
                    path=rel_path,
                    line=node.lineno,
                    symbol=symbol,
                    fact=f"生产路径导入已废弃的 {symbol} 进行运行时对象内存探测",
                )
            )
            if alias.name == "resident_size_bytes":
                direct_probe_aliases[bound] = "resident_size_bytes"
        elif module == "gc" and alias.name == "get_referents":
            direct_probe_aliases[bound] = "gc.get_referents"
            hits.append(
                Finding(
                    rule=RULE_CACHE_02,
                    kind="runtime_memory_probe",
                    path=rel_path,
                    line=node.lineno,
                    symbol="gc.get_referents",
                    fact="生产路径导入 gc.get_referents 进行运行时对象内存探测",
                )
            )
        elif module == "sys" and alias.name == "getsizeof":
            direct_probe_aliases[bound] = "sys.getsizeof"
            hits.append(
                Finding(
                    rule=RULE_CACHE_02,
                    kind="runtime_memory_probe",
                    path=rel_path,
                    line=node.lineno,
                    symbol="sys.getsizeof",
                    fact="生产路径导入 sys.getsizeof 进行运行时对象内存探测",
                )
            )


def _check_cache_01_call(
    rel_path: str,
    call: ast.Call,
    bindings: _FileBindings,
    is_read_cache_module: bool,
) -> List[Finding]:
    hits: List[Finding] = []
    if _is_cached_value_ref(call.func, bindings.cached_value_names):
        if is_read_cache_module:
            return hits
        hits.append(
            Finding(
                rule=RULE_CACHE_01,
                kind="direct_cached_value_init",
                path=rel_path,
                line=call.lineno,
                symbol="CachedValue",
                fact="直接实例化 CachedValue(...)，绕过定型缓存工厂",
            )
        )
        for kw_name in _forbidden_size_kwargs(call):
            hits.append(
                Finding(
                    rule=RULE_CACHE_01,
                    kind="manual_size_kwarg",
                    path=rel_path,
                    line=call.lineno,
                    symbol=f"CachedValue({kw_name}=...)",
                    fact=f"向 CachedValue 传入手填字节大小参数 {kw_name}",
                )
            )
        return hits

    factory = _cached_value_factory_name(call.func, bindings.cached_value_names)
    if factory is not None:
        for kw_name in _forbidden_size_kwargs(call):
            hits.append(
                Finding(
                    rule=RULE_CACHE_01,
                    kind="manual_size_kwarg",
                    path=rel_path,
                    line=call.lineno,
                    symbol=f"CachedValue.{factory}({kw_name}=...)",
                    fact=f"向 CachedValue.{factory} 传入手填字节大小参数 {kw_name}",
                )
            )
        if factory in STRICT_PAYLOAD_FACTORIES:
            payload = _payload_arg(call)
            container = _bare_container_kind(payload) if payload is not None else None
            if container is not None:
                hits.append(
                    Finding(
                        rule=RULE_CACHE_01,
                        kind="bare_container_payload",
                        path=rel_path,
                        line=call.lineno,
                        symbol=f"CachedValue.{factory}",
                        fact=f"向 CachedValue.{factory} 直接传入{container}",
                    )
                )
        return hits

    if _is_get_or_compute_call(call):
        for kw_name in _forbidden_size_kwargs(call):
            hits.append(
                Finding(
                    rule=RULE_CACHE_01,
                    kind="manual_size_kwarg",
                    path=rel_path,
                    line=call.lineno,
                    symbol=f"get_or_compute({kw_name}=...)",
                    fact=f"向 get_or_compute 传入手填字节大小参数 {kw_name}",
                )
            )
        if not is_read_cache_module:
            for kw in call.keywords:
                if kw.arg == "encode" and _is_cached_value_ref(kw.value, bindings.cached_value_names):
                    hits.append(
                        Finding(
                            rule=RULE_CACHE_01,
                            kind="direct_cached_value_init",
                            path=rel_path,
                            line=kw.value.lineno,
                            symbol="encode=CachedValue",
                            fact="向 get_or_compute 传入 encode=CachedValue 直接实例化，绕过定型缓存工厂",
                        )
                    )
        return hits

    if (
        not is_read_cache_module
        and _is_partial_call(call, bindings.partial_names)
        and call.args
        and _is_cached_value_ref(call.args[0], bindings.cached_value_names)
    ):
        hits.append(
            Finding(
                rule=RULE_CACHE_01,
                kind="direct_cached_value_init",
                path=rel_path,
                line=call.lineno,
                symbol="partial(CachedValue, ...)",
                fact="通过 partial(CachedValue, ...) 直接实例化，绕过定型缓存工厂",
            )
        )
    return hits


def _check_cache_02_attr(rel_path: str, node: ast.Attribute, bindings: _FileBindings) -> Optional[Finding]:
    if node.attr == "resident_size_bytes":
        return Finding(
            rule=RULE_CACHE_02,
            kind="deprecated_sizing_call",
            path=rel_path,
            line=node.lineno,
            symbol="resident_size_bytes",
            fact="生产路径调用 resident_size_bytes 进行运行时对象内存探测",
        )
    if not isinstance(node.value, ast.Name):
        return None
    if node.value.id in bindings.gc_module_names and node.attr == "get_referents":
        return Finding(
            rule=RULE_CACHE_02,
            kind="runtime_memory_probe",
            path=rel_path,
            line=node.lineno,
            symbol="gc.get_referents",
            fact="生产路径调用 gc.get_referents 进行运行时对象内存探测",
        )
    if node.value.id in bindings.sys_module_names and node.attr == "getsizeof":
        return Finding(
            rule=RULE_CACHE_02,
            kind="runtime_memory_probe",
            path=rel_path,
            line=node.lineno,
            symbol="sys.getsizeof",
            fact="生产路径调用 sys.getsizeof 进行运行时对象内存探测",
        )
    return None


def _check_cache_02_call(rel_path: str, call: ast.Call, bindings: _FileBindings) -> Optional[Finding]:
    if not isinstance(call.func, ast.Name):
        return None
    if call.func.id in bindings.direct_probe_aliases:
        canonical = bindings.direct_probe_aliases[call.func.id]
        kind = "deprecated_sizing_call" if canonical == "resident_size_bytes" else "runtime_memory_probe"
        return Finding(
            rule=RULE_CACHE_02,
            kind=kind,
            path=rel_path,
            line=call.lineno,
            symbol=canonical,
            fact=f"生产路径调用 {canonical} 进行运行时对象内存探测",
        )
    if call.func.id == "getattr" and len(call.args) >= 2:
        target, attr = call.args[0], call.args[1]
        if isinstance(target, ast.Name) and isinstance(attr, ast.Constant) and isinstance(attr.value, str):
            if target.id in bindings.gc_module_names and attr.value == "get_referents":
                return Finding(
                    rule=RULE_CACHE_02,
                    kind="runtime_memory_probe",
                    path=rel_path,
                    line=call.lineno,
                    symbol="gc.get_referents",
                    fact="生产路径调用 gc.get_referents 进行运行时对象内存探测",
                )
            if target.id in bindings.sys_module_names and attr.value == "getsizeof":
                return Finding(
                    rule=RULE_CACHE_02,
                    kind="runtime_memory_probe",
                    path=rel_path,
                    line=call.lineno,
                    symbol="sys.getsizeof",
                    fact="生产路径调用 sys.getsizeof 进行运行时对象内存探测",
                )
    return None


def scan_file(rel_path: str, source: str) -> List[Finding]:
    """扫描单个 Python 源文件并返回排序后的违规列表。解析失败直接抛出 SyntaxError（fail closed）。"""
    normalized_path = rel_path.replace("\\", "/")
    tree = ast.parse(source, filename=normalized_path)
    is_read_cache_module = normalized_path == READ_CACHE_REL_PATH
    bindings, hits = _collect_bindings_and_import_hits(normalized_path, tree)

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            hits.extend(_check_cache_01_call(normalized_path, node, bindings, is_read_cache_module))
            probe_hit = _check_cache_02_call(normalized_path, node, bindings)
            if probe_hit is not None:
                hits.append(probe_hit)
        elif isinstance(node, ast.Attribute):
            attr_hit = _check_cache_02_attr(normalized_path, node, bindings)
            if attr_hit is not None:
                hits.append(attr_hit)

    hits.sort(key=lambda item: (item.path, item.line, item.rule, item.kind, item.symbol))
    return hits


def scan(repo_root: str) -> Dict[str, Any]:
    root = os.path.abspath(repo_root)
    files = iter_files(root, SCAN_ROOTS, (".py",))
    findings: List[Finding] = []
    for rel_path in files:
        abs_path = os.path.join(root, rel_path.replace("/", os.sep))
        with open(abs_path, encoding="utf-8") as handle:
            findings.extend(scan_file(rel_path, handle.read()))
    findings.sort(key=lambda item: (item.path, item.line, item.rule, item.kind, item.symbol))
    by_rule: Dict[str, int] = {RULE_CACHE_01: 0, RULE_CACHE_02: 0}
    for item in findings:
        by_rule[item.rule] += 1
    return {
        "rule": RULE_NAME,
        "scan_roots": list(SCAN_ROOTS),
        "file_count": len(files),
        "total": len(findings),
        "by_rule": by_rule,
        "findings": [
            {
                "rule": item.rule,
                "kind": item.kind,
                "path": item.path,
                "line": item.line,
                "symbol": item.symbol,
                "fact": item.fact,
                "message": render_prescription(item),
            }
            for item in findings
        ],
    }


def render_text(result: Dict[str, Any]) -> str:
    by_rule = result["by_rule"]
    lines = [
        f"[{result['rule']}] 扫描 {result['file_count']} 个文件，命中 {result['total']} 处"
        f"（{RULE_CACHE_01}: {by_rule[RULE_CACHE_01]}，{RULE_CACHE_02}: {by_rule[RULE_CACHE_02]}）"
    ]
    lines.extend(str(item["message"]) for item in result["findings"])
    return "\n".join(lines)


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="读缓存准入边界处方式静态门禁（CACHE-01 / CACHE-02）")
    parser.add_argument("--root", default=resolve_repo_root(), help="仓库根目录，默认本工具所属仓库根。")
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告。")
    parser.add_argument(
        "--quiet-when-clean",
        action="store_true",
        help="零违规时不输出文本摘要（与 --json 互斥时以 --json 为准）。",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        result = scan(args.root)
    except (SyntaxError, UnicodeDecodeError) as exc:
        print(f"[read-cache-boundary] 源码解析失败，门禁已阻断：{exc}", file=sys.stderr, flush=True)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif not (args.quiet_when_clean and result["total"] == 0):
        print(render_text(result), flush=True)
    return 1 if result["total"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
