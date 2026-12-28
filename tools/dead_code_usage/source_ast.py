"""源码准入 AST 位置校正、按需 UTF-16 标识符跨度与唯一 ``TYPE_CHECKING`` 运行时分支分类。

零内部模块依赖，纯标准库、Python 3.8 兼容，供 ``dead_code_usage``、``scan_constant_arguments`` 与
``.codestable/checkup/scripts/callgraph_*`` 共用：
1. 按物理换行（``\\r\\n`` / ``\\n`` / ``\\r``）切分源码行，避免 ``\\x0c`` / ``\\u2028`` 错行；
2. 仅当 AST 含 ``ast.JoinedStr`` 时分词提取字符串 token，对最外层 f-string 字段做局部
   ``ast.parse("(" + expr + ")", mode="eval")`` 坐标平移（递归支持嵌套 f-string、``{{``/``}}``、
   ``\\N{...}``、``\\{``/``\\}``、调试 ``=``、转换符与 ``format_spec``）；
3. 提供纯函数 ``identifier_span_utf16(lines, node)`` 按需计算 ``ast.Name``、``ast.Attribute`` 与
   ``FunctionDef``/``AsyncFunctionDef`` 名称的真实 UTF-16 跨度，原生兼容组合音标与全角 NFKC 标识符；
4. 提供唯一语句写入名称提取原语 ``iter_stmt_assigned_names``、流敏感 ``TYPE_CHECKING`` 运行时分支分类与
   标准 ``@overload`` 存根分类（``OVERLOAD_EXTERNAL_SYMBOLS`` / ``classify_overload_stubs``）。
"""

from __future__ import annotations

import ast
import bisect
import io
import re
import tokenize
from dataclasses import dataclass
from typing import AbstractSet, Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

Pos2D = Tuple[int, int]  # (1-based line, 0-based UTF-16 code unit col)
Span2D = Tuple[Pos2D, Pos2D]  # 左闭右开二维区间 [start, end)

_PHYS_LINE_RE = re.compile(r"\r\n|\n|\r")
_LOCATED = (ast.expr, ast.stmt, ast.excepthandler, ast.arg)
_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
_COMPREHENSION_NODES = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_TYPING_MODS = frozenset({"typing", "typing_extensions"})
OVERLOAD_EXTERNAL_SYMBOLS = frozenset({"typing.overload", "typing_extensions.overload"})
_TC_MOD = "typing_mod"
_TC_FLAG = "typing_flag"
_TC_OTHER = "other"
_TcEnv = Dict[str, str]
_OV_MOD = "<ov_mod>"
_OV_FUNC = "<ov_func>"
_OV_OTHER = "<ov_other>"
_OV_UNBOUND = "<ov_unbound>"
_OV_FUNC_SET: FrozenSet[object] = frozenset({_OV_FUNC})
_OV_OTHER_SET: FrozenSet[object] = frozenset({_OV_OTHER})
_OV_UNBOUND_SET: FrozenSet[object] = frozenset({_OV_UNBOUND})
_OV_CONSUMERS = frozenset({"next", "list", "tuple", "set"})
_OvKey = Tuple["_OvScope", str]
_OvEnv = Dict[_OvKey, FrozenSet[object]]


@dataclass(frozen=True)
class _OvInst:
    cls: ast.ClassDef


@dataclass(frozen=True)
class ParsedSource:
    """一次源码准入解析的定型产物。"""

    lines: Tuple[str, ...]
    tree: ast.Module
    tc_ifs: Dict[int, bool]  # id(ast.If) -> True 表示 body 为类型检查臂（运行时走 orelse），False 表示相反


@dataclass(frozen=True)
class _StringToken:
    start_line: int
    start_char: int
    start_byte: int
    end_line: int
    end_byte: int
    raw: str


@dataclass(frozen=True)
class _FStringField:
    expr_text: str
    start_line: int
    start_char: int
    spec_fields: Tuple[_FStringField, ...]


def split_physical_lines(text: str) -> Tuple[str, ...]:
    """仅按物理换行符切行，避免 ``str.splitlines()`` 将 ``\\x0c`` 或 ``\\u2028`` 误切为新行。"""
    return tuple(_PHYS_LINE_RE.split(text))


def scip_position_encoding(doc: Mapping[str, Any]) -> str:
    """识别 SCIP 文档位置编码（``utf8`` / ``utf32`` / 默认 ``utf16``）。"""
    raw = doc.get("position_encoding")
    if raw is None:
        raw = doc.get("positionEncoding")
    if raw in (1, "UTF8CodeUnitOffsetFromLineStart"):
        return "utf8"
    if raw in (3, "UTF32CodeUnitOffsetFromLineStart"):
        return "utf32"
    return "utf16"


def scip_col_to_utf16(lines: Sequence[str], line_no: int, col: int, encoding: str) -> Optional[int]:
    """将 SCIP 位置编码下的列号转为 0-based UTF-16 码元列号。"""
    if encoding == "utf16":
        return col
    if line_no < 1 or line_no > len(lines):
        return None
    if encoding == "utf8":
        return utf16_col(lines[line_no - 1], col)
    return char_to_utf16_col(lines[line_no - 1], col)


def scip_occ_span(occ: Mapping[str, Any], encoding: str, lines: Sequence[str]) -> Optional[Span2D]:
    """将 SCIP occurrence 的三元或四元 ``range`` 转为统一 UTF-16 坐标 ``Span2D``。"""
    rng = occ.get("range")
    if not rng or len(rng) not in (3, 4):
        return None
    if len(rng) == 3:
        start_line, start_raw, end_line, end_raw = int(rng[0]) + 1, int(rng[1]), int(rng[0]) + 1, int(rng[2])
    else:
        start_line, start_raw, end_line, end_raw = int(rng[0]) + 1, int(rng[1]), int(rng[2]) + 1, int(rng[3])
    start_col = scip_col_to_utf16(lines, start_line, start_raw, encoding)
    end_col = scip_col_to_utf16(lines, end_line, end_raw, encoding)
    if start_col is None or end_col is None:
        return None
    return (start_line, start_col), (end_line, end_col)


def byte_to_char_col(line_str: str, byte_col: int) -> int:
    if byte_col <= 0 or line_str.isascii():
        return byte_col
    return len(line_str.encode("utf-8")[:byte_col].decode("utf-8"))


def char_to_byte_col(line_str: str, char_col: int) -> int:
    if char_col <= 0 or line_str.isascii():
        return char_col
    return len(line_str[:char_col].encode("utf-8"))


def char_to_utf16_col(line_str: str, char_col: int) -> int:
    if char_col <= 0 or line_str.isascii():
        return char_col
    return len(line_str[:char_col].encode("utf-16-le")) // 2


def utf16_col(line_str: str, byte_col: int) -> int:
    """将物理行 UTF-8 字节列号转为 UTF-16 码元列号。"""
    if byte_col <= 0 or line_str.isascii():
        return byte_col
    return char_to_utf16_col(line_str, byte_to_char_col(line_str, byte_col))


def _span_utf16(lines: Sequence[str], line: int, start_char: int, end_char: int) -> Span2D:
    line_str = lines[line - 1]
    return (
        (line, char_to_utf16_col(line_str, start_char)),
        (line, char_to_utf16_col(line_str, end_char)),
    )


def _is_ident_cont(ch: str) -> bool:
    return ("_" + ch).isidentifier()


def _skip_ws_cont_comment(lines: Sequence[str], line_idx: int, col: int) -> Tuple[int, int]:
    total = len(lines)
    while line_idx < total:
        line_str = lines[line_idx]
        n = len(line_str)
        while col < n and line_str[col] in " \t\f":
            col += 1
        if col >= n or line_str[col] in "\\#":
            line_idx += 1
            col = 0
            continue
        return line_idx, col
    return line_idx, col


