from __future__ import annotations

import atexit
import os
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple

from flask import Flask, Response, current_app, g, request
from werkzeug.serving import ThreadedWSGIServer

from core.infrastructure.database import ensure_schema_on_connection, get_connection
from core.infrastructure.logging import AppLogger, safe_log
from core.infrastructure.maintenance_lock import MaintenanceWindowError, is_maintenance_window_active
from core.infrastructure.runtime_paths import resolve_runtime_paths
from web.api_responses import (
    failure as workbench_api_failure,
)
from web.api_responses import (
    log_maintenance_detection_failure,
    maintenance_detection_failure,
)
from web.error_boundary import (
    render_error_template,
    wants_json_error_response,
)
from web.error_handlers import register_error_handlers
from web.routes.workbench.manual_page import bp as manual_bp
from web.routes.workbench.registration import bp as workbench_bp
from web.routes.workbench.system_runtime import bp as runtime_bp
from web.runtime_host import (
    MAINTENANCE_ADMISSION_HEADER,
    MAINTENANCE_ADMISSION_REJECTED,
    install_runtime_host,
    install_wall_clock,
)

from .app_config import config as _config_map
from .json_provider import StrictJSONProvider
from .launcher_observability import launcher_log_warning
from .launcher_shutdown import (
    RuntimeExitBackupManager,
    read_exit_backup_enabled,
    run_exit_backup,
)
from .paths import runtime_base_dir
from .schedule_config import bootstrap_schedule_config
from .security import apply_session_cookie_hardening, ensure_secret_key, register_security_headers
from .startup_config import resolve_config_class
from .static_versioning import install_versioned_url_for
from .workbench_request_lifecycle import (
    close_workbench_request_connection,
    install_workbench_request_lifecycle,
    track_workbench_request_connection,
)
from .workbench_request_lifecycle_wsgi import call_on_workbench_request_close
from .workbench_system_restore_recovery import (
    ColdSystemRestoreRecoveryApp,
    StartupRestoreCheck,
    check_system_restore_startup,
    make_cold_system_restore_recovery_host,
    prepare_system_restore_startup,
)

if TYPE_CHECKING:
    from .workbench_run_runtime import WorkbenchRunRuntime

# atexit 退出备份服务于不经 entrypoint 停机的宿主（如脚本直接调用 create_app_core）；
# entrypoint 在停机 finally 里经 run_exit_backup_now 接管。去重避免 create_app_core() 多次调用重复注册。
_EXIT_BACKUP_MANAGER = None
_EXIT_BACKUP_REGISTERED = False
_RUNTIME_SERVER: Any = None
_RUNTIME_SERVER_LOCK = threading.Lock()
_RUNTIME_SERVER_SHUTDOWN_REQUESTED = False
_FACTORY_ONCE_FLAGS_KEY = "aps.factory.once_flags"
_ENSURE_REQUEST_DB_EXTENSION = "aps.ensure_request_db"
_CHECK_MAINTENANCE_GATE_EXTENSION = "aps.check_maintenance_gate"
# 路由在完成纯内存准入后再按需打开正式库连接；全局维护锁门禁仍在 before_request 先执行。
_DEFERRED_DB_ENDPOINTS = frozenset(
    {
        ("POST", "/api/workbench/v1/scheduling/runs/preview"),
        ("GET", "/api/workbench/v1/dashboard"),
    }
)
# 路由在完成纯内存准入后自行执行维护锁门禁与按需开库；挂 g.app_logger 并保留 after_request 空闲维护。
_SELF_GATED_ENDPOINTS = frozenset({("POST", "/api/workbench/v1/system/config/save")})
# 纯内存释放端点：保留 WSGI 请求排空屏障与 g.app_logger，跳过文件维护锁、开库与空闲维护触发。
_MEMORY_ONLY_ENDPOINTS = frozenset({("POST", "/api/workbench/v1/calendar/range/release")})


