"""合法有限库存数量经仓储创建与更新的事务契约。"""

from __future__ import annotations

import math

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.material import Material
from data.repositories.material_repo import MaterialRepository


@pytest.fixture
def material_repo(schema_conn):
    schema_conn.execute("INSERT INTO Materials (material_id, name, stock_qty) VALUES ('M001', 'original', 5)")
    schema_conn.commit()
    return MaterialRepository(schema_conn)


def _write(repo, path, value):
    if path == "repo_create":
        return repo.create(Material(material_id="M002", name="new", stock_qty=value))
    if path == "repo_update":
        return repo.update("M001", {"name": "changed", "stock_qty": value, "remark": "changed"})
    raise AssertionError(path)


@pytest.mark.parametrize("path", ["repo_create", "repo_update"])
def test_finite_numeric_write_contract_is_preserved(material_repo, path):
    repo = material_repo
    with TransactionManager(repo.conn).transaction():
        result = _write(repo, path, 12.5)
    mid = "M001" if path == "repo_update" else "M002"
    row = repo.conn.execute("SELECT * FROM Materials WHERE material_id = ?", (mid,)).fetchone()
    assert row is not None
    stored = row["stock_qty"]
    assert stored == 12.5
    assert math.isfinite(stored)
    if path == "repo_create":
        assert result is not None
        assert result.stock_qty == 12.5
        assert repo.conn.execute("SELECT COUNT(*) FROM Materials").fetchone()[0] == 2
    else:
        assert result is None
        assert repo.conn.execute("SELECT COUNT(*) FROM Materials").fetchone()[0] == 1
