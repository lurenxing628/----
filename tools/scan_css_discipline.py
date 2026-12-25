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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, NamedTuple, Optional, Sequence, Set, Tuple

if __name__ == "__main__":  # 按文件路径运行时让仓库根下的 tools 包可导入
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.long_gate_paths import resolve_repo_root
from tools.over_defense_comments import JsToken, js_code_tokens

RULE_NAME = "css_discipline"
RULE_CSS_VAR = "CSS-VAR-01"
RULE_CSS_IMP = "CSS-IMP-01"

APP_REL_DIR = "frontend/workbench/app"
STYLES_REL_DIR = "frontend/workbench/app/styles"
INDEX_CSS_REL = "frontend/workbench/app/styles/index.css"

_INDEX_IMPORT_RE = re.compile(r'@import\s+(?:url\(\s*)?["\'](?:\./)?([^"\')]+)["\']\s*\)?\s*;')
_STYLE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.css\Z")
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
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


# --- JS/JSX 自定义属性真实写入追踪（复用 tools.over_defense_comments.js_code_tokens） ------------------


_JS_OTHER_SPLIT_RE = re.compile(
    r"===|!==|>>>=|<<=|>>=|\*\*=|&&=|\|\|=|\?\?=|>>>|=>|==|!=|<=|>=|<<|>>|\*\*|\+\+|--|&&|\|\||\?\?|[+\-*/%&|^]=|."
)
_JS_DECL_KW = frozenset({"const", "let", "var"})
_JS_ASSIGN_OPS = frozenset({"=", "+=", "-=", "*=", "/=", "%=", "**=", "&&=", "||=", "??="})
_JS_LOGIC_OPS = frozenset({"&&", "||", "??"})
_JS_CMP_OPS = frozenset(
    {"===", "!==", "==", "!=", "<=", ">=", ">", "-", "*", "/", "%", "**", "<<", ">>", ">>>", "&", "|", "^"}
)
_JS_CONT_PREV = _JS_ASSIGN_OPS | _JS_LOGIC_OPS | frozenset({"+", "-", "?", ":", "=>", "!", ",", "<"})
_JS_CONT_NEXT = _JS_LOGIC_OPS | frozenset({"?", ":", "+", "===", "!==", "==", "!=", "<=", ">=", "=>"})
_JS_CLOSE_TO_OPEN = {")": "(", "]": "[", "}": "{"}
_JS_EXPR_PREFIX_KW = frozenset({"return", "throw", "new", "typeof", "void", "await", "yield"})
_JS_PRIMITIVE_DEFINED_KW = frozenset({"null", "true", "false"})

_FLOW_NORMAL = "normal"
_FLOW_RETURN = "return"
_FLOW_THROW = "throw"
_FLOW_BREAK = "break"
_FLOW_CONTINUE = "continue"

_MAX_SYNTH_STR_LEN = 64
_MAX_SNAP_DEPTH = 3


def _combine_exits(left: str, right: str) -> str:
    """合并两条均确定退出的分支状态；保留可被外层循环消费的 break/continue。"""
    if left == _FLOW_BREAK or right == _FLOW_BREAK:
        return _FLOW_BREAK
    if left == _FLOW_CONTINUE or right == _FLOW_CONTINUE:
        return _FLOW_CONTINUE
    return left if left == right else _FLOW_RETURN


@dataclass(frozen=True)
class _JsNode:
    kind: str
    value: str
    line: int
    children: Tuple[_JsNode, ...] = ()
    raw_kind: str = ""

    def is_group(self, ch: str) -> bool:
        return self.kind == "group" and self.value == ch

    def is_op(self, op: str) -> bool:
        return self.kind == "other" and self.value == op

    def is_member(self) -> bool:
        return self.kind == "punct" and self.value in (".", "?.")


def _static_prop_prefix(val: str) -> Optional[str]:
    return val if val.startswith("--") and len(val) > 2 and _CUSTOM_PROP_RE.match(val) is not None else None


def _collect_js_literals(nodes: Sequence[_JsNode]) -> FrozenSet[str]:
    """收集源码中静态出现的字符串字面量，供有限不动点快照完整保留长字面量。"""
    out: Set[str] = set()
    stack: List[Sequence[_JsNode]] = [nodes]
    while stack:
        seq = stack.pop()
        for node in seq:
            if node.kind in ("str", "tpl_static", "tpl_head"):
                out.add(node.value)
            if node.children:
                stack.append(node.children)
    return frozenset(out)


def _group_js_tokens(tokens: Sequence[JsToken]) -> Tuple[_JsNode, ...]:
    """将共享词法流按 () / [] / {} 一次分组，并拆分粘连运算符。"""
    stack: List[Tuple[str, int, str, List[_JsNode]]] = [("", 0, "", [])]
    for tok in tokens:
        if tok.kind in ("punct", "other") and tok.value in ("(", "[", "{"):
            stack.append((tok.value, tok.line, tok.kind, []))
        elif tok.kind in ("punct", "other") and tok.value in _JS_CLOSE_TO_OPEN:
            wanted = _JS_CLOSE_TO_OPEN[tok.value]
            hit = next((i for i in range(len(stack) - 1, 0, -1) if stack[i][0] == wanted), None)
            while hit is not None and len(stack) > hit:
                ch, ln, rk, items = stack.pop()
                stack[-1][3].append(_JsNode("group", ch, ln, tuple(items), rk))
        elif tok.kind == "other" and len(tok.value) > 1 and not tok.value[0].isdigit() and tok.value[0] != ".":
            stack[-1][3].extend(_JsNode("other", p, tok.line) for p in _JS_OTHER_SPLIT_RE.findall(tok.value))
        else:
            stack[-1][3].append(_JsNode(tok.kind, tok.value, tok.line))
    while len(stack) > 1:
        ch, ln, rk, items = stack.pop()
        stack[-1][3].append(_JsNode("group", ch, ln, tuple(items), rk))
    return tuple(stack[0][3])


def _split_where(nodes: Sequence[_JsNode], pred: Callable[[int, _JsNode], bool]) -> List[List[_JsNode]]:
    parts: List[List[_JsNode]] = []
    start = 0
    for idx, node in enumerate(nodes):
        if pred(idx, node):
            parts.append(list(nodes[start:idx]))
            start = idx + 1
    parts.append(list(nodes[start:]))
    return parts


def _split_commas(nodes: Sequence[_JsNode]) -> List[List[_JsNode]]:
    return _split_where(nodes, lambda _i, n: n.is_op(","))


