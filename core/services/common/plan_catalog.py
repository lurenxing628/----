"""Transaction-scoped plan identity bindings and shared catalog reader."""

from __future__ import annotations

from functools import cached_property
from typing import Dict, Iterable, List

from core.services.common.plan_query import SchedulePlanQueryService
from data.repositories.workbench_plan_catalog_repo import WorkbenchPlanCatalogRepository
from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository


class PlanIdentityBindings:
    """Transaction-scoped plan identity bindings."""

    def __init__(
        self,
        conn,
        references: WorkbenchPlanIdentityRepository,
        *,
        repo: WorkbenchPlanCatalogRepository,
    ):
        self.conn = conn
        self.references = references
        self._repo = repo
        self._changes = conn.total_changes

    def check_snapshot(self) -> None:
        if not self.conn.in_transaction or self.conn.total_changes != self._changes:
            raise RuntimeError("Plan binding read snapshot changed")

    def resolve_plan(self, ref: str) -> int:
        """``ref`` 是请求边界已准入的计划编号或本库存储的计划编号。"""
        self.check_snapshot()
        cached_version = self._repo.cached_version_by_ref(ref)
        if cached_version is not None:
            return cached_version
        version = self.references.fetch_plan_version(ref)
        self._repo.cache_version_by_ref(ref, version)
        return version

    def resolve_plans(self, plan_refs: Iterable[str]) -> Dict[str, int]:
        self.check_snapshot()
        refs = list(dict.fromkeys(plan_refs))
        resolved: Dict[str, int] = {}
        missing: List[str] = []
        for ref in refs:
            cached_version = self._repo.cached_version_by_ref(ref)
            if cached_version is not None:
                resolved[ref] = cached_version
            else:
                missing.append(ref)
        if missing:
            fetched = self.references.fetch_plan_versions(missing)
            for ref, version in fetched.items():
                self._repo.cache_version_by_ref(ref, version)
                resolved[ref] = version
        return {ref: resolved[ref] for ref in refs}


class PlanCatalog:
    """Shared transaction-scoped plan catalog: one repo, identity bindings, and plan query service."""

    def __init__(self, conn, logger=None, *, references=None):
        if not conn.in_transaction:
            raise RuntimeError("Plan facts require a caller-owned read transaction")
        self.conn = conn
        self.references = references if references is not None else WorkbenchPlanIdentityRepository(conn, logger=logger)
        self.repo = WorkbenchPlanCatalogRepository(conn, logger=logger)

    @cached_property
    def bindings(self) -> PlanIdentityBindings:
        return PlanIdentityBindings(self.conn, self.references, repo=self.repo)

    @cached_property
    def plan_query(self) -> SchedulePlanQueryService:
        return SchedulePlanQueryService(self.repo)
