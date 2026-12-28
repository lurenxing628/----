"""Thin route helpers for subject command envelopes, pure action capabilities and preview handles."""

from __future__ import annotations

from typing import Any, Dict, Optional

from flask import current_app

from web.public_token_registry import PreviewRecord, get_preview_registry

from .request_json import BodyTexts, command_body


def subject_command_body(subject: str) -> Dict[str, Any]:
    """An ordinary edit command; every rejection names the subject that was not saved."""
    unreadable = f"提交的内容格式不正确，{subject}还没有保存。请刷新页面后重新填写。"
    texts = BodyTexts(
        transport=unreadable,
        malformed=unreadable,
        incomplete=f"提交的内容不完整或有多余项，{subject}还没有保存。请刷新页面后重新填写。",
    )
    return command_body(texts)


def policy_capabilities(policy) -> Dict[str, Any]:
    """A subject's action availability without any write token or expiry."""
    capabilities, blocked_reasons = policy
    return {"capabilities": capabilities, "blocked_reasons": blocked_reasons}


def retain_preview(
    scope: str,
    *,
    target_identity: Any,
    normalized_input: Any,
    preview_output_digest: str,
) -> str:
    """Register an immutable preview record in the app's ``PreviewRegistry`` and return its 32-char ref."""
    record = PreviewRecord(
        scope=scope,
        target_identity=target_identity,
        normalized_input=normalized_input,
        preview_output_digest=preview_output_digest,
    )
    return get_preview_registry(current_app).register(record)


def retain_preview_handle(scope: str, normalized_input: Any) -> str:
    """Register a self-verifying preview handle in the app's single ``PreviewRegistry`` and return its 32-char ref."""
    record = PreviewRecord(
        scope=scope,
        target_identity=None,
        normalized_input=normalized_input,
        preview_output_digest="",
    )
    return get_preview_registry(current_app).register(record)


def admit_preview(
    scope: str,
    ref: Any,
    *,
    stale_message: str,
    mismatch_message: Optional[str] = None,
) -> PreviewRecord:
    """Resolve a retained preview record by ``(scope, ref)`` from the app's ``PreviewRegistry``."""
    return get_preview_registry(current_app).resolve(
        scope,
        ref,
        stale_message=stale_message,
        mismatch_message=mismatch_message,
    )


__all__ = [
    "admit_preview",
    "policy_capabilities",
    "retain_preview",
    "retain_preview_handle",
    "subject_command_body",
]
