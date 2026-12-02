"""Lossless serialization and lexical tokenization for process route text."""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from core.models.enums import PYTHON38_ISSPACE_CODEPOINTS
from core.models.workbench_command import WorkbenchCommandRejected

MAX_ROUTE_OPERATIONS = 2000
MAX_ROUTE_TEXT_BYTES = 256 * 1024
MISSING_START_SEQ_ERROR = "工艺路线格式无效：必须以工序号开头"


def check_route_capacity(count: int) -> None:
    if count > MAX_ROUTE_OPERATIONS:
        raise WorkbenchCommandRejected("route_too_large", "工艺路线最多允许2000道输入，未截断。", 413)


def missing_tail_op_error(seq: str) -> str:
    return f"工艺路线尾部工序号 {seq} 缺少工种名"


_ROUTE_SPACE_CHARS = "".join(chr(cp) for cp in PYTHON38_ISSPACE_CODEPOINTS)
_ROUTE_SPACE_SET = frozenset(_ROUTE_SPACE_CHARS)
_HORIZONTAL_SPACE_CHARS = "".join(
    chr(cp) for cp in PYTHON38_ISSPACE_CODEPOINTS if cp not in (0x0A, 0x0D)
)
_HORIZONTAL_SPACE_SET = frozenset(_HORIZONTAL_SPACE_CHARS)
_HORIZONTAL_SPACE_RE = "[" + re.escape(_HORIZONTAL_SPACE_CHARS) + "]*"

# 需要移除的分隔符（空格、逗号、顿号、破折号、箭头等）
# 紧凑与显式词法边界均保留 Unicode 十进制数字 \d，统一由唯一值域函数 route_sequence 拒收非 ASCII 序号，防静默吞工序。
SEPARATORS = "[" + re.escape(_ROUTE_SPACE_CHARS) + r",，、\-—–→>＞]+"
ROUTE_TOKEN_PATTERN = r"(\d+)([^\d]+)"
EXPLICIT_ROUTE_PREFIX = re.compile(r"(\d+)" + _HORIZONTAL_SPACE_RE + r"[:：]")
_EXPLICIT_ROUTE_PROBE = re.compile(r"\d" + _HORIZONTAL_SPACE_RE + r"[:：]")


def _skip_route_space(text: str, cursor: int, *, horizontal: bool = False) -> int:
    allowed = _HORIZONTAL_SPACE_SET if horizontal else _ROUTE_SPACE_SET
    while cursor < len(text) and text[cursor] in allowed:
        cursor += 1
    return cursor


def _quoted_route_name(text: str, cursor: int) -> Tuple[str, int]:
    name = []
    while cursor < len(text):
        char = text[cursor]
        cursor += 1
        if char != '"':
            name.append(char)
        elif cursor < len(text) and text[cursor] == '"':
            name.append('"')
            cursor += 1
        else:
            cursor = _skip_route_space(text, cursor, horizontal=True)
            if cursor < len(text) and text[cursor] not in ";；\r\n":
                raise ValueError("工序名称后请用分号或换行分隔下一道工序。原输入已保留。")
            return "".join(name), cursor
    raise ValueError("工序名称的引号没有成对结束。请核对名称，原输入已保留。")


def _explicit_route_name(text: str, cursor: int) -> Tuple[str, int]:
    cursor = _skip_route_space(text, cursor, horizontal=True)
    if cursor < len(text) and text[cursor] == '"':
        return _quoted_route_name(text, cursor + 1)
    start = cursor
    while cursor < len(text) and text[cursor] not in ";；\r\n":
        cursor += 1
    name = text[start:cursor].strip(_ROUTE_SPACE_CHARS)
    if '"' in name:
        raise ValueError("名称中的引号需要成对填写；也可以切到逐行表格输入名称。原输入已保留。")
    return name, cursor


def parse_explicit_route(text: str) -> Optional[List[Tuple[str, str]]]:
    """Return explicit (sequence text, name) rows, or None for legacy input.

    A colon separates the sequence from a name that may contain digits/spaces.
    Semicolons/newlines separate operations. Quoted names use doubled quotes.
    Mixed or incomplete explicit rows are rejected, never reparsed as compact text.
    """
    if _EXPLICIT_ROUTE_PROBE.search(text) is None:
        return None
    rows: List[Tuple[str, str]] = []
    cursor, size = 0, len(text)
    while cursor < size:
        cursor = _skip_route_space(text, cursor)
        if cursor == size:
            break
        if len(rows) >= MAX_ROUTE_OPERATIONS and text[cursor] not in ";；":
            check_route_capacity(len(rows) + 1)
        prefix = EXPLICIT_ROUTE_PREFIX.match(text, cursor)
        if prefix is None:
            raise ValueError("请在每道工序号后加冒号，例如“10: 车削；20: 热处理”。原输入已保留。")
        seq = prefix.group(1)
        name, cursor = _explicit_route_name(text, prefix.end())
        rows.append((seq, name))
        if cursor < size:
            cursor += 1
    return rows


def preprocess_route_string(route_string: str) -> str:
    """预处理紧凑工艺路线字符串（移除空白与分隔符，不将全角数字静默转为半角）。"""
    return re.sub(SEPARATORS, "", route_string)


def route_format_errors(normalized: str) -> List[str]:
    errors: List[str] = []
    if re.match(r"^\d", normalized) is None:
        errors.append(MISSING_START_SEQ_ERROR)
    tail_m = re.search(r"(\d+)$", normalized)
    if tail_m:
        errors.append(missing_tail_op_error(tail_m.group(1)))
    return errors


def route_tokens(normalized: str) -> List[Tuple[str, str]]:
    return re.findall(ROUTE_TOKEN_PATTERN, normalized)


def _quote_route_name(name: str) -> str:
    if any(char in name for char in ';；"') or name != name.strip():
        return '"' + name.replace('"', '""') + '"'
    return name


def serialize_route_rows(rows: Iterable[Tuple[Any, str]]) -> str:
    return "；".join(f"{seq}: {_quote_route_name(name)}" for seq, name in rows)


def export_route_text(operations: Sequence[Dict[str, Any]], part: Dict[str, Any]) -> Any:
    if not operations:
        return part["route_raw"]
    quoted = [(row["seq"], _quote_route_name(row["op_type_name"])) for row in operations]
    readable = "；".join(f"{seq}: {name}" for seq, name in quoted)
    if len(readable.encode("utf-8")) <= MAX_ROUTE_TEXT_BYTES:
        return readable
    compact = ";".join(f"{seq}:{name}" for seq, name in quoted)
    if len(compact.encode("utf-8")) <= MAX_ROUTE_TEXT_BYTES:
        return compact
    return part["route_raw"]