def resolve_startup_debug_flag() -> bool:
    # 此处只读同一配置源；锁归属判定仍先于 create_app_core 的数据库及退出备份副作用。
    return bool(resolve_config_class(_config_map).DEBUG)


def _app_log_once(app: Flask, key: str, message: str, *args: Any) -> None:
    flags = app.extensions.setdefault(_FACTORY_ONCE_FLAGS_KEY, set())
    if key in flags:
        return
    flags.add(key)
    app.logger.warning(message, *args)


def _runtime_path_config(*, base_dir: str) -> Dict[str, Any]:
    values: Dict[str, Any] = {"BASE_DIR": base_dir}
    if os.path.isfile(os.path.join(base_dir, "aps-complex-sample.txt")):
        values["WORKBENCH_INSTANCE_LABEL"] = "复杂样例 · 独立数据"
    paths = resolve_runtime_paths(base_dir)
    values["DATABASE_PATH"] = paths.database_path
    values["LOG_DIR"] = paths.log_dir
    values["BACKUP_DIR"] = paths.backup_dir
    values["EXCEL_TEMPLATE_DIR"] = paths.excel_template_dir
    return values


@dataclass(frozen=True)
class StartupContext:
    base_dir: str
    cfg_class: Any
    path_config: Dict[str, Any]
    app_logger: AppLogger
    restore_check: StartupRestoreCheck


def _build_startup_context(*, base_dir: str) -> StartupContext:
    cfg_class = resolve_config_class(_config_map)
    path_config = _runtime_path_config(base_dir=base_dir)
    # 普通宿主与恢复宿主共用这套文件日志；它只建日志目录和文件，不碰数据库。
    # 打包宿主没有 stderr，恢复分流记下的维护记录损坏原因只能靠这里落盘。
    app_logger = AppLogger(
        app_name=cfg_class.APP_NAME,
        log_dir=path_config["LOG_DIR"],
        log_level=cfg_class.LOG_LEVEL,
        max_bytes=cfg_class.LOG_MAX_BYTES,
        backup_count=cfg_class.LOG_BACKUP_COUNT,
    )
    restore_check = check_system_restore_startup(path_config["DATABASE_PATH"], app_logger.logger)
    return StartupContext(
        base_dir=base_dir,
        cfg_class=cfg_class,
        path_config=path_config,
        app_logger=app_logger,
        restore_check=restore_check,
    )


def try_build_cold_recovery_app(*, base_dir: str) -> Tuple[Optional[ColdSystemRestoreRecoveryApp], StartupContext]:
    """Check the external maintenance journal before constructing Flask; return a pure WSGI host if recovery is needed."""
    startup_context = _build_startup_context(base_dir=base_dir)
    if not startup_context.restore_check.recovery_required:
        return None, startup_context
    cfg_class = startup_context.cfg_class
    config: Dict[str, Any] = {
        "DEBUG": bool(cfg_class.DEBUG),
        "APP_NAME": cfg_class.APP_NAME,
        "LOG_LEVEL": cfg_class.LOG_LEVEL,
        "LOG_MAX_BYTES": cfg_class.LOG_MAX_BYTES,
        "LOG_BACKUP_COUNT": cfg_class.LOG_BACKUP_COUNT,
        **startup_context.path_config,
    }
    host = make_cold_system_restore_recovery_host(
        config,
        startup_context.app_logger.logger,
        check=startup_context.restore_check,
    )
    return host, startup_context


def should_use_runtime_reloader(debug: bool, frozen: Optional[bool] = None) -> bool:
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    return bool(debug) and not is_frozen


def should_own_runtime_resources(
    debug: bool,
    frozen: Optional[bool] = None,
    run_main: Optional[str] = None,
) -> bool:
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    if not should_use_runtime_reloader(debug=bool(debug), frozen=is_frozen):
        return True
    marker = os.environ.get("WERKZEUG_RUN_MAIN") if run_main is None else run_main
    return str(marker or "").strip().lower() == "true"


