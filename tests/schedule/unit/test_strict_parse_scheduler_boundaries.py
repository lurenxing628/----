"""排产请求编码读取批次日期的严格日期契约（``core.shared.stored_dates``）：存储原文只认补零的本地 ISO 写法。"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from core.errors import ValidationError
from core.shared.stored_dates import require_optional_date, require_optional_datetime


def test_require_optional_date_and_datetime_enforce_zero_padded_local_iso() -> None:
    assert require_optional_date(None, field="due_date") is None
    assert require_optional_date("2026-05-20", field="due_date") == date(2026, 5, 20)
    assert require_optional_date("9999-12-31", field="due_date") == date.max

    for bad_date in (
        "",
        "   ",
        " 2026-05-20 ",
        "2026/05/20",
        "2026-5-2",
        "20260520",
        "2026-05-20 08:00:00",
        "2026-02-29",
        20260520,
    ):
        with pytest.raises(ValidationError) as exc_info:
            require_optional_date(bad_date, field="due_date")
        assert exc_info.value.field == "due_date"

    assert require_optional_datetime(None, field="created_at") is None
    now_val = datetime(2026, 5, 20, 8, 30, 15)
    assert require_optional_datetime("2026-05-20", field="created_at") == datetime(2026, 5, 20, 0, 0, 0)
    assert require_optional_datetime("2026-05-20 08:30", field="created_at") == datetime(2026, 5, 20, 8, 30, 0)
    assert require_optional_datetime("2026-05-20T08:30", field="created_at") == datetime(2026, 5, 20, 8, 30, 0)
    # SQLite CURRENT_TIMESTAMP space-separated format and 1..6 fractional digits:
    assert require_optional_datetime("2026-05-20 08:30:15", field="created_at") == now_val
    assert require_optional_datetime("2026-05-20 08:30:15.5", field="created_at") == datetime(
        2026, 5, 20, 8, 30, 15, 500000
    )
    assert require_optional_datetime("2026-05-20T08:30:15.123456", field="created_at") == datetime(
        2026, 5, 20, 8, 30, 15, 123456
    )

    for bad_dt in (
        "",
        "   ",
        " 2026-05-20 08:30:15 ",
        "2026/05/20 08:30:15",
        "2026-5-20 08:30:15",
        "2026-05-20 8:30:15",
        "20260520T083015",
        "2026-05-20T08:30:15Z",
        "2026-05-20T08:30:15+08:00",
        "2026-05-20 08:30:15.1234567",
        "2026-05-20 24:00",
        "2026-05-20T24:00:00",
        "2026-02-29 08:30:15",
        123,
    ):
        with pytest.raises(ValidationError) as dt_exc:
            require_optional_datetime(bad_dt, field="created_at")
        assert dt_exc.value.field == "created_at"
