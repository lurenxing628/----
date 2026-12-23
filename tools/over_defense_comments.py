"""反过度防御扫描的注释规则：OD-C2 开脱注释（excuse_comment）与 OD-C1 屏蔽指令/待办（suppression_or_todo_comment）。

只取真实注释，不看字符串字面量与 JSX 文本：Python 用 tokenize 的 COMMENT 记号；前端 .js/.jsx 用 `re.search`
跳到下一个有意义的记号，按四种模式取 `//...`、`/*...*/`：

- JS：整段跳过单/双引号字符串；`/` 按前一有效记号定性——前一记号是值（`return`、`typeof` 等关键字以外的
  标识符、数字、`]`、`++`/`--`、字符串、正则、普通括号闭合、模板或 JSX 元素结束）时是除号，否则先试正则字面量；
  控制流关键字后的括号闭合（如 `if (ok)`）与 `}` 之后算语句开头。前一记号同样决定 `<` 是 JSX 开标签还是小于号。
  注释不改变前一记号及其单词原文（`if /* 注释 */ (ok)` 仍是控制流括号）。
- TAG（JSX 开标签内）：属性的引号值可以跨行；`{` 进入 JS，`/>` 自闭合，`>` 进入标签体。
- TEXT（JSX 标签体）：只认闭合标签、子标签与 `{` 插值，其余（撇号、网址里的 `//`、`/*`）都是文本。
- TEMPLATE（模板字符串）：只认转义、`${` 与闭合反引号。

`{`、`${`、开标签与括号压进同一个上下文栈，闭合时弹出返回的模式；`)` 只弹括号、`}` 只弹花括号与插值压入的模式，
与栈顶对不上的闭合不动栈。命中的行号是注释里命中词所在的行。

- 开脱说法（大小写不敏感）：为了兼容、兜底、防御性、临时绕过、workaround、just in case。
- 屏蔽指令与待办标记（大小写不敏感）：Python 为 noqa、type: ignore、pyright: ignore，前端为 eslint-disable、
  @ts-ignore、@ts-expect-error，两边都查 TODO/FIXME/HACK/XXX。
"""

from __future__ import annotations

import io
import re
import tokenize
from typing import Callable, Dict, List, Match, NamedTuple, Optional, Pattern, Tuple

from tools.over_defense_findings import Hit

# 词表写在字符串里而不是注释里：扫描器读到自己的源码时不会自我命中。
EXCUSE_RE = re.compile(r"为了兼容|兜底|防御性|临时绕过|workaround|just in case", re.IGNORECASE)
FORMAT_SKIP = re.compile(r"\b(?:fmt:\s*(?:off|skip)|yapf:\s*disable)\b", re.ASCII | re.IGNORECASE)
PY_SUPPRESS_RE = re.compile(
    FORMAT_SKIP.pattern + r"|\bnoqa\b|(?:type|pyright):\s*ignore|\b(?:TODO|FIXME|HACK|XXX)\b", re.IGNORECASE | re.ASCII
)
JS_SUPPRESS_RE = re.compile(
    r"biome-ignore(?:-all|-start)?\s+format\b|eslint-disable|@ts-ignore|@ts-expect-error|\b(?:TODO|FIXME|HACK|XXX)\b",
    re.IGNORECASE | re.ASCII,
)

JS, TAG, TEXT, TEMPLATE = "js", "tag", "text", "template"
PAREN, CONTROL_PAREN = "paren", "control_paren"
START, VALUE = "start", "value"
_COMMENT = r"//[^\n]*|/\*[\s\S]*?\*/"
_MODE_TOKEN_RE: Dict[str, Pattern[str]] = {
    JS: re.compile(_COMMENT + r"""|'(?:[^'\\\n]|\\[\s\S])*'|"(?:[^"\\\n]|\\[\s\S])*"|[/`(){}<]"""),
    TAG: re.compile(_COMMENT + r"""|'[^']*'|"[^"]*"|/>|[>{]"""),
    TEXT: re.compile(r"</[^>]*>|[<{]"),
    TEMPLATE: re.compile(r"\\[\s\S]|`|\$\{"),
}
_JS_REGEX_RE = re.compile(r"/(?:[^/\\\[\n]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/")
_JSX_TAG_START_RE = re.compile(r"[A-Za-z_$>]")
# 片段末尾的有效记号：（可带成员访问点的）单词，或 ++/--/单个运算符。
_JS_TAIL_RE = re.compile(r"(?:(\.)\s*)?([\w$]+)\s*\Z|(\+\+|--|\S)\s*\Z")
_VALUE_OPERATORS = frozenset({"]", "++", "--"})
_JS_GAP_TOKEN_RE = re.compile(
    r"([A-Za-z_$][\w$]*)"
    r"|(\d+(?:\.\d+)?|\.\d+)"
    r"|(\.\.\.|\?\.(?!\d)|[.\[\]])"
    r"|([^\sA-Za-z_$.\[\]?0-9]+|\?)"
)
_CONTROL_WORDS = frozenset({"if", "while", "for", "with", "switch", "catch"})
_JS_REGEX_AFTER_WORDS = frozenset(
    {
        "return",
        "typeof",
        "case",
        "default",
        "do",
        "else",
        "in",
        "of",
        "new",
        "delete",
        "void",
        "throw",
        "instanceof",
        "yield",
        "await",
    }
)