@dataclass(frozen=True)
class _Key:
    strings: FrozenSet[str] = frozenset()
    prefixes: FrozenSet[str] = frozenset()
    unknown_str: bool = False
    obj_exact: FrozenSet[str] = frozenset()
    obj_prefixes: FrozenSet[str] = frozenset()
    elem: Optional[_Key] = None
    first: Optional[_Key] = None
    funcs: Tuple[_JsFunction, ...] = ()
    props: Tuple[Tuple[str, _Key], ...] = ()
    has_unknown_props: bool = True
    may_be_undefined: bool = False

    def is_pure_undefined(self) -> bool:
        return (
            self.may_be_undefined
            and not self.has_unknown_props
            and not self.strings
            and not self.prefixes
            and not self.unknown_str
            and not self.obj_exact
            and not self.obj_prefixes
            and self.elem is None
            and self.first is None
            and not self.funcs
            and not self.props
        )

    def without_undefined(self) -> _Key:
        if not self.may_be_undefined:
            return self
        return _Key(
            strings=self.strings,
            prefixes=self.prefixes,
            unknown_str=self.unknown_str,
            obj_exact=self.obj_exact,
            obj_prefixes=self.obj_prefixes,
            elem=self.elem,
            first=self.first,
            funcs=self.funcs,
            props=self.props,
            has_unknown_props=self.has_unknown_props,
            may_be_undefined=False,
        )

    def prop(self, name: str) -> _Key:
        for prop_name, prop_val in self.props:
            if prop_name == name:
                return prop_val
        return _EMPTY_KEY if self.has_unknown_props else _UNDEFINED_KEY

    def with_prop(self, name: str, value: _Key) -> _Key:
        prop_map = dict(self.props)
        prop_map[name] = value
        obj_exact = set(self.obj_exact)
        if _CUSTOM_PROP_RE.match(name) is not None:
            obj_exact.add(name)
        return _Key(
            strings=self.strings,
            prefixes=self.prefixes,
            unknown_str=self.unknown_str,
            obj_exact=frozenset(obj_exact),
            obj_prefixes=self.obj_prefixes,
            elem=self.elem,
            first=self.first,
            funcs=self.funcs,
            props=tuple(sorted(prop_map.items())),
            has_unknown_props=self.has_unknown_props,
            may_be_undefined=self.may_be_undefined,
        )

    def merge(self, other: _Key) -> _Key:
        if self is other:
            return self
        self_pure_undef = self.is_pure_undefined()
        other_pure_undef = other.is_pure_undefined()
        one_unknown = (bool(self.strings) and not other.strings and not other.prefixes and not other_pure_undef) or (
            bool(other.strings) and not self.strings and not self.prefixes and not self_pure_undef
        )
        seen = {id(fn) for fn in self.funcs}
        merged_props: Tuple[Tuple[str, _Key], ...]
        if self.props or other.props:
            self_map = dict(self.props)
            other_map = dict(other.props)
            items: List[Tuple[str, _Key]] = []
            for key in sorted(set(self_map) | set(other_map)):
                left_v = self_map[key] if key in self_map else self.prop(key)
                right_v = other_map[key] if key in other_map else other.prop(key)
                items.append((key, left_v.merge(right_v)))
            merged_props = tuple(items)
        else:
            merged_props = ()
        return _Key(
            strings=self.strings | other.strings,
            prefixes=self.prefixes | other.prefixes,
            unknown_str=self.unknown_str or other.unknown_str or one_unknown,
            obj_exact=self.obj_exact | other.obj_exact,
            obj_prefixes=self.obj_prefixes | other.obj_prefixes,
            elem=self.elem.merge(other.elem) if self.elem and other.elem else (self.elem or other.elem),
            first=self.first.merge(other.first) if self.first and other.first else (self.first or other.first),
            funcs=self.funcs + tuple(fn for fn in other.funcs if id(fn) not in seen),
            props=merged_props,
            has_unknown_props=self.has_unknown_props or other.has_unknown_props,
            may_be_undefined=self.may_be_undefined or other.may_be_undefined,
        )


_EMPTY_KEY = _Key()
_UNDEFINED_KEY = _Key(has_unknown_props=False, may_be_undefined=True)
_DEFINED_KEY = _Key(has_unknown_props=False)


def _merge_keys(values: Sequence[_Key]) -> _Key:
    acc = values[0] if values else _EMPTY_KEY
    for item in values[1:]:
        acc = acc.merge(item)
    return acc


def _assign_obj(base: _Key, patch: _Key) -> _Key:
    """按后覆盖前语义合并对象属性（供对象展开 {...a, ...b} 与 Object.assign 共用）。"""
    prop_map = dict(base.props)
    if patch.has_unknown_props:
        patch_keys = {k for k, _ in patch.props}
        for k in list(prop_map):
            if k not in patch_keys:
                prop_map[k] = prop_map[k].merge(_EMPTY_KEY)
    for k, v in patch.props:
        if v.is_pure_undefined() or not v.may_be_undefined or k not in prop_map:
            prop_map[k] = v
        else:
            prop_map[k] = prop_map[k].merge(v.without_undefined())
    return _Key(
        obj_exact=base.obj_exact | patch.obj_exact,
        obj_prefixes=base.obj_prefixes | patch.obj_prefixes,
        props=tuple(sorted(prop_map.items())),
        has_unknown_props=base.has_unknown_props or patch.has_unknown_props,
    )


def _concat_keys(left: _Key, right: _Key) -> _Key:
    prefixes, strings, unknown = set(left.prefixes), set(), left.unknown_str
    if left.strings:
        if right.strings and not right.unknown_str and len(left.strings) * len(right.strings) <= 64:
            strings = {a + b for a in left.strings for b in right.strings}
        else:
            prefixes.update(p for a in left.strings for p in (_static_prop_prefix(a),) if p is not None)
            unknown = True
    return _Key(strings=frozenset(strings), prefixes=frozenset(prefixes), unknown_str=unknown, has_unknown_props=False)


class _Scope:
    __slots__ = ("parent", "is_function", "bindings")

    def __init__(self, parent: Optional[_Scope] = None, *, is_function: bool = False) -> None:
        self.parent, self.is_function, self.bindings = parent, is_function, {}

    def _fn_scope(self) -> _Scope:
        cur: _Scope = self
        while not cur.is_function and cur.parent is not None:
            cur = cur.parent
        return cur

    def declare(self, name: str, value: _Key, *, is_var: bool = False) -> None:
        (self._fn_scope() if is_var else self).bindings[name] = value

    def assign(self, name: str, value: _Key) -> None:
        cur: Optional[_Scope] = self
        while cur is not None:
            if name in cur.bindings:
                cur.bindings[name] = value
                return
            cur = cur.parent
        self._fn_scope().bindings[name] = value

    def lookup_optional(self, name: str) -> Optional[_Key]:
        cur: Optional[_Scope] = self
        while cur is not None:
            if name in cur.bindings:
                return cur.bindings[name]
            cur = cur.parent
        return None

    def lookup(self, name: str) -> _Key:
        found = self.lookup_optional(name)
        return found if found is not None else _EMPTY_KEY

    def chain(self) -> List[_Scope]:
        out: List[_Scope] = []
        cur: Optional[_Scope] = self
        while cur is not None:
            out.append(cur)
            cur = cur.parent
        return out


_ChainSnap = List[Dict[str, _Key]]


def _snapshot_chain(chain: Sequence[_Scope]) -> _ChainSnap:
    return [dict(scope.bindings) for scope in chain]


def _restore_chain(chain: Sequence[_Scope], snap: _ChainSnap) -> None:
    for scope, bindings in zip(chain, snap):
        scope.bindings = dict(bindings)


def _merge_snaps(snaps: Sequence[_ChainSnap]) -> _ChainSnap:
    if len(snaps) == 1:
        return [dict(bindings) for bindings in snaps[0]]
    merged: _ChainSnap = []
    for level_maps in zip(*snaps):
        keys: Set[str] = set()
        for mapping in level_maps:
            keys.update(mapping.keys())
        level_out: Dict[str, _Key] = {}
        for key in keys:
            present = [mapping[key] for mapping in level_maps if key in mapping]
            level_out[key] = _merge_keys(present)
        merged.append(level_out)
    return merged


def _merge_into_chain(chain: Sequence[_Scope], snaps: Sequence[_ChainSnap]) -> None:
    _restore_chain(chain, _merge_snaps(snaps))


def _snap_str_set(values: FrozenSet[str], literals: FrozenSet[str]) -> Tuple[Tuple[str, ...], bool]:
    kept: List[str] = []
    widened = False
    for text in values:
        if text in literals or len(text) <= _MAX_SYNTH_STR_LEN:
            kept.append(text)
        else:
            widened = True
    kept.sort()
    return tuple(kept), widened


def _snap_key(
    key: _Key,
    literals: FrozenSet[str],
    depth: int,
    found_fns: List[_JsFunction],
) -> Any:
    if depth >= _MAX_SNAP_DEPTH:
        return ("...",)
    strings, s_wide = _snap_str_set(key.strings, literals)
    prefixes, p_wide = _snap_str_set(key.prefixes, literals)
    obj_exact, oe_wide = _snap_str_set(key.obj_exact, literals)
    obj_prefixes, op_wide = _snap_str_set(key.obj_prefixes, literals)
    unknown_str = key.unknown_str or s_wide or p_wide
    has_unknown_props = key.has_unknown_props or oe_wide or op_wide
    prop_snaps: List[Tuple[str, Any]] = []
    for prop_name, prop_val in key.props:
        if prop_name in literals or len(prop_name) <= _MAX_SYNTH_STR_LEN:
            prop_snaps.append((prop_name, _snap_key(prop_val, literals, depth + 1, found_fns)))
        else:
            has_unknown_props = True
    elem_snap = _snap_key(key.elem, literals, depth + 1, found_fns) if key.elem is not None else None
    first_snap = _snap_key(key.first, literals, depth + 1, found_fns) if key.first is not None else None
    func_sites = tuple(sorted({fn.site for fn in key.funcs}))
    found_fns.extend(key.funcs)
    return (
        strings,
        prefixes,
        unknown_str,
        obj_exact,
        obj_prefixes,
        elem_snap,
        first_snap,
        func_sites,
        tuple(prop_snaps),
        has_unknown_props,
        key.may_be_undefined,
    )


