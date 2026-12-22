"""pytest 共享 fixture 与门禁标注：按 tools.test_registry 的门禁必跑清单自动给对应文件的用例打 `required` marker（人用入口：pytest -m required），按 tools.full_test_debt_shards 给需独占进程态的用例打 `serial` marker；并提供 DB/app 共享 fixture（schema_conn/mem_conn/db_path/db_env/app_client）收口回归测试的建库样板。"""

from __future__ import annotations

import atexit
import logging
import os
import sys
from pathlib import Path

import pytest

# 让 tests 可以直接 import core/data/web（不要求 pip install -e .）
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._support.excel_templates import point_env_at_shared, publish_shared_dir, reset_shared_dir
from tests._support.schema_template import (
    cleanup_schema_templates,
    clone_memory_schema_conn,
    clone_schema_db,
)
from tests._support.sqlite_connection import open_test_connection
from tools.full_test_debt_shards import classify_nodeid
from tools.test_registry import iter_required_tests

SCHEMA_PATH = REPO_ROOT / "schema.sql"


def _required_test_paths() -> frozenset:
    return frozenset(str(path).replace("\\", "/") for path in iter_required_tests())


def pytest_collection_modifyitems(items):
    required_paths = _required_test_paths()
    for item in items:
        nodeid_path = str(item.nodeid).split("::", 1)[0].replace("\\", "/")
        if nodeid_path in required_paths:
            item.add_marker(pytest.mark.required)
        # P4：按 full_test_debt_shards 的单一真相源给需独占进程态的用例打 serial，daily 门禁据此
        # -m "not serial" 走 xdist 并行、-m serial 串行（与上面 required 同一套自动打标机制）。
        if classify_nodeid(str(item.nodeid)) == "serial":
            item.add_marker(pytest.mark.serial)


def pytest_sessionfinish(session, exitstatus):
    """关闭共享夹具资源（求解宿主、共享 Flask app、schema 模板），并收口 atexit logging 噪音。"""
    shared_app = sys.modules.get("tests._support.shared_app")
    if shared_app is not None:
        shared_app.reset_shared_app()
    cleanup_schema_templates()
    solve_host_support = sys.modules.get("tests._support.solve_host_support")
    if solve_host_support is not None:
        solve_host_support.SHARED_SOLVE_HOST.close()
    factory = sys.modules.get("web.bootstrap.factory")
    if factory is not None:
        atexit.unregister(factory._run_exit_backup)
    logging.raiseExceptions = False


@pytest.fixture(autouse=True)
def _isolate_os_environ():
    """运行时兜底：把每个测试对 os.environ 的改动在结束时还原到测试前快照，杜绝裸写泄漏。"""
    snapshot = dict(os.environ)
    yield
    for key in [k for k in os.environ if k not in snapshot]:
        del os.environ[key]
    for key, value in snapshot.items():
        if os.environ.get(key) != value:
            os.environ[key] = value


@pytest.fixture(autouse=True)
def _isolate_factory_exit_backup_globals():
    """运行时兜底：仅在进程已导入 web.bootstrap.factory 时于 teardown 还原退出备份全局并注销 atexit 回调。

    不在 setup 急切导入 factory，避免纯非 Web 单测支付 Flask/路由冷启动开销。
    """
    factory_before = sys.modules.get("web.bootstrap.factory")
    manager = factory_before._EXIT_BACKUP_MANAGER if factory_before is not None else None
    yield
    factory_after = sys.modules.get("web.bootstrap.factory")
    if factory_after is None:
        return
    atexit.unregister(factory_after._run_exit_backup)
    factory_after._EXIT_BACKUP_REGISTERED = False
    factory_after._EXIT_BACKUP_MANAGER = manager


# ---- 共享 DB/app fixture ----
# 磁盘库与内存库统一走 tests._support.schema_template 进程级只读模板克隆（首次由生产 ensure_schema
# 构建，之后 shutil.copyfile / sqlite3.Connection.backup 复制）；app_client 默认复用会话级 Flask app
# 并在每例对称重绑独立 DB 与运行时状态，避免每例重复编译 238 条 Werkzeug 路由。


@pytest.fixture
def schema_conn():
    """:memory: 连接 + 全量 schema.sql（从进程级内存模板 backup 克隆，配置与生产连接一致）。"""
    conn = clone_memory_schema_conn(schema_path=SCHEMA_PATH)
    yield conn
    conn.close()


@pytest.fixture
def mem_conn():
    """空 :memory: 连接（打开后配置与生产连接一致），建表交给测试自己（手写最小表场景）。"""
    conn = open_test_connection(":memory:")
    yield conn
    conn.close()


@pytest.fixture
def db_path(tmp_path):
    """临时文件库路径（str），从进程级 ensure_schema 模板库克隆，满足完整迁移契约。"""
    path = tmp_path / "aps_test.db"
    clone_schema_db(path, schema_path=SCHEMA_PATH)
    return str(path)


@pytest.fixture(scope="session", autouse=True)
def _shared_excel_templates(tmp_path_factory):
    """session 起始登记一个共享的 templates_excel 目录，供各用例的 APS_EXCEL_TEMPLATE_DIR 指过去。
    启动期模板生成已退役，这里不再预建任何模板文件；需要独立目录的用例不走它。"""
    publish_shared_dir(str(tmp_path_factory.mktemp("shared_excel_templates")))
    yield
    reset_shared_dir()


@pytest.fixture
def db_env(db_path, tmp_path, monkeypatch):
    """在 db_path 之上设好 APS_* 五件套环境（monkeypatch 自动还原），返回 db_path。"""
    for name, env in (("logs", "APS_LOG_DIR"), ("backups", "APS_BACKUP_DIR")):
        directory = tmp_path / name
        directory.mkdir()
        monkeypatch.setenv(env, str(directory))
    point_env_at_shared(monkeypatch)
    monkeypatch.setenv("APS_ENV", "development")
    monkeypatch.setenv("APS_DB_PATH", db_path)
    return db_path


@pytest.fixture
def app_client(db_env):
    """会话级共享 Flask app 的 test_client()，每例切换绑定到独立 db_env 并在结束时对称复位。"""
    import importlib

    shared_app = importlib.import_module("tests._support.shared_app")
    with shared_app.borrow_shared_client() as client:
        yield client


@pytest.fixture
def schema_path():
    """schema.sql 的绝对路径（str），供需自建特定版本旧库（迁移测试）而不能用 db_path 的用例。"""
    return str(SCHEMA_PATH)


@pytest.fixture
def repo_root():
    """仓库根 Path，供读取仓库内静态文件（模板等）的用例。"""
    return REPO_ROOT