def _run_exit_backup() -> bool:
    # 系统恢复宿主在 create_app_core 提前返回，未构造管理器，无备份可做。
    if _EXIT_BACKUP_MANAGER is None:
        return False
    return run_exit_backup(_EXIT_BACKUP_MANAGER, lambda target: read_exit_backup_enabled(target, get_connection))


def run_exit_backup_now() -> None:
    """自行停机的宿主（entrypoint finally）在排空后、释锁前调用：注销 atexit 回调并立即备份一次。"""
    global _EXIT_BACKUP_REGISTERED
    atexit.unregister(_run_exit_backup)
    _EXIT_BACKUP_REGISTERED = False
    _run_exit_backup()


def _maintenance_gate_response():
    message = "系统正在维护中，请稍后重试。"
    if request.path.startswith("/api/workbench/v1/"):
        response = workbench_api_failure(
            "service_unavailable",
            "系统暂时不能用，可能正在维护，这次操作没有执行。请稍后重试。",
            503,
        )
        response.headers[MAINTENANCE_ADMISSION_HEADER] = MAINTENANCE_ADMISSION_REJECTED
        return response
    if wants_json_error_response():
        return {"success": False, "error": {"code": "503", "message": message}}, 503
    return render_error_template(title="系统维护中", message=message), 503


def check_request_maintenance_gate(app: Flask, *, force_active: bool = False) -> Optional[Response]:
    if force_active:
        return app.make_response(_maintenance_gate_response())
    try:
        maintenance_active = bool(is_maintenance_window_active(app.config["DATABASE_PATH"], logger=app.logger))
    except MaintenanceWindowError as exc:
        if request.path.startswith("/api/workbench/v1/"):
            return maintenance_detection_failure(app.logger, exc)
        log_maintenance_detection_failure(app.logger, exc)
        message = "系统状态检测失败，请稍后重试。"
        if wants_json_error_response():
            return app.make_response(({"success": False, "error": {"code": "500", "message": message}}, 500))
        return app.make_response((render_error_template(title="系统状态检测失败", message=message), 500))
    if maintenance_active:
        return app.make_response(_maintenance_gate_response())
    return None


def _default_anchor_file() -> str:
    # 源码布局固定：web/bootstrap/factory.py 向上两级即仓库根目录
    return str(Path(__file__).resolve().parents[2] / "app.py")


def serve_runtime_app(*, server: ThreadedWSGIServer) -> None:
    global _RUNTIME_SERVER, _RUNTIME_SERVER_SHUTDOWN_REQUESTED
    with _RUNTIME_SERVER_LOCK:
        _RUNTIME_SERVER = server
        _RUNTIME_SERVER_SHUTDOWN_REQUESTED = False
    try:
        server.serve_forever()
    finally:
        server.server_close()
        with _RUNTIME_SERVER_LOCK:
            _RUNTIME_SERVER = None
            _RUNTIME_SERVER_SHUTDOWN_REQUESTED = False


def request_runtime_server_shutdown(logger=None) -> bool:
    global _RUNTIME_SERVER_SHUTDOWN_REQUESTED
    with _RUNTIME_SERVER_LOCK:
        server = _RUNTIME_SERVER
        if server is None:
            return False
        if _RUNTIME_SERVER_SHUTDOWN_REQUESTED:
            return True
        _RUNTIME_SERVER_SHUTDOWN_REQUESTED = True

    def _shutdown() -> None:
        time.sleep(0.05)
        try:
            server.shutdown()
        except Exception as e:
            safe_log(logger, "warning", "请求运行时 Server 关闭失败：%s", e)

    threading.Thread(target=_shutdown, daemon=True).start()
    return True