def _snap_scope(
    scope: _Scope,
    literals: FrozenSet[str],
    found_fns: List[_JsFunction],
) -> Tuple[Tuple[str, Any], ...]:
    effective: Dict[str, _Key] = {}
    cur: Optional[_Scope] = scope
    while cur is not None:
        for name, val in cur.bindings.items():
            if name not in effective:
                effective[name] = val
        cur = cur.parent
    return tuple((name, _snap_key(effective[name], literals, 0, found_fns)) for name in sorted(effective))


@dataclass
class _JsFunction:
    site: int
    env: _Scope
    params: Tuple[_JsNode, ...]
    body: Tuple[_JsNode, ...]
    is_block: bool
    called: bool = False

    def snapshot(self, literals: FrozenSet[str]) -> Tuple[Any, ...]:
        """提取捕获环境的有限抽象快照（工作列表按作用域身份去环，绝不暴露动态对象身份）。"""
        found_fns: List[_JsFunction] = []
        direct = _snap_scope(self.env, literals, found_fns)
        seen_scopes: Set[int] = {id(self.env)}
        queue: List[_Scope] = []
        for sub in found_fns:
            sid = id(sub.env)
            if sid not in seen_scopes:
                seen_scopes.add(sid)
                queue.append(sub.env)
        indirect: Set[Tuple[Tuple[str, Any], ...]] = set()
        idx = 0
        while idx < len(queue):
            cur_scope = queue[idx]
            idx += 1
            sub_fns: List[_JsFunction] = []
            indirect.add(_snap_scope(cur_scope, literals, sub_fns))
            for sub in sub_fns:
                sid = id(sub.env)
                if sid not in seen_scopes:
                    seen_scopes.add(sid)
                    queue.append(sub.env)
        return direct, frozenset(indirect)


