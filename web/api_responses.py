"""工作台 JSON 信封：失败与查询成功两种响应形态，绝不从跳转或 HTML 推断"已保存"。

web 根辅助模块：依赖 Flask 与中立 JSON/错误合同，供 routes / bootstrap 共同使用。
"""

from __future__ import annotations

import uuid
from typing import Any, Callable, Iterable, List, Mapping, Optional, Tuple

from flask import Response

from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.strict_json import canonical_json
from web.public_token_registry import PUBLIC_TOKEN_LENGTH


def encode_json_bytes(value) -> bytes:
    """Encode ``value`` into canonical compact UTF-8 JSON bytes."""
    return canonical_json(value).encode("utf-8")


def encode_object_with_preencoded_field(
    data_without_field: Mapping[str, Any],
    field_name: str,
    field_bytes: bytes,
) -> Tuple[bytes, ...]:
    """Assemble canonical compact UTF-8 JSON object chunks splicing pre-encoded ``field_bytes`` at ``field_name``."""
    before = {key: value for key, value in data_without_field.items() if key < field_name}
    after = {key: value for key, value in data_without_field.items() if key > field_name}
    field_key_bytes = encode_json_bytes(field_name) + b":"
    chunks: List[bytes] = []
    if before:
        chunks.append(encode_json_bytes(before)[:-1])
        chunks.append(b"," + field_key_bytes)
    else:
        chunks.append(b"{" + field_key_bytes)
    chunks.append(field_bytes)
    if after:
        chunks.append(b"," + encode_json_bytes(after)[1:])
    else:
        chunks.append(b"}")
    return tuple(chunks)


