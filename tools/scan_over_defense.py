"""反过度防御棘轮扫描器（over_defense 规则）。

前 6 类沿用 evidence/2026-10-25-over-defense-residual-scan/scan.py 中精度高的信号
（第 20 轮交接 Q4，用户裁决不收宽泛 except、`or` 兜底、伪可选参数等低精度信号），后 3 类是确定形态的注释与测试规则：

- internal_reflect_literal：生产代码 `getattr/hasattr/setattr/delattr(对象, "字面量", ...)`，
  对象不是本文件 import 进来的名字（对已导入模块/符号的反射豁免）。
- param_overwritten：函数参数在被读取前就被同名赋值覆盖——函数体（去掉 docstring）里第一条
  提到该参数的顶层语句是 `参数 = ...`（或元组解包/带注解赋值），且右侧不读它。
- zero_ref_func：生产代码中全仓同名唯一、名字不短于 4、非嵌套、无装饰器（装饰器视为框架注册）、
  非 dunder 的函数/方法，生产、测试、宿主工具三种角色的 Python 都没有引用（角色划分见 tools/path_roles.py），
  跨语言文本（前端、.cjs、模板、静态产物、打包脚本等）也搜不到。
- test_only_func：同上，但被测试角色（tests/ 与 tools/host_tests/）引用。
- foreign_private_attr_assign：函数内往非 self/cls、非导入名的对象写私有属性 `obj._attr = ...`
  （含增量赋值、带值注解赋值、元组/列表解包目标）。obj 是本函数里刚构造出的新对象时豁免：`X.__new__(...)`、
  本类构造（`本类名(...)`、`cls(...)`、`type(...)(...)`、`self.__class__(...)`）、`copy(...)` 克隆。
- js_typeof_command_reset：frontend/workbench/app 下 `typeof command.reset === 'function'`（文本匹配）。
- excuse_comment / suppression_or_todo_comment：生产 Python 与 frontend/workbench/app 的真实注释含开脱说法，
  或含屏蔽指令与待办标记（词表与注释提取见 tools/over_defense_comments.py）。测试与宿主工具仅检查禁用排版的注释。
- test_vacuous_assertion：测试角色 Python 里断言可能一次都不执行的 3 种确定形态（见 tools/over_defense_tests.py）。

每条命中都附四段处方 `[规则码] 位置｜事实：…｜源头修法：…｜禁止修法：…`（处方表见 tools/over_defense_findings.py），
文字输出与 --fail-on-new 的新增/增加条目下都打印，--json 结果放在顶层 prescriptions。

引用计数（与 scan.py 一致）：按名字计 Load 的 Name、Attribute 属性名、标识符形态的字符串常量和
import 别名；同名多处定义的函数不判定。每个文件按 kind 计数；基线只减不增，刷新走 --refresh。

用法：
    python -m tools.scan_over_defense [--json] [--fail-on-new] [--refresh [--allow-growth]] [--quiet-when-clean]
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import sys
from collections import Counter, defaultdict
from typing import Any, Dict, Iterable, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple, Union

from tools.boundary_baseline import EntryKey, add_ratchet_arguments, run_ratchet_cli
from tools.over_defense_comments import JsToken, frontend_comment_hits, js_code_tokens, python_comment_hits
from tools.over_defense_findings import FUNC_TYPES, PRESCRIPTIONS, FuncNode, Hit, qualname, render_prescription
from tools.over_defense_tests import vacuous_hits
from tools.path_roles import PRODUCTION, TEST, TOOL, iter_files, iter_role_files, role_roots

RULE = "over_defense"
FRONTEND_ROOT = "frontend/workbench/app"
FRONTEND_SUFFIXES = (".js", ".jsx", ".css")
SCAN_ROOTS = role_roots((PRODUCTION, TEST, TOOL)) + ("typings", FRONTEND_ROOT)
XLANG_ROOTS = ("frontend", "tests", "templates", "static", "scripts", "packaging")
XLANG_SUFFIXES = (".js", ".jsx", ".cjs", ".mjs", ".html", ".json", ".bat", ".ps1", ".spec", ".txt")
ROOT_XLANG_SUFFIXES = (".bat", ".spec", ".toml", ".json")
KINDS = tuple(PRESCRIPTIONS)
REFLECT_CALLS = frozenset({"getattr", "hasattr", "setattr", "delattr"})
JS_RESET_RE = re.compile(r"typeof\s+command\.reset\s*[!=]==?\s*['\"]function['\"]")
JS_GLOBAL_RECEIVERS = frozenset({"window", "globalThis", "self"})
JS_MEMBER_OPS = frozenset({".", "?."})
JS_TRANSPORT_REL = "frontend/workbench/app/shared/network/transport.js"
JS_WRITE_BASIS_REL = "frontend/workbench/app/shared/session/write-basis.js"
WORD_RE = re.compile(r"\w+")
MIN_DEF_NAME_LEN = 4
DEF_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
ASSIGN_TYPES = (ast.Assign, ast.AugAssign, ast.AnnAssign)
AssignNode = Union[ast.Assign, ast.AugAssign, ast.AnnAssign]
Scoped = Tuple[ast.AST, Optional[FuncNode], Optional[ast.ClassDef]]
BASELINE_NOTE = (
    "反过度防御棘轮基线（内部反射字面量/参数进门覆盖/零引用与只被测试引用的函数/往外部对象写私有属性/"
    "前端 typeof command.reset/开脱注释/屏蔽指令与待办注释/测试空跑断言）：条目只减不增，刷新走 --refresh。"
)


class DefSite(NamedTuple):
    path: str
    line: int
    is_class: bool
    nested: bool
    decorated: bool


def _read(repo_root: str, rel_path: str) -> str:
    with open(os.path.join(repo_root, rel_path), encoding="utf-8") as handle:
        return handle.read()


def _walk_scoped(tree: ast.AST) -> Iterator[Scoped]:
    """迭代遍历，给每个节点附上最近的外层函数与外层类（不含节点自身，与 scan.py 的父链口径一致）。"""
    stack: List[Scoped] = [(tree, None, None)]
    while stack:
        node, func, cls = stack.pop()
        yield node, func, cls
        inner_func = node if isinstance(node, FUNC_TYPES) else func
        inner_cls = node if isinstance(node, ast.ClassDef) else cls
        stack.extend((child, inner_func, inner_cls) for child in ast.iter_child_nodes(node))


def _count_reference(node: ast.AST, counter: Counter) -> None:
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
        counter[node.id] += 1
    elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
        counter[node.attr] += 1
    elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.isidentifier():
        counter[node.value] += 1
    elif isinstance(node, ast.alias):
        counter[node.name.split(".")[-1]] += 1


def _import_names(nodes: Iterable[ast.AST]) -> Set[str]:
    names: Set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            names.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name for alias in node.names)
    return names


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _is_private_attr(name: str) -> bool:
    return name.startswith("_") and not name.startswith("__")


def _names_in(node: ast.AST) -> Set[str]:
    return {sub.id for sub in ast.walk(node) if isinstance(sub, ast.Name)}


def _reflect_hit(rel_path: str, call: ast.Call, imported: Set[str]) -> Optional[Hit]:
    if not (isinstance(call.func, ast.Name) and call.func.id in REFLECT_CALLS and len(call.args) >= 2):
        return None
    attr = call.args[1]
    if not (isinstance(attr, ast.Constant) and isinstance(attr.value, str)):
        return None
    target = call.args[0]
    if isinstance(target, ast.Name) and target.id in imported:
        return None
    return Hit(rel_path, "internal_reflect_literal", call.lineno, f"{call.func.id}:{attr.value}")


def _strip_docstring(body: List[ast.stmt]) -> List[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


def _assign_targets(node: AssignNode) -> List[ast.expr]:
    return list(node.targets) if isinstance(node, ast.Assign) else [node.target]


def _assigned_names(stmt: Union[ast.Assign, ast.AnnAssign]) -> Set[str]:
    targets = _assign_targets(stmt)
    names: Set[str] = set()
    for target in targets:
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, ast.Tuple):
            names.update(elt.id for elt in target.elts if isinstance(elt, ast.Name))
    return names


def _param_overwritten(rel_path: str, fn: FuncNode, cls: Optional[ast.ClassDef]) -> List[Hit]:
    args = fn.args
    params = [
        arg.arg
        for arg in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs)
        if arg.arg not in ("self", "cls")
    ]
    if not params:
        return []
    body = _strip_docstring(fn.body)
    stmt_names = [_names_in(stmt) for stmt in body]
    hits: List[Hit] = []
    for param in params:
        for stmt, names in zip(body, stmt_names):
            if param not in names:
                continue
            if (
                isinstance(stmt, (ast.Assign, ast.AnnAssign))
                and stmt.value is not None
                and param in _assigned_names(stmt)
                and param not in _names_in(stmt.value)
            ):
                hits.append(Hit(rel_path, "param_overwritten", stmt.lineno, f"{qualname(fn, cls)}({param})"))
            break
    return hits


def _is_fresh_construction(call: ast.Call, owner: Optional[ast.ClassDef]) -> bool:
    """本函数刚造出的新对象：__new__、本类构造、type(x)(...)、x.__class__(...)、copy 克隆。"""
    callee = call.func
    if isinstance(callee, ast.Attribute):
        if callee.attr in ("__new__", "__class__"):
            return True
        return callee.attr == "copy" and isinstance(callee.value, ast.Name) and callee.value.id == "copy"
    if isinstance(callee, ast.Name):
        return callee.id in ("cls", "copy") or (owner is not None and callee.id == owner.name)
    return isinstance(callee, ast.Call) and isinstance(callee.func, ast.Name) and callee.func.id == "type"


def _fresh_object_names(fn: FuncNode, owner: Optional[ast.ClassDef]) -> Set[str]:
    names: Set[str] = set()
    for node in ast.walk(fn):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and _is_fresh_construction(node.value, owner)
        ):
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
    return names


def _flat_targets(node: AssignNode) -> Iterator[ast.expr]:
    pending = _assign_targets(node)
    while pending:
        target = pending.pop()
        if isinstance(target, (ast.Tuple, ast.List)):
            pending.extend(target.elts)
        elif isinstance(target, ast.Starred):
            pending.append(target.value)
        else:
            yield target


def _foreign_private_targets(node: AssignNode, imported: Set[str]) -> List[Tuple[str, str]]:
    """返回 (对象名, 私有属性名)：往非 self/cls、非导入名的对象上写单下划线属性（含解包目标）。"""
    if isinstance(node, ast.AnnAssign) and node.value is None:
        return []
    found: List[Tuple[str, str]] = []
    for target in _flat_targets(node):
        if (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id not in ("self", "cls")
            and target.value.id not in imported
            and _is_private_attr(target.attr)
        ):
            found.append((target.value.id, target.attr))
    return found


def _dict_subscript_symbol(target: ast.Subscript) -> Optional[str]:
    if not (isinstance(target.value, ast.Attribute) and target.value.attr == "__dict__"):
        return None
    owner_node = target.value.value
    if isinstance(owner_node, ast.Name):
        owner = owner_node.id
    elif isinstance(owner_node, ast.Attribute):
        owner = f"...{owner_node.attr}"
    else:
        owner = "<expr>"
    slice_node: Any = target.slice
    if isinstance(slice_node, ast.Index):
        slice_node = next(ast.iter_child_nodes(slice_node), slice_node)
    if isinstance(slice_node, ast.Constant) and isinstance(slice_node.value, str):
        key_repr = repr(slice_node.value)
    elif isinstance(slice_node, ast.Name):
        key_repr = slice_node.id
    else:
        key_repr = "..."
    return f"{owner}.__dict__[{key_repr}]"


def _dict_subscript_write_targets(node: AssignNode) -> List[str]:
    if isinstance(node, ast.AnnAssign) and node.value is None:
        return []
    found: List[str] = []
    for target in _flat_targets(node):
        if isinstance(target, ast.Subscript):
            symbol = _dict_subscript_symbol(target)
            if symbol is not None:
                found.append(symbol)
    return found


def _scan_prod_tree(
    rel_path: str,
    tree: ast.Module,
    hits: List[Hit],
    defs: Dict[str, List[DefSite]],
    refs: Counter,
) -> None:
    nodes = list(_walk_scoped(tree))
    imported = _import_names(node for node, _func, _cls in nodes)
    owner_class: Dict[int, Optional[ast.ClassDef]] = {}
    fresh_names: Dict[int, Set[str]] = {}
    for node, func, cls in nodes:
        _count_reference(node, refs)
        if isinstance(node, DEF_TYPES):
            if isinstance(node, FUNC_TYPES):
                owner_class[id(node)] = cls
                hits.extend(_param_overwritten(rel_path, node, cls))
            if not _is_dunder(node.name):
                defs[node.name].append(
                    DefSite(
                        rel_path,
                        node.lineno,
                        isinstance(node, ast.ClassDef),
                        func is not None,
                        bool(node.decorator_list),
                    )
                )
        elif isinstance(node, ast.Call):
            hit = _reflect_hit(rel_path, node, imported)
            if hit is not None:
                hits.append(hit)
        elif isinstance(node, ASSIGN_TYPES):
            for symbol in _dict_subscript_write_targets(node):
                hits.append(Hit(rel_path, "dict_subscript_write", node.lineno, symbol))
            if func is None:
                continue
            targets = _foreign_private_targets(node, imported)
            if not targets:
                continue
            if id(func) not in fresh_names:
                fresh_names[id(func)] = _fresh_object_names(func, owner_class[id(func)])
            for owner, attr in targets:
                if owner not in fresh_names[id(func)]:
                    hits.append(Hit(rel_path, "foreign_private_attr_assign", node.lineno, f"{owner}.{attr}"))


def _cross_language_words(repo_root: str) -> Set[str]:
    rels = iter_files(repo_root, XLANG_ROOTS, XLANG_SUFFIXES) + iter_files(repo_root, ("*",), ROOT_XLANG_SUFFIXES)
    words: Set[str] = set()
    for rel in rels:
        # 批处理等可能不是 UTF-8；这里只找 ASCII 标识符，坏字节替换成非单词字符不影响匹配。
        with open(os.path.join(repo_root, rel), encoding="utf-8", errors="replace") as handle:
            words.update(WORD_RE.findall(handle.read()))
    return words


def _reference_hits(
    repo_root: str,
    defs: Dict[str, List[DefSite]],
    refs_prod: Counter,
    refs_test: Counter,
    refs_tool: Counter,
) -> List[Hit]:
    hits: List[Hit] = []
    xlang_words: Optional[Set[str]] = None
    for name, sites in sorted(defs.items()):
        if len(sites) != 1 or len(name) < MIN_DEF_NAME_LEN:
            continue
        site = sites[0]
        if site.is_class or site.nested or site.decorated or refs_prod[name] or refs_tool[name]:
            continue
        if xlang_words is None:
            xlang_words = _cross_language_words(repo_root)
        if name in xlang_words:
            continue
        kind = "test_only_func" if refs_test[name] else "zero_ref_func"
        hits.append(Hit(site.path, kind, site.line, name))
    return hits


def _is_global_receiver(tokens: Sequence[JsToken], idx: int) -> bool:
    if idx < 0 or tokens[idx].kind != "ident" or tokens[idx].value not in JS_GLOBAL_RECEIVERS:
        return False
    return idx == 0 or not (tokens[idx - 1].kind == "punct" and tokens[idx - 1].value in JS_MEMBER_OPS)


def _call_open_paren(tokens: Sequence[JsToken], name_idx: int) -> Optional[int]:
    nxt = name_idx + 1
    if nxt < len(tokens) and tokens[nxt].kind == "punct" and tokens[nxt].value == "?.":
        nxt += 1
    if nxt < len(tokens) and tokens[nxt].kind == "punct" and tokens[nxt].value == "(":
        return nxt
    return None


def _matching_close_paren(tokens: Sequence[JsToken], open_idx: int) -> Optional[int]:
    depth = 1
    pos = open_idx + 1
    while pos < len(tokens):
        tok = tokens[pos]
        if tok.kind == "punct":
            if tok.value == "(":
                depth += 1
            elif tok.value == ")":
                depth -= 1
                if depth == 0:
                    return pos
        pos += 1
    return None


def _is_raw_fetch_call(tokens: Sequence[JsToken], idx: int) -> bool:
    tok = tokens[idx]
    if tok.kind != "ident" or tok.value != "fetch":
        return False
    open_idx = _call_open_paren(tokens, idx)
    if open_idx is None:
        return False
    if idx > 0 and tokens[idx - 1].kind == "punct" and tokens[idx - 1].value in JS_MEMBER_OPS:
        return _is_global_receiver(tokens, idx - 2)
    close_idx = _matching_close_paren(tokens, open_idx)
    if close_idx is not None and close_idx + 1 < len(tokens):
        after = tokens[close_idx + 1]
        if after.kind == "punct" and after.value == "{":
            return False
    return True


def _date_parse_open_paren(tokens: Sequence[JsToken], idx: int) -> Optional[int]:
    tok = tokens[idx]
    if tok.kind != "ident" or tok.value != "Date":
        return None
    if idx > 0 and tokens[idx - 1].kind == "punct" and tokens[idx - 1].value in JS_MEMBER_OPS:
        if not _is_global_receiver(tokens, idx - 2):
            return None
    if idx + 2 >= len(tokens):
        return None
    if not (tokens[idx + 1].kind == "punct" and tokens[idx + 1].value in JS_MEMBER_OPS):
        return None
    if not (tokens[idx + 2].kind == "ident" and tokens[idx + 2].value == "parse"):
        return None
    return _call_open_paren(tokens, idx + 2)


def _args_reference_expires_at(arg_tokens: Sequence[JsToken]) -> bool:
    for pos, tok in enumerate(arg_tokens):
        if tok.kind == "ident" and tok.value == "expires_at":
            return True
        if (
            tok.kind == "str"
            and tok.value == "expires_at"
            and pos > 0
            and pos + 1 < len(arg_tokens)
            and arg_tokens[pos - 1].kind == "punct"
            and arg_tokens[pos - 1].value == "["
            and arg_tokens[pos + 1].kind == "punct"
            and arg_tokens[pos + 1].value == "]"
        ):
            return True
    return False


def _frontend_code_hits(rel_path: str, text: str) -> List[Hit]:
    norm = rel_path.replace("\\", "/")
    check_fetch = norm != JS_TRANSPORT_REL and "fetch" in text
    check_expiry = norm != JS_WRITE_BASIS_REL and "expires_at" in text and "parse" in text
    if not check_fetch and not check_expiry:
        return []
    tokens = js_code_tokens(text)
    hits: List[Hit] = []
    for idx, tok in enumerate(tokens):
        if check_fetch and _is_raw_fetch_call(tokens, idx):
            hits.append(Hit(rel_path, "js_raw_fetch", tok.line, "fetch("))
        if check_expiry:
            open_idx = _date_parse_open_paren(tokens, idx)
            if open_idx is not None:
                close_idx = _matching_close_paren(tokens, open_idx)
                arg_tokens = tokens[open_idx + 1 : close_idx if close_idx is not None else len(tokens)]
                if _args_reference_expires_at(arg_tokens):
                    hits.append(Hit(rel_path, "js_raw_write_expiry", tok.line, "Date.parse(...expires_at)"))
    return hits


def _frontend_hits(rel_path: str, text: str) -> List[Hit]:
    if rel_path.endswith(".css"):
        return frontend_comment_hits(rel_path, text)
    hits = [
        Hit(rel_path, "js_typeof_command_reset", text.count("\n", 0, match.start()) + 1, "command.reset")
        for match in JS_RESET_RE.finditer(text)
    ]
    return hits + _frontend_code_hits(rel_path, text) + frontend_comment_hits(rel_path, text)


def prescriptions_by_entry(result: Dict[str, Any]) -> Dict[EntryKey, List[str]]:
    grouped: Dict[EntryKey, List[str]] = defaultdict(list)
    for item in result["prescriptions"]:
        grouped[(item["path"], item["kind"])].append(item["text"])
    return dict(grouped)


def _entries(hits: Iterable[Hit]) -> List[Dict[str, Any]]:
    grouped: Dict[Tuple[str, str], List[Hit]] = defaultdict(list)
    for hit in hits:
        grouped[(hit.path, hit.kind)].append(hit)
    return [
        {
            "path": path,
            "kind": kind,
            "count": len(items),
            "lines": sorted(item.line for item in items),
            "symbols": sorted({item.symbol for item in items}),
        }
        for (path, kind), items in sorted(grouped.items())
    ]


def scan(repo_root: str) -> Dict[str, Any]:
    hits: List[Hit] = []
    defs: Dict[str, List[DefSite]] = defaultdict(list)
    refs_prod: Counter = Counter()
    refs_test: Counter = Counter()
    refs_tool: Counter = Counter()
    prod_files = iter_role_files(repo_root, (PRODUCTION,), (".py",))
    for rel_path in prod_files:
        text = _read(repo_root, rel_path)
        _scan_prod_tree(rel_path, ast.parse(text, filename=rel_path), hits, defs, refs_prod)
        hits.extend(python_comment_hits(rel_path, text))
    test_files = iter_role_files(repo_root, (TEST,), (".py",))
    for rel_path in test_files:
        text = _read(repo_root, rel_path)
        hits.extend(python_comment_hits(rel_path, text, format_only=True))
        tree = ast.parse(text, filename=rel_path)
        for node in ast.walk(tree):
            _count_reference(node, refs_test)
        hits.extend(vacuous_hits(rel_path, tree))
    tool_files = iter_role_files(repo_root, (TOOL,), (".py",))
    for rel_path in tool_files:
        text = _read(repo_root, rel_path)
        hits.extend(python_comment_hits(rel_path, text, format_only=True))
        for node in ast.walk(ast.parse(text, filename=rel_path)):
            _count_reference(node, refs_tool)
    stubs = iter_files(repo_root, ("typings",), (".pyi",))
    for rel_path in stubs:
        hits.extend(python_comment_hits(rel_path, _read(repo_root, rel_path), format_only=True))
    hits.extend(_reference_hits(repo_root, defs, refs_prod, refs_test, refs_tool))
    frontend_files = iter_files(repo_root, (FRONTEND_ROOT,), FRONTEND_SUFFIXES)
    for rel_path in frontend_files:
        hits.extend(_frontend_hits(rel_path, _read(repo_root, rel_path)))
    entries = _entries(hits)
    kind_totals = {kind: 0 for kind in KINDS}
    for entry in entries:
        kind_totals[entry["kind"]] += entry["count"]
    return {
        "rule": RULE,
        "scan_roots": list(SCAN_ROOTS),
        "file_count": len(prod_files) + len(test_files) + len(tool_files) + len(stubs) + len(frontend_files),
        "reference_file_count": len(test_files) + len(tool_files),
        "kind_totals": kind_totals,
        "entries": entries,
        "total": sum(kind_totals.values()),
        "prescriptions": [
            {"path": hit.path, "kind": hit.kind, "line": hit.line, "text": render_prescription(hit)}
            for hit in sorted(hits, key=lambda item: (item.path, item.line, item.kind, item.symbol))
        ],
    }


def render_text(result: Dict[str, Any]) -> str:
    entries = result["entries"]
    lines = [
        f"[{RULE}] 扫描 {result['file_count']} 个文件，反过度防御信号 {result['total']} 处，涉及 {len(entries)} 个条目"
    ]
    for kind, count in result["kind_totals"].items():
        lines.append(f"  {kind:28s} {count:4d}")
    for entry in sorted(entries, key=lambda item: (-int(item["count"]), str(item["path"]), str(item["kind"])))[:15]:
        lines.append(f"  {entry['count']:3d}  {entry['path']}  [{entry['kind']}]  ({', '.join(entry['symbols'][:5])})")
    lines.extend(item["text"] for item in result["prescriptions"])
    return "\n".join(lines)


def _parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="反过度防御棘轮扫描器")
    add_ratchet_arguments(parser)
    return parser.parse_args(list(argv) if argv is not None else None)


def _error(message: str) -> None:
    print(f"[over-defense] {message}", file=sys.stderr, flush=True)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        result = scan(args.repo_root)
    except (SyntaxError, UnicodeDecodeError) as exc:
        _error(f"源码解析失败，门禁已阻断：{exc}")
        return 2
    return run_ratchet_cli(
        args,
        rule=RULE,
        result=result,
        note=BASELINE_NOTE,
        render_text=render_text,
        error_fn=_error,
        prescriptions=prescriptions_by_entry(result),
    )


if __name__ == "__main__":
    raise SystemExit(main())
