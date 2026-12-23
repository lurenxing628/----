"""反过度防御扫描的测试空跑规则 OD-TV1（test_vacuous_assertion）：测试角色 Python 里断言可能一次都不执行的 3 种确定形态。

1. for 遍历空字面量：`[]`、`()`、`{}`、`set()`。
2. 吞掉一切异常：裸 except 或捕获 Exception/BaseException（含捕获元组里有它们）、处理体只有 pass 或常量，
   且该 try 的 else 里没有 raise 或 pytest.fail(...)；精确的业务异常不报。这一形态检查文件里的全部函数与模块顶层。
3. test_ 函数里（函数体或其中的子块）循环体只有一条无 else 的正向过滤 if、if 体只有 assert，条件不是
   `!=`/`not in`/`is not` 排除式，且紧挨在循环前面的连续 assert 没有证明同一循环变量、同一序列、同一过滤条件
   至少命中一次。只认 assert 条件（不看 msg）里不在 `or` 之下的单生成器推导式：
   `sum(1 for x in seq if cond)` 或 `len([x for x in seq if cond])` 与整数字面量比较出至少 1（`== k`、`>= k`
   且 k ≥ 1，`> k` 且 k ≥ 0，及镜像写法）；`[x for x in seq if cond] == [...]` 且字面量里至少有一个非星号元素；
   `any(cond for x in seq)` 或 `any(值 for x in seq if cond)`。`all(...)`、循环之后的断言、`>= 0`/`== 0`
   都证明不了非空；中间隔着任何别的语句，前面的证明就作废。

只遍历语句块（表达式里不会再有语句）：节点自身的语句列表字段，以及 except 处理器的语句体。
"""

from __future__ import annotations

import ast
from typing import Dict, Iterator, List, Optional, Set, Tuple, Type, Union

from tools.over_defense_findings import FUNC_TYPES, FuncNode, Hit, qualname

KIND = "test_vacuous_assertion"
LOOP_TYPES = (ast.For, ast.AsyncFor)
BROAD_EXCEPTIONS = frozenset({"Exception", "BaseException"})
EXCLUSION_OPS = (ast.NotEq, ast.NotIn, ast.IsNot)
# `计数 OP k` 成立且 k 不小于下限时计数至少为 1；镜像写法 `k OP 计数` 先换成计数在左。
COUNT_LOWER_BOUNDS: Dict[Type[ast.cmpop], int] = {ast.Eq: 1, ast.GtE: 1, ast.Gt: 0}
MIRRORED_OPS: Dict[Type[ast.cmpop], Type[ast.cmpop]] = {ast.Eq: ast.Eq, ast.LtE: ast.GtE, ast.Lt: ast.Gt}
LoopNode = Union[ast.For, ast.AsyncFor]
Block = Tuple[List[ast.stmt], Optional[FuncNode], Optional[ast.ClassDef]]
FilterKey = Tuple[str, str, str]


def _is_empty_literal(node: ast.expr) -> bool:
    if isinstance(node, (ast.List, ast.Tuple)):
        return not node.elts
    if isinstance(node, ast.Dict):
        return not node.keys
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "set"
        and not node.args
        and not node.keywords
    )


def _is_inert(stmt: ast.stmt) -> bool:
    return isinstance(stmt, ast.Pass) or (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))


def _fails_when_nothing_raised(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Raise):
        return True
    call = stmt.value if isinstance(stmt, ast.Expr) else None
    return (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "fail"
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "pytest"
    )


def _broad_label(caught: Optional[ast.expr]) -> Optional[str]:
    """处理器捕获一切异常时的说法：裸 except，或捕获的名字（含元组成员）里有 Exception/BaseException。"""
    if caught is None:
        return "except"
    for member in caught.elts if isinstance(caught, ast.Tuple) else [caught]:
        if isinstance(member, ast.Name) and member.id in BROAD_EXCEPTIONS:
            return f"except {member.id}"
    return None


def _swallowed(node: ast.Try) -> Iterator[Tuple[ast.ExceptHandler, str]]:
    if any(_fails_when_nothing_raised(stmt) for stmt in node.orelse):
        return
    for handler in node.handlers:
        label = _broad_label(handler.type)
        if label is not None and all(_is_inert(stmt) for stmt in handler.body):
            yield handler, label


def _filtered_assert_branch(loop: LoopNode) -> Optional[ast.If]:
    """循环体只有一条无 else 的正向过滤 if、if 体只有 assert 时返回这条 if。"""
    if loop.orelse or len(loop.body) != 1 or not isinstance(loop.body[0], ast.If):
        return None
    branch = loop.body[0]
    if branch.orelse or not all(isinstance(stmt, ast.Assert) for stmt in branch.body):
        return None
    test = branch.test
    if isinstance(test, ast.Compare) and any(isinstance(op, EXCLUSION_OPS) for op in test.ops):
        return None
    return branch


def _filter_key(target: ast.expr, sequence: ast.expr, condition: ast.expr) -> FilterKey:
    return ast.dump(target), ast.dump(sequence), ast.dump(condition)


def _int_literal(node: ast.expr) -> Optional[int]:
    return node.value if isinstance(node, ast.Constant) and type(node.value) is int else None


