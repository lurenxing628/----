"""Temporary route fixtures and independent all-table/read-query oracles."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager

from core.models.workbench_process_commands import normalize_process_input
from core.services.workbench.process.mutations import WorkbenchProcessMutationService
from core.services.workbench.process.route_plan import route_review


def review_route(conn, scope, identity, body):
    """The form's route preview of ``body`` in ``scope``, planned through the review the preview endpoint uses."""
    service = WorkbenchProcessMutationService(conn)
    prepared = service.prepare_review("route_confirm", normalize_process_input("route_confirm", {"route": body}),
                                      identity, scope)
    return route_review(identity.ref, prepared.changes)


def all_table_snapshot(conn):
    schema = tuple(tuple(row) for row in conn.execute("SELECT * FROM sqlite_master ORDER BY type,name"))
    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    return schema, {name: tuple(tuple(row) for row in conn.execute('SELECT * FROM "' + name.replace('"', '""') + '" ORDER BY rowid'))
                    for name in tables}


@contextmanager
def read_only_probe(conn):
    statements, denied = [], []

    def authorize(action, arg1, arg2, db, trigger):
        if action not in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE):
            denied.append((action, arg1, arg2))
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_trace_callback(statements.append)
    conn.set_authorizer(authorize)
    try:
        yield statements
    finally:
        conn.set_authorizer(lambda *args: sqlite3.SQLITE_OK)
        conn.set_trace_callback(None)
    assert denied == []
