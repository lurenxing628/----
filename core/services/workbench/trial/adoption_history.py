"""Readonly scenario adoption directory; every page binds live identity state."""

from core.models.workbench_trial import reference, reject
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.shared.pagination import page_dict
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
from data.repositories.workbench_trial_adoption_history import TrialAdoptionHistoryRepository

from .adoption_history_evidence import (
    audit_fields,
    read_scenario_metadata,
    scenario_history_header,
)

MAX_DIRECTORY_BYTES = 8 * 1024 * 1024


def history_scope(scenario_ref, status, size):
    reference(scenario_ref)
    if status not in ("all", "current", "historical") or type(size) is not int or not 1 <= size <= 50:
        reject("invalid_input", "采用记录的状态筛选或每页条数不对，请重新选择。", 400)
    return {"source": "production", "kind": "trial_adoption_history", "scenario_ref": scenario_ref, "status": status, "size": size}


class WorkbenchTrialAdoptionHistoryService:
    def __init__(self, conn):
        self.conn = conn

    def read(self, scenario_ref, *, status, page, size, bind_snapshot):
        scope = history_scope(scenario_ref, status, size)
        if type(page) is not int or not 1 <= page <= 100000:
            reject("invalid_input", "页码必须是 1 至 100000 的整数。", 400)
        with candidate_read_snapshot(self.conn):
            return self._read(scope, page, bind_snapshot=bind_snapshot)

    def _read(self, scope, page, *, bind_snapshot):
        repo = TrialAdoptionHistoryRepository(self.conn)
        header = scenario_history_header(self.conn, scope["scenario_ref"])
        entry = repo.adoption_entry(scope["scenario_ref"])
        item = None
        adoptions = []
        if entry is not None:
            latest_version = SchedulePlanQueryRepository(self.conn).latest_version()
            version = entry["version"]
            state = "current" if version == latest_version else "historical"
            item = {
                "receipt_ref": entry["receipt_ref"],
                "request_key": entry["request_key"],
                "scenario_ref": header["scenario_ref"],
                "draft_ref": header["draft_ref"],
                "committed_at_utc": entry["committed_at_utc"],
                "committed_plan": {
                    "plan_ref": entry["plan_ref"],
                    "version": version,
                    "row_count": entry["op_count"],
                },
                "current_state": state,
                "adoption": audit_fields(history=entry),
            }
            adoptions.append(
                {
                    "receipt_ref": item["receipt_ref"],
                    "request_key": item["request_key"],
                    "plan_ref": entry["plan_ref"],
                    "version": version,
                    "current_state": state,
                }
            )
        content = {
            "scenario_ref": header["scenario_ref"],
            "draft_ref": header["draft_ref"],
            "scenario_revision": header["revision"],
            "draft_revision": header["draft_revision"],
            "save_request_key": header["request_key"],
            "adoptions": adoptions,
        }
        snapshot = bind_snapshot(scope, content)
        if page > 1:
            reject("invalid_input", "翻页位置已失效，请回到第 1 页重新查询。", 400)
        saved = read_scenario_metadata(repo, scope["scenario_ref"], header=header)
        items = (
            [item]
            if item is not None and (scope["status"] == "all" or item["current_state"] == scope["status"])
            else []
        )
        source = {
            "base": saved["base"],
            "base_identity": saved["base_identity"],
            "baseline": saved["baseline"],
            "name": saved["name"],
            "saved_at": header["saved_at"],
            "saved_by": header["local_operator"],
            "save_request_key": header["request_key"],
            "draft_ref": saved["draft_ref"],
            "scenario_ref": saved["scenario_ref"],
        }
        total = len(items)
        return (
            {
                "scope": scope,
                "source": source,
                "items": items,
                "page": page_dict(page, scope["size"], total),
                "total_adoptions": 0 if item is None else 1,
                "state": "available" if items else "empty",
            },
            snapshot,
        )
