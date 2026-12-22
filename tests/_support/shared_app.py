"""测试会话级共享 Flask app 管理器：单进程仅编译一次 238 条 Werkzeug 路由，每例切换绑定独立 DB 并对称复位运行时态。"""

from __future__ import annotations

import gc
import importlib
import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterator, List, Optional

from flask import Flask
from flask.testing import FlaskClient

from core.infrastructure.database import get_connection
from core.infrastructure.logging import AppLogger
from core.infrastructure.runtime_paths import resolve_runtime_paths
from core.services.workbench.facts.system_journal import system_journal_directory
from web.bootstrap import workbench_request_lifecycle as request_lifecycle_mod
from web.bootstrap.schedule_config import bootstrap_schedule_config
from web.bootstrap.workbench_request_lifecycle_state import WorkbenchRequestLifecycle
from web.runtime_host import (
    REQUEST_LIFECYCLE_EXTENSION,
    install_wall_clock,
    normalize_runtime_db_path,
)

_READ_CACHE_EXT = "aps_workbench_read_cache"
_RUN_RUNTIME_EXT = "workbench_run_runtime"
_ONCE_FLAGS_EXT = "aps.factory.once_flags"
_RUNTIME_IDENTITY_EXT = "aps.runtime_identity"
_RECOVERY_EXT = "workbench_system_restore_recovery"
_STARTUP_VERIFIED_EXT = "workbench_startup_maintenance_verified"


