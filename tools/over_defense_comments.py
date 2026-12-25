"""反过度防御扫描的注释规则：OD-C2 开脱注释（excuse_comment）与 OD-C1 屏蔽指令/待办（suppression_or_todo_comment）。

只取真实注释，不看字符串字面量与 JSX 文本：Python 用 tokenize 的 COMMENT 记号；前端 .css 用分支互斥、零回溯的
线性正则跳过转义斜杠/引号、单/双引号字符串（含转义与 CRLF 跨行）与无引号 `url(...)` 后提取 `/*...*/` 块注释；前端 .js/.jsx 用
`re.search` 跳到下一个有意义的记号，按四种模式取 `//...`、`/*...*/`：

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
- 屏蔽指令与待办标记（大小写不敏感）：Python 为 noqa、type: ignore、pyright: ignore 与格式跳过指令；前端 JS/JSX
  为 biome-ignore format（含多类别写法）、eslint-disable、@ts-ignore、@ts-expect-error，CSS 为 biome-ignore
  format（含多类别写法）；三者都查 TODO/FIXME/HACK/XXX。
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
_TODO_MARKERS = r"\b(?:TODO|FIXME|HACK|XXX)\b"
PY_SUPPRESS_RE = re.compile(
    FORMAT_SKIP.pattern + r"|\bnoqa\b|(?:type|pyright):\s*ignore|" + _TODO_MARKERS,
    re.IGNORECASE | re.ASCII,
)
JS_SUPPRESS_RE = re.compile(
    r"eslint-disable|@ts-ignore|@ts-expect-error|" + _TODO_MARKERS,
    re.IGNORECASE | re.ASCII,
)
CSS_SUPPRESS_RE = re.compile(_TODO_MARKERS, re.IGNORECASE | re.ASCII)
_BIOME_PREFIX_RE = re.compile(r"[Bb][Ii][Oo][Mm][Ee][-_][Ii][Gg][Nn][Oo][Rr][Ee](-ALL|-all|-START|-start|-END|-end)?")
_BIOME_STEP_RE = re.compile(r"[ \t]*(?:(:)|([^ \t:()]+))")
_BIOME_CATEGORY_RE = re.compile(r"[a-z][A-Za-z0-9]*(?:/[A-Za-z0-9_]+)*\Z")
_CSS_TOKEN_RE = re.compile(
    r"(/\*[\s\S]*?(?:\*/|\Z))"
    r"""|\\[\\/"']"""
    r'|"(?:[^"\\\r\n]|\\(?:\r\n|[\s\S]))*"'
    r"|'(?:[^'\\\r\n]|\\(?:\r\n|[\s\S]))*'"
    r"""|(?i:(?<![A-Za-z0-9_-])url\(\s*(?![\s"'])(?:[^"'()\\\s]|\\(?:\r\n|[\s\S]))+\s*\))"""
)

JS, TAG, TAG_SUPPRESSED, TEXT, TEMPLATE = "js", "tag", "tag_suppressed", "text", "template"
PAREN, CONTROL_PAREN, SUPPRESSED_PAREN = "paren", "control_paren", "suppressed_paren"
_PAREN_MODES = frozenset({PAREN, CONTROL_PAREN, SUPPRESSED_PAREN})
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
_JSX_TAG_NAME_RE = re.compile(r"([A-Za-z_$][\w$.-]*)")
_JSX_ATTR_NAME_RE = re.compile(r"([A-Za-z_:][\w:.-]*)\s*=\s*\Z")
_JSX_OBJ_KEY_RE = re.compile(r"([一-鿿A-Za-z0-9_$]*[一-鿿][一-鿿A-Za-z0-9_$]*)\s*:(?!:)")
# HTML / 原生 JSX 小写标签中面向用户的可见文本属性，供 scan_ui_copy 的 HTMLParser 共用。
HTML_VISIBLE_ATTRS = frozenset(
    {
        "alt",
        "aria-description",
        "aria-label",
        "aria-placeholder",
        "aria-roledescription",
        "aria-valuetext",
        "label",
        "placeholder",
        "title",
    }
)
# `<input>` 省略 type 或使用以下静态 type 时，静态 value / defaultValue 面向用户可见。
INPUT_VISIBLE_VALUE_TYPES = frozenset(
    {"", "text", "search", "url", "tel", "email", "number", "button", "submit", "reset"}
)
_DYNAMIC_INPUT_TYPE = "<dynamic>"
_DOM_SELECTOR_CALLS = frozenset({"querySelector", "querySelectorAll", "closest", "matches"})
_CALL_TARGET_RE = re.compile(r"([\w$]+)(?:\s*\?\.)?\s*\Z")
_URL_PREFIXES = ("/api/", "/workbench?", "/workbench/", "https://", "http://")
# React 自定义组件（大写标签）上属于样式/DOM/路由/协议的非可见结构属性。
_JSX_COMPONENT_STRUCTURAL_ATTRS = frozenset(
    {
        "aria-activedescendant",
        "aria-atomic",
        "aria-busy",
        "aria-checked",
        "aria-controls",
        "aria-current",
        "aria-describedby",
        "aria-disabled",
        "aria-expanded",
        "aria-haspopup",
        "aria-hidden",
        "aria-invalid",
        "aria-labelledby",
        "aria-live",
        "aria-modal",
        "aria-orientation",
        "aria-owns",
        "aria-pressed",
        "aria-readonly",
        "aria-required",
        "aria-selected",
        "aria-sort",
        "class",
        "className",
        "download",
        "field",
        "for",
        "formAction",
        "guardId",
        "href",
        "htmlFor",
        "icon",
        "id",
        "initialSection",
        "inputMode",
        "key",
        "kind",
        "layout",
        "method",
        "metric",
        "mode",
        "path",
        "ref",
        "rel",
        "role",
        "src",
        "target",
        "transfer",
        "type",
    }
)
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