def identifier_span_utf16(lines: Sequence[str], node: ast.AST) -> Optional[Span2D]:
    """按物理行直算 ``ast.Name``、``ast.Attribute`` 与函数定义名称的 UTF-16 跨度。"""
    if isinstance(node, ast.Name):
        line_str = lines[node.lineno - 1]
        start_char = byte_to_char_col(line_str, node.col_offset)
        end_char = start_char
        n = len(line_str)
        while end_char < n and _is_ident_cont(line_str[end_char]):
            end_char += 1
        if end_char == start_char:
            return None
        return _span_utf16(lines, node.lineno, start_char, end_char)

    if isinstance(node, ast.Attribute):
        assert node.end_lineno is not None and node.end_col_offset is not None
        line_str = lines[node.end_lineno - 1]
        end_char = byte_to_char_col(line_str, node.end_col_offset)
        start_char = end_char
        while start_char > 0 and _is_ident_cont(line_str[start_char - 1]):
            start_char -= 1
        if start_char == end_char:
            return None
        return _span_utf16(lines, node.end_lineno, start_char, end_char)

    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        line_idx = node.lineno - 1
        col = byte_to_char_col(lines[line_idx], node.col_offset)
        if isinstance(node, ast.AsyncFunctionDef):
            if not lines[line_idx].startswith("async", col):
                return None
            line_idx, col = _skip_ws_cont_comment(lines, line_idx, col + 5)
        if line_idx >= len(lines) or not lines[line_idx].startswith("def", col):
            return None
        line_idx, col = _skip_ws_cont_comment(lines, line_idx, col + 3)
        if line_idx >= len(lines):
            return None
        line_str = lines[line_idx]
        end_char = col
        n = len(line_str)
        while end_char < n and _is_ident_cont(line_str[end_char]):
            end_char += 1
        if end_char == col:
            return None
        return _span_utf16(lines, line_idx + 1, col, end_char)

    return None


def _tokenize_string_tokens(text: str, lines: Sequence[str]) -> List[_StringToken]:
    string_tokens: List[_StringToken] = []
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type == tokenize.STRING:
            s_line, s_char = tok.start
            e_line, e_char = tok.end
            string_tokens.append(
                _StringToken(
                    start_line=s_line,
                    start_char=s_char,
                    start_byte=char_to_byte_col(lines[s_line - 1], s_char),
                    end_line=e_line,
                    end_byte=char_to_byte_col(lines[e_line - 1], e_char),
                    raw=tok.string,
                )
            )
    return string_tokens


# --- f-string 字段词法扫描与坐标平移 ------------------------------------------------------------------


class _FStringScanner:
    __slots__ = ("text", "n", "idx", "line", "col", "is_raw")

    def __init__(self, content: str, start_line: int, start_char: int, is_raw: bool) -> None:
        self.text = content
        self.n = len(content)
        self.idx = 0
        self.line = start_line
        self.col = start_char
        self.is_raw = is_raw

    def _advance(self, count: int = 1) -> None:
        text = self.text
        end = min(self.idx + count, self.n)
        while self.idx < end:
            ch = text[self.idx]
            if ch == "\n" or (ch == "\r" and (self.idx + 1 >= self.n or text[self.idx + 1] != "\n")):
                self.line += 1
                self.col = 0
            else:
                self.col += 1
            self.idx += 1

    def _skip_escape(self) -> None:
        if self.idx + 2 < self.n and self.text[self.idx + 1] == "N" and self.text[self.idx + 2] == "{":
            self._advance(3)
            while self.idx < self.n and self.text[self.idx] != "}":
                self._advance(1)
            if self.idx < self.n:
                self._advance(1)
            return
        if self.idx + 1 < self.n and self.text[self.idx + 1] in "{}":
            self._advance(1)
            return
        self._advance(2)

    def scan_body(self) -> List[_FStringField]:
        fields: List[_FStringField] = []
        text = self.text
        while self.idx < self.n:
            ch = text[self.idx]
            if ch == "\\" and not self.is_raw:
                self._skip_escape()
                continue
            if ch == "{":
                if self.idx + 1 < self.n and text[self.idx + 1] == "{":
                    self._advance(2)
                    continue
                self._advance(1)
                fields.append(self._scan_field())
                continue
            if ch == "}" and self.idx + 1 < self.n and text[self.idx + 1] == "}":
                self._advance(2)
                continue
            self._advance(1)
        return fields

    def _scan_field(self) -> _FStringField:
        text = self.text
        expr_start_idx = self.idx
        expr_start_line = self.line
        expr_start_char = self.col
        paren_depth = 0
        in_quote: Optional[str] = None
        while self.idx < self.n:
            ch = text[self.idx]
            if in_quote is not None:
                if text.startswith(in_quote, self.idx):
                    self._advance(len(in_quote))
                    in_quote = None
                else:
                    self._advance(1)
                continue
            if ch in ("'", '"'):
                if text[self.idx : self.idx + 3] == ch * 3:
                    in_quote = ch * 3
                    self._advance(3)
                else:
                    in_quote = ch
                    self._advance(1)
                continue
            if ch in "([{":
                paren_depth += 1
                self._advance(1)
                continue
            if ch in ")]":
                paren_depth -= 1
                self._advance(1)
                continue
            if ch == "}":
                if paren_depth > 0:
                    paren_depth -= 1
                    self._advance(1)
                    continue
                expr_text = text[expr_start_idx : self.idx]
                self._advance(1)
                return _FStringField(expr_text, expr_start_line, expr_start_char, ())
            if paren_depth == 0:
                next_ch = text[self.idx + 1] if self.idx + 1 < self.n else ""
                prev_ch = text[self.idx - 1] if self.idx > expr_start_idx else ""
                if ch == "=" and next_ch != "=" and prev_ch not in ("!", "<", ">", "="):
                    expr_text = text[expr_start_idx : self.idx]
                    self._advance(1)
                    spec_fields = self._scan_after_debug_eq()
                    return _FStringField(expr_text, expr_start_line, expr_start_char, spec_fields)
                if ch == "!" and next_ch != "=":
                    expr_text = text[expr_start_idx : self.idx]
                    self._advance(2)
                    spec_fields = self._scan_after_conversion()
                    return _FStringField(expr_text, expr_start_line, expr_start_char, spec_fields)
                if ch == ":":
                    expr_text = text[expr_start_idx : self.idx]
                    self._advance(1)
                    spec_fields = self._scan_format_spec()
                    return _FStringField(expr_text, expr_start_line, expr_start_char, spec_fields)
            self._advance(1)
        return _FStringField(text[expr_start_idx : self.idx], expr_start_line, expr_start_char, ())

    def _skip_ws(self) -> None:
        while self.idx < self.n and self.text[self.idx] in " \t\r\n":
            self._advance(1)

    def _scan_after_debug_eq(self) -> Tuple[_FStringField, ...]:
        self._skip_ws()
        if self.idx < self.n and self.text[self.idx] == "!":
            self._advance(2)
            self._skip_ws()
        return self._scan_after_conversion()

    def _scan_after_conversion(self) -> Tuple[_FStringField, ...]:
        if self.idx < self.n and self.text[self.idx] == ":":
            self._advance(1)
            return self._scan_format_spec()
        if self.idx < self.n and self.text[self.idx] == "}":
            self._advance(1)
        return ()

    def _scan_format_spec(self) -> Tuple[_FStringField, ...]:
        fields: List[_FStringField] = []
        text = self.text
        while self.idx < self.n:
            ch = text[self.idx]
            if ch == "\\" and not self.is_raw:
                self._skip_escape()
                continue
            if ch == "{":
                self._advance(1)
                fields.append(self._scan_field())
                continue
            if ch == "}":
                self._advance(1)
                return tuple(fields)
            self._advance(1)
        return tuple(fields)