class _JsWrites:
    """单一词法作用域绑定求值器：追踪表达式、函数调用与三类 CSS 自定义属性写入出口。"""

    def __init__(self, exact: Set[str], prefixes: Set[str]) -> None:
        self.exact, self.prefixes = exact, prefixes
        self._active_calls: Set[int] = set()
        self._pending_fns: List[_JsFunction] = []
        self._break_snaps: List[Tuple[List[_Scope], List[_ChainSnap]]] = []

    def run(self, nodes: Sequence[_JsNode]) -> None:
        literals = _collect_js_literals(nodes)
        self._exec_stmts(nodes, _Scope(is_function=True), None)
        analyzed: Set[Tuple[int, Tuple[Any, ...]]] = set()
        idx = 0
        while idx < len(self._pending_fns):
            fn = self._pending_fns[idx]
            idx += 1
            if fn.called:
                continue
            state = (fn.site, fn.snapshot(literals))
            if state not in analyzed:
                analyzed.add(state)
                self._call_fn(fn, None)

    def _reg_fn(
        self, site: int, env: _Scope, params: Tuple[_JsNode, ...], body: Tuple[_JsNode, ...], is_block: bool
    ) -> _JsFunction:
        fn = _JsFunction(site, env, params, body, is_block)
        self._pending_fns.append(fn)
        return fn

    def _call_fn(self, fn: _JsFunction, args: Optional[Sequence[_Key]]) -> _Key:
        fn.called = True
        if fn.site in self._active_calls:
            return _EMPTY_KEY
        self._active_calls.add(fn.site)
        saved_breaks = self._break_snaps
        self._break_snaps = []
        try:
            call_scope = _Scope(parent=fn.env, is_function=True)
            if args is None:
                self._bind_list(fn.params, lambda _i, _rest: _EMPTY_KEY, call_scope)
            else:
                self._bind_list(
                    fn.params,
                    lambda i, rest: (
                        _Key(
                            elem=_merge_keys(args[i:]) if args[i:] else None,
                            first=args[i] if i < len(args) else None,
                            has_unknown_props=False,
                        )
                        if rest
                        else (args[i] if i < len(args) else _UNDEFINED_KEY)
                    ),
                    call_scope,
                )
            if not fn.is_block:
                return self._eval_expr(fn.body, call_scope)
            returns: List[_Key] = []
            exit_kind = self._exec_stmts(fn.body, call_scope, returns)
            if exit_kind == _FLOW_NORMAL:
                returns.append(_UNDEFINED_KEY)
            return _merge_keys(returns) if returns else _EMPTY_KEY
        finally:
            self._break_snaps = saved_breaks
            self._active_calls.discard(fn.site)

    def _resolve_default(self, val: _Key, default_nodes: Optional[Sequence[_JsNode]], scope: _Scope) -> _Key:
        """统一默认值规则：仅在确定缺失或显式 undefined 时求值默认表达式，未知对象不造假默认。"""
        if default_nodes is None or not val.may_be_undefined:
            return val
        default_v = self._eval_expr(default_nodes, scope)
        if val.is_pure_undefined():
            return default_v
        return val.without_undefined().merge(default_v)

    def _bind_list(
        self,
        nodes: Sequence[_JsNode],
        val_at: Callable[[int, bool], _Key],
        scope: _Scope,
        *,
        assign: bool = False,
        is_var: bool = False,
    ) -> None:
        for idx, seg in enumerate(_split_commas(nodes)):
            if not seg:
                continue
            is_rest = seg[0].kind == "punct" and seg[0].value == "..."
            pos = 1 if is_rest else 0
            if pos >= len(seg):
                continue
            default_nodes = seg[pos + 2 :] if pos + 2 <= len(seg) and seg[pos + 1].is_op("=") else None
            val = val_at(idx, is_rest)
            bound = self._resolve_default(val, default_nodes, scope)
            self._bind_pattern(seg[pos], bound, scope, assign=assign, is_var=is_var)

    def _bind_pattern(
        self, node: _JsNode, value: _Key, scope: _Scope, *, assign: bool = False, is_var: bool = False
    ) -> None:
        """统一处理声明解构、形参解构、for-of/in 绑定与赋值解构；绝不将其当作样式对象字面量。"""
        if node.kind == "ident":
            scope.assign(node.value, value) if assign else scope.declare(node.value, value, is_var=is_var)
        elif node.is_group("(") and len(node.children) == 1:
            self._bind_pattern(node.children[0], value, scope, assign=assign, is_var=is_var)
        elif node.is_group("["):
            known_empty = not value.has_unknown_props and value.first is None and value.elem is None
            first_v = (
                value.first
                if value.first is not None
                else (value.elem if value.elem is not None else (_UNDEFINED_KEY if known_empty else _EMPTY_KEY))
            )
            other_v = _UNDEFINED_KEY if known_empty else _EMPTY_KEY
            self._bind_list(
                node.children,
                lambda i, rest: value if rest else (first_v if i == 0 else other_v),
                scope,
                assign=assign,
                is_var=is_var,
            )
        elif node.is_group("{"):
            consumed: Set[str] = set()
            for seg in _split_commas(node.children):
                if not seg:
                    continue
                if seg[0].kind == "punct" and seg[0].value == "...":
                    if len(seg) >= 2:
                        rest_props = tuple((k, v) for k, v in value.props if k not in consumed)
                        rest_val = _Key(
                            props=rest_props,
                            has_unknown_props=value.has_unknown_props,
                            obj_exact=frozenset(k for k in value.obj_exact if k not in consumed),
                            obj_prefixes=value.obj_prefixes,
                        )
                        self._bind_pattern(seg[1], rest_val, scope, assign=assign, is_var=is_var)
                    continue
                if seg[0].is_group("["):
                    kv = self._eval_expr(seg[0].children, scope)
                    if kv.strings and not kv.unknown_str:
                        prop_val = _merge_keys([value.prop(k) for k in sorted(kv.strings)])
                        if len(kv.strings) == 1:
                            consumed.add(next(iter(kv.strings)))
                    else:
                        prop_val = _EMPTY_KEY
                elif seg[0].kind in ("ident", "str", "other"):
                    consumed.add(seg[0].value)
                    prop_val = value.prop(seg[0].value)
                else:
                    continue
                target, eq_pos = (seg[2], 3) if len(seg) >= 3 and seg[1].is_op(":") else (seg[0], 1)
                default_nodes = seg[eq_pos + 1 :] if eq_pos < len(seg) and seg[eq_pos].is_op("=") else None
                bound = self._resolve_default(prop_val, default_nodes, scope)
                self._bind_pattern(target, bound, scope, assign=assign, is_var=is_var)

    def _scan_expr_end(self, nodes: Sequence[_JsNode], start: int, *, stop_on_comma: bool) -> int:
        pos, limit = start, len(nodes)
        while pos < limit:
            node = nodes[pos]
            if node.is_op(";") or (stop_on_comma and node.is_op(",")):
                return pos
            if pos > start and node.kind == "ident" and node.value in ("else", "catch", "finally"):
                return pos
            if pos > start and node.line > nodes[pos - 1].line:
                prev = nodes[pos - 1]
                prev_cont = (
                    (prev.kind == "other" and prev.value in _JS_CONT_PREV)
                    or prev.is_member()
                    or prev.kind == "jsx_attr"
                    or (prev.kind == "punct" and prev.value == "...")
                    or (prev.kind == "ident" and prev.value in ("typeof", "await", "new", "void", "delete", "in", "of"))
                )
                cur_cont = (
                    node.is_member()
                    or (node.kind == "other" and node.value in _JS_CONT_NEXT)
                    or node.kind == "jsx_attr"
                    or (node.is_group("{") and node.raw_kind == "other")
                )
                if not prev_cont and not cur_cont:
                    return pos
            pos += 1
        return limit

    def _match_fn(
        self, nodes: Sequence[_JsNode], pos: int, *, require_name: bool
    ) -> Optional[Tuple[Optional[str], int, Tuple[_JsNode, ...], Tuple[_JsNode, ...], int]]:
        limit = len(nodes)
        cur = (
            pos + 1
            if pos + 1 < limit
            and nodes[pos].kind == "ident"
            and nodes[pos].value == "async"
            and nodes[pos + 1].line == nodes[pos].line
            else pos
        )
        if cur >= limit or not (nodes[cur].kind == "ident" and nodes[cur].value == "function"):
            return None
        site = id(nodes[cur])
        cur += 2 if cur + 1 < limit and nodes[cur + 1].is_op("*") else 1
        name = nodes[cur].value if cur < limit and nodes[cur].kind == "ident" else None
        cur += int(name is not None)
        if (require_name and name is None) or cur + 1 >= limit:
            return None
        if nodes[cur].is_group("(") and nodes[cur + 1].is_group("{"):
            return name, site, nodes[cur].children, nodes[cur + 1].children, cur + 2
        return None

    def _hoist_functions(self, nodes: Sequence[_JsNode], scope: _Scope) -> Dict[int, int]:
        """在当前块/函数作用域预提升函数声明（含同行 async function），ESM 块级声明不泄漏外层。"""
        hoisted: Dict[int, int] = {}
        for idx, node in enumerate(nodes):
            if node.kind != "ident" or node.value != "function":
                continue
            prev = nodes[idx - 1] if idx > 0 else None
            decl_pos = (
                idx - 1
                if prev is not None and prev.kind == "ident" and prev.value == "async" and prev.line == node.line
                else idx
            )
            before_decl = nodes[decl_pos - 1] if decl_pos > 0 else None
            if before_decl is not None and (
                (before_decl.kind == "other" and before_decl.value in _JS_CONT_PREV)
                or before_decl.is_member()
                or (before_decl.kind == "ident" and before_decl.value in _JS_EXPR_PREFIX_KW)
            ):
                continue
            matched = self._match_fn(nodes, decl_pos, require_name=True)
            if matched is not None and matched[0] is not None:
                fn = self._reg_fn(matched[1], scope, matched[2], matched[3], True)
                scope.declare(matched[0], _Key(funcs=(fn,), has_unknown_props=False))
                hoisted[decl_pos] = matched[4]
        return hoisted

    def _exec_stmts(self, nodes: Sequence[_JsNode], scope: _Scope, returns: Optional[List[_Key]]) -> str:
        hoisted = self._hoist_functions(nodes, scope)
        pos = 0
        while pos < len(nodes):
            pos, exit_kind = self._exec_stmt(nodes, pos, scope, returns, hoisted)
            if exit_kind != _FLOW_NORMAL:
                return exit_kind
        return _FLOW_NORMAL

    def _exec_stmt(
        self, nodes: Sequence[_JsNode], pos: int, scope: _Scope, returns: Optional[List[_Key]], hoisted: Dict[int, int]
    ) -> Tuple[int, str]:
        limit = len(nodes)
        while pos < limit and nodes[pos].is_op(";"):
            pos += 1
        if pos >= limit:
            return limit, _FLOW_NORMAL
        if pos in hoisted:
            return hoisted[pos], _FLOW_NORMAL
        node = nodes[pos]
        if node.is_group("{") and node.raw_kind == "punct":
            return pos + 1, self._exec_stmts(node.children, _Scope(parent=scope), returns)
        if node.kind == "ident":
            kw = node.value
            if kw == "export" and pos + 1 < limit and nodes[pos + 1].is_group("{"):
                cur = pos + 2
                if (
                    cur + 1 < limit
                    and nodes[cur].kind == "ident"
                    and nodes[cur].value == "from"
                    and nodes[cur + 1].kind == "str"
                ):
                    cur += 2
                return (cur + 1 if cur < limit and nodes[cur].is_op(";") else cur), _FLOW_NORMAL
            if (kw == "import" and (pos + 1 >= limit or not nodes[pos + 1].is_group("("))) or (
                kw == "export" and pos + 1 < limit and nodes[pos + 1].is_op("*")
            ):
                cur = pos + 1
                while cur < limit and not nodes[cur].is_op(";"):
                    if nodes[cur].kind == "str":
                        return (cur + 2 if cur + 1 < limit and nodes[cur + 1].is_op(";") else cur + 1), _FLOW_NORMAL
                    cur += 1
                return min(cur + 1, limit), _FLOW_NORMAL
            if kw == "case" or (kw == "default" and pos + 1 < limit and nodes[pos + 1].is_op(":")):
                return next((i + 1 for i in range(pos + 1, limit) if nodes[i].is_op(":")), limit), _FLOW_NORMAL
            if kw in ("export", "default"):
                return pos + 1, _FLOW_NORMAL
            if kw in ("break", "continue"):
                nxt = pos + 1
                if nxt < limit and nodes[nxt].kind == "ident" and nodes[nxt].line == node.line:
                    nxt += 1
                if nxt < limit and nodes[nxt].is_op(";"):
                    nxt += 1
                if kw == "break" and self._break_snaps:
                    brk_chain, brk_list = self._break_snaps[-1]
                    brk_list.append(_snapshot_chain(brk_chain))
                return nxt, (_FLOW_BREAK if kw == "break" else _FLOW_CONTINUE)
            if kw == "try":
                return self._exec_try(nodes, pos, scope, returns, hoisted)
            if kw == "catch":
                cur, c_scope = pos + 1, _Scope(parent=scope)
                if cur < limit and nodes[cur].is_group("("):
                    self._bind_list(nodes[cur].children, lambda _i, _r: _EMPTY_KEY, c_scope)
                    cur += 1
                if cur < limit and nodes[cur].is_group("{"):
                    return cur + 1, self._exec_stmts(nodes[cur].children, c_scope, returns)
                return cur, _FLOW_NORMAL
            if kw == "finally":
                return pos + 1, _FLOW_NORMAL
            matched_fn = self._match_fn(nodes, pos, require_name=True)
            if matched_fn is not None and matched_fn[0] is not None:
                fn = self._reg_fn(matched_fn[1], scope, matched_fn[2], matched_fn[3], True)
                scope.declare(matched_fn[0], _Key(funcs=(fn,), has_unknown_props=False))
                return matched_fn[4], _FLOW_NORMAL
            if kw in _JS_DECL_KW:
                return self._exec_decl(nodes, pos, scope), _FLOW_NORMAL
            if kw in ("return", "throw"):
                nxt = pos + 1
                if nxt < limit and (kw == "throw" or nodes[nxt].line == node.line) and not nodes[nxt].is_op(";"):
                    end = self._scan_expr_end(nodes, nxt, stop_on_comma=False)
                    val = self._eval_expr(nodes[nxt:end], scope)
                    if kw == "return" and returns is not None:
                        returns.append(val)
                    end_pos = end + 1 if end < limit and nodes[end].is_op(";") else end
                    return end_pos, (_FLOW_RETURN if kw == "return" else _FLOW_THROW)
                if kw == "return" and returns is not None:
                    returns.append(_UNDEFINED_KEY)
                end_pos = nxt + 1 if nxt < limit and nodes[nxt].is_op(";") else nxt
                return end_pos, (_FLOW_RETURN if kw == "return" else _FLOW_THROW)
            if kw == "if" and pos + 1 < limit and nodes[pos + 1].is_group("("):
                return self._exec_if(nodes, pos, scope, returns, hoisted)
            if kw == "for" and pos + 1 < limit and nodes[pos + 1].is_group("("):
                return self._exec_for(nodes, pos, scope, returns, hoisted)
            if kw == "while" and pos + 1 < limit and nodes[pos + 1].is_group("("):
                return self._exec_while(nodes, pos, scope, returns, hoisted)
            if kw == "do":
                return self._exec_do(nodes, pos, scope, returns, hoisted)
            if kw == "switch" and pos + 1 < limit and nodes[pos + 1].is_group("("):
                return self._exec_switch(nodes, pos, scope, returns)
            if kw == "class":
                cur = next((i for i in range(pos + 1, limit) if nodes[i].is_group("{")), limit)
                if cur < limit:
                    body = nodes[cur].children
                    for i in range(len(body) - 1):
                        if body[i].is_group("(") and body[i + 1].is_group("{"):
                            self._reg_fn(id(body[i + 1]), scope, body[i].children, body[i + 1].children, True)
                    return cur + 1, _FLOW_NORMAL
                return limit, _FLOW_NORMAL
        end = self._scan_expr_end(nodes, pos, stop_on_comma=False)
        if end == pos:
            return pos + 1, _FLOW_NORMAL
        self._eval_expr(nodes[pos:end], scope)
        return (end + 1 if end < limit and nodes[end].is_op(";") else end), _FLOW_NORMAL

    def _exec_decl(self, nodes: Sequence[_JsNode], pos: int, scope: _Scope) -> int:
        is_var, cur, limit = nodes[pos].value == "var", pos + 1, len(nodes)
        while cur < limit and (nodes[cur].kind == "ident" or nodes[cur].is_group("{") or nodes[cur].is_group("[")):
            target, cur = nodes[cur], cur + 1
            if cur < limit and nodes[cur].is_op("="):
                rhs_end = self._scan_expr_end(nodes, cur + 1, stop_on_comma=True)
                self._bind_pattern(target, self._eval_expr(nodes[cur + 1 : rhs_end], scope), scope, is_var=is_var)
                cur = rhs_end
            else:
                self._bind_pattern(target, _UNDEFINED_KEY, scope, is_var=is_var)
            if cur < limit and nodes[cur].is_op(","):
                cur += 1
                continue
            break
        return cur + 1 if cur < limit and nodes[cur].is_op(";") else cur

    def _exec_if(
        self, nodes: Sequence[_JsNode], pos: int, scope: _Scope, returns: Optional[List[_Key]], hoisted: Dict[int, int]
    ) -> Tuple[int, str]:
        self._eval_expr(nodes[pos + 1].children, scope)
        chain = scope.chain()
        before = _snapshot_chain(chain)
        after_then, then_exit = self._exec_stmt(nodes, pos + 2, scope, returns, hoisted)
        then_snap = _snapshot_chain(chain)
        if after_then < len(nodes) and nodes[after_then].kind == "ident" and nodes[after_then].value == "else":
            _restore_chain(chain, before)
            end_pos, else_exit = self._exec_stmt(nodes, after_then + 1, scope, returns, hoisted)
            else_snap = _snapshot_chain(chain)
        else:
            end_pos, else_exit, else_snap = after_then, _FLOW_NORMAL, before
        then_live = then_exit == _FLOW_NORMAL
        else_live = else_exit == _FLOW_NORMAL
        if then_live and else_live:
            _merge_into_chain(chain, (then_snap, else_snap))
            return end_pos, _FLOW_NORMAL
        if then_live:
            _restore_chain(chain, then_snap)
            return end_pos, _FLOW_NORMAL
        if else_live:
            _restore_chain(chain, else_snap)
            return end_pos, _FLOW_NORMAL
        _merge_into_chain(chain, (then_snap, else_snap))
        return end_pos, _combine_exits(then_exit, else_exit)

    def _exec_for(
        self, nodes: Sequence[_JsNode], pos: int, scope: _Scope, returns: Optional[List[_Key]], hoisted: Dict[int, int]
    ) -> Tuple[int, str]:
        header, loop_scope = nodes[pos + 1].children, _Scope(parent=scope)
        chain = scope.chain()
        before = _snapshot_chain(chain)
        of_in = next((i for i, n in enumerate(header) if n.kind == "ident" and n.value in ("of", "in")), None)
        if of_in is not None:
            lhs, rhs_v = header[:of_in], self._eval_expr(header[of_in + 1 :], scope)
            has_kw = bool(lhs and lhs[0].kind == "ident" and lhs[0].value in _JS_DECL_KW)
            if len(lhs) > int(has_kw):
                iter_v = (
                    (rhs_v.elem or _EMPTY_KEY)
                    if header[of_in].value == "of"
                    else _Key(strings=rhs_v.obj_exact, prefixes=rhs_v.obj_prefixes, has_unknown_props=False)
                )
                self._bind_pattern(
                    lhs[int(has_kw)], iter_v, loop_scope, assign=not has_kw, is_var=has_kw and lhs[0].value == "var"
                )
            brk_snaps: List[_ChainSnap] = []
            self._break_snaps.append((chain, brk_snaps))
            try:
                end_pos, body_exit = self._exec_stmt(nodes, pos + 2, loop_scope, returns, hoisted)
            finally:
                self._break_snaps.pop()
            snaps: List[_ChainSnap] = [before, *brk_snaps]
            if body_exit not in (_FLOW_RETURN, _FLOW_THROW):
                snaps.append(_snapshot_chain(chain))
            _merge_into_chain(chain, snaps)
            return end_pos, _FLOW_NORMAL
        parts = _split_where(header, lambda _i, n: n.is_op(";"))
        if parts and parts[0]:
            self._exec_stmts(parts[0], loop_scope, None)
        if len(parts) >= 2 and parts[1]:
            self._eval_expr(parts[1], loop_scope)
        after_init = _snapshot_chain(chain)
        brk_snaps = []
        self._break_snaps.append((chain, brk_snaps))
        try:
            end_pos, body_exit = self._exec_stmt(nodes, pos + 2, loop_scope, returns, hoisted)
            if len(parts) >= 3 and parts[2] and body_exit in (_FLOW_NORMAL, _FLOW_CONTINUE):
                self._eval_expr(parts[2], loop_scope)
        finally:
            self._break_snaps.pop()
        snaps = [after_init, *brk_snaps]
        if body_exit not in (_FLOW_RETURN, _FLOW_THROW):
            snaps.append(_snapshot_chain(chain))
        _merge_into_chain(chain, snaps)
        return end_pos, _FLOW_NORMAL

    def _exec_while(
        self, nodes: Sequence[_JsNode], pos: int, scope: _Scope, returns: Optional[List[_Key]], hoisted: Dict[int, int]
    ) -> Tuple[int, str]:
        self._eval_expr(nodes[pos + 1].children, scope)
        chain = scope.chain()
        before = _snapshot_chain(chain)
        brk_snaps: List[_ChainSnap] = []
        self._break_snaps.append((chain, brk_snaps))
        try:
            end_pos, body_exit = self._exec_stmt(nodes, pos + 2, scope, returns, hoisted)
        finally:
            self._break_snaps.pop()
        snaps: List[_ChainSnap] = [before, *brk_snaps]
        if body_exit not in (_FLOW_RETURN, _FLOW_THROW):
            snaps.append(_snapshot_chain(chain))
        _merge_into_chain(chain, snaps)
        return end_pos, _FLOW_NORMAL

    def _exec_do(
        self, nodes: Sequence[_JsNode], pos: int, scope: _Scope, returns: Optional[List[_Key]], hoisted: Dict[int, int]
    ) -> Tuple[int, str]:
        limit = len(nodes)
        chain = scope.chain()
        brk_snaps: List[_ChainSnap] = []
        self._break_snaps.append((chain, brk_snaps))
        try:
            after_body, body_exit = self._exec_stmt(nodes, pos + 1, scope, returns, hoisted)
        finally:
            self._break_snaps.pop()
        end_pos = after_body
        if (
            after_body < limit
            and nodes[after_body].kind == "ident"
            and nodes[after_body].value == "while"
            and after_body + 1 < limit
            and nodes[after_body + 1].is_group("(")
        ):
            if body_exit in (_FLOW_NORMAL, _FLOW_CONTINUE):
                self._eval_expr(nodes[after_body + 1].children, scope)
            end_pos = after_body + 2
            if end_pos < limit and nodes[end_pos].is_op(";"):
                end_pos += 1
        if body_exit in (_FLOW_RETURN, _FLOW_THROW) and not brk_snaps:
            return end_pos, body_exit
        snaps: List[_ChainSnap] = list(brk_snaps)
        if body_exit not in (_FLOW_RETURN, _FLOW_THROW):
            snaps.append(_snapshot_chain(chain))
        if snaps:
            _merge_into_chain(chain, snaps)
        return end_pos, _FLOW_NORMAL

    def _exec_switch(
        self, nodes: Sequence[_JsNode], pos: int, scope: _Scope, returns: Optional[List[_Key]]
    ) -> Tuple[int, str]:
        self._eval_expr(nodes[pos + 1].children, scope)
        if pos + 2 >= len(nodes) or not nodes[pos + 2].is_group("{"):
            return pos + 2, _FLOW_NORMAL
        body = nodes[pos + 2].children
        clauses: List[Tuple[bool, List[_JsNode], List[_JsNode]]] = []
        i, n = 0, len(body)
        while i < n:
            cur = body[i]
            if cur.kind == "ident" and cur.value == "case":
                q_depth = 0
                j = i + 1
                while j < n:
                    if body[j].is_op("?"):
                        q_depth += 1
                    elif body[j].is_op(":"):
                        if q_depth == 0:
                            break
                        q_depth -= 1
                    j += 1
                clauses.append((False, list(body[i + 1 : j]), []))
                i = min(j + 1, n)
                continue
            if cur.kind == "ident" and cur.value == "default" and i + 1 < n and body[i + 1].is_op(":"):
                clauses.append((True, [], []))
                i += 2
                continue
            if clauses:
                clauses[-1][2].append(cur)
            i += 1
        sw_scope = _Scope(parent=scope)
        chain = sw_scope.chain()
        before = _snapshot_chain(chain)
        has_default = any(is_def for is_def, _, _ in clauses)
        fallthrough: Optional[_ChainSnap] = None
        exit_snaps: List[_ChainSnap] = []
        non_break_exits: List[str] = []
        for _is_def, test_nodes, stmt_nodes in clauses:
            if test_nodes:
                _restore_chain(chain, before)
                self._eval_expr(test_nodes, sw_scope)
            if fallthrough is not None:
                _merge_into_chain(chain, (before, fallthrough))
            else:
                _restore_chain(chain, before)
            brk_snaps: List[_ChainSnap] = []
            self._break_snaps.append((chain, brk_snaps))
            try:
                clause_exit = self._exec_stmts(stmt_nodes, sw_scope, returns)
            finally:
                self._break_snaps.pop()
            clause_snap = _snapshot_chain(chain)
            exit_snaps.extend(brk_snaps)
            if clause_exit == _FLOW_NORMAL:
                fallthrough = clause_snap
            elif clause_exit == _FLOW_BREAK:
                if not brk_snaps:
                    exit_snaps.append(clause_snap)
                fallthrough = None
            else:
                non_break_exits.append(clause_exit)
                fallthrough = None
        if fallthrough is not None:
            exit_snaps.append(fallthrough)
        if not has_default:
            exit_snaps.append(before)
        if exit_snaps:
            _merge_into_chain(chain, exit_snaps)
            return pos + 3, _FLOW_NORMAL
        merged_exit = non_break_exits[0] if non_break_exits else _FLOW_NORMAL
        for item in non_break_exits[1:]:
            merged_exit = _combine_exits(merged_exit, item)
        return pos + 3, merged_exit

    def _exec_try(
        self, nodes: Sequence[_JsNode], pos: int, scope: _Scope, returns: Optional[List[_Key]], hoisted: Dict[int, int]
    ) -> Tuple[int, str]:
        limit = len(nodes)
        chain = scope.chain()
        before = _snapshot_chain(chain)
        cur, try_exit = self._exec_stmt(nodes, pos + 1, scope, returns, hoisted)
        try_snap = _snapshot_chain(chain)
        tc_exit = try_exit
        if cur < limit and nodes[cur].kind == "ident" and nodes[cur].value == "catch":
            _merge_into_chain(chain, (before, try_snap))
            cur += 1
            c_scope = _Scope(parent=scope)
            if cur < limit and nodes[cur].is_group("("):
                self._bind_list(nodes[cur].children, lambda _i, _r: _EMPTY_KEY, c_scope)
                cur += 1
            if cur < limit and nodes[cur].is_group("{"):
                catch_exit = self._exec_stmts(nodes[cur].children, c_scope, returns)
                cur += 1
            else:
                catch_exit = _FLOW_NORMAL
            catch_snap = _snapshot_chain(chain)
            try_live = try_exit == _FLOW_NORMAL
            catch_live = catch_exit == _FLOW_NORMAL
            if try_live and catch_live:
                _merge_into_chain(chain, (try_snap, catch_snap))
                tc_exit = _FLOW_NORMAL
            elif try_live:
                _restore_chain(chain, try_snap)
                tc_exit = _FLOW_NORMAL
            elif catch_live:
                _restore_chain(chain, catch_snap)
                tc_exit = _FLOW_NORMAL
            else:
                _merge_into_chain(chain, (try_snap, catch_snap))
                tc_exit = _combine_exits(try_exit, catch_exit)
        if cur < limit and nodes[cur].kind == "ident" and nodes[cur].value == "finally":
            cur, fin_exit = self._exec_stmt(nodes, cur + 1, scope, returns, hoisted)
            return cur, (fin_exit if fin_exit != _FLOW_NORMAL else tc_exit)
        return cur, tc_exit

    def _eval_expr(self, nodes: Sequence[_JsNode], scope: _Scope) -> _Key:
        while len(nodes) == 1 and nodes[0].is_group("("):
            nodes = nodes[0].children
        if not nodes:
            return _EMPTY_KEY
        comma_parts = _split_commas(nodes)
        if len(comma_parts) > 1:
            return [self._eval_expr(p, scope) for p in comma_parts][-1]
        a_pos = 1 if nodes[0].kind == "ident" and nodes[0].value == "async" else 0
        if (
            a_pos + 2 < len(nodes)
            and nodes[a_pos + 1].is_op("=>")
            and (nodes[a_pos].kind == "ident" or nodes[a_pos].is_group("("))
        ):
            params: Tuple[_JsNode, ...] = (nodes[a_pos],) if nodes[a_pos].kind == "ident" else nodes[a_pos].children
            body = tuple(nodes[a_pos + 2 :])
            is_blk = len(body) == 1 and body[0].is_group("{") and body[0].raw_kind == "punct"
            fn = self._reg_fn(id(nodes[a_pos + 1]), scope, params, body[0].children if is_blk else body, is_blk)
            return _Key(funcs=(fn,), has_unknown_props=False)
        for idx, node in enumerate(nodes):
            if idx > 0 and node.kind == "other" and node.value in _JS_ASSIGN_OPS:
                return self._eval_assign(nodes[:idx], node.value, nodes[idx + 1 :], scope)
        q_idx, nested = -1, 0
        for idx, node in enumerate(nodes):
            if node.is_op("?"):
                q_idx, nested = (idx, nested) if q_idx < 0 else (q_idx, nested + 1)
            elif q_idx >= 0 and node.is_op(":"):
                if nested == 0:
                    self._eval_expr(nodes[:q_idx], scope)
                    return self._eval_expr(nodes[q_idx + 1 : idx], scope).merge(
                        self._eval_expr(nodes[idx + 1 :], scope)
                    )
                nested -= 1
        logical = _split_where(nodes, lambda _i, n: n.kind == "other" and n.value in _JS_LOGIC_OPS)
        if len(logical) > 1:
            return _merge_keys([self._eval_expr(p, scope) for p in logical])
        cmp_parts = _split_where(
            nodes,
            lambda i, n: (
                i > 0
                and nodes[i - 1].kind not in ("other", "jsx_attr")
                and (
                    (n.kind == "other" and (n.value in _JS_CMP_OPS or n.value == "<"))
                    or (n.kind == "ident" and n.value in ("in", "instanceof"))
                )
            ),
        )
        if len(cmp_parts) > 1:
            for p in cmp_parts:
                self._eval_expr(p, scope)
            return _DEFINED_KEY
        plus_parts = _split_where(
            nodes, lambda i, n: i > 0 and n.is_op("+") and nodes[i - 1].kind not in ("other", "jsx_attr")
        )
        if len(plus_parts) > 1:
            acc = self._eval_expr(plus_parts[0], scope)
            for p in plus_parts[1:]:
                acc = _concat_keys(acc, self._eval_expr(p, scope))
            return acc
        first = nodes[0]
        if first.kind == "ident" and first.value == "await":
            return self._eval_expr(nodes[1:], scope)
        if first.kind == "ident" and first.value == "void":
            self._eval_expr(nodes[1:], scope)
            return _UNDEFINED_KEY
        if (first.kind == "other" and first.value in ("!", "~", "+", "-", "++", "--")) or (
            first.kind == "ident" and first.value in ("typeof", "delete", "new")
        ):
            self._eval_expr(nodes[1:], scope)
            return _DEFINED_KEY if first.value != "new" else _EMPTY_KEY
        return self._eval_postfix(nodes, scope)

    def _eval_assign(self, lhs: Sequence[_JsNode], op: str, rhs: Sequence[_JsNode], scope: _Scope) -> _Key:
        rhs_v = self._eval_expr(rhs, scope)
        while len(lhs) == 1 and lhs[0].is_group("("):
            lhs = lhs[0].children
        if len(lhs) == 1 and lhs[0].kind == "ident":
            name = lhs[0].value
            val = (
                rhs_v
                if op == "="
                else _concat_keys(scope.lookup(name), rhs_v)
                if op == "+="
                else scope.lookup(name).merge(rhs_v)
                if op in ("??=", "||=", "&&=")
                else _DEFINED_KEY
            )
            if op in ("=", "+=", "??=", "||=", "&&="):
                scope.assign(name, val)
            return val
        if op == "=" and len(lhs) == 1 and (lhs[0].is_group("{") or lhs[0].is_group("[")):
            self._bind_pattern(lhs[0], rhs_v, scope, assign=True)
            return rhs_v
        if op == "=" and len(lhs) == 3 and lhs[0].kind == "ident" and lhs[1].is_member() and lhs[2].kind == "ident":
            existing = scope.lookup_optional(lhs[0].value)
            if existing is not None:
                scope.assign(lhs[0].value, existing.with_prop(lhs[2].value, rhs_v))
                return rhs_v
        self._eval_expr(lhs, scope)
        return rhs_v

    def _eval_postfix(self, nodes: Sequence[_JsNode], scope: _Scope) -> _Key:
        first, pos, n, val, root_ident = nodes[0], 1, len(nodes), _EMPTY_KEY, None
        if first.is_op("<"):
            while pos < n:
                cur = nodes[pos]
                if cur.kind == "jsx_attr" and pos + 1 < n and nodes[pos + 1].is_group("{"):
                    av = self._eval_expr(nodes[pos + 1].children, scope)
                    if cur.value == "style":
                        self.exact.update(av.obj_exact)
                        self.prefixes.update(av.obj_prefixes)
                    pos += 2
                elif cur.is_group("{") and cur.raw_kind == "other":
                    inner = cur.children
                    self._eval_expr(
                        inner[1:] if inner and inner[0].kind == "punct" and inner[0].value == "..." else inner, scope
                    )
                    pos += 1
                else:
                    pos += 1
            return _EMPTY_KEY
        if first.is_op("`"):
            if pos < n and nodes[pos].kind == "tpl_static":
                val, pos = _Key(strings=frozenset((nodes[pos].value,)), has_unknown_props=False), pos + 1
            elif pos < n and nodes[pos].kind == "tpl_head":
                prefix = _static_prop_prefix(nodes[pos].value)
                val, pos = (
                    (
                        _Key(prefixes=frozenset((prefix,)), unknown_str=True, has_unknown_props=False)
                        if prefix is not None
                        else _Key(unknown_str=True, has_unknown_props=False)
                    ),
                    pos + 1,
                )
                while pos < n and nodes[pos].is_group("{") and nodes[pos].raw_kind == "other":
                    self._eval_expr(nodes[pos].children, scope)
                    pos += 1
        elif first.kind == "str":
            val = _Key(strings=frozenset((first.value,)), has_unknown_props=False)
        elif first.kind == "other" and first.value and (first.value[0].isdigit() or first.value[0] == "."):
            val = _DEFINED_KEY
        elif first.kind == "ident" and first.value in ("function", "async"):
            matched = self._match_fn(nodes, 0, require_name=False)
            if matched is not None:
                fn = self._reg_fn(matched[1], scope, matched[2], matched[3], True)
                val, pos = _Key(funcs=(fn,), has_unknown_props=False), matched[4]
            else:
                root_ident, val = first.value, scope.lookup(first.value)
        elif first.is_group("{") and first.raw_kind == "punct":
            val = self._eval_obj(first.children, scope)
        elif first.is_group("["):
            val = self._eval_arr(first.children, scope)
        elif first.is_group("("):
            val = self._eval_expr(first.children, scope)
        elif first.kind == "ident":
            root_ident = first.value
            found = scope.lookup_optional(first.value)
            if found is not None:
                val = found
            elif first.value == "undefined":
                val = _UNDEFINED_KEY
            elif first.value in _JS_PRIMITIVE_DEFINED_KW:
                val = _DEFINED_KEY
            else:
                val = _EMPTY_KEY
        while pos < n:
            cur = nodes[pos]
            if cur.is_member() and pos + 1 < n and nodes[pos + 1].kind == "ident":
                method = nodes[pos + 1].value
                c_idx = (
                    pos + 3
                    if pos + 2 < n and nodes[pos + 2].kind == "punct" and nodes[pos + 2].value == "?."
                    else pos + 2
                )
                if c_idx < n and nodes[c_idx].is_group("("):
                    val, root_ident, pos = (
                        self._eval_method(root_ident, val, method, nodes[c_idx].children, scope),
                        None,
                        c_idx + 1,
                    )
                else:
                    val, root_ident, pos = val.prop(method), None, pos + 2
                continue
            if cur.kind == "punct" and cur.value == "?." and pos + 1 < n and nodes[pos + 1].is_group("("):
                pos, cur = pos + 1, nodes[pos + 1]
            if cur.is_group("("):
                arg_vals = [self._eval_expr(seg, scope) for seg in _split_commas(cur.children) if seg]
                val = _merge_keys([self._call_fn(fn, arg_vals) for fn in val.funcs]) if val.funcs else _EMPTY_KEY
            elif cur.is_group("["):
                idx_v = self._eval_expr(cur.children, scope)
                is_zero = len(cur.children) == 1 and cur.children[0].is_op("0")
                if idx_v.strings and not idx_v.unknown_str:
                    val = _merge_keys([val.prop(k) for k in sorted(idx_v.strings)])
                elif is_zero and (val.first is not None or val.elem is not None):
                    val = val.first if val.first is not None else (val.elem or _EMPTY_KEY)
                elif val.elem is not None:
                    val = val.elem
                else:
                    val = _EMPTY_KEY
            root_ident, pos = None, pos + 1
        return val

    def _eval_obj(self, children: Sequence[_JsNode], scope: _Scope) -> _Key:
        acc = _Key(has_unknown_props=False)
        for seg in _split_commas(children):
            if not seg:
                continue
            first = seg[0]
            if first.kind == "punct" and first.value == "...":
                acc = _assign_obj(acc, self._eval_expr(seg[1:], scope))
                continue
            if len(seg) >= 3 and seg[-2].is_group("(") and seg[-1].is_group("{"):
                head = seg[:-2]
                if len(head) >= 2 and head[0].kind == "ident" and head[0].value == "async":
                    head = head[1:]
                if len(head) >= 2 and head[0].is_op("*"):
                    head = head[1:]
                if len(head) >= 2 and head[0].kind == "ident" and head[0].value in ("get", "set"):
                    head = head[1:]
                if len(head) == 1:
                    fn = self._reg_fn(id(seg[-1]), scope, seg[-2].children, seg[-1].children, True)
                    fn_val = _Key(funcs=(fn,), has_unknown_props=False)
                    if head[0].is_group("["):
                        kv = self._eval_expr(head[0].children, scope)
                        if kv.strings and not kv.unknown_str:
                            if len(kv.strings) == 1:
                                acc = acc.with_prop(next(iter(kv.strings)), fn_val)
                            else:
                                for k in sorted(kv.strings):
                                    acc = acc.with_prop(k, acc.prop(k).merge(fn_val))
                        else:
                            acc = _assign_obj(acc, _EMPTY_KEY)
                    elif head[0].kind in ("ident", "str", "other"):
                        acc = acc.with_prop(head[0].value, fn_val)
                    continue
            if first.is_group("[") and len(seg) >= 3 and seg[1].is_op(":"):
                kv, val = self._eval_expr(first.children, scope), self._eval_expr(seg[2:], scope)
                if "style" in kv.strings:
                    self.exact.update(val.obj_exact)
                    self.prefixes.update(val.obj_prefixes)
                if kv.strings and not kv.unknown_str:
                    if len(kv.strings) == 1:
                        acc = acc.with_prop(next(iter(kv.strings)), val)
                    else:
                        for k in sorted(kv.strings):
                            acc = acc.with_prop(k, acc.prop(k).merge(val))
                    if kv.prefixes:
                        acc = _Key(
                            obj_exact=acc.obj_exact,
                            obj_prefixes=acc.obj_prefixes | kv.prefixes,
                            props=acc.props,
                            has_unknown_props=acc.has_unknown_props,
                        )
                else:
                    acc = _Key(
                        obj_exact=acc.obj_exact | frozenset(s for s in kv.strings if _CUSTOM_PROP_RE.match(s)),
                        obj_prefixes=acc.obj_prefixes | kv.prefixes,
                        props=acc.props,
                        has_unknown_props=True,
                    )
            elif len(seg) >= 3 and seg[1].is_op(":") and first.kind in ("ident", "str", "other"):
                val = self._eval_expr(seg[2:], scope)
                acc = acc.with_prop(first.value, val)
                if first.kind in ("ident", "str") and first.value == "style":
                    self.exact.update(val.obj_exact)
                    self.prefixes.update(val.obj_prefixes)
            elif len(seg) == 1 and first.kind == "ident":
                val = scope.lookup(first.value)
                acc = acc.with_prop(first.value, val)
                if first.value == "style":
                    self.exact.update(val.obj_exact)
                    self.prefixes.update(val.obj_prefixes)
        return acc

    def _eval_arr(self, children: Sequence[_JsNode], scope: _Scope) -> _Key:
        items, first_val = [], None
        for idx, seg in enumerate(_split_commas(children)):
            if not seg:
                continue
            if seg[0].kind == "punct" and seg[0].value == "...":
                sp = self._eval_expr(seg[1:], scope)
                item = sp.elem or _EMPTY_KEY
                if idx == 0:
                    first_val = sp.first if sp.first is not None else item
            else:
                item = self._eval_expr(seg, scope)
                if idx == 0:
                    first_val = item
            items.append(item)
        return _Key(elem=_merge_keys(items) if items else None, first=first_val, has_unknown_props=False)

    def _eval_method(
        self, root_ident: Optional[str], recv: _Key, method: str, arg_nodes: Sequence[_JsNode], scope: _Scope
    ) -> _Key:
        raw_args = [seg for seg in _split_commas(arg_nodes) if seg]
        args = [self._eval_expr(seg, scope) for seg in raw_args]
        if method == "setProperty":
            if args:
                self.exact.update(s for s in args[0].strings if _CUSTOM_PROP_RE.match(s) is not None)
                self.prefixes.update(args[0].prefixes)
            return _EMPTY_KEY
        if root_ident == "Object":
            if method == "freeze":
                return args[0] if args else _EMPTY_KEY
            if method == "assign":
                merged = args[0] if args else _EMPTY_KEY
                for patch in args[1:]:
                    merged = _assign_obj(merged, patch)
                if raw_args and len(raw_args[0]) == 1 and raw_args[0][0].kind == "ident":
                    scope.assign(raw_args[0][0].value, merged)
                return merged
            if method in ("keys", "entries") and args:
                ki = _Key(strings=args[0].obj_exact, prefixes=args[0].obj_prefixes, has_unknown_props=False)
                item = _Key(elem=ki, first=ki, has_unknown_props=False) if method == "entries" else ki
                return _Key(elem=item, first=item, has_unknown_props=False)
            if method == "fromEntries" and args and args[0].elem and args[0].elem.first:
                fv = args[0].elem.first
                return _Key(
                    obj_exact=frozenset(s for s in fv.strings if _CUSTOM_PROP_RE.match(s) is not None),
                    obj_prefixes=fv.prefixes,
                )
            return _EMPTY_KEY
        prop_val = recv.prop(method)
        if prop_val.funcs:
            return _merge_keys([self._call_fn(fn, args) for fn in prop_val.funcs])
        elem = recv.elem if recv.elem is not None else _EMPTY_KEY
        if method == "forEach" and args and args[0].funcs:
            for fn in args[0].funcs:
                self._call_fn(fn, (elem, _DEFINED_KEY, recv))
            return _UNDEFINED_KEY
        if method in ("map", "flatMap") and args and args[0].funcs:
            mapped = _merge_keys([self._call_fn(fn, (elem, _DEFINED_KEY, recv)) for fn in args[0].funcs])
            if method == "flatMap" and mapped.elem is not None:
                mapped = mapped.elem
            return _Key(elem=mapped, first=mapped, has_unknown_props=False)
        if method == "filter":
            for fn in args[0].funcs if args else ():
                self._call_fn(fn, (elem, _DEFINED_KEY, recv))
            return recv
        if method == "slice":
            return recv
        return _EMPTY_KEY