class _AutoClosingFlaskClient(FlaskClient):
    """记录本用例经 test_client 发出的响应，在用例 teardown 时确定性关闭未读完的 WSGI 迭代器。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._tracked_responses: List[Any] = []

    def open(self, *args: Any, **kwargs: Any) -> Any:
        response = super().open(*args, **kwargs)
        self._tracked_responses.append(response)
        return response

    def close_tracked_responses(self) -> None:
        responses = self._tracked_responses
        self._tracked_responses = []
        for response in responses:
            response.close()


@dataclass
class _SharedAppSlot:
    app: Flask
    base_config: Dict[str, Any]
    base_extensions: Dict[str, Any]
    base_wsgi_app: Any
    gate: WorkbenchRequestLifecycle


_SLOT: Optional[_SharedAppSlot] = None


def _can_use_shared_app() -> bool:
    env_name = os.environ.get("APS_ENV", "development").strip().lower()
    disabled = os.environ.get("APS_DISABLE_SHARED_TEST_APP", "").strip() == "1"
    return env_name == "development" and not disabled


def _close_file_handlers(app: Flask) -> None:
    app_name = str(app.config.get("APP_NAME") or "APS")
    seen = set()
    for logger in (app.logger, logging.getLogger(app_name)):
        for handler in list(logger.handlers):
            if isinstance(handler, logging.FileHandler):
                logger.removeHandler(handler)
                if id(handler) not in seen:
                    seen.add(id(handler))
                    handler.close()


def _cleanup_runtime_extensions(app: Flask) -> None:
    runtime = app.extensions.get(_RUN_RUNTIME_EXT)
    if runtime is not None:
        runtime.shutdown(wait=True, timeout=5.0)
    cache = app.extensions.get(_READ_CACHE_EXT)
    if cache is not None:
        cache.clear()


def _restore_base_extensions(slot: _SharedAppSlot) -> None:
    app = slot.app
    app.extensions.clear()
    app.extensions.update(slot.base_extensions)
    app.extensions.pop(_ONCE_FLAGS_EXT, None)
    app.extensions.pop(_RUNTIME_IDENTITY_EXT, None)
    app.extensions[_STARTUP_VERIFIED_EXT] = True
    install_wall_clock(app, datetime.now)


def _ensure_dirs(database_path: str, log_dir: str, backup_dir: str, template_dir: str) -> None:
    db_dir = os.path.dirname(database_path)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    os.makedirs(log_dir, exist_ok=True)
    os.makedirs(backup_dir, exist_ok=True)
    os.makedirs(template_dir, exist_ok=True)


def _rebind_gate(gate: WorkbenchRequestLifecycle, new_db_path: str) -> None:
    new_key = normalize_runtime_db_path(new_db_path)
    with request_lifecycle_mod._INSTALL_LOCK:
        with gate._condition:
            old_key = gate.db_path
            if request_lifecycle_mod._GATES.get(old_key) is gate:
                request_lifecycle_mod._GATES.pop(old_key, None)
            gate.db_path = new_key
            gate._state = "accepting"
            gate._failures = 0
            gate._owner = None
            gate._drain_hooks.clear()
            gate._active.clear()
        request_lifecycle_mod._GATES[new_key] = gate


def _release_gate(gate: WorkbenchRequestLifecycle) -> bool:
    if gate._active:
        gc.collect()
    with request_lifecycle_mod._INSTALL_LOCK:
        with gate._condition:
            if request_lifecycle_mod._GATES.get(gate.db_path) is gate:
                request_lifecycle_mod._GATES.pop(gate.db_path, None)
            if gate._active:
                return False
            gate._state = "accepting"
            gate._failures = 0
            gate._owner = None
            gate._drain_hooks.clear()
            return True


def _rebind_shared_app(slot: _SharedAppSlot) -> None:
    app = slot.app
    _cleanup_runtime_extensions(app)

    base_dir = str(slot.base_config["BASE_DIR"])
    paths = resolve_runtime_paths(base_dir)
    _ensure_dirs(paths.database_path, paths.log_dir, paths.backup_dir, paths.excel_template_dir)

    app.config.clear()
    app.config.update(slot.base_config)
    app.config["DATABASE_PATH"] = paths.database_path
    app.config["LOG_DIR"] = paths.log_dir
    app.config["BACKUP_DIR"] = paths.backup_dir
    app.config["EXCEL_TEMPLATE_DIR"] = paths.excel_template_dir
    app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"] = system_journal_directory(paths.database_path)
    explicit_secret = os.environ.get("SECRET_KEY")
    if explicit_secret:
        app.config["SECRET_KEY"] = explicit_secret

    app_logger = AppLogger(
        app_name=app.config["APP_NAME"],
        log_dir=paths.log_dir,
        log_level=app.config["LOG_LEVEL"],
        max_bytes=app.config["LOG_MAX_BYTES"],
        backup_count=app.config["LOG_BACKUP_COUNT"],
    )
    app.logger.handlers = app_logger.logger.handlers
    app.logger.setLevel(app_logger.logger.level)

    _restore_base_extensions(slot)
    _rebind_gate(slot.gate, paths.database_path)

    conn = get_connection(paths.database_path)
    try:
        bootstrap_schedule_config(conn, app.logger)
    finally:
        conn.close()


def _release_shared_app(slot: _SharedAppSlot) -> bool:
    _cleanup_runtime_extensions(slot.app)
    _restore_base_extensions(slot)
    _close_file_handlers(slot.app)
    gate_clean = _release_gate(slot.gate)
    return gate_clean and (slot.app.wsgi_app is slot.base_wsgi_app)


def _create_fresh_app() -> Flask:
    return importlib.import_module("app").create_app()


@contextmanager
def borrow_shared_app() -> Iterator[Flask]:
    """借出绑定当前 `APS_*` 环境的 Flask app；开发态默认跨用例复用蓝图与路由表，退出时对称复位。"""
    global _SLOT

    if not _can_use_shared_app():
        fresh = _create_fresh_app()
        try:
            yield fresh
        finally:
            _cleanup_runtime_extensions(fresh)
            _close_file_handlers(fresh)
        return

    slot = _SLOT
    if slot is None:
        app = _create_fresh_app()
        gate = app.extensions.get(REQUEST_LIFECYCLE_EXTENSION)
        if app.extensions.get(_RECOVERY_EXT) or not isinstance(gate, WorkbenchRequestLifecycle):
            try:
                yield app
            finally:
                _cleanup_runtime_extensions(app)
                _close_file_handlers(app)
            return
        slot = _SharedAppSlot(
            app=app,
            base_config=dict(app.config),
            base_extensions=dict(app.extensions),
            base_wsgi_app=app.wsgi_app,
            gate=gate,
        )
        _SLOT = slot
    else:
        _rebind_shared_app(slot)

    try:
        yield slot.app
    finally:
        if not _release_shared_app(slot):
            _SLOT = None


@contextmanager
def borrow_shared_client() -> Iterator[FlaskClient]:
    """借出绑定当前 `APS_*` 环境的共享 Flask `test_client()`，退出时先关闭未显式关闭的响应再复位 app。"""
    with borrow_shared_app() as app:
        client = _AutoClosingFlaskClient(app, app.response_class, use_cookies=True)
        try:
            yield client
        finally:
            client.close_tracked_responses()


def reset_shared_app() -> None:
    """会话收尾清理共享 Flask app 缓存与文件日志句柄。"""
    global _SLOT
    slot = _SLOT
    _SLOT = None
    if slot is not None:
        _release_shared_app(slot)