def _strip_fstring_token(tok: _StringToken) -> Optional[Tuple[str, int, int, bool]]:
    raw = tok.raw
    prefix_end = 0
    while prefix_end < len(raw) and raw[prefix_end] in "rRuUbBfF":
        prefix_end += 1
    prefix = raw[:prefix_end].lower()
    if "f" not in prefix:
        return None
    is_raw = "r" in prefix
    rest = raw[prefix_end:]
    quote_len = 3 if rest[:3] in ('"""', "'''") else 1
    content = rest[quote_len:-quote_len]
    return content, tok.start_line, tok.start_char + prefix_end + quote_len, is_raw


def _extract_fields_for_tokens(tokens: Sequence[_StringToken]) -> List[_FStringField]:
    fields: List[_FStringField] = []
    for tok in tokens:
        stripped = _strip_fstring_token(tok)
        if stripped is None:
            continue
        content, start_line, start_char, is_raw = stripped
        fields.extend(_FStringScanner(content, start_line, start_char, is_raw).scan_body())
    return fields


def _to_phys_char(
    local_line: int, local_char: int, origin_line: int, origin_char: int, col_bias: int
) -> Tuple[int, int]:
    if local_line == 1:
        return origin_line, origin_char + local_char - col_bias
    return origin_line + local_line - 1, local_char


def _translate_char_pos(
    lines: Sequence[str],
    local_lines: Sequence[str],
    local_line: int,
    local_byte: int,
    origin_line: int,
    origin_char: int,
    col_bias: int,
) -> Tuple[int, int]:
    local_char = byte_to_char_col(local_lines[local_line - 1], local_byte)
    phys_line, phys_char = _to_phys_char(local_line, local_char, origin_line, origin_char, col_bias)
    return phys_line, char_to_byte_col(lines[phys_line - 1], phys_char)


def _sync_positions(
    orig: ast.AST,
    fixed: ast.AST,
    lines: Sequence[str],
    local_lines: Sequence[str],
    origin_line: int,
    origin_char: int,
    col_bias: int,
) -> None:
    if isinstance(orig, _LOCATED) and isinstance(fixed, _LOCATED):
        assert fixed.end_lineno is not None and fixed.end_col_offset is not None
        p_line, p_col = _translate_char_pos(
            lines, local_lines, fixed.lineno, fixed.col_offset, origin_line, origin_char, col_bias
        )
        pe_line, pe_col = _translate_char_pos(
            lines, local_lines, fixed.end_lineno, fixed.end_col_offset, origin_line, origin_char, col_bias
        )
        orig.lineno = p_line
        orig.col_offset = p_col
        orig.end_lineno = pe_line
        orig.end_col_offset = pe_col
    orig_children = list(ast.iter_child_nodes(orig))
    fixed_children = list(ast.iter_child_nodes(fixed))
    assert len(orig_children) == len(fixed_children)
    for o_child, f_child in zip(orig_children, fixed_children):
        _sync_positions(o_child, f_child, lines, local_lines, origin_line, origin_char, col_bias)


def _fix_fstring_expr_local(expr_text: str) -> Tuple[ast.expr, Tuple[str, ...]]:
    """局部解析 ``"(" + expr_text + ")"`` 并递归修复其中可能嵌套的 f-string。"""
    wrapped = "(" + expr_text + ")"
    local_lines = split_physical_lines(wrapped)
    sub_tree = ast.parse(wrapped, mode="eval").body
    if _has_joined_str(sub_tree):
        _fix_joined_strs(sub_tree, local_lines, _tokenize_string_tokens(wrapped, local_lines))
    return sub_tree, local_lines


def _tokens_in_range(
    string_tokens: Sequence[_StringToken],
    starts: Sequence[Tuple[int, int]],
    node: ast.JoinedStr,
) -> List[_StringToken]:
    assert node.end_lineno is not None and node.end_col_offset is not None
    lo_key = (node.lineno, node.col_offset)
    hi_key = (node.end_lineno, node.end_col_offset)
    idx = bisect.bisect_left(starts, lo_key)
    matched: List[_StringToken] = []
    while idx < len(string_tokens):
        tok = string_tokens[idx]
        if (tok.start_line, tok.start_byte) >= hi_key:
            break
        if (tok.end_line, tok.end_byte) <= hi_key:
            matched.append(tok)
        idx += 1
    return matched


def _apply_fields_to_joined_str(
    joined: ast.JoinedStr,
    fields: Sequence[_FStringField],
    lines: Sequence[str],
) -> None:
    fvals = [part for part in joined.values if isinstance(part, ast.FormattedValue)]
    assert len(fvals) == len(fields)
    for fv, field in zip(fvals, fields):
        sub_tree, local_lines = _fix_fstring_expr_local(field.expr_text)
        _sync_positions(fv.value, sub_tree, lines, local_lines, field.start_line, field.start_char, 1)
        fv.lineno = fv.value.lineno
        fv.col_offset = fv.value.col_offset
        fv.end_lineno = fv.value.end_lineno
        fv.end_col_offset = fv.value.end_col_offset
        if isinstance(fv.format_spec, ast.JoinedStr):
            _apply_fields_to_joined_str(fv.format_spec, field.spec_fields, lines)


def _fix_joined_strs(root: ast.AST, lines: Sequence[str], string_tokens: Sequence[_StringToken]) -> None:
    starts = [(t.start_line, t.start_byte) for t in string_tokens]
    stack: List[ast.AST] = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.JoinedStr):
            toks = _tokens_in_range(string_tokens, starts, node)
            fields = _extract_fields_for_tokens(toks)
            _apply_fields_to_joined_str(node, fields, lines)
            continue
        stack.extend(ast.iter_child_nodes(node))


# --- 唯一运行时名称写入提取原语与 TYPE_CHECKING 运行时分支分类 -----------------------------------------


def has_future_annotations(tree: ast.Module) -> bool:
    """判断模块是否启用 ``from __future__ import annotations``。"""
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
            if any(alias.name == "annotations" for alias in stmt.names):
                return True
        elif not (
            isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)
        ):
            break
    return False


def iter_signature_annotations(
    node: Union[ast.FunctionDef, ast.AsyncFunctionDef],
) -> Iterable[Tuple[Optional[ast.arg], ast.expr]]:
    """按 Python 3.8.10 真实求值顺序枚举签名注解（普通位置、仅位置、*args、仅关键字、**kwargs、返回）。"""
    args = node.args
    for arg in (*args.args, *args.posonlyargs, args.vararg, *args.kwonlyargs, args.kwarg):
        if arg is not None and arg.annotation is not None:
            yield arg, arg.annotation
    if node.returns is not None:
        yield None, node.returns


def _iter_comp_exprs(node: ast.AST, *, include_first_iter: bool = True) -> Iterable[ast.expr]:
    """按执行顺序枚举推导式/生成器表达式的子表达式（可选跳过首个 ``iter``）。"""
    assert isinstance(node, _COMPREHENSION_NODES)
    for idx, gen in enumerate(node.generators):
        if idx > 0 or include_first_iter:
            yield gen.iter
        yield from gen.ifs
    if isinstance(node, ast.DictComp):
        yield node.key
        yield node.value
    else:
        yield node.elt


