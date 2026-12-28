"""工作台活跃 CSS 纪律处方式静态门禁（CSS-VAR-01 / CSS-IMP-01）。

纯 Python 3.8 标准库单遍词法扫描，按 ``frontend/workbench/app/styles/index.css`` 显式导入清单读取活跃样式表，
并复用 ``tools.over_defense_comments.js_code_tokens`` 追踪 ``frontend/workbench/app/**/*.{js,jsx}`` 中的真实自定义属性写入，
输出四段处方式报错：``[规则ID] 位置｜事实｜源头修法｜禁止搬家修法``

- CSS-VAR-01：禁止活跃 CSS 声明值出现无顶层 fallback、且全仓活跃 CSS 未定义、且生产 JS/JSX 未写入的 ``var(--name)``。
- CSS-IMP-01：禁止活跃 CSS 声明使用常规 ``!important``，仅豁免以下两类正向证明：
  1. 存在某层 ``@media`` 使全部顶层逗号分支均正向限定打印（``print``），或在动效/过渡/滚动抑制白名单声明下正向限定 ``prefers-reduced-motion: reduce``；
  2. 选择器列表全部分支最终目标宿主均正向包含 ``[hidden]``（且非伪元素）的 ``display: none !important``。

用法：
    python -m tools.scan_css_discipline [--root <path>] [--json] [--quiet-when-clean] [--fail-on-new]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Set, Tuple

if __name__ == "__main__":  # 按文件路径运行时让仓库根下的 tools 包可导入
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.workbench.build import active_style_names
from tools.long_gate_paths import resolve_repo_root
from tools.over_defense_comments import JsToken, js_code_tokens

RULE_NAME = "css_discipline"
RULE_CSS_VAR = "CSS-VAR-01"
RULE_CSS_IMP = "CSS-IMP-01"

APP_REL_DIR = "frontend/workbench/app"
STYLES_REL_DIR = "frontend/workbench/app/styles"
INDEX_CSS_REL = "frontend/workbench/app/styles/index.css"

_CUSTOM_PROP_RE = re.compile(r"--[A-Za-z0-9_-]+\Z")
_ZERO_DURATION_RE = re.compile(r"^[+-]?(?:0+(?:\.0+)?|\.0+)m?s\Z")
_MINIMAL_DURATION_RE = re.compile(r"^\+?0*\.010*ms\Z")
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")

_DECL_AT_RULES = frozenset(
    {
        "@font-face",
        "@page",
        "@property",
        "@counter-style",
        "@font-palette-values",
        "@position-try",
    }
)
_MEDIA_KEYWORDS = frozenset({"not", "and", "or", "only"})
_LEGACY_PSEUDO_ELEMENTS = frozenset({"before", "after", "first-line", "first-letter"})
_DURATION_REDUCED_MOTION_PROPS = frozenset({"transition-duration", "animation-duration"})
_DELAY_REDUCED_MOTION_PROPS = frozenset({"transition-delay", "animation-delay"})
_NONE_ONLY_REDUCED_MOTION_PROPS = frozenset({"animation", "transition", "animation-name", "transition-property"})


class _Tok(NamedTuple):
    kind: str  # IDENT | FUNCTION | AT | STRING | URL | WS | DELIM
    value: str
    line: int


_AtFrame = Tuple[str, Tuple[_Tok, ...]]


class _VarRef(NamedTuple):
    path: str
    line: int
    prop: str
    var_name: str
    has_fallback: bool


class Finding(NamedTuple):
    rule: str
    kind: str
    path: str
    line: int
    symbol: str
    fact: str
    fix: str
    forbid: str


def render_prescription(finding: Finding) -> str:
    return f"[{finding.rule}] {finding.path}:{finding.line}｜{finding.fact}｜{finding.fix}｜{finding.forbid}"


# --- CSS 单遍词法分析 ---------------------------------------------------------------------------------


def _is_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch in ("-", "_") or ord(ch) >= 0x80


def _is_valid_css_escape(source: str, i: int) -> bool:
    return i + 1 < len(source) and source[i] == "\\" and source[i + 1] not in ("\n", "\r", "\f")


def _consume_css_escape(source: str, i: int, line: int) -> Tuple[int, int, str]:
    """按 CSS Syntax Level 3 消费单个合法反斜杠转义（含 1～6 位十六进制及可选单空白）。"""
    n = len(source)
    i += 1
    if source[i] in _HEX_DIGITS:
        hex_start = i
        limit = min(n, i + 6)
        while i < limit and source[i] in _HEX_DIGITS:
            i += 1
        codepoint = int(source[hex_start:i], 16)
        if i < n:
            if source[i] == "\r" and i + 1 < n and source[i + 1] == "\n":
                i += 2
                line += 1
            elif source[i] in (" ", "\t", "\n", "\r", "\f"):
                if source[i] == "\n":
                    line += 1
                i += 1
        decoded = (
            "\ufffd" if codepoint == 0 or codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF else chr(codepoint)
        )
        return i, line, decoded
    return i + 1, line, source[i]


def _consume_css_name(source: str, i: int, line: int) -> Tuple[int, int, str]:
    """统一消费 CSS 标识符、函数名、at-rule 名、自定义属性名及 important 关键字。"""
    n = len(source)
    parts: List[str] = []
    while i < n:
        ch = source[i]
        if _is_ident_char(ch):
            start = i
            i += 1
            while i < n and _is_ident_char(source[i]):
                i += 1
            parts.append(source[start:i])
        elif _is_valid_css_escape(source, i):
            i, line, decoded = _consume_css_escape(source, i, line)
            parts.append(decoded)
        else:
            break
    return i, line, "".join(parts)


def _consume_backslash_in_raw(source: str, i: int, line: int) -> Tuple[int, int]:
    """消费字符串或无引号 URL 内部的反斜杠转义（含 CRLF 跨行）。"""
    n = len(source)
    if i + 1 >= n:
        return i + 1, line
    if source[i + 1] == "\r" and i + 2 < n and source[i + 2] == "\n":
        return i + 3, line + 1
    if source[i + 1] == "\n":
        return i + 2, line + 1
    return i + 2, line


def _tokenize_css(source: str) -> List[_Tok]:
    tokens: List[_Tok] = []
    n = len(source)
    i = 0
    line = 1
    while i < n:
        ch = source[i]
        # 注释 /* ... */
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            end = source.find("*/", i + 2)
            if end == -1:
                line += source.count("\n", i)
                break
            line += source.count("\n", i, end + 2)
            i = end + 2
            continue
        # 空白
        if ch.isspace():
            start = i
            start_line = line
            while i < n and source[i].isspace():
                if source[i] == "\n":
                    line += 1
                i += 1
            tokens.append(_Tok("WS", source[start:i], start_line))
            continue
        # 字符串 '...' / "..."
        if ch in ("'", '"'):
            quote = ch
            start = i
            start_line = line
            i += 1
            while i < n:
                cur = source[i]
                if cur == "\\":
                    i, line = _consume_backslash_in_raw(source, i, line)
                    continue
                if cur == "\n":
                    line += 1
                if cur == quote:
                    i += 1
                    break
                i += 1
            tokens.append(_Tok("STRING", source[start:i], start_line))
            continue
        # @at-rule 关键字
        if ch == "@" and i + 1 < n and (_is_ident_char(source[i + 1]) or _is_valid_css_escape(source, i + 1)):
            start_line = line
            i, line, name = _consume_css_name(source, i + 1, line)
            tokens.append(_Tok("AT", "@" + name, start_line))
            continue
        # 标识符或函数调用 name( / 无引号 url(...)
        if _is_ident_char(ch) or _is_valid_css_escape(source, i):
            start = i
            start_line = line
            i, line, ident = _consume_css_name(source, i, line)
            if i < n and source[i] == "(":
                if ident.lower() == "url":
                    j = i + 1
                    while j < n and source[j].isspace():
                        j += 1
                    if j < n and source[j] not in ("'", '"'):
                        url_start = start
                        i += 1
                        while i < n:
                            c = source[i]
                            if c == "\\":
                                i, line = _consume_backslash_in_raw(source, i, line)
                                continue
                            if c == "\n":
                                line += 1
                            if c == ")":
                                i += 1
                                break
                            i += 1
                        tokens.append(_Tok("URL", source[url_start:i], start_line))
                        continue
                i += 1
                tokens.append(_Tok("FUNCTION", ident + "(", start_line))
            else:
                tokens.append(_Tok("IDENT", ident, start_line))
            continue
        # 其余单字符分隔符
        tokens.append(_Tok("DELIM", ch, line))
        i += 1
    return tokens


# --- CSS 结构解析与正向豁免证明 -----------------------------------------------------------------------


def _tokens_text(tokens: Sequence[_Tok]) -> str:
    return "".join(tok.value for tok in tokens)


def _trim_ws(tokens: Sequence[_Tok]) -> List[_Tok]:
    start = 0
    end = len(tokens)
    while start < end and tokens[start].kind == "WS":
        start += 1
    while end > start and tokens[end - 1].kind == "WS":
        end -= 1
    return list(tokens[start:end])


def _non_ws(tokens: Sequence[_Tok]) -> List[_Tok]:
    return [tok for tok in tokens if tok.kind != "WS"]


def _split_top_level_comma_tokens(tokens: Sequence[_Tok]) -> List[List[_Tok]]:
    parts: List[List[_Tok]] = []
    cur: List[_Tok] = []
    p_depth = 0
    b_depth = 0
    for tok in tokens:
        if tok.kind == "FUNCTION" or (tok.kind == "DELIM" and tok.value == "("):
            p_depth += 1
            cur.append(tok)
        elif tok.kind == "DELIM" and tok.value == ")":
            p_depth = max(0, p_depth - 1)
            cur.append(tok)
        elif tok.kind == "DELIM" and tok.value == "[":
            b_depth += 1
            cur.append(tok)
        elif tok.kind == "DELIM" and tok.value == "]":
            b_depth = max(0, b_depth - 1)
            cur.append(tok)
        elif tok.kind == "DELIM" and tok.value == "," and p_depth == 0 and b_depth == 0:
            parts.append(cur)
            cur = []
        else:
            cur.append(tok)
    parts.append(cur)
    return parts


def _split_media_condition(
    items: Sequence[_Tok],
    *,
    allow_or: bool,
) -> Optional[Tuple[str, List[List[_Tok]]]]:
    """拆解 <media-in-parens> [and|or <media-in-parens>]*；语法非法或混用 and/or 返回 None。"""
    n = len(items)
    if n == 0:
        return None
    groups: List[List[_Tok]] = []
    combinator = ""
    i = 0
    while i < n:
        if not (items[i].kind == "DELIM" and items[i].value == "("):
            return None
        depth = 1
        j = i + 1
        while j < n and depth > 0:
            cur = items[j]
            if cur.kind == "FUNCTION" or (cur.kind == "DELIM" and cur.value == "("):
                depth += 1
            elif cur.kind == "DELIM" and cur.value == ")":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if depth != 0 or j == i + 1:
            return None
        groups.append(list(items[i + 1 : j]))
        i = j + 1
        if i >= n:
            break
        if items[i].kind != "IDENT":
            return None
        op = items[i].value.lower()
        if op not in ("and", "or"):
            return None
        if op == "or" and not allow_or:
            return None
        if combinator and combinator != op:
            return None
        combinator = op
        i += 1
        if i >= n:
            return None
    return combinator or "single", groups


def _is_valid_media_condition(tokens: Sequence[_Tok], *, allow_or: bool) -> bool:
    items = _non_ws(tokens)
    if not items:
        return False
    if items[0].kind == "IDENT" and items[0].value.lower() == "not":
        parsed = _split_media_condition(items[1:], allow_or=False)
        return parsed is not None and parsed[0] == "single"
    return _split_media_condition(items, allow_or=allow_or) is not None


def _query_proves_print(query_tokens: Sequence[_Tok]) -> bool:
    items = _non_ws(query_tokens)
    if not items:
        return False
    idx = 1 if items[0].kind == "IDENT" and items[0].value.lower() == "only" else 0
    if idx >= len(items) or items[idx].kind != "IDENT" or items[idx].value.lower() != "print":
        return False
    rest = items[idx + 1 :]
    if not rest:
        return True
    if rest[0].kind == "IDENT" and rest[0].value.lower() == "and":
        return _is_valid_media_condition(rest[1:], allow_or=False)
    return False


def _parens_proves_reduced_motion(inner_tokens: Sequence[_Tok]) -> bool:
    items = _non_ws(inner_tokens)
    if (
        len(items) == 3
        and items[0].kind == "IDENT"
        and items[0].value.lower() == "prefers-reduced-motion"
        and items[1].kind == "DELIM"
        and items[1].value == ":"
        and items[2].kind == "IDENT"
        and items[2].value.lower() == "reduce"
    ):
        return True
    return _cond_proves_reduced_motion(items, allow_or=True)


def _cond_proves_reduced_motion(tokens: Sequence[_Tok], *, allow_or: bool) -> bool:
    items = _non_ws(tokens)
    if not items:
        return False
    if items[0].kind == "IDENT" and items[0].value.lower() == "not":
        return False
    parsed = _split_media_condition(items, allow_or=allow_or)
    if parsed is None:
        return False
    combinator, groups = parsed
    if combinator in ("single", "and"):
        return any(_parens_proves_reduced_motion(group) for group in groups)
    return all(_parens_proves_reduced_motion(group) for group in groups)


def _query_proves_reduced_motion(query_tokens: Sequence[_Tok]) -> bool:
    items = _non_ws(query_tokens)
    if not items:
        return False
    if items[0].kind == "IDENT":
        first = items[0].value.lower()
        if first == "not":
            return False
        idx = 1 if first == "only" else 0
        if idx >= len(items) or items[idx].kind != "IDENT":
            return False
        if items[idx].value.lower() in _MEDIA_KEYWORDS:
            return False
        rest = items[idx + 1 :]
        if len(rest) >= 2 and rest[0].kind == "IDENT" and rest[0].value.lower() == "and":
            return _cond_proves_reduced_motion(rest[1:], allow_or=False)
        return False
    return _cond_proves_reduced_motion(items, allow_or=True)


def _is_media_exempt(
    at_stack: Sequence[_AtFrame],
    prop_lower: str,
    clean_value_tokens: Sequence[_Tok],
) -> bool:
    suppression = _is_reduced_motion_suppression(prop_lower, clean_value_tokens)
    for at_name, prelude in at_stack:
        if at_name != "@media":
            continue
        branches = _split_top_level_comma_tokens(prelude)
        if branches and all(
            _query_proves_print(branch) or (suppression and _query_proves_reduced_motion(branch)) for branch in branches
        ):
            return True
    return False


def _is_zero_duration_list(value_text: str, *, allow_minimal_ms: bool) -> bool:
    parts = [part.strip() for part in value_text.split(",")]
    if not parts or any(not part for part in parts):
        return False
    for part in parts:
        if _ZERO_DURATION_RE.match(part) is not None:
            continue
        if allow_minimal_ms and _MINIMAL_DURATION_RE.match(part) is not None:
            continue
        return False
    return True


def _is_reduced_motion_suppression(prop_lower: str, clean_value_tokens: Sequence[_Tok]) -> bool:
    if not clean_value_tokens:
        return False
    if any(tok.kind in ("STRING", "URL", "FUNCTION") for tok in clean_value_tokens):
        return False
    value_text = _tokens_text(clean_value_tokens).strip().lower()
    if not value_text:
        return False
    if prop_lower in _DURATION_REDUCED_MOTION_PROPS:
        return _is_zero_duration_list(value_text, allow_minimal_ms=True)
    if prop_lower in _DELAY_REDUCED_MOTION_PROPS:
        return _is_zero_duration_list(value_text, allow_minimal_ms=False)
    if prop_lower == "animation-iteration-count":
        parts = [part.strip() for part in value_text.split(",")]
        return bool(parts) and all(part in ("0", "1") for part in parts)
    if prop_lower == "scroll-behavior":
        return value_text == "auto"
    if prop_lower in _NONE_ONLY_REDUCED_MOTION_PROPS:
        return value_text == "none"
    return False


def _is_display_none(clean_value_tokens: Sequence[_Tok]) -> bool:
    items = _non_ws(clean_value_tokens)
    return len(items) == 1 and items[0].kind == "IDENT" and items[0].value.lower() == "none"


def _matching_css_paren(tokens: Sequence[_Tok], open_idx: int) -> int:
    depth = 1
    j = open_idx + 1
    n = len(tokens)
    while j < n and depth > 0:
        cur = tokens[j]
        if cur.kind == "FUNCTION" or (cur.kind == "DELIM" and cur.value == "("):
            depth += 1
        elif cur.kind == "DELIM" and cur.value == ")":
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return n


def _compound_targets_hidden(selector_tokens: Sequence[_Tok]) -> bool:
    trimmed = _trim_ws(selector_tokens)
    if not trimmed:
        return False
    # 定位最后一个顶层组合器（空白 / > / + / ~）之后的宿主复合选择器
    p_depth = 0
    b_depth = 0
    subject_start = 0
    for idx, tok in enumerate(trimmed):
        if tok.kind == "FUNCTION" or (tok.kind == "DELIM" and tok.value == "("):
            p_depth += 1
        elif tok.kind == "DELIM" and tok.value == ")":
            p_depth = max(0, p_depth - 1)
        elif tok.kind == "DELIM" and tok.value == "[":
            b_depth += 1
        elif tok.kind == "DELIM" and tok.value == "]":
            b_depth = max(0, b_depth - 1)
        elif p_depth == 0 and b_depth == 0:
            if tok.kind == "WS" or (tok.kind == "DELIM" and tok.value in (">", "+", "~")):
                subject_start = idx + 1
    subject = _trim_ws(trimmed[subject_start:])
    if not subject:
        return False
    has_hidden = False
    i = 0
    n = len(subject)
    while i < n:
        tok = subject[i]
        if tok.kind == "DELIM" and tok.value == ":":
            if i + 1 >= n:
                i += 1
                continue
            nxt = subject[i + 1]
            # 任意双冒号伪元素 ::before / ::after / ::first-line 等直接拒绝
            if nxt.kind == "DELIM" and nxt.value == ":":
                return False
            # CSS2 单冒号伪元素 :before / :after / :first-line / :first-letter 直接拒绝
            if nxt.kind == "IDENT":
                if nxt.value.lower() in _LEGACY_PSEUDO_ELEMENTS:
                    return False
                i += 2
                continue
            if nxt.kind == "FUNCTION":
                close_idx = _matching_css_paren(subject, i + 1)
                fn_name = nxt.value[:-1].lower()
                if fn_name in ("is", "where") and _is_hidden_selector(subject[i + 2 : close_idx]):
                    has_hidden = True
                i = close_idx + 1
                continue
            i += 1
            continue
        if tok.kind == "DELIM" and tok.value == "[":
            j = i + 1
            inner: List[_Tok] = []
            while j < n and not (subject[j].kind == "DELIM" and subject[j].value == "]"):
                if subject[j].kind != "WS":
                    inner.append(subject[j])
                j += 1
            if j < n and len(inner) == 1 and inner[0].kind == "IDENT" and inner[0].value.lower() == "hidden":
                has_hidden = True
            i = j + 1
            continue
        if tok.kind == "FUNCTION" or (tok.kind == "DELIM" and tok.value == "("):
            i = _matching_css_paren(subject, i) + 1
            continue
        i += 1
    return has_hidden


def _is_hidden_selector(selector_tokens: Sequence[_Tok]) -> bool:
    if not selector_tokens:
        return False
    selectors = _split_top_level_comma_tokens(selector_tokens)
    return bool(selectors) and all(_compound_targets_hidden(sel) for sel in selectors)


def _extract_var_refs(
    rel_path: str,
    prop: str,
    value_tokens: Sequence[_Tok],
    out: List[_VarRef],
) -> None:
    """递归提取声明值中所有 var(--name[, fallback])，精确追踪嵌套括号深度判定顶层 fallback 逗号。"""
    i = 0
    n = len(value_tokens)
    while i < n:
        tok = value_tokens[i]
        if tok.kind == "FUNCTION" and tok.value.lower() == "var(":
            var_line = tok.line
            close_idx = _matching_css_paren(value_tokens, i)
            inner = value_tokens[i + 1 : close_idx]
            var_name = ""
            comma_idx: Optional[int] = None
            sub_depth = 0
            for idx, item in enumerate(inner):
                if item.kind == "FUNCTION" or (item.kind == "DELIM" and item.value == "("):
                    sub_depth += 1
                elif item.kind == "DELIM" and item.value == ")":
                    sub_depth = max(0, sub_depth - 1)
                elif sub_depth == 0:
                    if not var_name and item.kind != "WS":
                        if item.kind == "IDENT" and item.value.startswith("--"):
                            var_name = item.value
                    elif item.kind == "DELIM" and item.value == "," and comma_idx is None:
                        comma_idx = idx
            if var_name:
                out.append(
                    _VarRef(
                        path=rel_path,
                        line=var_line,
                        prop=prop,
                        var_name=var_name,
                        has_fallback=comma_idx is not None,
                    )
                )
            if comma_idx is not None:
                _extract_var_refs(rel_path, prop, inner[comma_idx + 1 :], out)
            i = close_idx + 1
            continue
        i += 1


def _strip_important(value_tokens: Sequence[_Tok]) -> Tuple[bool, Optional[int], List[_Tok]]:
    non_ws_indices = [idx for idx, tok in enumerate(value_tokens) if tok.kind != "WS"]
    if len(non_ws_indices) >= 2:
        bang_idx = non_ws_indices[-2]
        imp_idx = non_ws_indices[-1]
        if (
            value_tokens[bang_idx].kind == "DELIM"
            and value_tokens[bang_idx].value == "!"
            and value_tokens[imp_idx].kind == "IDENT"
            and value_tokens[imp_idx].value.lower() == "important"
        ):
            return True, value_tokens[bang_idx].line, _trim_ws(value_tokens[:bang_idx])
    return False, None, _trim_ws(value_tokens)


def _check_declaration(
    rel_path: str,
    decl_tokens: Sequence[_Tok],
    selector_tokens: Sequence[_Tok],
    at_stack: Sequence[_AtFrame],
    defined_vars: Set[str],
    var_refs: List[_VarRef],
    imp_findings: List[Finding],
) -> None:
    trimmed = _trim_ws(decl_tokens)
    if not trimmed:
        return
    colon_idx: Optional[int] = None
    p_depth = 0
    b_depth = 0
    for idx, tok in enumerate(trimmed):
        if tok.kind == "FUNCTION" or (tok.kind == "DELIM" and tok.value == "("):
            p_depth += 1
        elif tok.kind == "DELIM" and tok.value == ")":
            p_depth = max(0, p_depth - 1)
        elif tok.kind == "DELIM" and tok.value == "[":
            b_depth += 1
        elif tok.kind == "DELIM" and tok.value == "]":
            b_depth = max(0, b_depth - 1)
        elif tok.kind == "DELIM" and tok.value == ":" and p_depth == 0 and b_depth == 0:
            colon_idx = idx
            break
    if colon_idx is None:
        return
    prop_tokens = _trim_ws(trimmed[:colon_idx])
    if len(prop_tokens) != 1 or prop_tokens[0].kind != "IDENT":
        return
    prop = prop_tokens[0].value
    prop_lower = prop.lower()
    value_tokens = trimmed[colon_idx + 1 :]
    if prop.startswith("--"):
        defined_vars.add(prop)
    _extract_var_refs(rel_path, prop, value_tokens, var_refs)
    has_imp, imp_line, clean_value_tokens = _strip_important(value_tokens)
    if not has_imp:
        return
    assert imp_line is not None
    if _is_media_exempt(at_stack, prop_lower, clean_value_tokens):
        return
    if prop_lower == "display" and _is_display_none(clean_value_tokens) and _is_hidden_selector(selector_tokens):
        return
    imp_findings.append(
        Finding(
            rule=RULE_CSS_IMP,
            kind="disallowed_important",
            path=rel_path,
            line=imp_line,
            symbol=prop,
            fact=(
                f"声明 {prop} 使用了常规 !important"
                "（不属于 @media print、@media (prefers-reduced-motion: reduce) 动效抑制白名单或 [hidden] 隐藏豁免）"
            ),
            fix="按 styles/index.css 单向层序将规则归位到对应宿主表并清理冲突旧声明，以自然级联胜出",
            forbid="禁止用 !important、@layer、重复祖先选择器堆权重或将常规样式塞进 print/reduced-motion/[hidden] 豁免块",
        )
    )


def _record_property_at_rule(prelude_tokens: Sequence[_Tok], defined_vars: Set[str]) -> None:
    for ptok in prelude_tokens:
        if ptok.kind == "IDENT" and ptok.value.startswith("--"):
            defined_vars.add(ptok.value)
            return


def _parse_declaration_block(
    rel_path: str,
    tokens: Sequence[_Tok],
    pos: int,
    selector_tokens: Sequence[_Tok],
    at_stack: Tuple[_AtFrame, ...],
    defined_vars: Set[str],
    var_refs: List[_VarRef],
    imp_findings: List[Finding],
) -> int:
    n = len(tokens)
    cur: List[_Tok] = []
    p_depth = 0
    b_depth = 0
    while pos < n:
        tok = tokens[pos]
        if tok.kind == "FUNCTION" or (tok.kind == "DELIM" and tok.value == "("):
            p_depth += 1
            cur.append(tok)
            pos += 1
        elif tok.kind == "DELIM" and tok.value == ")":
            p_depth = max(0, p_depth - 1)
            cur.append(tok)
            pos += 1
        elif tok.kind == "DELIM" and tok.value == "[":
            b_depth += 1
            cur.append(tok)
            pos += 1
        elif tok.kind == "DELIM" and tok.value == "]":
            b_depth = max(0, b_depth - 1)
            cur.append(tok)
            pos += 1
        elif tok.kind == "DELIM" and tok.value == ";" and p_depth == 0 and b_depth == 0:
            _check_declaration(rel_path, cur, selector_tokens, at_stack, defined_vars, var_refs, imp_findings)
            cur = []
            pos += 1
        elif tok.kind == "DELIM" and tok.value == "{" and p_depth == 0 and b_depth == 0:
            nested_header = _trim_ws(cur)
            cur = []
            if nested_header and nested_header[0].kind == "AT":
                at_name = nested_header[0].value.lower()
                prelude_tokens = tuple(_trim_ws(nested_header[1:]))
                if at_name == "@property":
                    _record_property_at_rule(prelude_tokens, defined_vars)
                next_selector: Sequence[_Tok] = () if at_name in _DECL_AT_RULES else selector_tokens
                pos = _parse_declaration_block(
                    rel_path,
                    tokens,
                    pos + 1,
                    next_selector,
                    (*at_stack, (at_name, prelude_tokens)),
                    defined_vars,
                    var_refs,
                    imp_findings,
                )
            else:
                pos = _parse_declaration_block(
                    rel_path,
                    tokens,
                    pos + 1,
                    nested_header,
                    at_stack,
                    defined_vars,
                    var_refs,
                    imp_findings,
                )
        elif tok.kind == "DELIM" and tok.value == "}" and p_depth == 0 and b_depth == 0:
            _check_declaration(rel_path, cur, selector_tokens, at_stack, defined_vars, var_refs, imp_findings)
            return pos + 1
        else:
            cur.append(tok)
            pos += 1
    _check_declaration(rel_path, cur, selector_tokens, at_stack, defined_vars, var_refs, imp_findings)
    return pos


def _parse_rule_list(
    rel_path: str,
    tokens: Sequence[_Tok],
    pos: int,
    at_stack: Tuple[_AtFrame, ...],
    defined_vars: Set[str],
    var_refs: List[_VarRef],
    imp_findings: List[Finding],
    *,
    stop_on_rbrace: bool,
) -> int:
    n = len(tokens)
    while pos < n:
        tok = tokens[pos]
        if tok.kind == "WS" or (tok.kind == "DELIM" and tok.value == ";"):
            pos += 1
            continue
        if stop_on_rbrace and tok.kind == "DELIM" and tok.value == "}":
            return pos + 1
        if tok.kind == "AT":
            at_name = tok.value.lower()
            pos += 1
            prelude_tokens: List[_Tok] = []
            p_depth = 0
            b_depth = 0
            while pos < n:
                t = tokens[pos]
                if t.kind == "FUNCTION" or (t.kind == "DELIM" and t.value == "("):
                    p_depth += 1
                elif t.kind == "DELIM" and t.value == ")":
                    p_depth = max(0, p_depth - 1)
                elif t.kind == "DELIM" and t.value == "[":
                    b_depth += 1
                elif t.kind == "DELIM" and t.value == "]":
                    b_depth = max(0, b_depth - 1)
                elif p_depth == 0 and b_depth == 0 and t.kind == "DELIM" and t.value in (";", "{", "}"):
                    break
                prelude_tokens.append(t)
                pos += 1
            if pos >= n:
                break
            delim = tokens[pos].value
            if delim == ";":
                pos += 1
                continue
            if delim == "}":
                return pos + 1 if stop_on_rbrace else pos
            trimmed_prelude = tuple(_trim_ws(prelude_tokens))
            if at_name == "@property":
                _record_property_at_rule(trimmed_prelude, defined_vars)
            next_stack = (*at_stack, (at_name, trimmed_prelude))
            if at_name in _DECL_AT_RULES:
                pos = _parse_declaration_block(
                    rel_path, tokens, pos + 1, (), next_stack, defined_vars, var_refs, imp_findings
                )
            else:
                pos = _parse_rule_list(
                    rel_path,
                    tokens,
                    pos + 1,
                    next_stack,
                    defined_vars,
                    var_refs,
                    imp_findings,
                    stop_on_rbrace=True,
                )
            continue
        # 普通样式规则：读选择器直到 {
        sel_tokens: List[_Tok] = []
        p_depth = 0
        b_depth = 0
        while pos < n:
            t = tokens[pos]
            if t.kind == "FUNCTION" or (t.kind == "DELIM" and t.value == "("):
                p_depth += 1
            elif t.kind == "DELIM" and t.value == ")":
                p_depth = max(0, p_depth - 1)
            elif t.kind == "DELIM" and t.value == "[":
                b_depth += 1
            elif t.kind == "DELIM" and t.value == "]":
                b_depth = max(0, b_depth - 1)
            elif p_depth == 0 and b_depth == 0 and t.kind == "DELIM" and t.value in ("{", ";", "}"):
                break
            sel_tokens.append(t)
            pos += 1
        if pos >= n:
            break
        delim = tokens[pos].value
        if delim == ";":
            pos += 1
            continue
        if delim == "}":
            return pos + 1 if stop_on_rbrace else pos
        pos = _parse_declaration_block(
            rel_path, tokens, pos + 1, sel_tokens, at_stack, defined_vars, var_refs, imp_findings
        )
    return pos


# --- JS/JSX 受控自定义属性写入提取（复用 tools.over_defense_comments.js_code_tokens） ------------------


_JS_OTHER_SPLIT_RE = re.compile(r"===|!==|==|!=|<=|>=|=>|&&|\|\||\?\?|.")
_JS_DECL_KW = frozenset({"const", "let", "var"})
_JS_CONTROL_KW = frozenset({"if", "while", "for", "with", "switch", "catch"})
_JS_OPEN_TO_CLOSE = {"(": ")", "[": "]", "{": "}"}
_JS_CONT_PREV = frozenset({"=", "?", ":", "&&", "||", "??", "+", "-", "!", "=>", "(", "[", "{"})
_JS_CONT_NEXT = frozenset({"?", ":", "&&", "||", "??", ".", "?."})


def _normalize_js_tokens(tokens: Sequence[JsToken]) -> List[JsToken]:
    out: List[JsToken] = []
    for tok in tokens:
        if tok.kind == "other" and len(tok.value) > 1:
            for part in _JS_OTHER_SPLIT_RE.findall(tok.value):
                out.append(JsToken("other", part, tok.line))
        else:
            out.append(tok)
    return out


def _is_tok(tokens: Sequence[JsToken], idx: int, kind: str, value: str) -> bool:
    return 0 <= idx < len(tokens) and tokens[idx].kind == kind and tokens[idx].value == value


def _matching_js_close(tokens: Sequence[JsToken], open_idx: int) -> int:
    open_val = tokens[open_idx].value
    close_val = _JS_OPEN_TO_CLOSE[open_val]
    depth = 1
    i = open_idx + 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.kind in ("punct", "other"):
            if tok.value == open_val:
                depth += 1
            elif tok.value == close_val:
                depth -= 1
                if depth == 0:
                    return i
        i += 1
    return n


def _lookup_scope(scopes: Sequence[Dict[str, Set[str]]], name: str) -> Set[str]:
    for scope in reversed(scopes):
        if name in scope:
            return scope[name]
    return set()


def _extract_object_custom_props(tokens: Sequence[JsToken], open_idx: int, close_idx: int) -> Tuple[Set[str], Set[str]]:
    """提取对象字面量顶层显式 `--*` 键（含 `['--x']:`）及顶层展开标识符 `...ident`。"""
    props: Set[str] = set()
    spreads: Set[str] = set()
    i = open_idx + 1
    at_entry_start = True
    while i < close_idx:
        tok = tokens[i]
        if at_entry_start:
            if tok.kind == "punct" and tok.value == "...":
                if i + 1 < close_idx and tokens[i + 1].kind == "ident":
                    spreads.add(tokens[i + 1].value)
                    i += 2
                    at_entry_start = False
                    continue
            elif tok.kind == "str" and _CUSTOM_PROP_RE.match(tok.value) and _is_tok(tokens, i + 1, "other", ":"):
                props.add(tok.value)
                i += 2
                at_entry_start = False
                continue
            elif (
                tok.kind == "punct"
                and tok.value == "["
                and i + 3 < close_idx
                and tokens[i + 1].kind == "str"
                and _CUSTOM_PROP_RE.match(tokens[i + 1].value)
                and _is_tok(tokens, i + 2, "punct", "]")
                and _is_tok(tokens, i + 3, "other", ":")
            ):
                props.add(tokens[i + 1].value)
                i += 4
                at_entry_start = False
                continue
            at_entry_start = False
        if tok.kind in ("punct", "other") and tok.value in _JS_OPEN_TO_CLOSE:
            i = _matching_js_close(tokens, i) + 1
            continue
        if tok.kind == "other" and tok.value == ",":
            at_entry_start = True
        i += 1
    return props, spreads


def _extract_style_expr(
    tokens: Sequence[JsToken],
    start: int,
    end: int,
    scopes: Sequence[Dict[str, Set[str]]],
    out: Set[str],
) -> None:
    """解析受控样式对象表达式：直接对象字面量、三元/逻辑分支对象与同文件单跳 `const` 标识符。"""
    while start < end and _is_tok(tokens, start, "punct", "(") and _matching_js_close(tokens, start) == end - 1:
        start += 1
        end -= 1
    if start >= end:
        return
    # 扫描顶层三元 `? ... : ...` 或逻辑 `&&` / `||` / `??`
    q_idx: Optional[int] = None
    colon_idx: Optional[int] = None
    ternary_depth = 0
    logic_idx: Optional[int] = None
    logic_op = ""
    i = start
    while i < end:
        tok = tokens[i]
        if tok.kind in ("punct", "other") and tok.value in _JS_OPEN_TO_CLOSE:
            i = _matching_js_close(tokens, i) + 1
            continue
        if tok.kind == "other":
            if tok.value == "?":
                if q_idx is None:
                    q_idx = i
                else:
                    ternary_depth += 1
            elif tok.value == ":" and q_idx is not None:
                if ternary_depth == 0:
                    colon_idx = i
                    break
                ternary_depth -= 1
            elif q_idx is None and logic_idx is None and tok.value in ("&&", "||", "??"):
                logic_idx = i
                logic_op = tok.value
        i += 1
    if q_idx is not None and colon_idx is not None:
        _extract_style_expr(tokens, q_idx + 1, colon_idx, scopes, out)
        _extract_style_expr(tokens, colon_idx + 1, end, scopes, out)
        return
    if logic_idx is not None:
        if logic_op in ("||", "??"):
            _extract_style_expr(tokens, start, logic_idx, scopes, out)
        _extract_style_expr(tokens, logic_idx + 1, end, scopes, out)
        return
    if (
        tokens[start].kind in ("punct", "other")
        and tokens[start].value == "{"
        and _matching_js_close(tokens, start) == end - 1
    ):
        props, spreads = _extract_object_custom_props(tokens, start, end - 1)
        out.update(props)
        for name in spreads:
            out.update(_lookup_scope(scopes, name))
        return
    if end == start + 1 and tokens[start].kind == "ident":
        out.update(_lookup_scope(scopes, tokens[start].value))


def _scan_decl_rhs_end(tokens: Sequence[JsToken], start: int) -> int:
    n = len(tokens)
    i = start
    prev: Optional[JsToken] = None
    while i < n:
        tok = tokens[i]
        if (
            prev is not None
            and tok.line > prev.line
            and prev.value not in _JS_CONT_PREV
            and tok.value not in _JS_CONT_NEXT
        ):
            return i
        if tok.kind == "other" and tok.value in (";", ","):
            return i
        if tok.kind in ("punct", "other") and tok.value == "}":
            return i
        if tok.kind in ("punct", "other") and tok.value in _JS_OPEN_TO_CLOSE:
            close_idx = _matching_js_close(tokens, i)
            prev = tokens[close_idx] if close_idx < n else tok
            i = close_idx + 1
            continue
        prev = tok
        i += 1
    return n


def _is_empty_js_string_arg(tokens: Sequence[JsToken], start: int, end: int) -> bool:
    """判断 setProperty 第 2 参数是否为确定的空字符串字面量（'' / "" / ``）或空参。"""
    if start >= end:
        return True
    if end == start + 1:
        return tokens[start].kind == "str" and tokens[start].value == ""
    return (
        end == start + 2
        and _is_tok(tokens, start, "other", "`")
        and tokens[start + 1].kind == "tpl_static"
        and tokens[start + 1].value == ""
    )


def _find_top_level_comma(tokens: Sequence[JsToken], start: int, end: int) -> int:
    i = start
    while i < end:
        tok = tokens[i]
        if tok.kind in ("punct", "other") and tok.value in _JS_OPEN_TO_CLOSE:
            i = _matching_js_close(tokens, i) + 1
            continue
        if tok.kind == "other" and tok.value == ",":
            return i
        i += 1
    return end


def _extract_file_js_written_vars(text: str, exact: Set[str]) -> None:
    """从单个 JS/JSX 源码提取三类受控自定义属性写入（.setProperty / JSX style / 非解构 style:）。"""
    if "--" not in text or ("style" not in text and "setProperty" not in text):
        return
    tokens = _normalize_js_tokens(js_code_tokens(text))
    n = len(tokens)
    scopes: List[Dict[str, Set[str]]] = [{}]
    brace_destructuring: List[bool] = [False]
    paren_params: List[bool] = []
    i = 0
    while i < n:
        tok = tokens[i]
        # 形态 1：成员调用 .setProperty('--literal', value[, priority]) / ?.setProperty(...)
        # 排除缺第 2 参数或第 2 参数为确定空串字面量的清理调用。
        if (
            tok.kind == "punct"
            and tok.value in (".", "?.")
            and i + 4 < n
            and tokens[i + 1].kind == "ident"
            and tokens[i + 1].value == "setProperty"
            and _is_tok(tokens, i + 2, "punct", "(")
            and tokens[i + 3].kind == "str"
            and _CUSTOM_PROP_RE.match(tokens[i + 3].value) is not None
            and (tokens[i + 4].value in (",", ")"))
        ):
            close_idx = _matching_js_close(tokens, i + 2)
            if tokens[i + 4].value == ",":
                arg2_end = _find_top_level_comma(tokens, i + 5, close_idx)
                if not _is_empty_js_string_arg(tokens, i + 5, arg2_end):
                    exact.add(tokens[i + 3].value)
            i = close_idx + 1
            continue
        # 形态 2：JSX style={...}
        if tok.kind == "jsx_attr" and tok.value == "style" and i + 1 < n and tokens[i + 1].value == "{":
            close_idx = _matching_js_close(tokens, i + 1)
            _extract_style_expr(tokens, i + 2, close_idx, scopes, exact)
            i = close_idx + 1
            continue
        # 同文件单跳绑定：const/let/var name = <obj_or_ternary_expr>
        if (
            tok.kind == "ident"
            and tok.value in _JS_DECL_KW
            and i + 2 < n
            and tokens[i + 1].kind == "ident"
            and _is_tok(tokens, i + 2, "other", "=")
        ):
            rhs_end = _scan_decl_rhs_end(tokens, i + 3)
            bound_props: Set[str] = set()
            _extract_style_expr(tokens, i + 3, rhs_end, scopes, bound_props)
            if bound_props:
                scopes[-1][tokens[i + 1].value] = bound_props
            else:
                scopes[-1].pop(tokens[i + 1].value, None)
        # 形态 3：非解构对象属性 style: { '--x': ... }
        if (
            not brace_destructuring[-1]
            and tok.kind == "ident"
            and tok.value == "style"
            and _is_tok(tokens, i + 1, "other", ":")
            and i + 2 < n
            and tokens[i + 2].kind in ("punct", "other")
            and tokens[i + 2].value == "{"
        ):
            close_idx = _matching_js_close(tokens, i + 2)
            _extract_style_expr(tokens, i + 2, close_idx + 1, scopes, exact)
            i = close_idx + 1
            continue
        if tok.kind == "punct" and tok.value == "(":
            close_p = _matching_js_close(tokens, i)
            prev_is_ctrl = i > 0 and tokens[i - 1].kind == "ident" and tokens[i - 1].value in _JS_CONTROL_KW
            is_params = close_p + 1 < n and (
                _is_tok(tokens, close_p + 1, "other", "=>")
                or (_is_tok(tokens, close_p + 1, "punct", "{") and not prev_is_ctrl)
            )
            paren_params.append(is_params)
        elif tok.kind == "punct" and tok.value == ")":
            if paren_params:
                paren_params.pop()
        elif tok.kind in ("punct", "other") and tok.value == "{":
            close_b = _matching_js_close(tokens, i)
            in_params = bool(paren_params and paren_params[-1])
            prev_is_decl = i > 0 and tokens[i - 1].kind == "ident" and tokens[i - 1].value in _JS_DECL_KW
            after_is_assign = close_b + 1 < n and _is_tok(tokens, close_b + 1, "other", "=")
            brace_destructuring.append(brace_destructuring[-1] or in_params or prev_is_decl or after_is_assign)
            scopes.append({})
        elif tok.kind in ("punct", "other") and tok.value == "}":
            if len(brace_destructuring) > 1:
                brace_destructuring.pop()
            if len(scopes) > 1:
                scopes.pop()
        i += 1


def _collect_js_written_vars(app_dir: Path) -> Set[str]:
    """收集前端生产 JS/JSX 写入的 CSS 自定义属性字面量。"""
    exact: Set[str] = set()
    for path in sorted(p for p in app_dir.rglob("*") if p.is_file() and p.suffix in (".js", ".jsx")):
        _extract_file_js_written_vars(path.read_text(encoding="utf-8"), exact)
    return exact


# --- 活跃样式清单与主入口 -----------------------------------------------------------------------------


def load_active_style_rel_paths(repo_root: str) -> List[str]:
    """复用 scripts/workbench/build.py 的 styles/index.css 活跃样式表解析清单。"""
    root = Path(os.path.abspath(repo_root))
    styles_dir = root / STYLES_REL_DIR
    imported = active_style_names(styles_dir)
    rel_paths: List[str] = []
    for name in imported:
        style_path = styles_dir / name
        if not style_path.is_file():
            raise ValueError(f"{INDEX_CSS_REL} 引用了不存在的样式文件：{STYLES_REL_DIR}/{name}")
        rel_paths.append(f"{STYLES_REL_DIR}/{name}")
    return rel_paths


def scan(repo_root: str) -> Dict[str, Any]:
    root = os.path.abspath(repo_root)
    style_rels = load_active_style_rel_paths(root)
    defined_vars: Set[str] = set()
    var_refs: List[_VarRef] = []
    findings: List[Finding] = []

    for rel_path in style_rels:
        abs_path = os.path.join(root, rel_path.replace("/", os.sep))
        with open(abs_path, encoding="utf-8") as handle:
            tokens = _tokenize_css(handle.read())
        _parse_rule_list(rel_path, tokens, 0, (), defined_vars, var_refs, findings, stop_on_rbrace=False)

    js_exact_vars = _collect_js_written_vars(Path(root) / APP_REL_DIR)

    for ref in var_refs:
        if ref.has_fallback:
            continue
        if ref.var_name in defined_vars or ref.var_name in js_exact_vars:
            continue
        findings.append(
            Finding(
                rule=RULE_CSS_VAR,
                kind="undefined_css_var",
                path=ref.path,
                line=ref.line,
                symbol=ref.var_name,
                fact=f"声明 {ref.prop} 引用了未定义且无 fallback 的 CSS 变量 {ref.var_name}",
                fix=(
                    f"在共享令牌表（如 00-tokens.css / colors.css / dark.css）或对应宿主表定义 {ref.var_name}，"
                    "或改用已存在的语义变量/提供显式 fallback"
                ),
                forbid="禁止用空壳别名变量、无效占位定义或放宽门禁掩盖悬空变量",
            )
        )

    findings.sort(key=lambda item: (item.path, item.line, item.rule, item.kind, item.symbol))
    by_rule: Dict[str, int] = {RULE_CSS_VAR: 0, RULE_CSS_IMP: 0}
    for item in findings:
        by_rule[item.rule] += 1
    return {
        "rule": RULE_NAME,
        "style_file_count": len(style_rels),
        "defined_var_count": len(defined_vars),
        "js_written_var_count": len(js_exact_vars),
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
        f"[{result['rule']}] 扫描 {result['style_file_count']} 个活跃样式表，命中 {result['total']} 处"
        f"（{RULE_CSS_VAR}: {by_rule[RULE_CSS_VAR]}，{RULE_CSS_IMP}: {by_rule[RULE_CSS_IMP]}）"
    ]
    lines.extend(str(item["message"]) for item in result["findings"])
    return "\n".join(lines)


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="工作台活跃 CSS 纪律处方式静态门禁（CSS-VAR-01 / CSS-IMP-01）")
    parser.add_argument(
        "--root",
        "--repo-root",
        dest="root",
        default=resolve_repo_root(),
        help="仓库根目录，默认本工具所属仓库根。",
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告。")
    parser.add_argument(
        "--quiet-when-clean",
        action="store_true",
        help="零违规时不输出文本摘要（与 --json 互斥时以 --json 为准）。",
    )
    parser.add_argument(
        "--fail-on-new",
        action="store_true",
        help="零基线门禁统一 CLI 兼容参数（命中任意违规即返回退出码 1）。",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        result = scan(args.root)
    except (ValueError, UnicodeDecodeError, OSError) as exc:
        print(f"[css-discipline] 样式清单或源码读取失败，门禁已阻断：{exc}", file=sys.stderr, flush=True)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif not (args.quiet_when_clean and result["total"] == 0):
        print(render_text(result), flush=True)
    return 1 if result["total"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