def _single_filter(node: ast.expr) -> Optional[FilterKey]:
    """单生成器、单过滤条件的列表或生成器推导式的过滤键。"""
    if not isinstance(node, (ast.ListComp, ast.GeneratorExp)) or len(node.generators) != 1:
        return None
    generator = node.generators[0]
    if len(generator.ifs) != 1:
        return None
    return _filter_key(generator.target, generator.iter, generator.ifs[0])


def _single_arg(node: ast.expr, func: str) -> Optional[ast.expr]:
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == func
        and len(node.args) == 1
        and not node.keywords
    ):
        return node.args[0]
    return None


def _counted_filter(node: ast.expr) -> Optional[FilterKey]:
    """`sum(1 for x in seq if cond)` 或 `len([x for x in seq if cond])` 计数的过滤键。"""
    summed, measured = _single_arg(node, "sum"), _single_arg(node, "len")
    if isinstance(summed, ast.GeneratorExp) and _int_literal(summed.elt) == 1:
        return _single_filter(summed)
    if isinstance(measured, ast.ListComp):
        return _single_filter(measured)
    return None


def _is_nonempty_literal(node: ast.expr) -> bool:
    return isinstance(node, (ast.List, ast.Tuple)) and any(not isinstance(elt, ast.Starred) for elt in node.elts)


def _compare_proof(test: ast.Compare) -> Optional[FilterKey]:
    if len(test.ops) != 1:
        return None
    op, left, right = type(test.ops[0]), test.left, test.comparators[0]
    orientations = [(left, right, op)] + ([(right, left, MIRRORED_OPS[op])] if op in MIRRORED_OPS else [])
    for subject, other, subject_op in orientations:
        counted, bound = _counted_filter(subject), _int_literal(other)
        if (
            counted is not None
            and bound is not None
            and subject_op in COUNT_LOWER_BOUNDS
            and bound >= COUNT_LOWER_BOUNDS[subject_op]
        ):
            return counted
        if subject_op is ast.Eq and isinstance(subject, ast.ListComp) and _is_nonempty_literal(other):
            listed = _single_filter(subject)
            if listed is not None:
                return listed
    return None


def _any_proof(test: ast.expr) -> Optional[FilterKey]:
    """`any(cond for x in seq)` 或 `any(值 for x in seq if cond)` 证明的过滤键。"""
    scanned = _single_arg(test, "any")
    if not isinstance(scanned, ast.GeneratorExp) or len(scanned.generators) != 1:
        return None
    generator = scanned.generators[0]
    if not generator.ifs:
        return _filter_key(generator.target, generator.iter, scanned.elt)
    return _single_filter(scanned)


def _nonempty_proofs(test: ast.expr) -> List[FilterKey]:
    """assert 条件成立时确定至少命中一次的过滤：`and` 的每一项分别看，`or` 之下的不算。"""
    if isinstance(test, ast.BoolOp):
        return [key for value in test.values for key in _nonempty_proofs(value)] if isinstance(test.op, ast.And) else []
    proof = _compare_proof(test) if isinstance(test, ast.Compare) else _any_proof(test)
    return [proof] if proof is not None else []


def _walk_blocks(tree: ast.Module) -> Iterator[Block]:
    """每个语句块及它所在的函数与类：节点自身的语句列表字段，except 处理器作为节点再取它的语句体。"""
    stack: List[Tuple[ast.AST, Optional[FuncNode], Optional[ast.ClassDef]]] = [(tree, None, None)]
    while stack:
        node, func, cls = stack.pop()
        func = node if isinstance(node, FUNC_TYPES) else func
        cls = node if isinstance(node, ast.ClassDef) else cls
        for _field, value in ast.iter_fields(node):
            if not isinstance(value, list) or not value:
                continue
            if isinstance(value[0], ast.stmt):
                yield value, func, cls
            if isinstance(value[0], (ast.stmt, ast.excepthandler)):
                stack.extend((child, func, cls) for child in value)


def vacuous_hits(rel_path: str, tree: ast.Module) -> List[Hit]:
    hits: List[Hit] = []
    for block, func, cls in _walk_blocks(tree):
        scope = qualname(func, cls) if func is not None else "<模块>"
        in_test = func is not None and func.name.startswith("test_")
        proved: Set[FilterKey] = set()  # 紧挨在当前语句前的连续 assert 证明过非空的过滤
        for stmt in block:
            if isinstance(stmt, ast.Assert):
                if in_test:
                    proved.update(_nonempty_proofs(stmt.test))
                continue
            if isinstance(stmt, ast.Try):
                hits.extend(
                    Hit(rel_path, KIND, handler.lineno, f"{scope}：{label} 只有 pass")
                    for handler, label in _swallowed(stmt)
                )
            elif isinstance(stmt, LOOP_TYPES) and _is_empty_literal(stmt.iter):
                hits.append(Hit(rel_path, KIND, stmt.lineno, f"{scope}：for 遍历空字面量"))
            elif isinstance(stmt, LOOP_TYPES) and in_test:
                branch = _filtered_assert_branch(stmt)
                if branch is not None and _filter_key(stmt.target, stmt.iter, branch.test) not in proved:
                    hits.append(Hit(rel_path, KIND, stmt.lineno, f"{scope}：for 只在过滤命中时断言"))
            proved.clear()
    return hits
