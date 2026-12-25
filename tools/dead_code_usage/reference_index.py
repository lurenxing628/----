"""公开引用索引：``dead_code_usage`` 对外的唯一入口。

``build_reference_index`` 解析给定文件，跑类型传播，给出：

- ``references``：每个函数（调用图限定名）与每个模块级变量（``rel::NAME``）的全部已解析引用。
  函数引用的 kind 见 ``model``：call / constructor 附实参绑定（``binder.Binding``），reference 是非调用
  引用（与逃逸传播分离），property / protocol / decorator / callback 是隐式使用；变量引用的 kind 是 load / store /
  delete，附祖先链 context；import、def、class 重新绑定模块级变量也记 store（节点是该语句，context 为空）。
  库调用赋给外部属性的值（``protocols.EXTERNAL_ATTRIBUTE_SLOTS``）时，这次调用按库的真实形状合成在赋值处，
  记为 call，绑定里的实参是库传入的值。每条引用带记下它的节点的
  完整跨度（``Reference.span``），起点相同的嵌套节点各算各的。
  每条引用与未解析访问都带来源 origin（``Reference.origin``）：生产与工具代码自己就给出的取所在文件的角色，
  加入测试代码后才出现的记测试角色；角色由调用方经 ``CodeRoles`` 给出。
- ``unresolved_attributes``：接收者类型没能解析的属性访问，按属性名分组；同名函数若有这类访问，
  就可能存在没解析到的调用。
- ``functions``：每个函数的定义节点与签名（含默认值表达式）。
- ``module_scopes``：每个模块顶层的词法作用域（类型传播用的同一份），供消费方判断名字绑定在哪。

消费方据此下结论时，未解析、逃逸、不可判定的绑定一律不能当成“没有其他调用”。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, FrozenSet, Optional, Sequence, Set, Tuple

from .binder import Signature
from .model import FUNCTION_KINDS, AttributeSite, CodeRoles, FunctionRecord, Reference, is_external_to_group
from .program import FunctionInfo, Program
from .scope import Scope
from .solver import Solver
from .walker import Walker


@dataclass(frozen=True)
class FunctionDefinition:
    qual: str
    rel: str
    line: int
    signature: Signature


@dataclass(frozen=True)
class ReferenceIndex:
    references: Dict[str, Tuple[Reference, ...]]
    unresolved_attributes: Dict[str, Tuple[AttributeSite, ...]]
    functions: Dict[str, FunctionDefinition]
    module_scopes: Dict[str, Scope]


def build_reference_index(
    repo_root: str,
    records: Dict[str, FunctionRecord],
    rels: Sequence[str],
    roles: CodeRoles,
    *,
    candidate_groups: Optional[Sequence[FrozenSet[str]]] = None,
) -> ReferenceIndex:
    """rels 是要解析的文件（仓库相对路径，调用方按路径角色给出）；records 是调用图给出的函数身份；
    roles 是证据来源用的代码角色。

    分两段求解：先只遍历生产与工具代码到不动点，这时的引用与未解析访问是生产证据（来源取所在文件的角色）；
    再在同一份状态上加入测试代码继续求解，新出现的都记为测试证据。两段都有的按生产证据留一条；
    生产段里有、加入测试后因拓宽不再出现的也留下，生产代码自己就给出了它。

    仅查孤岛时，每个候选强连通分量至少有一个成员获得环外非测试引用即可短路跳过测试段。默认仍给出所有引用、绑定与未解析访问。
    """
    target_candidates: Optional[FrozenSet[str]] = (
        None if candidate_groups is None else frozenset(qual for group in candidate_groups for qual in group)
    )
    program = Program(repo_root, records, rels)
    solver = Solver(program, target_candidates)
    solver.solve(Walker, lambda unit: roles.of(unit.rel) != roles.test, roles.of)
    found, sites_found = solver.evidence()
    if candidate_groups is None or not _all_groups_live(candidate_groups, found, roles.test):
        solver.solve(Walker, lambda unit: roles.of(unit.rel) == roles.test, lambda rel: roles.test)
        complete_refs, complete_unresolved = solver.evidence()
        found.extend(complete_refs)
        sites_found.extend(complete_unresolved)
    # 同一位置、同一种类的引用只留一条（先到的生产证据优先）；同一调用点的不同绑定（如经实例与经类调用同一方法）各留一条。
    grouped: Dict[str, Dict[Tuple, Reference]] = defaultdict(dict)
    for reference in found:
        grouped[reference.target].setdefault(_order(reference), reference)
    unresolved: Dict[str, Dict[Tuple, AttributeSite]] = defaultdict(dict)
    for site in sites_found:
        unresolved[site.name].setdefault((site.source_rel, site.line, site.col, site.source_qual), site)
    return ReferenceIndex(
        references={target: tuple(rows[key] for key in sorted(rows)) for target, rows in grouped.items()},
        unresolved_attributes={name: tuple(sites[key] for key in sorted(sites)) for name, sites in unresolved.items()},
        functions={qual: _definition(function) for qual, function in program.by_qual.items()},
        module_scopes={rel: module.scope for rel, module in program.modules.items()},
    )


def _all_groups_live(groups: Sequence[FrozenSet[str]], found: Sequence[Reference], test_role: str) -> bool:
    group_of = {qual: index for index, group in enumerate(groups) for qual in group}
    live_groups: Set[int] = set()
    for ref in found:
        if ref.origin == test_role or ref.kind not in FUNCTION_KINDS:
            continue
        group_index = group_of[ref.target]
        if is_external_to_group(ref.source_qual, groups[group_index]):
            live_groups.add(group_index)
    return len(live_groups) == len(groups)


def _origin_key(origin) -> Tuple:
    return (
        origin.has_synthetic,
        tuple(
            (src.rel, src.expr.lineno, src.expr.col_offset, src.expr.end_lineno or 0, src.expr.end_col_offset or 0)
            for src in origin.sources
        ),
    )


def _order(reference: Reference) -> Tuple:
    """引用的去重与排序键：节点跨度、种类、来源，加上统一 6 字段绑定的完整跨文件来源跨度。"""
    binding = reference.binding
    if binding is None:
        shape: Tuple = ()
    else:
        shape = (
            binding.decidable,
            () if binding.receiver is None else (binding.receiver,),
            tuple((name, _origin_key(origin)) for name, origin in binding.arguments),
            binding.defaulted,
            tuple(_origin_key(origin) for origin in binding.var_positional),
            tuple((name, _origin_key(origin)) for name, origin in binding.var_keyword),
        )
    return reference.source_rel, reference.span, reference.kind, reference.detail, reference.source_qual, shape


def _definition(function: FunctionInfo) -> FunctionDefinition:
    assert function.signature is not None
    return FunctionDefinition(function.qual, function.rel, function.node.lineno, function.signature)
