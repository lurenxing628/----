"""Read bindings retain one 16-byte digest of their canonical facts and their original clock."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple, cast

from flask import current_app

from core.errors import ValidationError
from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench import messages
from web.public_token_registry import (
    PUBLIC_TOKEN_LENGTH,
    PublicTokenIssuer,
    drop_public_token,
    resolve_public_token,
)
from web.runtime_host import wall_clock

_SCOPE = "workbench-read-v1"


def provisional_snapshot_ref() -> str:
    """Exact ASCII placeholder matching ``PUBLIC_TOKEN_LENGTH`` for pre-issuance byte accounting."""
    return "0" * PUBLIC_TOKEN_LENGTH


def text_fact(encoded: bytes) -> Tuple[str, bytes]:
    """The ``fact_value`` digest of caller-supplied text, from the UTF-8 bytes the caller has already encoded."""
    return "text", hashlib.blake2b(encoded, digest_size=16).digest()


def fact_value(facts: Any) -> Tuple[str, bytes]:
    """The 16-byte digest of the facts' canonical text, kept apart by whether the caller supplied text or a value.

    Read and write bindings retain only this digest, never the facts themselves."""
    if isinstance(facts, str):
        return text_fact(facts.encode("utf-8"))
    return "canonical", hashlib.blake2b(content_text(facts).encode("utf-8"), digest_size=16).digest()


@dataclass(frozen=True)
class ReadBinding:
    """``revisions`` are the source revisions the issuing read was admitted under, kept for a read that checks
    them before loading anything; a read without that precheck binds ``None``."""

    scope: str
    fingerprint: tuple
    as_of: str
    revisions: Optional[Mapping[str, int]]

    @property
    def as_of_time(self) -> datetime:
        return datetime.fromisoformat(self.as_of)

    def require_scope_fields(
        self,
        expected: Mapping[str, Any],
        filters: Optional[Mapping[str, Any]],
        *,
        allowed_extra: Optional[Iterable[str]] = None,
    ) -> None:
        """The token names a read of ``expected`` and ``filters``: every expected key, one expected to be ``None``
        included, is in the saved scope with an equal value; a read without filters (``filters`` None) binds none, a
        detail read binds filters holding each of ``filters`` (those its request fixes) with an equal value; and with
        ``allowed_extra`` the saved scope holds no other key outside it. Another domain's, kind's or filter's token is
        stale (409)."""
        saved = json.loads(self.scope)
        if not _holds(saved, expected) or ("filters" in saved) != (filters is not None) or (
            filters is not None and not _holds(saved["filters"], filters)
        ) or (allowed_extra is not None and not set(saved).difference(expected) <= set(allowed_extra)):
            raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)


def _holds(saved: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
    return all(key in saved and saved[key] == value for key, value in expected.items())


def current_snapshot_time() -> datetime:
    """一次读或预览请求的“现在”：入口只取这一次，再显式交给服务、快照绑定和出口元数据。"""
    return wall_clock(current_app)().replace(microsecond=0)


def _as_of_text(as_of) -> str:
    """One factory-local second clock text for bound and unbound read metadata."""
    return as_of if isinstance(as_of, str) else as_of.isoformat(timespec="seconds")


def unbound_snapshot(as_of):
    """Read metadata for documents with no rebindable snapshot (previews, receipts, assembled pages)."""
    return {"snapshot_ref": None, "as_of": _as_of_text(as_of)}


def resolve_read_snapshot(token) -> ReadBinding:
    try:
        return resolve_public_token(_SCOPE, token, message=messages.STALE, field="snapshot_ref")
    except ValidationError as exc:
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE) from exc


def drop_read_snapshot(token: str) -> None:
    drop_public_token(_SCOPE, token)


def read_snapshot_time(token) -> Tuple[datetime, Optional[ReadBinding]]:
    if token is None:
        return current_snapshot_time(), None
    payload = resolve_read_snapshot(token)
    return payload.as_of_time, payload


def page_integer(value: str, *, max_digits=6,
                 message="页码或每页数量填写不对，列表没有变化。请回到第 1 页重新查询。") -> int:
    if not value.isascii() or not value.isdigit() or len(value) > max_digits:
        raise WorkbenchCommandRejected("invalid_input", message, 400)
    number = int(value)
    if number < 1:
        raise WorkbenchCommandRejected("invalid_input", message, 400)
    return number


def precheck_read_facts(
    partial_scope: Mapping[str, Any],
    facts: Tuple[str, bytes],
    binding: ReadBinding,
) -> None:
    """Verify already-resolved scope fields and fact digest against ``binding`` before expensive scope queries."""
    binding.require_scope_fields(partial_scope, filters=None)
    if binding.fingerprint != facts:
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)


def rebind_prechecked_scope(scope: Any, token: str, binding: ReadBinding):
    """Complete rebinding after ``precheck_read_facts`` already verified ``binding.fingerprint``."""
    if binding.scope != content_text(scope):
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
    return {"snapshot_ref": token, "as_of": binding.as_of}


def rebind_bound_facts(facts: Tuple[str, bytes], token: str, binding: ReadBinding, *, stale_message=messages.STALE):
    """Rebind ``token`` whose resolved ``binding`` already names this read's scope: only the ``fact_value`` digest
    ``facts`` read now is compared. The snapshot keeps the token and its as_of and never reads the clock."""
    if binding.fingerprint != facts:
        raise WorkbenchCommandRejected("snapshot_stale", stale_message)
    return {"snapshot_ref": token, "as_of": binding.as_of}


def rebind_read_facts_text(
    scope_text: str,
    facts: Tuple[str, bytes],
    token: str,
    *,
    binding=None,
    stale_message=messages.STALE,
):
    """A later read of the snapshot ``token`` names: its scope must be ``scope_text`` (already-canonical scope
    text), then ``rebind_bound_facts`` compares the facts; ``binding`` is the token already resolved at the request
    entry."""
    payload = resolve_read_snapshot(token) if binding is None else binding
    if payload.scope != scope_text:
        raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
    return rebind_bound_facts(facts, token, payload, stale_message=stale_message)


def rebind_read_facts(scope, facts, token, *, binding=None, stale_message=messages.STALE):
    return rebind_read_facts_text(content_text(scope), facts, token, binding=binding, stale_message=stale_message)


def rebind_read_snapshot(scope, fingerprint, token, *, binding=None, stale_message=messages.STALE):
    return rebind_read_facts(scope, fact_value(fingerprint), token, binding=binding, stale_message=stale_message)


def issue_read_facts_text(scope_text: str, facts: Tuple[str, bytes], *, as_of, revisions=None):
    """Issue a fresh snapshot from already-canonical ``scope_text`` and ``fact_value`` digest ``facts`` at ``as_of``."""
    as_of_text = _as_of_text(as_of)
    issuer = PublicTokenIssuer(_SCOPE, group=facts, ttl_seconds=900)
    reference, _ = issuer.issue_bound_with_expiry(
        lambda canonical: ReadBinding(scope_text, canonical, as_of_text, revisions), key=(scope_text, as_of_text))
    return {"snapshot_ref": reference, "as_of": as_of_text}


def issue_read_facts(scope, facts, *, as_of, revisions=None):
    return issue_read_facts_text(content_text(scope), facts, as_of=as_of, revisions=revisions)


def bind_read_facts_text(
    scope_text: str,
    facts: Tuple[str, bytes],
    token=None,
    *,
    as_of,
    binding=None,
    stale_message=messages.STALE,
):
    """Rebind ``token``, or issue a fresh snapshot at ``as_of``, from canonical ``scope_text`` and ``facts``."""
    if token is not None:
        return rebind_read_facts_text(scope_text, facts, token, binding=binding, stale_message=stale_message)
    return issue_read_facts_text(scope_text, facts, as_of=as_of)


def bind_read_snapshot(scope, fingerprint, token=None, *, as_of, binding=None, stale_message=messages.STALE):
    """Rebind ``token``, or issue a fresh snapshot at ``as_of``."""
    return bind_read_facts_text(
        content_text(scope), fact_value(fingerprint), token, as_of=as_of, binding=binding, stale_message=stale_message
    )


def bind_revision_snapshot(scope, token, *, as_of, binding, revisions):
    """Bind a read admitted under ``revisions``, its snapshot's source revisions, once ``token``'s ``binding`` (None
    without a token) was found to name this ``scope`` and those revisions before anything loaded
    (``DashboardFacts.precheck_binding``).

    Equal revisions mean equal source facts, so a rebind keeps the token and its as_of without comparing again; a
    fresh read issues a snapshot of ``revisions``'s digest at ``as_of`` that binds ``revisions``."""
    if binding is not None:
        return {"snapshot_ref": token, "as_of": binding.as_of}
    return issue_read_facts(scope, fact_value(revisions), as_of=as_of, revisions=revisions)