def input_value_is_visible(input_type: Optional[str]) -> bool:
    if input_type is None:
        return True
    return input_type.strip().lower() in INPUT_VISIBLE_VALUE_TYPES


def _is_url_text(text: str) -> bool:
    return text.startswith(_URL_PREFIXES)


def _jsx_attr_visible(tag_name: str, attr_name: str) -> bool:
    if not attr_name:
        return False
    lower = attr_name.lower()
    if lower.startswith("data-") or lower == "style":
        return False
    if tag_name and tag_name[0].islower():
        return lower in HTML_VISIBLE_ATTRS
    return attr_name not in _JSX_COMPONENT_STRUCTURAL_ATTRS


class JsToken(NamedTuple):
    kind: str
    value: str
    line: int


class _OpenTag:
    __slots__ = ("name", "input_type", "input_values")

    def __init__(self, name: str) -> None:
        self.name = name
        self.input_type: Optional[str] = None
        self.input_values: List[Tuple[int, str]] = []


class _TemplateFrame:
    __slots__ = ("buf", "start_line", "open_line", "is_url", "head_emitted")

    def __init__(self, start_line: int) -> None:
        self.buf: List[str] = []
        self.start_line = start_line
        self.open_line = start_line
        self.is_url: Optional[bool] = None
        self.head_emitted = False


