"""Scenario header metadata and structured ScheduleHistory audit fields for adoption history."""

from typing import Any, Dict, NoReturn

from core.models.workbench_trial import reject
from core.models.workbench_trial_scenario_archive import load_scenario_header
from data.repositories.workbench_trial_repo import WorkbenchTrialRepository


def invalid() -> NoReturn:
    reject("adoption_history_invalid", "采用记录里的试调方案、草稿和结果对不上，这里没有改动原记录。请刷新后重试。")


def scenario_history_header(conn, scenario_ref) -> Dict[str, Any]:
    header = WorkbenchTrialRepository(conn).scenario_adoption_history_header(scenario_ref)
    if header is None:
        reject("entity_not_found", "未找到指定试调场景。", 404)
    return header


def read_scenario_metadata(repo, scenario_ref, *, header) -> Dict[str, Any]:
    """Read only the scenario's compact header metadata without decoding its task rows or resources."""
    metadata = load_scenario_header(repo.scenario_snapshot_json(scenario_ref), on_invalid=invalid)
    if metadata.get("scenario_ref") != header["scenario_ref"] or metadata.get("draft_ref") != header["draft_ref"]:
        invalid()
    return metadata


def audit_fields(*, history):
    return {key: history[key] for key in ("reason", "declared_operator", "application_operator", "adopted_at")}