class DeferredReadSnapshot:
    """One read's snapshot binding. A continuation (``token``) rebinds inside the read transaction, as soon as the read
    reaches its scope and facts; a first read holds them until its encoded response passes the byte budget and only
    then issues (``issue``), so a rejected first read leaves no token."""

    def __init__(self, token: Optional[str]):
        self.token = token
        self.as_of, self.binding = read_snapshot_time(token)
        self.as_of_text = self.as_of.isoformat(timespec="seconds")
        self.rebound: Optional[Dict[str, str]] = None
        self._pending: Optional[Tuple[Any, Tuple[str, bytes]]] = None
        self._prechecked = False

    def require_scope(self, requested: Mapping[str, Any], *, allowed_extra: Tuple[str, ...] = ()) -> None:
        """A continuation's early check, once its permanent object is found and before any archive loads: the token
        names a read of ``requested`` (each key equal) and holds no other key outside ``allowed_extra``, the scope keys
        only the archive resolves. Another read's token is stale (409); a first read has no token to check."""
        if self.binding is not None:
            self.binding.require_scope_fields(requested, filters=None, allowed_extra=allowed_extra)

    def precheck(self, partial_scope: Dict[str, Any], fingerprint: Any) -> None:
        """A continuation's early check of the scope fields resolved so far and of the facts (``precheck_read_facts``),
        before the read's expensive queries; ``bind`` then compares only the complete scope."""
        if self.binding is not None:
            precheck_read_facts(partial_scope, fact_value(fingerprint), self.binding)
            self._prechecked = True

    def bind(self, scope: Any, fingerprint: Any, *, stale_message=messages.STALE) -> Optional[Dict[str, str]]:
        """Rebind the continuation to ``scope`` and ``fingerprint`` (``stale_message`` when the facts changed) and
        return its snapshot, or hold them for the first read's ``issue`` (None)."""
        if self.token is not None:
            self.rebound = (
                rebind_prechecked_scope(scope, self.token, cast(ReadBinding, self.binding))
                if self._prechecked
                else rebind_read_snapshot(scope, fingerprint, self.token, binding=self.binding, stale_message=stale_message)
            )
            return self.rebound
        self._pending = (scope, fact_value(fingerprint))
        return None

    def export_snapshot(self) -> Dict[str, str]:
        assert self.rebound is not None
        return self.rebound

    def issue(self) -> Dict[str, str]:
        assert self._pending is not None
        scope, facts = self._pending
        return issue_read_facts(scope, facts, as_of=self.as_of_text)


def snapshot_binder(token):
    """The ``bind_snapshot(scope, state)`` callback a read service calls before projecting; the read's as_of is
    taken here, once, when the route builds the callback."""
    as_of, binding = read_snapshot_time(token)
    return lambda scope, state: bind_read_snapshot(scope, state, token, as_of=as_of, binding=binding)
