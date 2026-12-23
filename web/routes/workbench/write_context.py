"""Short-lived edit context, separate from permanent database entity references."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Tuple

from core.errors import ValidationError
from core.models.workbench_action_values import AtomicActionPreview, StagedWriteSnapshot
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench import messages
from web.public_token_registry import PublicTokenIssuer, issue_public_token_with_expiry, resolve_public_token

from .read_context import fact_value
from .request_json import BodyTexts, command_body

_SCOPE = "workbench-write-v1"
_TTL_SECONDS = 15 * 60


def subject_command_body(subject: str) -> Dict[str, Any]:
    """An ordinary edit command; every rejection names the subject that was not saved."""
    unreadable = f"提交的内容格式不正确，{subject}还没有保存。请刷新页面后重新填写。"
    texts = BodyTexts(
        transport=unreadable,
        malformed=unreadable,
        incomplete=f"提交的内容不完整或有多余项，{subject}还没有保存。请刷新页面后重新填写。",
    )
    return command_body(texts, stale=f"本页数据已过期，{subject}还没有保存。请点「刷新资料」后重新填写。")


@dataclass(frozen=True)
class WriteBinding:
    subject_ref: str
    actions: tuple
    snapshot: tuple
    head_snapshot: Optional[tuple] = None
    admitted_payload: Any = None


@dataclass(frozen=True)
class AdmittedWriteContext:
    """Live write-context ticket admitted in memory before reading facts or taking the write lock."""

    token: str
    binding: WriteBinding

    def confirm_live(self) -> None:
        """Re-check under the write lock that ``self.token`` has not expired while waiting."""
        try:
            resolve_public_token(_SCOPE, self.token, message=messages.STALE, field="write_token")
        except ValidationError as exc:
            raise WorkbenchCommandRejected("stale_write", messages.STALE) from exc

    def confirm_head(self, current_head_snapshot: Mapping[str, Any]) -> None:
        """Compare lightweight scalar head facts before heavy reads, after ``confirm_live()`` already ran. A ticket
        issued without head facts never equals the ``fact_value`` tuple of the current head."""
        if self.binding.head_snapshot != fact_value(current_head_snapshot):
            raise WorkbenchCommandRejected("stale_write", messages.STALE)

    def confirm_snapshot(self, current_snapshot: Any) -> None:
        """Compare facts against the admitted snapshot after ``confirm_live()`` already ran under the lock."""
        if self.binding.snapshot != fact_value(current_snapshot):
            raise WorkbenchCommandRejected("stale_write", messages.STALE)

    def confirm(self, current_snapshot: Any) -> None:
        """Re-check liveness under the write lock, then compare facts against the admitted snapshot."""
        self.confirm_live()
        self.confirm_snapshot(current_snapshot)


@dataclass(frozen=True)
class AdmittedPreviewToken:
    """Live preview ticket admitted in memory before taking the write lock; lock rechecks liveness only."""

    scope: str
    ref: str
    value: Any
    expired_message: str

    def confirm_live(self) -> Any:
        """Re-check under the write lock that ``self.ref`` is still live in the token registry."""
        try:
            resolve_public_token(self.scope, self.ref, message=self.expired_message, field="preview_ref")
        except ValidationError as exc:
            raise WorkbenchCommandRejected("stale_write", self.expired_message) from exc
        return self.value


class WriteContextFactory:
    """A single context or a batch of subjects bound to one canonical snapshot."""

    def __call__(
        self,
        subject_ref: str,
        actions: Iterable[str],
        snapshot: Any,
        *,
        max_expires_at: Optional[float] = None,
        admitted_payload: Any = None,
    ) -> Dict[str, Any]:
        return self.for_snapshot(snapshot, max_expires_at=max_expires_at, admitted_payload=admitted_payload)(
            subject_ref, actions
        )

    def for_snapshot(
        self, snapshot: Any, *, max_expires_at: Optional[float] = None, admitted_payload: Any = None
    ) -> Callable[[str, Iterable[str]], Dict[str, Any]]:
        """The actual page/operation owns this issuer; rows supply only small keys."""
        if isinstance(snapshot, StagedWriteSnapshot):
            facts = fact_value(snapshot.full_snapshot)
            head_facts: Optional[Tuple[str, bytes]] = fact_value(snapshot.head_snapshot)
        else:
            facts = fact_value(snapshot)
            head_facts = None
        issuer = PublicTokenIssuer(_SCOPE, group=facts, ttl_seconds=_TTL_SECONDS, max_expires_at=max_expires_at)

        def issue(subject_ref: str, actions: Iterable[str]) -> Dict[str, Any]:
            actions_value = tuple(sorted(set(actions)))
            try:
                token, expiry = issuer.issue_bound_with_expiry(
                    lambda canonical: WriteBinding(subject_ref, actions_value, canonical, head_facts, admitted_payload),
                    key=(subject_ref, actions_value, head_facts),
                )
            except ValidationError as exc:
                raise WorkbenchCommandRejected("snapshot_stale", messages.STALE) from exc
            return {
                "write_token": token,
                "expires_at": datetime.fromtimestamp(expiry).isoformat(timespec="seconds"),
                "capabilities": {action: True for action in actions_value},
                "blocked_reasons": [],
            }

        return issue


issue_write_context = WriteContextFactory()


def policy_write_context(policy) -> Dict[str, Any]:
    """A list row's action availability, without a write token: editing reads the row's detail for one."""
    _actions, capabilities, blocked_reasons = policy
    return {"capabilities": capabilities, "blocked_reasons": blocked_reasons}


def entity_with_context(record, policy, state) -> Dict[str, Any]:
    """A detail entity with its write context; the family's action policy supplies actions and blocks."""
    actions, capabilities, blocked_reasons = policy
    context = issue_write_context(record.identity.ref, actions, state)
    context.update(capabilities=capabilities, blocked_reasons=blocked_reasons)
    return {**record.entity, "write_context": context}