def iter_stmt_assigned_names(stmt: ast.stmt) -> List[str]:
    """提取单条语句自身（不进入子语句块、嵌套函数/类/lambda 体及推导式循环目标）写入的名称。

    - 覆盖 ``If.test``、``While.test`` 等条件表达式中的海象写入；
    - 推导式循环目标属推导式局部不产出，但推导式内 ``NamedExpr`` 仍写入外层作用域；
    - 裸类型注解 ``AnnAssign(value=None)`` 不写入值，返回空列表；
    - 仅按 ``ast.Name(ctx=Store)`` 节点去重产出，杜绝 ``NamedExpr`` 双计。
    """
    if isinstance(stmt, ast.AnnAssign) and stmt.value is None:
        return []
    names: List[str] = []
    seen_nodes: Set[int] = set()
    stack: List[ast.AST] = [
        child for child in reversed(list(ast.iter_child_nodes(stmt))) if not isinstance(child, ast.stmt)
    ]
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.Name):
            if isinstance(cur.ctx, ast.Store) and id(cur) not in seen_nodes:
                seen_nodes.add(id(cur))
                names.append(cur.id)
            continue
        if isinstance(cur, ast.Lambda):
            defaults = [
                *cur.args.defaults,
                *(val for val in cur.args.kw_defaults if val is not None),
            ]
            stack.extend(reversed(defaults))
            continue
        if isinstance(cur, _COMPREHENSION_NODES):
            stack.extend(reversed(list(_iter_comp_exprs(cur))))
            continue
        if isinstance(cur, ast.ExceptHandler):
            if cur.type is not None:
                stack.append(cur.type)
            continue
        stack.extend(child for child in reversed(list(ast.iter_child_nodes(cur))) if not isinstance(child, ast.stmt))
    return names


def _tc_lookup(name: str, envs: Sequence[_TcEnv]) -> str:
    for env in reversed(envs):
        if name in env:
            return env[name]
    return _TC_OTHER


def _tc_eval_test(test: ast.expr, envs: Sequence[_TcEnv]) -> Optional[bool]:
    if isinstance(test, ast.Name):
        return True if _tc_lookup(test.id, envs) == _TC_FLAG else None
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING" and isinstance(test.value, ast.Name):
        return True if _tc_lookup(test.value.id, envs) == _TC_MOD else None
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = _tc_eval_test(test.operand, envs)
        return (not inner) if inner is not None else None
    return None


def _tc_merge_envs(envs: Sequence[_TcEnv]) -> _TcEnv:
    keys = set().union(*(env.keys() for env in envs))
    merged: _TcEnv = {}
    for key in keys:
        vals = {env.get(key, _TC_OTHER) for env in envs}
        merged[key] = next(iter(vals)) if len(vals) == 1 else _TC_OTHER
    return merged


def _tc_param_names(args: ast.arguments) -> List[str]:
    names = [arg.arg for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]]
    if args.vararg is not None:
        names.append(args.vararg.arg)
    if args.kwarg is not None:
        names.append(args.kwarg.arg)
    return names


def _tc_function_locals(node: ast.AST) -> List[str]:
    assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    bound: List[str] = list(_tc_param_names(node.args))
    declared_global = set()
    stack: List[ast.AST] = list(node.body)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bound.append(cur.name)
            continue
        if isinstance(cur, ast.ClassDef):
            bound.append(cur.name)
            continue
        if isinstance(cur, ast.Lambda):
            stack.extend(cur.args.defaults)
            stack.extend(val for val in cur.args.kw_defaults if val is not None)
            continue
        if isinstance(cur, _COMPREHENSION_NODES):
            stack.extend(_iter_comp_exprs(cur))
            continue
        if isinstance(cur, ast.Global):
            declared_global.update(cur.names)
        elif isinstance(cur, ast.Import):
            bound.extend(a.asname or a.name.split(".")[0] for a in cur.names)
        elif isinstance(cur, ast.ImportFrom):
            bound.extend(a.asname or a.name for a in cur.names if a.name != "*")
        elif isinstance(cur, ast.ExceptHandler):
            if cur.name:
                bound.append(cur.name)
            stack.extend(ast.iter_child_nodes(cur))
        elif isinstance(cur, ast.Name) and isinstance(cur.ctx, ast.Store):
            bound.append(cur.id)
        else:
            stack.extend(ast.iter_child_nodes(cur))
    return [name for name in bound if name not in declared_global]


def _tc_walk_block(
    stmts: Iterable[ast.stmt],
    outer_envs: Sequence[_TcEnv],
    cur_env: _TcEnv,
    tc_ifs: Dict[int, bool],
    *,
    is_class: bool = False,
) -> _TcEnv:
    env = dict(cur_env)
    for stmt in stmts:
        env = _tc_walk_stmt(stmt, outer_envs, env, tc_ifs, is_class=is_class)
    return env


def _tc_walk_stmt(
    stmt: ast.stmt,
    outer_envs: Sequence[_TcEnv],
    env: _TcEnv,
    tc_ifs: Dict[int, bool],
    *,
    is_class: bool,
) -> _TcEnv:
    active_envs = (*outer_envs, env)
    if isinstance(stmt, ast.Import):
        for alias in stmt.names:
            if alias.asname:
                env[alias.asname] = _TC_MOD if alias.name in _TYPING_MODS else _TC_OTHER
            else:
                head = alias.name.split(".")[0]
                env[head] = _TC_MOD if head in _TYPING_MODS else _TC_OTHER
        return env
    if isinstance(stmt, ast.ImportFrom):
        is_typing = stmt.level == 0 and (stmt.module or "") in _TYPING_MODS
        for alias in stmt.names:
            if alias.name != "*":
                bound = alias.asname or alias.name
                env[bound] = _TC_FLAG if (is_typing and alias.name == "TYPE_CHECKING") else _TC_OTHER
        return env
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for name in iter_stmt_assigned_names(stmt):
            env[name] = _TC_OTHER
        fn_outer = outer_envs if is_class else active_envs
        fn_env: _TcEnv = {name: _TC_OTHER for name in _tc_function_locals(stmt)}
        _tc_walk_block(stmt.body, fn_outer, fn_env, tc_ifs)
        env[stmt.name] = _TC_OTHER
        return env
    if isinstance(stmt, ast.ClassDef):
        for name in iter_stmt_assigned_names(stmt):
            env[name] = _TC_OTHER
        cls_outer = outer_envs if is_class else active_envs
        _tc_walk_block(stmt.body, cls_outer, {}, tc_ifs, is_class=True)
        env[stmt.name] = _TC_OTHER
        return env
    if isinstance(stmt, ast.If):
        branch = _tc_eval_test(stmt.test, active_envs)
        for name in iter_stmt_assigned_names(stmt):
            env[name] = _TC_OTHER
        if branch is not None:
            tc_ifs[id(stmt)] = branch
            run_arm = stmt.orelse if branch else stmt.body
            return _tc_walk_block(run_arm, outer_envs, env, tc_ifs, is_class=is_class)
        after_body = _tc_walk_block(stmt.body, outer_envs, env, tc_ifs, is_class=is_class)
        after_else = _tc_walk_block(stmt.orelse, outer_envs, env, tc_ifs, is_class=is_class)
        return _tc_merge_envs((after_body, after_else))
    if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
        if isinstance(stmt, ast.While):
            for name in iter_stmt_assigned_names(stmt):
                env[name] = _TC_OTHER
            before = dict(env)
        else:
            before = dict(env)
            for name in iter_stmt_assigned_names(stmt):
                env[name] = _TC_OTHER
        after_body = _tc_walk_block(stmt.body, outer_envs, env, tc_ifs, is_class=is_class)
        merged = _tc_merge_envs((before, after_body))
        return _tc_walk_block(stmt.orelse, outer_envs, merged, tc_ifs, is_class=is_class)
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        for name in iter_stmt_assigned_names(stmt):
            env[name] = _TC_OTHER
        return _tc_walk_block(stmt.body, outer_envs, env, tc_ifs, is_class=is_class)
    if isinstance(stmt, ast.Try):
        before = dict(env)
        after_body = _tc_walk_block(stmt.body, outer_envs, env, tc_ifs, is_class=is_class)
        handler_envs: List[_TcEnv] = []
        for handler in stmt.handlers:
            h_env = _tc_merge_envs((before, after_body))
            if handler.name:
                h_env[handler.name] = _TC_OTHER
            handler_envs.append(_tc_walk_block(handler.body, outer_envs, h_env, tc_ifs, is_class=is_class))
        after_else = _tc_walk_block(stmt.orelse, outer_envs, after_body, tc_ifs, is_class=is_class)
        merged = _tc_merge_envs((after_else, *handler_envs))
        return _tc_walk_block(stmt.finalbody, outer_envs, merged, tc_ifs, is_class=is_class)
    if isinstance(stmt, ast.Delete):
        for target in stmt.targets:
            if isinstance(target, ast.Name):
                env[target.id] = _TC_OTHER
        return env
    for name in iter_stmt_assigned_names(stmt):
        env[name] = _TC_OTHER
    return env


