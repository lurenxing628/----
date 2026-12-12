"""Scenario lineage for adoption history."""

from typing import Any, Dict, NoReturn

from core.models.content import StoredJsonCorrupt
from core.models.workbench_trial import reject
from core.models.workbench_trial_codec import load_object
from core.models.workbench_trial_scenario_archive import SCENARIO_ROW_FORMAT, check_scenario_bytes


def invalid() -> NoReturn:
    reject("adoption_history_invalid", "采用记录里的试调方案、草稿和结果对不上，这里没有改动原记录。请刷新后重试。")


def read_scenario_lineage(repo, scenario_ref: str) -> Dict[str, Any]:
    """The saved scenario's base, root identity, baseline and direct source name (the parent scenario's name, only
    for a draft derived from a scenario), point-read by JSON path from its header archive under the archive's
    stored-bytes limit and format, without decoding the rest of the archive (task rows, resources, validation)."""
    stored = repo.scenario_lineage(scenario_ref)
    if stored is None:
        raise StoredJsonCorrupt()
    archive_bytes, archive_format, base_json, identity_json, baseline_json, from_name = stored
    check_scenario_bytes(archive_bytes)
    if archive_format != SCENARIO_ROW_FORMAT:
        invalid()
    base = load_object(base_json)
    return {
        "base": base,
        "direct_source_name": from_name if "scenario_ref" in base else None,
        "base_identity": load_object(identity_json),
        "baseline": load_object(baseline_json),
    }