class _JsLexer:
    def __init__(self, text: str, collect_tokens: bool = False, collect_copy: bool = False) -> None:
        self.text = text
        self.comments: List[Tuple[int, str]] = []
        self.tokens: List[JsToken] = []
        self.copy_texts: List[Tuple[int, str]] = []
        self.collect_tokens = collect_tokens
        self.collect_copy = collect_copy
        self.stack: List[str] = []
        self._tag_stack: List[_OpenTag] = []
        self._elem_suppressed: List[bool] = []
        self._template_stack: List[_TemplateFrame] = []
        self._suppressed_depth = 0
        self.mode, self.prev, self.index = JS, START, 0
        self.word = ""
        self._call_word = ""
        self.line, self.counted = 1, 0

    def _line_at(self, offset: int) -> int:
        if offset > self.counted:
            self.line += self.text.count("\n", self.counted, offset)
            self.counted = offset
        return self.line

    def _emit_token(self, kind: str, value: str, offset: int) -> None:
        if self.collect_tokens:
            self.tokens.append(JsToken(kind, value, self._line_at(offset)))

    def _emit_copy_from_line(self, text: str, start_line: int) -> None:
        if not self.collect_copy or self._suppressed_depth > 0 or not text:
            return
        for line_offset, chunk in enumerate(text.split("\n")):
            stripped = chunk.strip()
            if stripped:
                self.copy_texts.append((start_line + line_offset, stripped))

    def _emit_copy_lines(self, text: str, base_offset: int) -> None:
        if not self.collect_copy or self._suppressed_depth > 0 or not text:
            return
        self._emit_copy_from_line(text, self._line_at(base_offset))

    def _flush_open_tag(self, tag: _OpenTag) -> None:
        if self.collect_copy and tag.name == "input" and tag.input_values and input_value_is_visible(tag.input_type):
            for start_line, raw_value in tag.input_values:
                self._emit_copy_from_line(raw_value, start_line)

    def _emit_gap_obj_keys(self, gap: str, base_offset: int) -> None:
        if not self.collect_copy or self._suppressed_depth > 0 or not gap:
            return
        for match in _JSX_OBJ_KEY_RE.finditer(gap):
            self.copy_texts.append((self._line_at(base_offset + match.start()), match.group(1)))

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
                    self._emit_gap_obj_keys(self.text[self.index :], self.index)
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
        self._emit_gap_obj_keys(gap, self.index)
        if value[0] in "/(<":
            kind, word = _tail(gap)
            if kind is not None:
                self.prev, self.word = kind, word
        if self.collect_copy and (value == "(" or value.startswith(("//", "/*"))) and gap.strip():
            call_match = _CALL_TARGET_RE.search(gap)
            self._call_word = call_match.group(1) if call_match is not None else ""
        self.index = token.end()
        if value.startswith(("//", "/*")):
            self._comment(token)
            return
        word, self.word = self.word, ""
        call_word, self._call_word = self._call_word, ""
        if value == "/":
            literal = _JS_REGEX_RE.match(self.text, start) if self.prev == START else None
            if literal is not None:
                self.index = literal.end()
            self._emit_token("other", "/", start)
            self.prev = START if literal is None else VALUE
        elif value == "(":
            self._emit_token("punct", "(", start)
            if word in _CONTROL_WORDS:
                self.stack.append(CONTROL_PAREN)
            elif self.collect_copy and call_word in _DOM_SELECTOR_CALLS:
                self._suppressed_depth += 1
                self.stack.append(SUPPRESSED_PAREN)
            else:
                self.stack.append(PAREN)
            self.prev = START
        elif value == ")":
            self._emit_token("punct", ")", start)
            if self.stack and self.stack[-1] in _PAREN_MODES:
                popped = self.stack.pop()
                if popped == SUPPRESSED_PAREN:
                    self._suppressed_depth -= 1
                self.prev = START if popped == CONTROL_PAREN else VALUE
            else:
                self.prev = VALUE
        elif value == "<":
            if self.prev == START and _JSX_TAG_START_RE.match(self.text, self.index):
                self.stack.append(JS)
                self.mode = TAG
                name_match = _JSX_TAG_NAME_RE.match(self.text, self.index)
                self._tag_stack.append(_OpenTag(name_match.group(1) if name_match is not None else ""))
            self._emit_token("other", "<", start)
            self.prev = START
        elif value == "{":
            self._emit_token("punct", "{", start)
            self._enter_js(JS, start)
        elif value == "}":
            popped = self.stack.pop() if self.stack and self.stack[-1] not in _PAREN_MODES else None
            if popped is not None:
                if popped == TAG_SUPPRESSED:
                    self._suppressed_depth -= 1
                    self.mode = TAG
                else:
                    self.mode = popped
                    if popped == TEMPLATE and self.collect_copy:
                        self._template_stack[-1].start_line = self._line_at(self.index)
            is_js_brace = popped is None or popped == JS
            self._emit_token("punct" if is_js_brace else "other", "}", start)
            self.prev = START
        elif value == "`":
            self._emit_token("other", "`", start)
            self.mode = TEMPLATE
            if self.collect_copy or self.collect_tokens:
                self._template_stack.append(_TemplateFrame(self._line_at(self.index)))
        else:
            raw = value[1:-1]
            self._emit_token("str", raw, start)
            if not _is_url_text(raw):
                self._emit_copy_lines(raw, start)
            self.prev = VALUE

    def _tag(self, token: Match[str]) -> None:
        value, start = token.group(), token.start()
        gap_start = self.index
        gap = self.text[gap_start:start]
        self.index = token.end()
        if value.startswith(("//", "/*")):
            self._comment(token)
        elif value == "{":
            attr_match = _JSX_ATTR_NAME_RE.search(gap)
            tag = self._tag_stack[-1]
            attr_name = attr_match.group(1) if attr_match is not None else ""
            if attr_match is not None:
                self._emit_token("jsx_attr", attr_name, gap_start + attr_match.start(1))
            if self.collect_copy and tag.name == "input" and attr_name.lower() == "type":
                tag.input_type = _DYNAMIC_INPUT_TYPE
            if self.collect_copy and attr_name and not _jsx_attr_visible(tag.name, attr_name):
                self._suppressed_depth += 1
                self._enter_js(TAG_SUPPRESSED, start)
            else:
                self._enter_js(TAG, start)
        elif value == "/>":
            self._flush_open_tag(self._tag_stack.pop())
            self.mode, self.prev = self.stack.pop(), VALUE
        elif value == ">":
            tag = self._tag_stack.pop()
            self._flush_open_tag(tag)
            suppress_body = self.collect_copy and tag.name == "style"
            self._elem_suppressed.append(suppress_body)
            if suppress_body:
                self._suppressed_depth += 1
            self.mode = TEXT
        elif self.collect_copy:
            attr_match = _JSX_ATTR_NAME_RE.search(gap)
            attr_name = attr_match.group(1) if attr_match is not None else ""
            tag = self._tag_stack[-1]
            raw = value[1:-1]
            if tag.name == "input":
                if attr_name.lower() == "type":
                    tag.input_type = raw
                    return
                if attr_name in ("value", "defaultValue"):
                    tag.input_values.append((self._line_at(start), raw))
                    return
            if _jsx_attr_visible(tag.name, attr_name):
                self._emit_copy_lines(raw, start)

    def _text(self, token: Match[str]) -> None:
        value, start = token.group(), token.start()
        if self.collect_copy:
            self._emit_copy_lines(self.text[self.index : start], self.index)
        self.index = token.end()
        if value == "<":
            self.stack.append(TEXT)
            self.mode = TAG
            name_match = _JSX_TAG_NAME_RE.match(self.text, self.index)
            self._tag_stack.append(_OpenTag(name_match.group(1) if name_match is not None else ""))
        elif value == "{":
            self._enter_js(TEXT, start)
        else:
            if self._elem_suppressed.pop():
                self._suppressed_depth -= 1
            self.mode, self.prev = self.stack.pop(), VALUE

    def _template(self, token: Match[str]) -> None:
        value, start = token.group(), token.start()
        if self.collect_copy or self.collect_tokens:
            frame = self._template_stack[-1]
            if value.startswith("\\"):
                frame.buf.append(self.text[self.index : token.end()])
            else:
                frame.buf.append(self.text[self.index : start])
                segment = "".join(frame.buf)
                frame.buf.clear()
                if self.collect_tokens and not frame.head_emitted:
                    frame.head_emitted = True
                    self.tokens.append(JsToken("tpl_head" if value == "${" else "tpl_static", segment, frame.open_line))
                if self.collect_copy:
                    if frame.is_url is None:
                        frame.is_url = _is_url_text(segment)
                        if frame.is_url:
                            self._suppressed_depth += 1
                    self._emit_copy_from_line(segment, frame.start_line)
        self.index = token.end()
        if value == "${":
            self._enter_js(TEMPLATE, start)
        elif value == "`":
            if self.collect_copy or self.collect_tokens:
                popped_frame = self._template_stack.pop()
                if self.collect_copy and popped_frame.is_url:
                    self._suppressed_depth -= 1
            self.mode, self.prev = JS, VALUE