def classify_type_checking_ifs(tree: ast.Module) -> Dict[int, bool]:
    """流敏感分类模块内全部 ``if TYPE_CHECKING`` 节点：``True`` 表示运行时走 ``orelse``，``False`` 表示走 ``body``。"""
    tc_ifs: Dict[int, bool] = {}
    _tc_walk_block(tree.body, (), {}, tc_ifs)
    return tc_ifs


def runtime_if_branches(node: ast.If, tc_ifs: Mapping[int, bool]) -> Tuple[Sequence[ast.stmt], ...]:
    """返回 ``ast.If`` 在运行期会执行的语句块元组。"""
    branch = tc_ifs.get(id(node))
    if branch is None:
        return (node.body, node.orelse)
    return (node.orelse,) if branch else (node.body,)


def type_checking_if_arm(node: ast.If, tc_ifs: Mapping[int, bool]) -> Optional[Sequence[ast.stmt]]:
    """返回 ``ast.If`` 仅在静态类型检查期生效的语句块；普通条件分支返回 None。"""
    branch = tc_ifs.get(id(node))
    if branch is None:
        return None
    return node.body if branch else node.orelse


# --- 纯标准库 AST 级标准 @overload 存根分类 ------------------------------------------------------------


class _OvScope:
    __slots__ = ("kind", "node", "parent", "locals", "declared_global", "declared_nonlocal")

    def __init__(self, kind: str, node: ast.AST, parent: Optional[_OvScope]) -> None:
        self.kind = kind
        self.node = node
        self.parent = parent
        self.locals: Set[str] = set()
        self.declared_global: Set[str] = set()
        self.declared_nonlocal: Set[str] = set()

    def binding_scope(self, name: str) -> Optional[_OvScope]:
        scope: Optional[_OvScope] = self
        own = True
        while scope is not None:
            if scope.kind == "class" and not own:
                scope = scope.parent
                continue
            if name in scope.declared_global:
                cur = scope
                while cur.parent is not None:
                    cur = cur.parent
                return cur
            if name in scope.locals and name not in scope.declared_nonlocal:
                return scope
            scope = scope.parent
            own = False
        return None

    def outer_binding_scope(self, name: str) -> Optional[_OvScope]:
        scope = self.parent
        while scope is not None:
            if scope.kind == "class":
                scope = scope.parent
                continue
            if name in scope.declared_global:
                cur = scope
                while cur.parent is not None:
                    cur = cur.parent
                return cur
            if name in scope.locals and name not in scope.declared_nonlocal:
                return scope
            scope = scope.parent
        return None


def _scan_ov_comp_walrus(roots: Iterable[ast.AST], scope: _OvScope) -> None:
    stack: List[ast.AST] = list(roots)
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.NamedExpr):
            scope.locals.add(cur.target.id)
            stack.append(cur.value)
        elif isinstance(cur, ast.Lambda):
            stack.extend(cur.args.defaults)
            stack.extend(val for val in cur.args.kw_defaults if val is not None)
        elif isinstance(cur, _COMPREHENSION_NODES):
            stack.extend(_iter_comp_exprs(cur))
        else:
            stack.extend(ast.iter_child_nodes(cur))


def _build_ov_scope(node: ast.AST, kind: str, parent: Optional[_OvScope], scopes: Dict[int, _OvScope]) -> _OvScope:
    scope = _OvScope(kind, node, parent)
    scopes[id(node)] = scope
    if isinstance(node, _FUNCTION_NODES):
        scope.locals.update(_tc_param_names(node.args))
    assert isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
    stack: List[ast.AST] = list(node.body)
    while stack:
        cur = stack.pop()
        if isinstance(cur, _FUNCTION_NODES):
            scope.locals.add(cur.name)
            stack.extend(cur.decorator_list)
            stack.extend(cur.args.defaults)
            stack.extend(val for val in cur.args.kw_defaults if val is not None)
            for arg in (*cur.args.posonlyargs, *cur.args.args, *cur.args.kwonlyargs, cur.args.vararg, cur.args.kwarg):
                if arg is not None and arg.annotation is not None:
                    stack.append(arg.annotation)
            if cur.returns is not None:
                stack.append(cur.returns)
            _build_ov_scope(cur, "function", scope, scopes)
        elif isinstance(cur, ast.ClassDef):
            scope.locals.add(cur.name)
            stack.extend(cur.decorator_list)
            stack.extend(cur.bases)
            stack.extend(kw.value for kw in cur.keywords)
            _build_ov_scope(cur, "class", scope, scopes)
        elif isinstance(cur, ast.Lambda):
            stack.extend(cur.args.defaults)
            stack.extend(val for val in cur.args.kw_defaults if val is not None)
        elif isinstance(cur, _COMPREHENSION_NODES):
            stack.append(cur.generators[0].iter)
            _scan_ov_comp_walrus(_iter_comp_exprs(cur, include_first_iter=False), scope)
        elif isinstance(cur, ast.Name):
            if not isinstance(cur.ctx, ast.Load):
                scope.locals.add(cur.id)
        elif isinstance(cur, (ast.Import, ast.ImportFrom)):
            for alias in cur.names:
                if alias.name != "*":
                    scope.locals.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(cur, ast.Global):
            scope.declared_global.update(cur.names)
        elif isinstance(cur, ast.Nonlocal):
            scope.declared_nonlocal.update(cur.names)
        elif isinstance(cur, ast.ExceptHandler):
            if cur.name:
                scope.locals.add(cur.name)
            stack.extend(ast.iter_child_nodes(cur))
        else:
            stack.extend(ast.iter_child_nodes(cur))
    return scope


