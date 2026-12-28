"""工作台活跃 CSS 纪律处方式静态门禁（CSS-VAR-01 / CSS-IMP-01）。

纯 Python 3.8 标准库单遍词法扫描，按 ``frontend/workbench/app/styles/index.css`` 显式导入清单读取活跃样式表，
并复用 ``tools.over_defense_comments.js_code_tokens`` 追踪 ``frontend/workbench/app/**/*.{js,jsx}`` 中的显式自定义属性写入，
输出四段处方式报错：``[规则ID] 位置｜事实｜源头修法｜禁止搬家修法``

- CSS-VAR-01：禁止活跃 CSS 声明值出现无顶层 fallback、且全仓活跃 CSS 未定义、且生产 JS/JSX 未写入的 ``var(--name)``。
- CSS-IMP-01：禁止活跃 CSS 声明使用常规 ``!important``，仅豁免以下两类受控写法：
  1. 位于字面 ``@media print`` 内，或位于字面 ``@media (prefers-reduced-motion: reduce)`` 内的动效/过渡/滚动抑制白名单声明；
  2. 选择器列表全部分支最终目标宿主均直接包含 ``[hidden]``（且非伪元素）的 ``display: none !important``。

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

_DECL_AT_RULES = frozenset({"@font-face", "@page"})
_LEGACY_PSEUDO_ELEMENTS = frozenset({"before", "after", "first-line", "first-letter"})
_DURATION_REDUCED_MOTION_PROPS = frozenset({"transition-duration", "animation-duration"})
_DELAY_REDUCED_MOTION_PROPS = frozenset({"transition-delay", "animation-delay"})
_NONE_ONLY_REDUCED_MOTION_PROPS = frozenset({"animation", "transition", "animation-name", "transition-property"})
_JS_OPEN_TO_CLOSE = {"(": ")", "[": "]", "{": "}"}


class _Tok(NamedTuple):
    kind: str  # IDENT | FUNCTION | AT | STRING | WS | DELIM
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
                    if i + 2 < n and source[i + 1] == "\r" and source[i + 2] == "\n":
                        i += 3
                        line += 1
                    elif i + 1 < n and source[i + 1] == "\n":
                        i += 2
                        line += 1
                    else:
                        i += 2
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
        if ch == "@" and i + 1 < n and _is_ident_char(source[i + 1]):
            start = i
            i += 2
            while i < n and _is_ident_char(source[i]):
                i += 1
            tokens.append(_Tok("AT", source[start:i], line))
            continue
        # 标识符或函数调用 name(
        if _is_ident_char(ch):
            start = i
            i += 1
            while i < n and _is_ident_char(source[i]):
                i += 1
            ident = source[start:i]
            if i < n and source[i] == "(":
                i += 1
                tokens.append(_Tok("FUNCTION", ident + "(", line))
            else:
                tokens.append(_Tok("IDENT", ident, line))
            continue
        tokens.append(_Tok("DELIM", ch, line))
        i += 1
    return tokens


# --- CSS 结构解析与受控豁免判定 -----------------------------------------------------------------------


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


def _is_literal_reduced_motion_media(items: Sequence[_Tok]) -> bool:
    return (
        len(items) == 5
        and items[0].kind == "DELIM"
        and items[0].value == "("
        and items[1].kind == "IDENT"
        and items[1].value.lower() == "prefers-reduced-motion"
        and items[2].kind == "DELIM"
        and items[2].value == ":"
        and items[3].kind == "IDENT"
        and items[3].value.lower() == "reduce"
        and items[4].kind == "DELIM"
        and items[4].value == ")"
    )


def _is_media_exempt(
    at_stack: Sequence[_AtFrame],
    prop_lower: str,
    clean_value_tokens: Sequence[_Tok],
) -> bool:
    suppression = _is_reduced_motion_suppression(prop_lower, clean_value_tokens)
    for at_name, prelude in at_stack:
        if at_name != "@media":
            continue
        items = _non_ws(prelude)
        if len(items) == 1 and items[0].kind == "IDENT" and items[0].value.lower() == "print":
            return True
        if suppression and _is_literal_reduced_motion_media(items):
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
    if any(tok.kind in ("STRING", "FUNCTION") for tok in clean_value_tokens):
        return False
    value_text = "".join(tok.value for tok in clean_value_tokens).strip().lower()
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
                i = _matching_css_paren(subject, i + 1) + 1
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
    """递归提取声明值中所有 var(--name[, fallback])，追踪嵌套括号深度判定顶层 fallback 逗号。"""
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
        elif tok.kind == "DELIM" and tok.value == "}" and p_depth == 0 and b_depth == 0:
            _check_declaration(rel_path, cur, selector_tokens, at_stack, defined_vars, var_refs, imp_findings)
            return pos + 1
        else:
            cur.append(tok)
            pos += 1
    _check_declaration(rel_path, cur, selector_tokens, at_stack, defined_vars, var_refs, imp_findings)
    return pos


def _scan_header_until_block_delim(tokens: Sequence[_Tok], pos: int) -> Tuple[List[_Tok], int]:
    n = len(tokens)
    header: List[_Tok] = []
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
        header.append(t)
        pos += 1
    return header, pos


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
            prelude_tokens, pos = _scan_header_until_block_delim(tokens, pos + 1)
            if pos >= n:
                break
            delim = tokens[pos].value
            if delim == ";":
                pos += 1
                continue
            if delim == "}":
                return pos + 1 if stop_on_rbrace else pos
            next_stack = (*at_stack, (at_name, tuple(_trim_ws(prelude_tokens))))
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
        sel_tokens, pos = _scan_header_until_block_delim(tokens, pos)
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


def _normalize_js_tokens(tokens: Sequence[JsToken]) -> List[JsToken]:
    out: List[JsToken] = []
    for tok in tokens:
        if tok.kind == "other" and len(tok.value) > 1 and not tok.value[0].isdigit():
            for ch in tok.value:
                out.append(JsToken("other", ch, tok.line))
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


def _extract_object_custom_props(tokens: Sequence[JsToken], open_idx: int, close_idx: int, out: Set[str]) -> None:
    """提取对象字面量顶层显式 `--*` 键（含 `['--x']:`）。"""
    i = open_idx + 1
    at_entry_start = True
    while i < close_idx:
        tok = tokens[i]
        if at_entry_start:
            if tok.kind == "str" and _CUSTOM_PROP_RE.match(tok.value) and _is_tok(tokens, i + 1, "other", ":"):
                out.add(tok.value)
                i += 2
                at_entry_start = False
                continue
            if (
                tok.kind == "punct"
                and tok.value == "["
                and i + 3 < close_idx
                and tokens[i + 1].kind == "str"
                and _CUSTOM_PROP_RE.match(tokens[i + 1].value)
                and _is_tok(tokens, i + 2, "punct", "]")
                and _is_tok(tokens, i + 3, "other", ":")
            ):
                out.add(tokens[i + 1].value)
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
    """从单个 JS/JSX 源码提取两类受控自定义属性写入（.setProperty 与 JSX style={{ ... }}）。"""
    if "--" not in text or ("style" not in text and "setProperty" not in text):
        return
    tokens = _normalize_js_tokens(js_code_tokens(text))
    n = len(tokens)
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
            and tokens[i + 4].value in (",", ")")
        ):
            close_idx = _matching_js_close(tokens, i + 2)
            if tokens[i + 4].value == ",":
                arg2_end = _find_top_level_comma(tokens, i + 5, close_idx)
                if not _is_empty_js_string_arg(tokens, i + 5, arg2_end):
                    exact.add(tokens[i + 3].value)
            i = close_idx + 1
            continue
        # 形态 2：JSX style={{ '--literal': ... }}（含跨多行与计算字面量键）
        if tok.kind == "jsx_attr" and tok.value == "style" and i + 2 < n and tokens[i + 1].value == "{":
            close_expr = _matching_js_close(tokens, i + 1)
            if (
                tokens[i + 2].kind in ("punct", "other")
                and tokens[i + 2].value == "{"
                and _matching_js_close(tokens, i + 2) == close_expr - 1
            ):
                _extract_object_custom_props(tokens, i + 2, close_expr - 1, exact)
            i = close_expr + 1
            continue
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