def _ensure_runtime_dirs(app: Flask) -> None:
    db_dir = os.path.dirname(app.config["DATABASE_PATH"])
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    os.makedirs(app.config["LOG_DIR"], exist_ok=True)
    os.makedirs(app.config["BACKUP_DIR"], exist_ok=True)
    os.makedirs(app.config["EXCEL_TEMPLATE_DIR"], exist_ok=True)


def _register_all_blueprints(app: Flask) -> None:
    # 工作台是唯一的业务入口；另有说明书页与启动器依赖的运行时健康/关停接口。
    app.register_blueprint(manual_bp)
    app.register_blueprint(runtime_bp)
    app.register_blueprint(workbench_bp)


def _register_exit_backup(app: Flask) -> None:
    # global 退出备份：_EXIT_BACKUP_MANAGER 赋值 + atexit 注册须在 BackupManager 构造后、return 前同一逻辑点；
    # conftest 依赖 _run_exit_backup / _EXIT_BACKUP_REGISTERED 模块级名字不改名。
    backup_manager = RuntimeExitBackupManager(app)

    global _EXIT_BACKUP_MANAGER, _EXIT_BACKUP_REGISTERED
    _EXIT_BACKUP_MANAGER = backup_manager

    if not _EXIT_BACKUP_REGISTERED and should_own_runtime_resources(app.config["DEBUG"]):
        atexit.register(_run_exit_backup)
        _EXIT_BACKUP_REGISTERED = True


def ensure_request_db(app: Flask):
    """Open and track the request-scoped SQLite connection on ``g.db`` if not already mounted."""
    if "db" not in g:
        conn = None
        try:
            conn = get_connection(app.config["DATABASE_PATH"])
            track_workbench_request_connection(conn)
        except Exception:
            if conn is not None:
                try:
                    close_workbench_request_connection(conn)
                except Exception as close_exc:
                    _app_log_once(
                        app,
                        "request_scope_mount_close_failed",
                        "请求级容器装配失败后的数据库关闭失败，已按清理型尽力而为继续：%s",
                        close_exc,
                    )
            raise

        g.db = conn
    return g.db


def _register_request_db_hooks(app: Flask) -> None:
    app.extensions[_ENSURE_REQUEST_DB_EXTENSION] = lambda: ensure_request_db(app)
    app.extensions[_CHECK_MAINTENANCE_GATE_EXTENSION] = lambda *, force_active=False: check_request_maintenance_gate(
        app, force_active=force_active
    )

    @app.before_request
    def _open_db():
        g._aps_req_started = time.perf_counter()
        req_path = request.path
        # 白名单短路路径只允许走“无业务依赖”的轻量请求：
        # 不挂载 g.app_logger / g.db，避免把静态资源与健康检查误带入请求级连接生命周期。
        # 若未来某个中间件需要这些请求级对象，则不应复用该白名单短路路径。
        if req_path.startswith("/static") or req_path in {"/system/health", "/system/runtime/shutdown"}:
            return
        endpoint = (request.method, req_path)
        if endpoint in _MEMORY_ONLY_ENDPOINTS or endpoint in _SELF_GATED_ENDPOINTS:
            g.app_logger = current_app.logger
            return
        blocked = check_request_maintenance_gate(app)
        if blocked is not None:
            return blocked
        g.app_logger = current_app.logger
        if endpoint in _DEFERRED_DB_ENDPOINTS:
            return
        ensure_request_db(app)

    @app.teardown_appcontext
    def _close_db(_exc):
        db = g.pop("db", None)
        if db is not None:
            try:
                close_workbench_request_connection(db)
            except Exception as exc:
                _app_log_once(app, "close_db_failed", "数据库连接关闭失败，已按清理型尽力而为继续：%s", exc)


