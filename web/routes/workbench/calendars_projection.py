"""Public global-calendar DTOs; private revisions and tombstones stay server-side."""

from typing import Any, Dict, List, Mapping, Sequence

_STATE_FIELDS = (
    "date",
    "explicit",
    "calendar_ref",
    "revision",
    "row",
    "identity",
    "history",
    "effective",
    "default_periods",
)


def _copy_periods(periods: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    return [dict(item) for item in periods]


def _copy_effective(effective: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        **effective,
        "periods": _copy_periods(effective["periods"]),
        "windows": [dict(item) for item in effective["windows"]],
    }


def _copy_request(request: Mapping[str, Any]) -> Dict[str, Any]:
    fields = dict(request["fields"])
    if "periods" in fields:
        fields["periods"] = _copy_periods(fields["periods"])
    return {**request, "fields": fields}


def calendar_snapshot(day: Dict[str, Any]) -> Dict[str, Any]:
    """Exclude month decorations/the clock from the authoritative edit binding."""
    return {key: day[key] for key in _STATE_FIELDS}


def calendar_policy(state: Dict[str, Any]) -> Dict[str, Any]:
    effective, row = state["effective"], state["row"]
    fields = {key: effective[key] for key in ("hours", "eff", "allowNormal", "allowUrgent")}
    # 编辑类型是这一天规则的日类型（登记的工作日 / 假期，没登记的按默认规则），不是能不能排产：
    # 两类都停排的工作日仍是工作日，文件导入的带工时假期仍是休息日。能不能排产由 effective 回答。
    fields["type"] = "work" if effective["day_type"] == "workday" else "rest"
    fields["periods"] = _copy_periods(effective["periods"])
    fields["note"] = row["remark"] if row is not None else None
    return {
        "explicit": state["explicit"],
        "fields": fields,
        "effective": _copy_effective(effective),
        "default_periods": _copy_periods(state["default_periods"]),
    }


def calendar_day(state: Dict[str, Any]) -> Dict[str, Any]:
    public = {"date": state["date"], "calendar_ref": state["calendar_ref"], **calendar_policy(state)}
    public["entity"] = (
        None
        if not state["explicit"]
        else {
            "ref": state["calendar_ref"],
            "business_code": state["date"],
            "label": state["date"],
            "status": "configured",
            "fields": public["fields"],
            "relationships": {},
            "issues": [],
        }
    )
    return public


def calendar_preview(preview) -> Dict[str, Any]:
    days = [
        {
            "date": item["date"],
            "before": calendar_day(item["before"]),
            "after": calendar_policy(item["after"]),
            "changed": item["before"]["row"] != item["after"]["row"],
        }
        for item in preview.days
    ]
    changed = sum(item["changed"] for item in days)
    return {
        "preview_ref": preview.preview_ref,
        "created_at": preview.created_at,
        "expires_at": preview.expires_at,
        "request": _copy_request(preview.request),
        "dates": list(preview.dates),
        "days": days,
        "counts": {
            "selected": len(days),
            "changed": changed,
            "unchanged": len(days) - changed,
            "configured_before": sum(item["before"]["explicit"] for item in days),
            "configured_after": sum(item["after"]["explicit"] for item in days),
        },
    }
