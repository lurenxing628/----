"""Input and diagnostic contracts for a read-only route preview."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, Dict, List, NoReturn, Tuple, TypedDict

from core.models.process_route_text import (
    MAX_ROUTE_TEXT_BYTES,
    MISSING_START_SEQ_ERROR,
    check_route_capacity,
    missing_tail_op_error,
    parse_explicit_route,
    preprocess_route_string,
    route_tokens,
    serialize_route_rows,
)
from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.key_sets import keys_conform
from core.shared.strict_parse import JS_SAFE_INT_MAX

# PartOperations.seq is an exact JSON-safe positive integer (1..JS_SAFE_INT_MAX).
MAX_ROUTE_SEQUENCE = JS_SAFE_INT_MAX
_EMPTY_ROUTE_MESSAGE = "这条工艺路线里没有可检查的工序。请先填写工序。"


def route_diagnostic(code, message, *, severity="error", sequence=None):
    result = {"code": code, "severity": severity, "message": message}
    if sequence is not None:
        result["sequence"] = sequence
    return result


def _reject_route_too_large() -> NoReturn:
    raise WorkbenchCommandRejected("route_too_large", "路线文字不能超过256 KiB（UTF-8），未截断。", 413)


def check_decoded_route_size(text: str) -> int:
    size = len(text.encode("utf-8"))
    if size > MAX_ROUTE_TEXT_BYTES:
        _reject_route_too_large()
    return size


def utf8_route_size(text: str) -> int:
    if "\x00" in text:
        raise WorkbenchCommandRejected("invalid_input", "路线文字包含不支持的空字符，不能保存。", 422)
    try:
        return check_decoded_route_size(text)
    except UnicodeEncodeError:
        raise WorkbenchCommandRejected("invalid_input", "路线文字包含无效Unicode字符。", 422) from None


def route_sequence(value):
    if type(value) is str:
        if not (value.isascii() and value.isdecimal()):
            return None
        digits = value.lstrip("0") or "0"
        if len(digits) > 16:
            return None
        value = int(digits)
    return value if type(value) is int and 1 <= value <= MAX_ROUTE_SEQUENCE else None


def append_duplicate_diagnostics(sequences, diagnostics):
    for seq, count in sorted(Counter(sequences).items()):
        if count > 1:
            diagnostics.append(
                route_diagnostic("duplicate_sequence", f"工序号{seq}重复出现，未自动合并或丢弃。", sequence=seq)
            )


class ProcessRoutePreviewInput(TypedDict):
    mode: str
    compact: bool
    route_raw: str
    rows: List[Tuple[int, str]]
    diagnostics: List[Dict[str, Any]]


def _object(value, keys):
    if not keys_conform(value, keys):
        raise WorkbenchCommandRejected("invalid_input", "预检内容缺少必填项或含有多余项，请刷新页面后重试。", 400)


def _segment_ambiguities(segment: str) -> bool:
    # Validate BEFORE the legacy normalizer can erase a sign or join two numbers/names.
    spacing = re.sub(r"[\-—–→>＞]", "", segment)
    return (
        re.search(r"^\s*[+\-−]\s*\d|\s[+\-−]\d|\d[.．]\d|\d[eE][+\-]?\d", segment) is not None
        or re.search(r"\d\s+\d|[^\d\s]\s+[^\d\s]", spacing) is not None
    )


def _explicit_rows(explicit: List[Tuple[str, str]], diagnostics: List[Dict[str, Any]]) -> List[Tuple[int, str]]:
    result: List[Tuple[int, str]] = []
    sequences: List[int] = []
    for raw_seq, name in explicit:
        seq = route_sequence(raw_seq)
        if seq is None:
            diagnostics.append(route_diagnostic("invalid_sequence", "工序号必须是正整数，而且不能超出可用范围。"))
            continue
        sequences.append(seq)
        if not name.strip():
            diagnostics.append(route_diagnostic("missing_operation_name", f"工序{seq}缺少工种名称。", sequence=seq))
        elif "\r" in name or "\n" in name:
            diagnostics.append(
                route_diagnostic("invalid_operation_name", f"工序{seq}的工种名称不能包含换行符。", sequence=seq)
            )
        else:
            result.append((seq, name))
    append_duplicate_diagnostics(sequences, diagnostics)
    return result


def _segment_diagnostics(segment: str, normalized: str, tail, diagnostics: List[Dict[str, Any]]) -> None:
    if re.match(r"^\d", normalized) is None:
        diagnostics.append(route_diagnostic("missing_sequence", MISSING_START_SEQ_ERROR))
    if tail is not None:
        diagnostics.append(
            route_diagnostic(
                "missing_operation_name",
                missing_tail_op_error(tail.group(1)),
                sequence=route_sequence(tail.group(1)),
            )
        )
    if _segment_ambiguities(segment):
        diagnostics.append(
            route_diagnostic(
                "ambiguous_route_format",
                "工艺路线里有符号、小数、指数或空格，拼不出明确的工序。请改用逐行填工序号和工种名。",
            )
        )


def _append_compact_tokens(
    tokens: List[Tuple[str, str]],
    operations: List[Tuple[int, str]],
    sequences: List[int],
    diagnostics: List[Dict[str, Any]],
) -> None:
    for seq, name in tokens:
        sequence = route_sequence(seq)
        if sequence is None:
            diagnostics.append(route_diagnostic("invalid_sequence", "工序号必须是正整数，而且不能超出可用范围。"))
        else:
            sequences.append(sequence)
            operations.append((sequence, name.strip()))


def _append_compact_tail(tail, sequences: List[int], diagnostics: List[Dict[str, Any]]) -> None:
    if tail is None:
        return
    sequence = route_sequence(tail.group(1))
    if sequence is None:
        diagnostics.append(route_diagnostic("invalid_sequence", "最后一道工序号必须是正整数，而且不能超出可用范围。"))
    else:
        sequences.append(sequence)


def _compact_rows(raw: str, diagnostics: List[Dict[str, Any]]) -> List[Tuple[int, str]]:
    operations: List[Tuple[int, str]] = []
    sequences: List[int] = []
    input_count = 0
    # Hard boundaries must survive until each fragment's missing prefix/tail is diagnosed.
    for segment in re.split(r"[,，、;；\r\n]", raw):
        normalized = preprocess_route_string(segment)
        if not normalized:
            continue
        # Bound digit runs before the formal regexes; an invalid huge token becomes
        # a diagnosed invalid zero, never an expensive regex/int conversion.
        normalized = re.sub(r"\d{20,}", lambda match: str(route_sequence(match.group()) or 0), normalized)
        tokens = route_tokens(normalized)
        tail = re.search(r"(\d+)$", normalized)
        input_count += max(1, len(tokens) + bool(tail))
        check_route_capacity(input_count)
        _segment_diagnostics(segment, normalized, tail, diagnostics)
        _append_compact_tokens(tokens, operations, sequences, diagnostics)
        _append_compact_tail(tail, sequences, diagnostics)
    append_duplicate_diagnostics(sequences, diagnostics)
    return operations


def _text_rows(raw: str, diagnostics: List[Dict[str, Any]]) -> Tuple[List[Tuple[int, str]], bool]:
    try:
        explicit = parse_explicit_route(raw)
    except WorkbenchCommandRejected:
        raise
    except ValueError as exc:
        diagnostics.append(route_diagnostic("explicit_route_invalid", str(exc)))
        return [], False
    return (
        (_explicit_rows(explicit, diagnostics), False)
        if explicit is not None
        else (_compact_rows(raw, diagnostics), True)
    )


def _structured_name_warnings(rows: List[Tuple[int, str]], diagnostics: List[Dict[str, Any]]) -> None:
    for seq, name in rows:
        normalized = preprocess_route_string(str(seq) + name)
        if (
            any(char.isdecimal() for char in name)
            or route_tokens(normalized) != [(str(seq), name)]
            or ";" in name
            or "；" in name
        ):
            diagnostics.append(
                route_diagnostic(
                    "structured_name_preserved",
                    "工种名称已原样保留；系统会在整条路线中保留工序号和名称的边界，可直接导出后继续维护。",
                    severity="warning",
                    sequence=seq,
                )
            )


def _row_input(rows) -> ProcessRoutePreviewInput:
    if type(rows) is not list:
        raise WorkbenchCommandRejected("invalid_input", "工艺内容必须逐行提交。", 422)
    check_route_capacity(len(rows))
    operations, diagnostics, raw_rows, sequences = [], [], [], []
    total_bytes = 0
    for index, row in enumerate(rows, 1):
        _object(row, {"seq", "op_type_name"})
        seq, name = row["seq"], row["op_type_name"]
        if type(seq) is not int or type(name) is not str:
            raise WorkbenchCommandRejected("invalid_input", "序号必须是整数且不能是bool，工种名称必须是文字。", 422)
        total_bytes += utf8_route_size(name)
        if total_bytes > MAX_ROUTE_TEXT_BYTES:
            _reject_route_too_large()
        # Check magnitude before formatting potentially enormous Python integers.
        if route_sequence(seq) is None:
            diagnostics.append(
                route_diagnostic("invalid_sequence", f"第 {index} 行的工序号必须是正整数，而且不能过大。")
            )
            continue
        sequences.append(seq)
        if not name.strip():
            raw_rows.append((seq, ""))
            diagnostics.append(route_diagnostic("missing_operation_name", f"工序{seq}缺少工种名称。", sequence=seq))
            continue
        if "\r" in name or "\n" in name:
            diagnostics.append(
                route_diagnostic("invalid_operation_name", f"工序{seq}的工种名称不能包含换行符。", sequence=seq)
            )
            continue
        raw_rows.append((seq, name))
        operations.append((seq, name))
    raw = serialize_route_rows(raw_rows)
    check_decoded_route_size(raw)
    append_duplicate_diagnostics(sequences, diagnostics)
    _structured_name_warnings(operations, diagnostics)
    if not operations:
        diagnostics.append(route_diagnostic("empty_route", _EMPTY_ROUTE_MESSAGE))
    return {"mode": "rows", "compact": False, "route_raw": raw, "rows": operations, "diagnostics": diagnostics}


def _admit_parsed_route_text(raw: str) -> ProcessRoutePreviewInput:
    diagnostics: List[Dict[str, Any]] = []
    rows, compact = _text_rows(raw, diagnostics)
    if not rows:
        diagnostics.append(route_diagnostic("empty_route", _EMPTY_ROUTE_MESSAGE))
    return {"mode": "text", "compact": compact, "route_raw": raw, "rows": rows, "diagnostics": diagnostics}


def admit_decoded_route_text(raw: str) -> ProcessRoutePreviewInput:
    check_decoded_route_size(raw)
    return _admit_parsed_route_text(raw)


def admit_route_text(raw: Any) -> ProcessRoutePreviewInput:
    if type(raw) is not str:
        raise WorkbenchCommandRejected("invalid_input", "route_raw必须是文字。", 422)
    utf8_route_size(raw)
    return _admit_parsed_route_text(raw)


def matches_admitted_route(admitted: ProcessRoutePreviewInput, raw_route: Any) -> bool:
    """Return True iff ``raw_route`` is type-identical to the exact request that produced ``admitted``."""
    mode = admitted["mode"]
    if mode == "text":
        return (
            keys_conform(raw_route, ("mode", "route_raw"))
            and type(raw_route["mode"]) is str
            and raw_route["mode"] == "text"
            and type(raw_route["route_raw"]) is str
            and raw_route["route_raw"] == admitted["route_raw"]
        )
    if not (
        keys_conform(raw_route, ("mode", "rows"))
        and type(raw_route["mode"]) is str
        and raw_route["mode"] == "rows"
        and type(raw_route["rows"]) is list
        and len(raw_route["rows"]) == len(admitted["rows"])
    ):
        return False
    for item, (seq, name) in zip(raw_route["rows"], admitted["rows"]):
        if not (
            keys_conform(item, ("seq", "op_type_name"))
            and type(item["seq"]) is int
            and item["seq"] == seq
            and type(item["op_type_name"]) is str
            and item["op_type_name"] == name
        ):
            return False
    return True


def normalize_route_preview_input(body) -> ProcessRoutePreviewInput:
    if type(body) is not dict or type(body.get("mode")) is not str or body["mode"] not in ("text", "rows"):
        raise WorkbenchCommandRejected("invalid_input", "预检mode必须是text或rows。", 400)
    mode = body["mode"]
    _object(body, {"mode", "route_raw"} if mode == "text" else {"mode", "rows"})
    if mode == "rows":
        return _row_input(body["rows"])
    return admit_route_text(body["route_raw"])