def css_comments(text: str) -> List[Tuple[int, str]]:
    """前端 CSS 源码里的真实块注释 (起始行, 原文)。"""
    comments: List[Tuple[int, str]] = []
    line, counted = 1, 0
    for match in _CSS_TOKEN_RE.finditer(text):
        comment = match.group(1)
        if comment is None:
            continue
        start = match.start()
        line += text.count("\n", counted, start)
        counted = start
        comments.append((line, comment))
    return comments


def js_comments(text: str) -> List[Tuple[int, str]]:
    """前端源码里的真实注释 (起始行, 原文)。"""
    return _JsLexer(text).run()


def js_code_tokens(text: str) -> List[JsToken]:
    """前端 JS/JSX 代码区的轻量词法记号流（剥离注释、正则、模板非首段文本与 JSX 文本，保留 str、tpl_head、tpl_static、jsx_attr 与成员访问符号）。"""
    lexer = _JsLexer(text, collect_tokens=True)
    lexer.run()
    return lexer.tokens


def js_copy_texts(text: str) -> List[Tuple[int, str]]:
    """前端 JS/JSX 里的用户可见文案候选 (行号, 文本)：字符串字面量、模板文本段、JSX 文本、中文对象键与可见 JSX 属性。"""
    lexer = _JsLexer(text, collect_copy=True)
    lexer.run()
    return lexer.copy_texts


