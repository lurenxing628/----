"""工作台 JSON 信封：失败与查询成功两种响应形态，绝不从跳转或 HTML 推断"已保存"。

web 根辅助模块：依赖 Flask 与中立 JSON/错误合同，供 routes / bootstrap 共同使用。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple, Union

from flask import Response

from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.strict_json import canonical_json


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


def failure(code, message, status, *, fields=None, request_ref=None):
    return json_response(
        failure_payload(code, message, status, fields=fields, request_ref=request_ref),
        status=status,
    )


def _as_of_text(as_of: Union[datetime, str]) -> str:
    return as_of if isinstance(as_of, str) else as_of.isoformat(timespec="seconds")


def _query_meta(as_of: Union[datetime, str], *, source_stamp: Optional[str] = None) -> Dict[str, str]:
    meta = {"as_of": _as_of_text(as_of)}
    if source_stamp is not None:
        meta["source_stamp"] = source_stamp
    return meta


def query_payload(data: Any, as_of: Union[datetime, str], *, source_stamp: Optional[str] = None) -> Dict[str, Any]:
    return {
        "ok": True,
        "data": data,
        "meta": _query_meta(as_of, source_stamp=source_stamp),
    }


def query_envelope_tail(as_of: Union[datetime, str], *, source_stamp: Optional[str] = None) -> bytes:
    return b',"meta":' + encode_json_bytes(_query_meta(as_of, source_stamp=source_stamp)) + b',"ok":true}'


def query_envelope_chunks(
    data_chunks: Iterable[bytes], as_of: Union[datetime, str], *, source_stamp: Optional[str] = None
) -> Tuple[bytes, ...]:
    """Assemble canonical ``query_payload`` UTF-8 chunks without copying or re-encoding ``data_chunks``."""
    return (b'{"data":', *data_chunks, query_envelope_tail(as_of, source_stamp=source_stamp))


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
    as_of: Union[datetime, str],
    *,
    source_stamp: Optional[str] = None,
    byte_limit: Optional[int],
    too_large_code: str = "query_too_large",
    too_large_message: str = "这次要读的数据超过上限，请缩小范围后重试。",
) -> Response:
    parts = query_envelope_chunks(data_chunks, as_of, source_stamp=source_stamp)
    total = sum(len(chunk) for chunk in parts)
    if byte_limit is not None and total > byte_limit:
        raise WorkbenchCommandRejected(too_large_code, too_large_message, 413)
    return checked_query_response(parts, total)


def query_success_bytes(
    data_bytes: bytes,
    as_of: Union[datetime, str],
    *,
    source_stamp: Optional[str] = None,
    byte_limit: Optional[int],
    too_large_code: str = "query_too_large",
    too_large_message: str = "这次要读的数据超过上限，请缩小范围后重试。",
) -> Response:
    return query_success_chunks(
        (data_bytes,),
        as_of,
        source_stamp=source_stamp,
        byte_limit=byte_limit,
        too_large_code=too_large_code,
        too_large_message=too_large_message,
    )


def query_success(
    data: Any,
    as_of: Union[datetime, str],
    *,
    source_stamp: Optional[str] = None,
    byte_limit: Optional[int] = None,
    too_large_code: str = "query_too_large",
    too_large_message: str = "这次要读的数据超过上限，请缩小范围后重试。",
) -> Response:
    return json_response(
        query_payload(data, as_of, source_stamp=source_stamp),
        byte_limit=byte_limit,
        too_large_code=too_large_code,
        too_large_message=too_large_message,
    )