def _python_comments(text: str) -> List[Tuple[int, str]]:
    return [
        (token.start[0], token.string)
        for token in tokenize.generate_tokens(io.StringIO(text).readline)
        if token.type == tokenize.COMMENT
    ]


def _tail(fragment: str) -> Tuple[Optional[str], str]:
    """JS 文本片段末尾有效记号的类别（片段全是空白时为 None），以及它作为非成员访问单词时的原文。"""
    tail = _JS_TAIL_RE.search(fragment)
    if tail is None:
        return None, ""
    dot, word, operator = tail.groups()
    if word is None:
        return (VALUE if operator in _VALUE_OPERATORS else START), ""
    if dot is not None:
        return VALUE, ""
    return (START if word in _JS_REGEX_AFTER_WORDS else VALUE), word


class JsToken(NamedTuple):
    kind: str
    value: str
    line: int


class _JsLexer:
    def __init__(self, text: str, collect_tokens: bool = False) -> None:
        self.text = text
        self.comments: List[Tuple[int, str]] = []
        self.tokens: List[JsToken] = []
        self.collect_tokens = collect_tokens
        self.stack: List[str] = []
        self.mode, self.prev, self.index = JS, START, 0
        self.word = ""
        self.line, self.counted = 1, 0

    def _line_at(self, offset: int) -> int:
        if offset > self.counted:
            self.line += self.text.count("\n", self.counted, offset)
            self.counted = offset
        return self.line

    def _emit_token(self, kind: str, value: str, offset: int) -> None:
        if self.collect_tokens:
            self.tokens.append(JsToken(kind, value, self._line_at(offset)))

    def _emit_gap_tokens(self, gap: str, base_offset: int) -> None:
        if not self.collect_tokens or not gap:
            return
        for match in _JS_GAP_TOKEN_RE.finditer(gap):
            ident, number, punct, other = match.groups()
            offset = base_offset + match.start()
            if ident is not None:
                self._emit_token("ident", ident, offset)
            elif punct is not None:
                self._emit_token("punct", punct, offset)
            else:
                self._emit_token("other", number if number is not None else other, offset)

    def run(self) -> List[Tuple[int, str]]:
        steps: Dict[str, Callable[[Match[str]], None]] = {
            JS: self._js,
            TAG: self._tag,
            TEXT: self._text,
            TEMPLATE: self._template,
        }
        while True:
            token = _MODE_TOKEN_RE[self.mode].search(self.text, self.index)
            if token is None:
                if self.mode == JS:
                    self._emit_gap_tokens(self.text[self.index :], self.index)
                return self.comments
            steps[self.mode](token)

    def _comment(self, token: Match[str]) -> None:
        self.comments.append((self._line_at(token.start()), token.group()))

    def _enter_js(self, back: str, offset: int) -> None:
        self.stack.append(back)
        self.mode, self.prev = JS, START
        if back != JS:
            self._emit_token("other", "{", offset)

    def _js(self, token: Match[str]) -> None:
        value, start = token.group(), token.start()
        gap = self.text[self.index : start]
        self._emit_gap_tokens(gap, self.index)
        if value[0] in "/(<":
            kind, word = _tail(gap)
            if kind is not None:
                self.prev, self.word = kind, word
        self.index = token.end()
        if value.startswith(("//", "/*")):
            self._comment(token)
            return
        word, self.word = self.word, ""
        if value == "/":
            literal = _JS_REGEX_RE.match(self.text, start) if self.prev == START else None
            if literal is not None:
                self.index = literal.end()
            self._emit_token("other", "/", start)
            self.prev = START if literal is None else VALUE
        elif value == "(":
            self._emit_token("punct", "(", start)
            self.stack.append(CONTROL_PAREN if word in _CONTROL_WORDS else PAREN)
            self.prev = START
        elif value == ")":
            self._emit_token("punct", ")", start)
            if self.stack and self.stack[-1] in (PAREN, CONTROL_PAREN):
                self.prev = START if self.stack.pop() == CONTROL_PAREN else VALUE
            else:
                self.prev = VALUE
        elif value == "<":
            if self.prev == START and _JSX_TAG_START_RE.match(self.text, self.index):
                self.stack.append(JS)
                self.mode = TAG
            self._emit_token("other", "<", start)
            self.prev = START
        elif value == "{":
            self._emit_token("punct", "{", start)
            self._enter_js(JS, start)
        elif value == "}":
            popped = self.stack.pop() if self.stack and self.stack[-1] not in (PAREN, CONTROL_PAREN) else None
            if popped is not None:
                self.mode = popped
            is_js_brace = popped is None or popped == JS
            self._emit_token("punct" if is_js_brace else "other", "}", start)
            self.prev = START
        elif value == "`":
            self._emit_token("other", "`", start)
            self.mode = TEMPLATE
        else:
            self._emit_token("str", value[1:-1], start)
            self.prev = VALUE

    def _tag(self, token: Match[str]) -> None:
        value = token.group()
        self.index = token.end()
        if value.startswith(("//", "/*")):
            self._comment(token)
        elif value == "{":
            self._enter_js(TAG, token.start())
        elif value == "/>":
            self.mode, self.prev = self.stack.pop(), VALUE
        elif value == ">":
            self.mode = TEXT

    def _text(self, token: Match[str]) -> None:
        value = token.group()
        self.index = token.end()
        if value == "<":
            self.stack.append(TEXT)
            self.mode = TAG
        elif value == "{":
            self._enter_js(TEXT, token.start())
        else:
            self.mode, self.prev = self.stack.pop(), VALUE

    def _template(self, token: Match[str]) -> None:
        value = token.group()
        self.index = token.end()
        if value == "${":
            self._enter_js(TEMPLATE, token.start())
        elif value == "`":
            self.mode, self.prev = JS, VALUE