def _match_biome_header(stripped: str, offset: int, comment: str) -> Optional[Tuple[int, str]]:
    prefix = _BIOME_PREFIX_RE.match(stripped)
    if prefix is None:
        return None
    suffix = prefix.group(1)
    canonical = "biome-ignore" if suffix is None else f"biome-ignore{suffix.lower()}"
    if canonical not in comment:
        return None
    pos, end = prefix.end(), len(stripped)
    hit_end: Optional[int] = None
    while pos < end:
        step = _BIOME_STEP_RE.match(stripped, pos)
        if step is None:
            return None
        colon = step.group(1)
        pos = step.end()
        if colon is not None:
            if hit_end is None or not stripped[pos:].strip():
                return None
            return offset, stripped[:hit_end]
        category = step.group(2)
        if category == "format":
            if hit_end is None:
                hit_end = pos
        elif category.startswith("format/") or _BIOME_CATEGORY_RE.match(category) is None:
            return None
        if pos < end and stripped[pos] == "(":
            close = stripped.find(")", pos + 1)
            if close == -1:
                return None
            pos = close + 1
    return None


def biome_format_skip(comment: str) -> Optional[Tuple[int, str]]:
    """解析单条 JS/CSS 注释是否含 Biome 格式化抑制指令；命中返回 (起始偏移, 前缀至首个 format 类别的片段)。"""
    if comment.startswith("//"):
        line_body = comment[2:].split("\n", 1)[0].split("\r", 1)[0]
        stripped = line_body.lstrip()
        return _match_biome_header(stripped, 2 + len(line_body) - len(stripped), comment)
    if not comment.startswith("/*"):
        return None
    inner = comment[2:-2] if comment.endswith("*/") else comment[2:]
    pos, inner_len = 0, len(inner)
    while pos <= inner_len:
        nl = inner.find("\n", pos)
        if nl == -1:
            raw_end, next_pos = inner_len, inner_len + 1
        else:
            raw_end = nl - 1 if nl > pos and inner[nl - 1] == "\r" else nl
            next_pos = nl + 1
        line_body = inner[pos:raw_end]
        stripped = line_body.lstrip()
        if stripped.startswith("*"):
            stripped = stripped.lstrip("*").lstrip()
        matched = _match_biome_header(stripped, 2 + pos + len(line_body) - len(stripped), comment)
        if matched is not None:
            return matched
        pos = next_pos
    return None


class _CommentRule(NamedTuple):
    kind: str
    prefilter: Callable[[str], bool]
    match: Callable[[str], Optional[Tuple[int, str]]]


def _regex_rule(kind: str, pattern: Pattern[str]) -> _CommentRule:
    def _match(comment: str) -> Optional[Tuple[int, str]]:
        hit = pattern.search(comment)
        return None if hit is None else (hit.start(), hit.group())

    return _CommentRule(kind, lambda text: pattern.search(text) is not None, _match)


def _frontend_suppress_rule(pattern: Pattern[str]) -> _CommentRule:
    def _prefilter(text: str) -> bool:
        return "biome-ignore" in text or pattern.search(text) is not None

    def _match(comment: str) -> Optional[Tuple[int, str]]:
        biome = biome_format_skip(comment)
        if biome is not None:
            return biome
        hit = pattern.search(comment)
        return None if hit is None else (hit.start(), hit.group())

    return _CommentRule("suppression_or_todo_comment", _prefilter, _match)


def _comment_hits(
    rel_path: str,
    text: str,
    extract: Callable[[str], List[Tuple[int, str]]],
    rules: Tuple[_CommentRule, ...],
) -> List[Hit]:
    # 注释是源码的子串：全文都没有词表里的词时不必提取注释。
    if not any(rule.prefilter(text) for rule in rules):
        return []
    hits: List[Hit] = []
    for line, comment in extract(text):
        for rule in rules:
            matched = rule.match(comment)
            if matched is not None:
                offset, symbol = matched
                hits.append(Hit(rel_path, rule.kind, line + comment.count("\n", 0, offset), symbol))
    return hits


_EXCUSE = _regex_rule("excuse_comment", EXCUSE_RE)
_PY_RULES = (_EXCUSE, _regex_rule("suppression_or_todo_comment", PY_SUPPRESS_RE))
_FORMAT_RULES = (_regex_rule("suppression_or_todo_comment", FORMAT_SKIP),)
_JS_RULES = (_EXCUSE, _frontend_suppress_rule(JS_SUPPRESS_RE))
_CSS_RULES = (_EXCUSE, _frontend_suppress_rule(CSS_SUPPRESS_RE))


def python_comment_hits(rel_path: str, text: str, *, format_only: bool = False) -> List[Hit]:
    return _comment_hits(rel_path, text, _python_comments, _FORMAT_RULES if format_only else _PY_RULES)


def frontend_comment_hits(rel_path: str, text: str) -> List[Hit]:
    if rel_path.endswith(".css"):
        return _comment_hits(rel_path, text, css_comments, _CSS_RULES)
    return _comment_hits(rel_path, text, js_comments, _JS_RULES)