def _has_css_var_write_candidate(tokens: Sequence[JsToken]) -> bool:
    """快速词法预筛：同时具备 style/setProperty 候选与 '-' 开头字符串/模板时才展开深解析。"""
    has_target, has_dash = False, False
    for tok in tokens:
        if not has_target and (
            (tok.kind == "jsx_attr" and tok.value == "style")
            or (tok.kind == "ident" and tok.value in ("style", "setProperty"))
            or (tok.kind == "str" and tok.value == "style")
        ):
            has_target = True
        if not has_dash and tok.kind in ("str", "tpl_static", "tpl_head") and tok.value.startswith("-"):
            has_dash = True
        if has_target and has_dash:
            return True
    return False


def _extract_file_js_written_vars(tokens: Sequence[JsToken], exact: Set[str], prefixes: Set[str]) -> None:
    """从单个 JS/JSX 文件的共享词法流提取三类真实写入证据（.setProperty / JSX style / 对象 style:）。"""
    if not _has_css_var_write_candidate(tokens):
        return
    _JsWrites(exact, prefixes).run(_group_js_tokens(tokens))


def _collect_js_written_vars(app_dir: Path) -> Tuple[Set[str], Set[str]]:
    """收集前端生产 JS/JSX 写入的 CSS 自定义属性字面量与动态前缀。"""
    exact: Set[str] = set()
    prefixes: Set[str] = set()
    if not app_dir.is_dir():
        return exact, prefixes
    for path in sorted(p for p in app_dir.rglob("*") if p.is_file() and p.suffix in (".js", ".jsx")):
        tokens = js_code_tokens(path.read_text(encoding="utf-8"))
        _extract_file_js_written_vars(tokens, exact, prefixes)
    return exact, prefixes