def live_write_context(token: str, subject_ref: str, action: str) -> Optional[AdmittedWriteContext]:
    """Return the live write context when ``token`` currently matches ``(subject_ref, action)``, else ``None``."""
    try:
        binding = resolve_public_token(_SCOPE, token, message=messages.STALE, field="write_token")
    except ValidationError:
        return None
    if binding.subject_ref != subject_ref or action not in binding.actions:
        return None
    return AdmittedWriteContext(token, binding)


def admit_write_context(token: str, subject_ref: str, action: str) -> AdmittedWriteContext:
    """The live context ``token`` names, issued for ``subject_ref`` and permitting ``action``, before any fact is
    read; ``WorkbenchCommandService`` admits it in Step 0 and passes the returned ticket to ``guard(ticket)`` under
    the write lock. A committed request is replayed before Step 0, even if the original context has expired."""
    try:
        binding = resolve_public_token(_SCOPE, token, message=messages.STALE, field="write_token")
    except ValidationError as exc:
        raise WorkbenchCommandRejected("stale_write", messages.STALE) from exc
    if binding.subject_ref != subject_ref or action not in binding.actions:
        raise WorkbenchCommandRejected("stale_write", "本页数据和这次操作对不上，还没有保存。请刷新页面后重新填写。")
    return AdmittedWriteContext(token, binding)


def preview_write_context(preview_ref: str, expires_at: str, actions: Iterable[str]) -> Dict[str, Any]:
    """Reuse the retained preview's opaque token and expiry for confirmation.

    The preview registry owns the immutable document and permitted operation.
    Confirmation resolves that registry and rebuilds current business facts;
    issuing another token for the same preview adds no independent state.
    """
    return {
        "write_token": preview_ref,
        "expires_at": expires_at,
        "capabilities": {action: True for action in actions},
        "blocked_reasons": [],
    }


def validate_preview_confirmation(write_token: str, preview_ref: str) -> None:
    """Call after resolving the live preview and checking its operation."""
    if write_token != preview_ref:
        raise WorkbenchCommandRejected("stale_write", "预检结果和这次操作对不上，还没有保存。请重新预检。")


def retain_action_preview(scope: str, preview: AtomicActionPreview) -> Tuple[str, str]:
    """Retain the frozen preview itself; the same document reissues the same ref, which is also its write token."""
    token, expiry = issue_public_token_with_expiry(scope, preview, key=preview.document, ttl_seconds=_TTL_SECONDS)
    return token, datetime.fromtimestamp(expiry).isoformat(timespec="seconds")


def admit_action_preview(
    scope: str,
    ref: str,
    operation: str,
    write_token: str,
    *,
    expired_message: str,
    mismatch_message: str,
) -> AdmittedPreviewToken:
    """Admit a retained action preview in Step 0; the write lock only rechecks token liveness via ``confirm_live``."""
    try:
        preview = resolve_public_token(scope, ref, message=expired_message, field="preview_ref")
    except ValidationError as exc:
        raise WorkbenchCommandRejected("stale_write", expired_message) from exc
    if preview.as_dict()["operation"] != operation:
        raise WorkbenchCommandRejected("stale_write", mismatch_message)
    validate_preview_confirmation(write_token, ref)
    return AdmittedPreviewToken(scope, ref, preview, expired_message)