def _register_after_request_hooks(app: Flask) -> None:
    @app.after_request
    def _schedule_idle_maintenance(resp):
        runtime: Optional[WorkbenchRunRuntime] = app.extensions.get("workbench_run_runtime")
        if (
            runtime is not None
            and runtime.ready
            and resp.status_code < 400
            and not request.path.startswith("/static/")
            and request.path not in {"/system/health", "/system/runtime/shutdown"}
            and (request.method, request.path) not in _MEMORY_ONLY_ENDPOINTS
        ):
            call_on_workbench_request_close(runtime.request_maintenance_check)
        return resp

    @app.after_request
    def _perf_headers(resp):
        # 慢请求可观测：帮助区分“前端卡”与“后端慢”
        def _is_prefetch_req() -> bool:
            purpose = (request.headers.get("Purpose") or "").strip().lower()
            sec_purpose = (request.headers.get("Sec-Purpose") or "").strip().lower()
            x_moz = (request.headers.get("X-Moz") or "").strip().lower()
            return "prefetch" in purpose or "prefetch" in sec_purpose or x_moz == "prefetch"

        started = g.get("_aps_req_started")
        if started is not None:
            total_ms = int((time.perf_counter() - float(started)) * 1000)
            resp.headers.setdefault("Server-Timing", f"app;dur={total_ms}")
            req_path = request.path
            if total_ms >= 300 and not req_path.startswith("/static") and not _is_prefetch_req():
                app.logger.warning(f"慢请求: {request.method} {req_path} {total_ms}ms")
        return resp


def create_app_core(*, startup_context: Optional[StartupContext] = None) -> Flask:
    if startup_context is None:
        startup_context = _build_startup_context(base_dir=runtime_base_dir(anchor_file=_default_anchor_file()))

    base_dir = startup_context.base_dir
    static_dir = os.path.join(base_dir, "static")
    templates_dir = os.path.join(base_dir, "templates")

    app = Flask(__name__, static_folder=static_dir, template_folder=templates_dir)
    app.json = StrictJSONProvider(app)
    install_runtime_host(app, request_shutdown=request_runtime_server_shutdown)
    install_wall_clock(app, datetime.now)
    app.config.from_object(startup_context.cfg_class)
    app.config.update(startup_context.path_config)
    app.logger.handlers = startup_context.app_logger.logger.handlers
    app.logger.setLevel(startup_context.app_logger.logger.level)
    if prepare_system_restore_startup(app, startup_check=startup_context.restore_check):
        return app
    # 静态资源长缓存（配合 url_for('static', ...) 版本参数）；只在没配置时给默认值，配成 0 就是不缓存。
    static_max_age = app.config["SEND_FILE_MAX_AGE_DEFAULT"]
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 43200 if static_max_age is None else int(static_max_age)
    install_versioned_url_for(app, static_dir)

    ensure_secret_key(app)
    apply_session_cookie_hardening(app)

    _ensure_runtime_dirs(app)

    schema_path = os.path.abspath(os.path.join(base_dir, "schema.sql"))
    schema_started = time.perf_counter()
    launcher_log_warning(
        app.logger,
        "启动阶段 schema_begin pid=%s。",
        os.getpid(),
        cfg_log_dir=app.config["LOG_DIR"],
        logger_level="info",
    )
    current_db_path = app.config["DATABASE_PATH"]
    startup_conn = get_connection(current_db_path)
    try:
        ensure_schema_on_connection(
            startup_conn,
            app.logger,
            schema_path=schema_path if os.path.exists(schema_path) else None,
        )
        launcher_log_warning(
            app.logger,
            "启动阶段 schema_complete pid=%s duration=%.3fs。",
            os.getpid(),
            time.perf_counter() - schema_started,
            cfg_log_dir=app.config["LOG_DIR"],
            logger_level="info",
        )
        bootstrap_schedule_config(startup_conn, app.logger)
    finally:
        startup_conn.close()

    install_workbench_request_lifecycle(app)
    _register_request_db_hooks(app)
    register_security_headers(app)
    _register_after_request_hooks(app)
    register_error_handlers(app)

    _register_all_blueprints(app)
    _register_exit_backup(app)

    app.logger.info("应用启动完成。")
    return app
