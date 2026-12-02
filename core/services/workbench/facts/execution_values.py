"""Factory wall-clock presentation; unknown values are not zero measurements."""

from datetime import datetime

from core.shared.local_datetime import parse_local_datetime


def local_dt(value):
    if isinstance(value, datetime):
        return value if value.tzinfo is None else None
    parsed = parse_local_datetime(value)
    if parsed is None or parsed.tzinfo is not None:
        return None
    return parsed


def _minutes_between(planned_dt, actual_dt):
    if planned_dt is None or actual_dt is None:
        return None
    return round((actual_dt - planned_dt).total_seconds() / 60, 2)


def local_time(value):
    parsed = local_dt(value)
    return parsed.isoformat() if parsed is not None else None


def minutes(planned, actual):
    if planned is None or actual is None:
        return None
    return _minutes_between(local_dt(planned), local_dt(actual))


def execution_deviation(planned_end, projection, as_of: datetime):
    """One rounded-minute deadline rule for the saved plan and execution ledger."""
    as_of_value = as_of.isoformat()
    planned = local_dt(planned_end)
    complete = projection["execution_state"] == "complete"
    confirmed = local_dt(projection["confirmed_finish"]) if complete else None
    due = planned is not None and planned <= as_of
    finish = _minutes_between(planned, confirmed) if complete else None
    elapsed = _minutes_between(planned, as_of) if due and not complete else None
    return {
        "state": "partial" if planned is None else "available",
        "as_of": as_of_value,
        "finish_deviation_minutes": finish,
        "elapsed_since_planned_minutes": elapsed,
        "due": due,
        "complete": complete,
        "unclosed": due and not complete,
        "late_open": elapsed is not None and elapsed > 10,
        "finish_late": finish is not None and finish > 10,
    }