# --- 活跃样式清单与主入口 -----------------------------------------------------------------------------


def load_active_style_rel_paths(repo_root: str) -> List[str]:
    """按 scripts/workbench/build.py 同口径解析 styles/index.css 的活跃 CSS 相对路径列表。"""
    root = Path(os.path.abspath(repo_root))
    styles_dir = root / STYLES_REL_DIR
    index_file = styles_dir / "index.css"
    if not index_file.is_file():
        raise ValueError(f"缺少活跃样式入口：{INDEX_CSS_REL}")
    raw = index_file.read_text(encoding="utf-8")
    imported = _INDEX_IMPORT_RE.findall(_CSS_COMMENT_RE.sub("", raw))
    if (
        not imported
        or any(name == "index.css" or _STYLE_NAME_RE.match(name) is None for name in imported)
        or len(imported) != len(set(imported))
    ):
        raise ValueError(f"{INDEX_CSS_REL} 的 @import 清单必须为显式且唯一的 CSS 文件名")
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

    js_exact_vars, js_var_prefixes = _collect_js_written_vars(Path(root) / APP_REL_DIR)

    for ref in var_refs:
        if ref.has_fallback:
            continue
        if ref.var_name in defined_vars or ref.var_name in js_exact_vars:
            continue
        if any(ref.var_name.startswith(prefix) for prefix in js_var_prefixes):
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