def js_comments(text: str) -> List[Tuple[int, str]]:
    """前端源码里的真实注释 (起始行, 原文)。"""
    return _JsLexer(text).run()


def js_code_tokens(text: str) -> List[JsToken]:
    """前端 JS/JSX 代码区的轻量词法记号流（剥离注释、正则、模板文本与 JSX 文本，保留字符串键与成员访问符号）。"""
    lexer = _JsLexer(text, collect_tokens=True)
    lexer.run()
    return lexer.tokens


def _comment_hits(
    rel_path: str,
    text: str,
    extract: Callable[[str], List[Tuple[int, str]]],
    rules: Tuple[Tuple[str, Pattern[str]], ...],
) -> List[Hit]:
    # 注释是源码的子串：全文都没有词表里的词时不必提取注释。
    if not any(pattern.search(text) for _, pattern in rules):
        return []
    hits: List[Hit] = []
    for line, comment in extract(text):
        for kind, pattern in rules:
            match = pattern.search(comment)
            if match is not None:
                hits.append(Hit(rel_path, kind, line + comment.count("\n", 0, match.start()), match.group()))
    return hits


_EXCUSE = ("excuse_comment", EXCUSE_RE)
_PY_RULES = (_EXCUSE, ("suppression_or_todo_comment", PY_SUPPRESS_RE))
_FORMAT_RULES = (("suppression_or_todo_comment", FORMAT_SKIP),)
_JS_RULES = (_EXCUSE, ("suppression_or_todo_comment", JS_SUPPRESS_RE))


def python_comment_hits(rel_path: str, text: str, *, format_only: bool = False) -> List[Hit]:
    return _comment_hits(rel_path, text, _python_comments, _FORMAT_RULES if format_only else _PY_RULES)


def frontend_comment_hits(rel_path: str, text: str) -> List[Hit]:
    return _comment_hits(rel_path, text, js_comments, _JS_RULES)