def json_response(
    payload,
    *,
    byte_limit=None,
    too_large_code="query_too_large",
    too_large_message="这次要读的数据超过上限，请缩小范围后重试。",
    status=200,
):
    """Encode the actual HTTP envelope once and send those same UTF-8 bytes."""
    content = encode_json_bytes(payload)
    if byte_limit is not None and len(content) > byte_limit:
        raise WorkbenchCommandRejected(too_large_code, too_large_message, 413)
    return Response(
        content,
        status=status,
        content_type="application/json; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


def failure_payload(code, message, status, *, fields=None, conflicts=None, row_number=None, request_ref=None):
    reference = request_ref or uuid.uuid4().hex
    error = {
        "code": code,
        "message": message,
        "fields": fields or [],
        "retryable": status >= 500,
        "request_ref": reference,
    }
    if conflicts:
        error["conflicts"] = conflicts
    if row_number is not None:
        error["row_number"] = row_number
    return {"ok": False, "committed": False, "error": error}


def failure(code, message, status, *, fields=None, conflicts=None, row_number=None, request_ref=None):
    return json_response(
        failure_payload(
            code, message, status, fields=fields, conflicts=conflicts, row_number=row_number, request_ref=request_ref
        ),
        status=status,
    )


def log_maintenance_detection_failure(logger: Any, exc: BaseException) -> str:
    request_ref = uuid.uuid4().hex
    logger.error(
        "系统状态检测失败，已中止请求 request_ref=%s：%s",
        request_ref,
        exc.__cause__ if exc.__cause__ is not None else exc,
    )
    return request_ref


def maintenance_detection_failure(logger: Any, exc: BaseException) -> Response:
    request_ref = log_maintenance_detection_failure(logger, exc)
    return failure(
        "request_failed",
        "系统状态检测失败，这次操作没有执行。请稍后重试；仍不行请联系维护人员，并告知下方编号。",
        500,
        request_ref=request_ref,
    )


def _query_meta(snapshot):
    return {
        "request_ref": uuid.uuid4().hex,
        "source": "production",
        "time_basis": "factory_local",
        **snapshot,
    }


def _normalize_warnings(warnings):
    return warnings if isinstance(warnings, list) else list(warnings)


def query_payload(data, snapshot, warnings=()):
    return {
        "ok": True,
        "schema_version": 1,
        "data": data,
        "meta": _query_meta(snapshot),
        "warnings": _normalize_warnings(warnings),
    }


def query_envelope_tail(snapshot, warnings=()) -> bytes:
    return (
        b',"meta":'
        + encode_json_bytes(_query_meta(snapshot))
        + b',"ok":true,"schema_version":1,"warnings":'
        + encode_json_bytes(_normalize_warnings(warnings))
        + b"}"
    )


def query_envelope_chunks(data_chunks: Iterable[bytes], snapshot, warnings=()) -> Tuple[bytes, ...]:
    """Assemble canonical ``query_payload`` UTF-8 chunks without copying or re-encoding ``data_chunks``."""
    return (b'{"data":', *data_chunks, query_envelope_tail(snapshot, warnings))


def deferred_envelope_tail(as_of_text: str, warnings=()) -> Tuple[bytes, bytes, int]:
    """Canonical ``query_payload`` tail split around an unissued ``PUBLIC_TOKEN_LENGTH``-byte ASCII ``snapshot_ref``."""
    prefix = (
        b',"meta":{"as_of":'
        + encode_json_bytes(as_of_text)
        + b',"request_ref":"'
        + uuid.uuid4().hex.encode("ascii")
        + b'","snapshot_ref":"'
    )
    suffix = (
        b'","source":"production","time_basis":"factory_local"},"ok":true,"schema_version":1,"warnings":'
        + encode_json_bytes(_normalize_warnings(warnings))
        + b"}"
    )
    return prefix, suffix, len(prefix) + PUBLIC_TOKEN_LENGTH + len(suffix)


def checked_query_response(parts: Tuple[bytes, ...], total: int) -> Response:
    """Return an HTTP 200 JSON response from pre-measured UTF-8 chunks without re-encoding or re-summing."""
    return Response(
        parts,
        status=200,
        content_type="application/json; charset=utf-8",
        headers={"Cache-Control": "no-store", "Content-Length": str(total)},
    )


def query_success_chunks(
    data_chunks: Iterable[bytes],
    snapshot,
    warnings=(),
    *,
    byte_limit: Optional[int],
    too_large_code="query_too_large",
    too_large_message="这次要读的数据超过上限，请缩小范围后重试。",
) -> Response:
    parts = query_envelope_chunks(data_chunks, snapshot, warnings)
    total = sum(len(chunk) for chunk in parts)
    if byte_limit is not None and total > byte_limit:
        raise WorkbenchCommandRejected(too_large_code, too_large_message, 413)
    return checked_query_response(parts, total)


def query_success_bytes(
    data_bytes: bytes,
    snapshot,
    warnings=(),
    *,
    byte_limit: Optional[int],
    too_large_code="query_too_large",
    too_large_message="这次要读的数据超过上限，请缩小范围后重试。",
) -> Response:
    return query_success_chunks(
        (data_bytes,),
        snapshot,
        warnings,
        byte_limit=byte_limit,
        too_large_code=too_large_code,
        too_large_message=too_large_message,
    )


def query_success_issued_chunks(
    data_chunks: Iterable[bytes],
    *,
    snapshot: Optional[Mapping[str, Any]],
    as_of_text: str,
    issue_snapshot: Callable[[], Mapping[str, Any]],
    byte_limit: Optional[int],
    warnings=(),
    too_large_code="query_too_large",
    too_large_message="这次要读的数据超过上限，请缩小范围后重试。",
) -> Response:
    """Measure the full HTTP envelope once and issue a fresh read token only after ``byte_limit`` passes."""
    if snapshot is not None:
        return query_success_chunks(
            data_chunks,
            snapshot,
            warnings,
            byte_limit=byte_limit,
            too_large_code=too_large_code,
            too_large_message=too_large_message,
        )
    chunks = tuple(data_chunks)
    tail_prefix, tail_suffix, tail_len = deferred_envelope_tail(as_of_text, warnings)
    total = len(b'{"data":') + sum(len(chunk) for chunk in chunks) + tail_len
    if byte_limit is not None and total > byte_limit:
        raise WorkbenchCommandRejected(too_large_code, too_large_message, 413)
    issued = issue_snapshot()
    parts = (b'{"data":', *chunks, tail_prefix, issued["snapshot_ref"].encode("ascii"), tail_suffix)
    return checked_query_response(parts, total)


def query_success_issued_bytes(
    data_bytes: bytes,
    *,
    snapshot: Optional[Mapping[str, Any]],
    as_of_text: str,
    issue_snapshot: Callable[[], Mapping[str, Any]],
    byte_limit: Optional[int],
    warnings=(),
    too_large_code="query_too_large",
    too_large_message="这次要读的数据超过上限，请缩小范围后重试。",
) -> Response:
    return query_success_issued_chunks(
        (data_bytes,),
        snapshot=snapshot,
        as_of_text=as_of_text,
        issue_snapshot=issue_snapshot,
        warnings=warnings,
        byte_limit=byte_limit,
        too_large_code=too_large_code,
        too_large_message=too_large_message,
    )


def query_success(
    data,
    snapshot,
    warnings=(),
    *,
    byte_limit=None,
    too_large_code="query_too_large",
    too_large_message="这次要读的数据超过上限，请缩小范围后重试。",
):
    return json_response(
        query_payload(data, snapshot, warnings),
        byte_limit=byte_limit,
        too_large_code=too_large_code,
        too_large_message=too_large_message,
    )
