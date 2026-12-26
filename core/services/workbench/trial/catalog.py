"""Readonly directory summaries never choose a default/latest draft or candidate."""

from core.models.content import content_text
from core.models.workbench_action_values import StagedWriteSnapshot
from core.models.workbench_trial import DISCARD, draft_head_snapshot, public_trial_base, reject
from core.models.workbench_trial_catalog import MAX_CATALOG_ROWS, SCENARIO_STATUS, TrialCatalogScope
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.source_revisions import TRIAL_CATALOG_SOURCE_KEYS, read_source_revisions
from core.shared.pagination import page_count
from data.repositories.workbench_trial_catalog_repo import WorkbenchTrialCatalogRepository


class WorkbenchTrialCatalogService:
    def __init__(self, conn, *, context_factory):
        self.conn = conn
        self.context_factory = context_factory

    def catalog(self, scope: TrialCatalogScope, *, bind_snapshot, continuation: bool = False):
        read_scope = scope.scope()
        with candidate_read_snapshot(self.conn):
            revisions = read_source_revisions(self.conn, TRIAL_CATALOG_SOURCE_KEYS)
            content = content_text(revisions)
            snapshot = bind_snapshot(read_scope, content) if continuation else None
            rows, page = _bounded_page(WorkbenchTrialCatalogRepository(self.conn), scope)
            if snapshot is None:
                snapshot = bind_snapshot(read_scope, content)
        items = [_summary(row, scope.collection, context_factory=self.context_factory) for row in rows]
        return {
            "items": items,
            "page": page,
            "scope": read_scope,
            "state": "available" if items else "empty",
            "selection": None,
        }, snapshot


def _bounded_page(repo, scope):
    """One page while retaining the directory row cap."""
    total = repo.count_rows(scope, MAX_CATALOG_ROWS)
    if total > MAX_CATALOG_ROWS:
        reject("query_too_large", f"试调记录超过 {MAX_CATALOG_ROWS} 条，请先按状态或来源筛选后再查。", 413)
    pages = page_count(total, scope.size)
    if scope.page > pages:
        reject("invalid_input", "当前页已超出列表范围，请刷新列表或回到第 1 页。", 400)
    offset = (scope.page - 1) * scope.size
    selected = repo.page_rows(scope, limit=scope.size, offset=offset) if total else []
    return selected, {"number": scope.page, "size": scope.size, "total": total, "pages": pages}


def _source_label(row):
    if row["base_kind"] == "candidate_ref":
        return (
            "候选方案 "
            + str(row["candidate_sequence"] + 1)
            + "（"
            + row["candidate_accepted_at"].replace("T", " ")[:16]
            + "）"
        )
    if row["base_kind"] == "trial_scenario":
        return "试调方案《" + row["base_scenario_name"] + "》"
    return "正式计划 v" + str(row["base_version"])


def _summary(row, collection, *, context_factory):
    # 来源种类、行数、三个永久编号与展示文本由 WorkbenchTrialDrafts、WorkbenchTrialScenarios 的准入与表结构定型。
    base_kind, base_ref = row["base_kind"], row["base_ref"]
    source = _source_label(row)
    is_draft = collection == "drafts"
    ref = row["draft_ref"] if is_draft else row["scenario_ref"]
    status = row["status"] if is_draft else SCENARIO_STATUS
    if is_draft:
        if row["name"]:
            title = row["name"]
        elif base_kind == "trial_scenario":
            title = "基于《" + row["base_scenario_name"] + "》的试调"
        else:
            title = source + " 的试调"
    else:
        title = row["name"]
    target_key = "draft_ref" if is_draft else "scenario_ref"
    result = {
        target_key: ref,
        "display_name": title,
        "status": status,
        "base": public_trial_base(base_kind, base_ref),
        "base_display_name": source,
        "task_count": row["row_count"],
        "local_operator": row["local_operator"],
        "created_at": row["created_at"] if is_draft else row["saved_at"],
        "updated_at": row["updated_at"] if is_draft else row["saved_at"],
        "open_target": {"kind": "draft" if is_draft else "scenario", target_key: ref},
        "detail_target": "/api/workbench/v1/trial/" + collection + "/" + ref,
    }
    if is_draft:
        result["name"] = row["name"]
        result["revision"] = row["revision"]
        result["scenario_count"] = row["scenario_count"]
        result["latest_saved_at"] = row["latest_saved_at"]
        if status == "editing":
            head = draft_head_snapshot({"draft_ref": ref, "revision": row["revision"], "status": status})
            result["discard_write_context"] = context_factory(
                ref,
                [DISCARD],
                StagedWriteSnapshot(head_snapshot=head, full_snapshot=head),
            )
    else:
        result["source_draft_ref"] = row["draft_ref"]
    return result
