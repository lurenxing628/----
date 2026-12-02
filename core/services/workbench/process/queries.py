"""Snapshot-bound process query entry opening explicit ProcessFactScope instances."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from typing import Iterable, Iterator, Optional, Tuple

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_identity import WorkbenchEntityIdentity
from core.services.workbench.facts.source_revisions import PROCESS_SOURCE_KEYS, read_source_revisions
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
from data.repositories.workbench_process_query_repo import WorkbenchProcessQueryRepository

from .scope import ProcessFactScope


class WorkbenchProcessQueryService:
    def __init__(self, conn, logger=None, *, part_ref=None):
        self.conn = conn
        self.part_ref = part_ref
        self.repo = WorkbenchProcessQueryRepository(conn, logger=logger)
        self.identities = WorkbenchIdentityRepository(conn, logger=logger)

    @contextmanager
    def read_snapshot(self, *, part_codes: Optional[Iterable[str]] = None) -> Iterator[ProcessFactScope]:
        """One read snapshot, pinned by the process source revisions it reads first.

        A detail reader (``part_ref``) reads the closure of its part, whose identity is resolved here once;
        ``part_codes`` the closure of the parts a collection file names; any other reader the whole template
        catalog. Nothing heavier is read here: a caller that binds the state calls ``state_fingerprint()`` itself."""
        tx = nullcontext() if self.conn.in_transaction else TransactionManager(self.conn).transaction()
        with tx:
            revisions = read_source_revisions(self.conn, PROCESS_SOURCE_KEYS)
            part: Optional[WorkbenchEntityIdentity] = None
            targets: Optional[Tuple[str, ...]]
            if part_codes is not None:
                targets = tuple(sorted(set(part_codes)))
            elif self.part_ref is None:
                targets = None
            else:
                identity = self.identities.get(self.part_ref)
                if identity is not None and identity.kind == "part" and identity.active:
                    part = identity
                targets = () if part is None else (part.entity_key,)
            yield ProcessFactScope(reader=self, revisions=revisions, targets=targets, part=part)
