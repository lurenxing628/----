"""DT-only temporary integration support; fixed DI/DO/v29 fixtures stay intact."""

import pytest


@pytest.fixture(name="external_handling_case")
def external_handling_case(external_case):
    with external_case.app.app_context():
        yield external_case


def ledger_counts(conn):
    return tuple(
        conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
        for table in (
            "WorkbenchDashboardStates",
            "WorkbenchDashboardHistory",
            "WorkbenchCommandReceipts",
        )
    )