def _has_typing_import(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                target = alias.name if alias.asname else alias.name.split(".")[0]
                if target in _TYPING_MODS:
                    return True
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and (node.module or "") in _TYPING_MODS:
                return True
    return False


def _ov_import_entries(stmt: ast.stmt) -> List[Tuple[str, FrozenSet[object]]]:
    entries: List[Tuple[str, FrozenSet[object]]] = []
    if isinstance(stmt, ast.Import):
        for alias in stmt.names:
            bound = alias.asname or alias.name.split(".")[0]
            target = alias.name if alias.asname else bound
            val: FrozenSet[object] = frozenset({_OV_MOD}) if target in _TYPING_MODS else _OV_OTHER_SET
            entries.append((bound, val))
    elif isinstance(stmt, ast.ImportFrom):
        is_std = stmt.level == 0 and (stmt.module or "") in _TYPING_MODS
        for alias in stmt.names:
            if alias.name == "*":
                continue
            bound = alias.asname or alias.name
            val = _OV_FUNC_SET if (is_std and alias.name == "overload") else _OV_OTHER_SET
            entries.append((bound, val))
    return entries


def _ov_merge_envs(envs: Sequence[_OvEnv]) -> _OvEnv:
    if not envs:
        return {}
    if len(envs) == 1:
        return dict(envs[0])
    keys: Set[_OvKey] = set()
    for env in envs:
        keys.update(env.keys())
    merged: _OvEnv = {}
    for key in keys:
        merged[key] = frozenset().union(*(env.get(key, _OV_UNBOUND_SET) for env in envs))
    return merged


def _ov_bind(scope: _OvScope, name: str, vals: FrozenSet[object], env: _OvEnv) -> None:
    owner = scope.binding_scope(name)
    if owner is not None:
        env[(owner, name)] = vals


def _ov_delete(scope: _OvScope, name: str, env: _OvEnv) -> None:
    owner = scope.binding_scope(name)
    if owner is None:
        return
    if owner.kind == "class":
        env.pop((owner, name), None)
    else:
        env[(owner, name)] = _OV_UNBOUND_SET


def _ov_ancestor_scopes(scope: _OvScope) -> FrozenSet[_OvScope]:
    ancestors: Set[_OvScope] = set()
    cur = scope.parent
    while cur is not None:
        if cur.kind != "class":
            ancestors.add(cur)
        cur = cur.parent
    return frozenset(ancestors)


def _comp_target_names(comp: ast.AST) -> Set[str]:
    assert isinstance(comp, _COMPREHENSION_NODES)
    names: Set[str] = set()
    for gen in comp.generators:
        for sub in ast.walk(gen.target):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                names.add(sub.id)
    return names


def classify_overload_stubs(
    tree: ast.Module,
    tc_ifs: Mapping[int, bool],
) -> FrozenSet[int]:
    """纯标准库 AST 级唯一真值：仅当函数节点所有可达执行期绑定均为标准 ``overload`` 时纳入存根集。"""
    if not _has_typing_import(tree):
        return frozenset()
    is_future = has_future_annotations(tree)
    scopes: Dict[int, _OvScope] = {}
    mod_scope = _build_ov_scope(tree, "module", None, scopes)
    seen_stub: Dict[int, Set[bool]] = {}
    called_fns: Set[int] = set()
    active_calls: Set[int] = set()
    cls_attrs: Dict[int, Dict[str, FrozenSet[object]]] = {}
    gen_scopes: Dict[int, _OvScope] = {}
    fn_cache: Dict[
        Tuple[int, Tuple[Tuple[int, str, FrozenSet[object]], ...]],
        Tuple[Dict[_OvKey, FrozenSet[object]], FrozenSet[ast.GeneratorExp]],
    ] = {}

    def lookup_name(scope: _OvScope, name: str, env: _OvEnv) -> FrozenSet[object]:
        if scope.kind == "class":
            local_vals = env.get((scope, name))
            if local_vals is None:
                outer = scope.outer_binding_scope(name)
                return env.get((outer, name), _OV_UNBOUND_SET) if outer is not None else _OV_OTHER_SET
            if _OV_UNBOUND not in local_vals:
                return local_vals
            outer = scope.outer_binding_scope(name)
            fb = env.get((outer, name), _OV_UNBOUND_SET) if outer is not None else _OV_OTHER_SET
            return (local_vals - _OV_UNBOUND_SET) | fb
        owner = scope.binding_scope(name)
        if owner is None:
            return _OV_OTHER_SET
        return env.get((owner, name), _OV_UNBOUND_SET)

    def run_function(fn: ast.AST, env: _OvEnv) -> Tuple[Dict[_OvKey, FrozenSet[object]], FrozenSet[ast.GeneratorExp]]:
        assert isinstance(fn, _FUNCTION_NODES)
        fid = id(fn)
        if fid in active_calls:
            return {}, frozenset()
        fn_scope = scopes[fid]
        ancestors = _ov_ancestor_scopes(fn_scope)
        anc_env: _OvEnv = {k: v for k, v in env.items() if k[0] in ancestors}
        sig = tuple(sorted(((id(k[0]), k[1], v) for k, v in anc_env.items()), key=lambda item: (item[0], item[1])))
        cache_key = (fid, sig)
        cached = fn_cache.get(cache_key)
        if cached is not None:
            return cached
        active_calls.add(fid)
        try:
            body_env: _OvEnv = dict(anc_env)
            for pname in _tc_param_names(fn.args):
                body_env[(fn_scope, pname)] = _OV_OTHER_SET
            defined: List[ast.AST] = []
            ret_gens: Set[ast.GeneratorExp] = set()
            exit_env, _ = walk_block(fn.body, fn_scope, body_env, defined, in_tc=False, ret_gens=ret_gens)
            for sub in defined:
                if id(sub) not in called_fns:
                    run_function(sub, dict(exit_env))
            delta = {k: v for k, v in exit_env.items() if k[0] in ancestors and anc_env.get(k) != v}
            result = (delta, frozenset(ret_gens))
            fn_cache[cache_key] = result
            return result
        finally:
            active_calls.discard(fid)

    def eval_comp_rest(comp: ast.AST, def_scope: _OvScope, env: _OvEnv, *, in_tc: bool) -> None:
        assert isinstance(comp, _COMPREHENSION_NODES)
        cid = id(comp)
        if cid in active_calls:
            return
        active_calls.add(cid)
        comp_scope = _OvScope("comp", comp, def_scope)
        comp_scope.locals.update(_comp_target_names(comp))
        try:
            for idx, gen in enumerate(comp.generators):
                if idx > 0:
                    eval_expr(gen.iter, comp_scope, env, in_tc=in_tc)
                bind_target(gen.target, _OV_OTHER_SET, comp_scope, env, in_tc=in_tc)
                for cond in gen.ifs:
                    eval_expr(cond, comp_scope, env, in_tc=in_tc)
            if isinstance(comp, ast.DictComp):
                eval_expr(comp.key, comp_scope, env, in_tc=in_tc)
                eval_expr(comp.value, comp_scope, env, in_tc=in_tc)
            else:
                eval_expr(comp.elt, comp_scope, env, in_tc=in_tc)
        finally:
            for key in [k for k in env if k[0] is comp_scope]:
                del env[key]
            active_calls.discard(cid)

    def consume_generators(vals: FrozenSet[object], env: _OvEnv, *, in_tc: bool) -> None:
        for val in vals:
            if isinstance(val, ast.GeneratorExp):
                def_scope = gen_scopes.get(id(val))
                if def_scope is not None:
                    eval_comp_rest(val, def_scope, env, in_tc=in_tc)

    def eval_expr(expr: ast.AST, scope: _OvScope, env: _OvEnv, *, in_tc: bool) -> FrozenSet[object]:
        if isinstance(expr, ast.Name):
            return lookup_name(scope, expr.id, env)
        if isinstance(expr, ast.Attribute):
            base_vals = eval_expr(expr.value, scope, env, in_tc=in_tc)
            found: Set[object] = set()
            for val in base_vals:
                if val == _OV_MOD and expr.attr == "overload":
                    found.add(_OV_FUNC)
                elif isinstance(val, _OvInst):
                    found.update(cls_attrs.get(id(val.cls), {}).get(expr.attr, _OV_OTHER_SET))
                elif isinstance(val, ast.ClassDef):
                    found.update(cls_attrs.get(id(val), {}).get(expr.attr, _OV_OTHER_SET))
                else:
                    found.add(_OV_OTHER)
            return frozenset(found) if found else _OV_OTHER_SET
        if isinstance(expr, ast.Call):
            callees = eval_expr(expr.func, scope, env, in_tc=in_tc)
            arg_vals = [eval_expr(arg, scope, env, in_tc=in_tc) for arg in expr.args]
            for kw in expr.keywords:
                eval_expr(kw.value, scope, env, in_tc=in_tc)
            if (
                isinstance(expr.func, ast.Name)
                and expr.func.id in _OV_CONSUMERS
                and scope.binding_scope(expr.func.id) is None
                and arg_vals
            ):
                consume_generators(arg_vals[0], env, in_tc=in_tc)
            fns = [c for c in callees if isinstance(c, _FUNCTION_NODES)]
            ret_gens: Set[ast.GeneratorExp] = set()
            if fns and not in_tc:
                called_fns.update(id(fn) for fn in fns)
                if len(callees) == 1:
                    delta, rg = run_function(fns[0], env)
                    env.update(delta)
                    ret_gens.update(rg)
                else:
                    branch_envs: List[_OvEnv] = []
                    for fn in fns:
                        b_env = dict(env)
                        delta, rg = run_function(fn, env)
                        b_env.update(delta)
                        ret_gens.update(rg)
                        branch_envs.append(b_env)
                    if len(fns) < len(callees):
                        branch_envs.append(dict(env))
                    merged = _ov_merge_envs(branch_envs)
                    env.clear()
                    env.update(merged)
            insts: Set[object] = {_OvInst(c) for c in callees if isinstance(c, ast.ClassDef)}
            if ret_gens:
                insts.update(ret_gens)
            if len(insts) < len(callees) or not insts:
                insts.add(_OV_OTHER)
            return frozenset(insts)
        if isinstance(expr, ast.IfExp):
            eval_expr(expr.test, scope, env, in_tc=in_tc)
            b_env = dict(env)
            e_env = dict(env)
            b_vals = eval_expr(expr.body, scope, b_env, in_tc=in_tc)
            e_vals = eval_expr(expr.orelse, scope, e_env, in_tc=in_tc)
            merged = _ov_merge_envs((b_env, e_env))
            env.clear()
            env.update(merged)
            return b_vals | e_vals
        if isinstance(expr, ast.NamedExpr):
            vals = eval_expr(expr.value, scope, env, in_tc=in_tc)
            target_scope = scope
            while target_scope.kind == "comp" and target_scope.parent is not None:
                target_scope = target_scope.parent
            _ov_bind(target_scope, expr.target.id, vals, env)
            return vals
        if isinstance(expr, ast.Lambda):
            for d in expr.args.defaults:
                eval_expr(d, scope, env, in_tc=in_tc)
            for d in expr.args.kw_defaults:
                if d is not None:
                    eval_expr(d, scope, env, in_tc=in_tc)
            return _OV_OTHER_SET
        if isinstance(expr, ast.GeneratorExp):
            eval_expr(expr.generators[0].iter, scope, env, in_tc=in_tc)
            gen_scopes[id(expr)] = scope
            return frozenset({expr})
        if isinstance(expr, _COMPREHENSION_NODES):
            eval_expr(expr.generators[0].iter, scope, env, in_tc=in_tc)
            eval_comp_rest(expr, scope, env, in_tc=in_tc)
            return _OV_OTHER_SET
        for child in ast.iter_child_nodes(expr):
            if isinstance(child, (ast.expr, ast.slice)):
                eval_expr(child, scope, env, in_tc=in_tc)
        return _OV_OTHER_SET

    def bind_target(target: ast.AST, vals: FrozenSet[object], scope: _OvScope, env: _OvEnv, *, in_tc: bool) -> None:
        if isinstance(target, ast.Name):
            _ov_bind(scope, target.id, vals, env)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                bind_target(elt, _OV_OTHER_SET, scope, env, in_tc=in_tc)
        elif isinstance(target, ast.Starred):
            bind_target(target.value, _OV_OTHER_SET, scope, env, in_tc=in_tc)
        elif isinstance(target, ast.Attribute):
            eval_expr(target.value, scope, env, in_tc=in_tc)
        elif isinstance(target, ast.Subscript):
            eval_expr(target.value, scope, env, in_tc=in_tc)
            eval_expr(target.slice, scope, env, in_tc=in_tc)

    def walk_block(
        stmts: Sequence[ast.stmt],
        scope: _OvScope,
        env: _OvEnv,
        defined: List[ast.AST],
        *,
        in_tc: bool,
        ret_gens: Optional[Set[ast.GeneratorExp]] = None,
    ) -> Tuple[_OvEnv, bool]:
        cur = dict(env)
        for stmt in stmts:
            if isinstance(stmt, _FUNCTION_NODES):
                dec_vals = [eval_expr(dec, scope, cur, in_tc=in_tc) for dec in stmt.decorator_list]
                for d in stmt.args.defaults:
                    eval_expr(d, scope, cur, in_tc=in_tc)
                for d in stmt.args.kw_defaults:
                    if d is not None:
                        eval_expr(d, scope, cur, in_tc=in_tc)
                if not is_future:
                    for _arg, ann in iter_signature_annotations(stmt):
                        eval_expr(ann, scope, cur, in_tc=in_tc)
                is_std_stub = any(vals == _OV_FUNC_SET for vals in dec_vals)
                seen_stub.setdefault(id(stmt), set()).add(is_std_stub)
                defined.append(stmt)
                if not is_std_stub:
                    _ov_bind(scope, stmt.name, frozenset({stmt}), cur)
            elif isinstance(stmt, ast.ClassDef):
                for part in (*stmt.decorator_list, *stmt.bases, *(kw.value for kw in stmt.keywords)):
                    eval_expr(part, scope, cur, in_tc=in_tc)
                cls_scope = scopes[id(stmt)]
                cls_defined: List[ast.AST] = []
                cls_exit, _ = walk_block(stmt.body, cls_scope, cur, cls_defined, in_tc=in_tc)
                cls_attrs[id(stmt)] = {k[1]: v for k, v in cls_exit.items() if k[0] is cls_scope}
                defined.extend(cls_defined)
                cur = {k: v for k, v in cls_exit.items() if k[0] is not cls_scope}
                _ov_bind(scope, stmt.name, frozenset({stmt}), cur)
            elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                for bound, vals in _ov_import_entries(stmt):
                    _ov_bind(scope, bound, vals, cur)
            elif isinstance(stmt, ast.Assign):
                vals = eval_expr(stmt.value, scope, cur, in_tc=in_tc)
                for target in stmt.targets:
                    bind_target(target, vals, scope, cur, in_tc=in_tc)
            elif isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    vals = eval_expr(stmt.value, scope, cur, in_tc=in_tc)
                    bind_target(stmt.target, vals, scope, cur, in_tc=in_tc)
            elif isinstance(stmt, ast.AugAssign):
                eval_expr(stmt.value, scope, cur, in_tc=in_tc)
                bind_target(stmt.target, _OV_OTHER_SET, scope, cur, in_tc=in_tc)
            elif isinstance(stmt, ast.Delete):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        _ov_delete(scope, target.id, cur)
                    else:
                        eval_expr(target, scope, cur, in_tc=in_tc)
            elif isinstance(stmt, ast.If):
                tc_arm = type_checking_if_arm(stmt, tc_ifs)
                if tc_arm is not None:
                    walk_block(tc_arm, scope, dict(cur), [], in_tc=True)
                    (run_arm,) = runtime_if_branches(stmt, tc_ifs)
                    cur, reach = walk_block(run_arm, scope, cur, defined, in_tc=in_tc, ret_gens=ret_gens)
                    if not reach:
                        return cur, False
                    continue
                eval_expr(stmt.test, scope, cur, in_tc=in_tc)
                b_env, b_reach = walk_block(stmt.body, scope, dict(cur), defined, in_tc=in_tc, ret_gens=ret_gens)
                e_env, e_reach = walk_block(stmt.orelse, scope, dict(cur), defined, in_tc=in_tc, ret_gens=ret_gens)
                live = [e for e, r in ((b_env, b_reach), (e_env, e_reach)) if r]
                if not live:
                    return _ov_merge_envs((b_env, e_env)), False
                cur = _ov_merge_envs(live)
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                iter_vals = eval_expr(stmt.iter, scope, cur, in_tc=in_tc)
                consume_generators(iter_vals, cur, in_tc=in_tc)
                before = dict(cur)
                header = dict(cur)
                for _ in range(2):
                    step_env = dict(header)
                    bind_target(stmt.target, _OV_OTHER_SET, scope, step_env, in_tc=in_tc)
                    after_body, _ = walk_block(stmt.body, scope, step_env, defined, in_tc=in_tc, ret_gens=ret_gens)
                    next_header = _ov_merge_envs((before, after_body))
                    if next_header == header:
                        break
                    header = next_header
                cur, reach = walk_block(stmt.orelse, scope, header, defined, in_tc=in_tc, ret_gens=ret_gens)
                if not reach:
                    return cur, False
            elif isinstance(stmt, ast.While):
                before = dict(cur)
                header = dict(cur)
                for _ in range(2):
                    step_env = dict(header)
                    eval_expr(stmt.test, scope, step_env, in_tc=in_tc)
                    after_body, _ = walk_block(stmt.body, scope, step_env, defined, in_tc=in_tc, ret_gens=ret_gens)
                    next_header = _ov_merge_envs((before, after_body))
                    if next_header == header:
                        break
                    header = next_header
                cur, reach = walk_block(stmt.orelse, scope, header, defined, in_tc=in_tc, ret_gens=ret_gens)
                if not reach:
                    return cur, False
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    eval_expr(item.context_expr, scope, cur, in_tc=in_tc)
                    if item.optional_vars is not None:
                        bind_target(item.optional_vars, _OV_OTHER_SET, scope, cur, in_tc=in_tc)
                cur, reach = walk_block(stmt.body, scope, cur, defined, in_tc=in_tc, ret_gens=ret_gens)
                if not reach:
                    return cur, False
            elif isinstance(stmt, ast.Try):
                before = dict(cur)
                after_body, body_reach = walk_block(
                    stmt.body, scope, dict(cur), defined, in_tc=in_tc, ret_gens=ret_gens
                )
                live_exits: List[_OvEnv] = []
                for handler in stmt.handlers:
                    if handler.type is not None:
                        eval_expr(handler.type, scope, dict(before), in_tc=in_tc)
                    h_env = _ov_merge_envs((before, after_body))
                    if handler.name:
                        _ov_bind(scope, handler.name, _OV_OTHER_SET, h_env)
                    h_out, h_reach = walk_block(handler.body, scope, h_env, defined, in_tc=in_tc, ret_gens=ret_gens)
                    if h_reach:
                        live_exits.append(h_out)
                if body_reach:
                    e_out, e_reach = walk_block(
                        stmt.orelse, scope, dict(after_body), defined, in_tc=in_tc, ret_gens=ret_gens
                    )
                    if e_reach:
                        live_exits.append(e_out)
                reach = bool(live_exits)
                cur = _ov_merge_envs(live_exits) if reach else _ov_merge_envs((before, after_body))
                if stmt.finalbody:
                    cur, fin_reach = walk_block(stmt.finalbody, scope, cur, defined, in_tc=in_tc, ret_gens=ret_gens)
                    reach = reach and fin_reach
                if not reach:
                    return cur, False
            elif isinstance(stmt, ast.Return):
                if stmt.value is not None:
                    rvals = eval_expr(stmt.value, scope, cur, in_tc=in_tc)
                    if ret_gens is not None:
                        for v in rvals:
                            if isinstance(v, ast.GeneratorExp):
                                ret_gens.add(v)
                return cur, False
            elif isinstance(stmt, ast.Raise):
                for child in ast.iter_child_nodes(stmt):
                    if isinstance(child, ast.expr):
                        eval_expr(child, scope, cur, in_tc=in_tc)
                return cur, False
            elif isinstance(stmt, (ast.Break, ast.Continue)):
                return cur, False
            elif isinstance(stmt, ast.Expr):
                eval_expr(stmt.value, scope, cur, in_tc=in_tc)
            elif isinstance(stmt, ast.Assert):
                eval_expr(stmt.test, scope, cur, in_tc=in_tc)
                if stmt.msg is not None:
                    eval_expr(stmt.msg, scope, cur, in_tc=in_tc)
        return cur, True

    top_defined: List[ast.AST] = []
    top_exit, _ = walk_block(tree.body, mod_scope, {}, top_defined, in_tc=False)
    for fn in top_defined:
        if id(fn) not in called_fns:
            run_function(fn, dict(top_exit))
    return frozenset(nid for nid, flags in seen_stub.items() if flags == {True})


def _has_joined_str(root: ast.AST) -> bool:
    for node in ast.walk(root):
        if isinstance(node, ast.JoinedStr):
            return True
    return False


def is_always_true_test(test: ast.expr) -> bool:
    """编译期恒真常量条件（如 ``while True:``、``while 1:``）。"""
    return isinstance(test, ast.Constant) and bool(test.value) is True


def root_module_heads(indexed_rels: Iterable[str]) -> FrozenSet[str]:
    """返回仓根已索引的全部顶层模块名与顶层目录名（供兄弟导入防撞仓根）。"""
    heads: Set[str] = set()
    for rel in indexed_rels:
        if "/" in rel:
            heads.add(rel.split("/", 1)[0])
        elif rel.endswith(".py") and rel != "__init__.py":
            heads.add(rel[:-3])
    return frozenset(heads)


def resolve_script_sibling_module(
    rel: str,
    dotted: str,
    indexed_rels: AbstractSet[str],
    root_heads: AbstractSet[str],
) -> Optional[str]:
    """非包脚本目录严格交集兄弟导入解析（5 条交集全满足才将单段导入解析为同目录模块名）。"""
    if not dotted or "." in dotted or "/" not in rel:
        return None
    rel_dir = rel.rsplit("/", 1)[0]
    if not rel_dir:
        return None
    if f"{rel_dir}/__init__.py" in indexed_rels:
        return None
    if dotted in root_heads:
        return None
    sibling_rel = f"{rel_dir}/{dotted}.py"
    if sibling_rel not in indexed_rels:
        return None
    return ".".join(part for part in f"{rel_dir}/{dotted}".split("/") if part)


def parse_source(text: str, filename: str, *, type_comments: bool = False) -> ParsedSource:
    """统一源码准入入口：返回坐标校正后的 AST、物理行切片与唯一 ``TYPE_CHECKING`` 分类。"""
    tree = ast.parse(text, filename=filename, type_comments=type_comments)
    lines = split_physical_lines(text)
    if _has_joined_str(tree):
        _fix_joined_strs(tree, lines, _tokenize_string_tokens(text, lines))
    tc_ifs = classify_type_checking_ifs(tree)
    return ParsedSource(lines=lines, tree=tree, tc_ifs=tc_ifs)
