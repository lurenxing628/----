"""反过度防御扫描的命中记录与四段处方（`tools.scan_over_defense` 及其注释、测试规则模块共用）。

每条规则产出 Hit；处方表按 kind 给出规则码、事实、源头修法与禁止修法，处方行与
solver_go/cmd/gatecheck/diag.go 同为四段：`[规则码] 位置｜事实：…｜源头修法：…｜禁止修法：…`。
处方表的键序就是扫描结果 kind_totals 的顺序。
"""

from __future__ import annotations

import ast
from typing import Dict, NamedTuple, Optional, Union

FUNC_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef)
FuncNode = Union[ast.FunctionDef, ast.AsyncFunctionDef]


class Hit(NamedTuple):
    path: str
    kind: str
    line: int
    symbol: str


class Prescription(NamedTuple):
    code: str
    fact: str  # 含 {symbol} 占位
    fix: str
    forbid: str


PRESCRIPTIONS: Dict[str, Prescription] = {
    "internal_reflect_literal": Prescription(
        "OD-REFLECT",
        "对非导入对象做字面量反射 {symbol}",
        "回到对象的构造或准入处把该属性定成必有成员，调用方直接按属性访问；确属外部输入的，在唯一外部边界判型一次并交出定型结构",
        "禁止换成 try/except AttributeError、vars()/__dict__ 查表或 .get() 继续探测，禁止把反射挪进下层 helper",
    ),
    "param_overwritten": Prescription(
        "OD-PARAM",
        "参数在读取前被同名赋值覆盖 {symbol}",
        "删掉这个断头参数并迁移全部调用方；下层需要的值由上游算好后作为必填参数传入",
        "禁止把参数改名、改成 =None 伪可选或写 `_ = 参数` 骗过检查",
    ),
    "zero_ref_func": Prescription(
        "OD-ZEROREF",
        "函数全仓零引用 {symbol}",
        "动态确认没有隐式调用（框架回调、协议方法、跨语言引用）后，连同只为它存在的 helper、测试与文档一起删除",
        "禁止为保活补调用、加进 __all__、挂装饰器或在字符串里写一遍名字绕过检查",
    ),
    "test_only_func": Prescription(
        "OD-TESTONLY",
        "生产函数只被测试引用 {symbol}",
        "生产不走的入口连同锁住它的测试一起删除，测试改经真实生产入口验证行为",
        "禁止为续命在生产代码里补调用，禁止搬进测试夹具后在原处留转发壳",
    ),
    "foreign_private_attr_assign": Prescription(
        "OD-PRIVATTR",
        "往外部对象写私有属性 {symbol}",
        "把要传递的数据改成显式参数、返回值或所属类自己的构造字段，在构造时一次定型",
        "禁止改用 setattr/__dict__ 写入、改成公开属性名绕过检查，禁止临时写入后在 finally 里置空复原",
    ),
    "dict_subscript_write": Prescription(
        "OD-DICTWRITE",
        "直接向实例 __dict__ 下标写入属性 {symbol}",
        "回到对象的构造函数显式保存定型字段，由唯一属性或方法读取原语消费",
        "禁止改成 setattr、vars() 写入或临时挂私有属性后在 finally 置空复原",
    ),
    "js_typeof_command_reset": Prescription(
        "OD-JSRESET",
        "前端探测 typeof {symbol}",
        "命令对象来自 shared/session/command-session.js 的共同命令会话，reset 恒存在，直接调用 command.reset()",
        "禁止换成 command.reset && command.reset()、可选链 command.reset?.() 或 try/catch 继续探测",
    ),
    "js_raw_fetch": Prescription(
        "OD-JSFETCH",
        "传输层之外裸调用 {symbol}",
        "所有前端请求统一经 frontend/workbench/app/shared/network/transport.js 的受控入口发起",
        "禁止改用 window.fetch / globalThis.fetch / self.fetch 或在业务模块内另起 fetch 包装壳绕过传输层",
    ),
    "js_raw_write_expiry": Prescription(
        "OD-JSEXPIRY",
        "在 write-basis.js 之外手写写票预检过期解析 {symbol}",
        "统一复用 frontend/workbench/app/shared/session/write-basis.js 的 useWriteExpiry(expiresAt) 获取 expired 与实时 checkExpired()",
        "禁止手写 setTimeout + Date.parse(...expires_at) 或把过期解析挪进局部 helper 绕过实时校验",
    ),
    "excuse_comment": Prescription(
        "OD-C2",
        "注释含开脱说法“{symbol}”",
        "按共同机制在源头改正这段实现；注释只直接陈述真实的领域规则、外部限制或绑定测试的不变量",
        "禁止换同义词（保底、托底、回退等）继续替绕路实现辩护，禁止把说法挪进字符串或文档",
    ),
    "suppression_or_todo_comment": Prescription(
        "OD-C1",
        "注释含屏蔽指令或待办标记 {symbol}",
        "现在就修好被屏蔽的问题（类型不符改结构或签名，lint 报错改代码），待办现在做完或删掉",
        "禁止换一种屏蔽写法（pyright: ignore、cast、Any、eslint 行内配置）压掉检查，也禁止换个写法继续留待办",
    ),
    "test_vacuous_assertion": Prescription(
        "OD-TV1",
        "测试断言可能一次都不执行（{symbol}）",
        "先证明命中非空：筛出目标集合并断言它的精确内容或条数再逐条断言；预期抛错用 pytest.raises 指定精确异常，清理动作直接调用让错误暴露",
        "禁止改写成 assert all(...) 包住同一过滤、给循环补 else 或计数却不断言，禁止用宽泛 except 吞掉失败",
    ),
}


def qualname(fn: FuncNode, cls: Optional[ast.ClassDef]) -> str:
    """命中符号里的函数名：方法写成 `类名.方法名`。"""
    return f"{cls.name}.{fn.name}" if cls is not None else fn.name


def render_prescription(hit: Hit) -> str:
    rule = PRESCRIPTIONS[hit.kind]
    return (
        f"[{rule.code}] {hit.path}:{hit.line}｜事实：{rule.fact.format(symbol=hit.symbol)}"
        f"｜源头修法：{rule.fix}｜禁止修法：{rule.forbid}"
    )
