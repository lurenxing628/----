from __future__ import annotations

import argparse
import os
import secrets
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Sequence

from core.infrastructure.kernel_session import close_default_kernel_session
from core.infrastructure.migration_state import SchemaVersionMismatchError
from core.infrastructure.runtime_paths import is_portable_runtime, resolve_runtime_paths, set_active_data_root
from web.runtime_host import runtime_identity

from . import factory as _factory
from .factory import (
    create_app_core,
    resolve_startup_debug_flag,
    serve_runtime_app,
    should_own_runtime_resources,
    should_use_runtime_reloader,
)
from .launcher_cleanup_result import delete_runtime_contract_files_result
from .launcher_contracts import (
    clear_launch_error,
    write_runtime_contract_file,
)
from .launcher_network import pick_bind_host
from .launcher_observability import launcher_log_warning, write_launch_error
from .launcher_paths import (
    current_runtime_owner,
    resolve_prelaunch_log_dir,
    resolve_runtime_db_path,
)
from .launcher_processes import (
    current_process_executable,
    serve_with_reloader,
    spawn_restarted_process,
    supervise_reloader,
)
from .launcher_runtime_lock import ReusableRuntimeInstance, acquire_runtime_lock, release_runtime_lock
from .launcher_stop import stop_runtime_from_dir
from .paths import runtime_base_dir
from .runtime_server import prepare_runtime_server
from .workbench_run_lifecycle import install_run_lifecycle, release_runtime_after_jobs, stop_run_runtime
from .workbench_system_restore_recovery import RECOVERY

PUBLIC_LAUNCH_ERROR_MESSAGE = "应用启动失败：程序没有正常启动，请把 launcher.log 发给维护人员排查。"


@dataclass(frozen=True)
class EntryPointDeps:
    create_host: Callable[..., Any]
    clear_launch_error: Callable[..., Any]
    current_runtime_owner: Callable[[], str]
    resolve_prelaunch_log_dir: Callable[[str], str]
    acquire_runtime_lock: Callable[..., Any]
    release_runtime_lock: Callable[..., Any]
    delete_runtime_contract_files: Callable[..., Any]
    write_runtime_contract_file: Callable[..., Any]
    pick_bind_host: Callable[..., str]
    stop_runtime_from_dir: Callable[..., int]
    serve_runtime_app: Callable[..., Any]
    should_use_runtime_reloader: Callable[[bool], bool]
    should_own_runtime_resources: Callable[[bool], bool]
    install_run_runtime: Callable[..., Any]
    resolve_startup_debug_flag: Callable[[], bool]
    resolve_runtime_db_path: Callable[[str], str]
    prepare_runtime_server: Callable[..., Any]


@dataclass(frozen=True)
class _ParsedCliArgs:
    runtime_stop: str
    stop_aps_chrome: bool
    sample_inject: bool
    data_root: str
    sample_mode: bool


def create_runtime_host(base_dir: str, *, sample_mode: bool = False) -> Any:
    cold_app, startup_context = _factory.try_build_cold_recovery_app(base_dir=base_dir, sample_mode=sample_mode)
    return cold_app if cold_app is not None else create_app_core(startup_context=startup_context)


def _non_empty_cli_text(value: str) -> str:
    text = value.strip()
    if not text:
        raise argparse.ArgumentTypeError("value must not be empty")
    return text


def _parse_cli_args(raw_argv: Sequence[str], *, runtime_dir: str) -> Optional[_ParsedCliArgs]:
    parser = argparse.ArgumentParser(prog="aps", add_help=False, allow_abbrev=False)
    parser.add_argument("--runtime-stop", default=None, type=_non_empty_cli_text)
    parser.add_argument("--stop-aps-chrome", action="store_true")
    parser.add_argument("--sample-inject", action="store_true")
    parser.add_argument("--data-root", default=None, type=_non_empty_cli_text)
    parser.add_argument("--sample-mode", action="store_true")
    try:
        parsed = parser.parse_args(list(raw_argv))
    except SystemExit:
        return None

    if parsed.runtime_stop is not None:
        if any((parsed.sample_inject, parsed.sample_mode, parsed.data_root is not None)):
            return None
        return _ParsedCliArgs(
            runtime_stop=parsed.runtime_stop,
            stop_aps_chrome=bool(parsed.stop_aps_chrome),
            sample_inject=False,
            data_root="",
            sample_mode=False,
        )

    if parsed.stop_aps_chrome:
        return None
    data_root = os.path.abspath(parsed.data_root) if parsed.data_root is not None else ""
    if parsed.sample_inject and not all((parsed.sample_mode, data_root)):
        return None
    if parsed.sample_mode and is_portable_runtime(runtime_dir):
        formal_root = os.path.abspath(os.path.join(runtime_dir, "user-data"))
        if not data_root or os.path.normcase(os.path.realpath(data_root)) == os.path.normcase(
            os.path.realpath(formal_root)
        ):
            return None

    return _ParsedCliArgs(
        runtime_stop="",
        stop_aps_chrome=False,
        sample_inject=bool(parsed.sample_inject),
        data_root=data_root,
        sample_mode=bool(parsed.sample_mode),
    )


def _default_deps() -> EntryPointDeps:
    from .workbench_run_runtime import install_workbench_run_runtime

    return EntryPointDeps(
        create_host=create_runtime_host,
        clear_launch_error=clear_launch_error,
        current_runtime_owner=current_runtime_owner,
        resolve_prelaunch_log_dir=resolve_prelaunch_log_dir,
        acquire_runtime_lock=acquire_runtime_lock,
        release_runtime_lock=release_runtime_lock,
        delete_runtime_contract_files=delete_runtime_contract_files_result,
        write_runtime_contract_file=write_runtime_contract_file,
        pick_bind_host=pick_bind_host,
        stop_runtime_from_dir=stop_runtime_from_dir,
        serve_runtime_app=serve_runtime_app,
        should_use_runtime_reloader=should_use_runtime_reloader,
        should_own_runtime_resources=should_own_runtime_resources,
        resolve_startup_debug_flag=resolve_startup_debug_flag,
        resolve_runtime_db_path=resolve_runtime_db_path,
        install_run_runtime=install_workbench_run_runtime,
        prepare_runtime_server=prepare_runtime_server,
    )


def configure_runtime_contract(
    app: Any,
    runtime_dir: str,
    host: str,
    port: int,
    owner: str,
    *,
    deps: EntryPointDeps,
    runtime_lock: Dict[str, Any],
    sample_mode: bool = False,
) -> Dict[str, Any]:
    shutdown_token = secrets.token_urlsafe(32)
    app.config["APS_RUNTIME_SHUTDOWN_TOKEN"] = shutdown_token
    app.config["APS_RUNTIME_DIR"] = runtime_dir
    app.config["APS_RUNTIME_OWNER"] = owner
    identity = runtime_identity(app)
    runtime_paths = resolve_runtime_paths(runtime_dir)

    return deps.write_runtime_contract_file(
        runtime_dir,
        host,
        port,
        db_path=app.config["DATABASE_PATH"],
        shutdown_token=shutdown_token,
        instance_id=identity["instance_id"],
        log_dir=app.config["LOG_DIR"],
        backup_dir=app.config["BACKUP_DIR"],
        data_root=runtime_paths.data_root,
        sample_mode=bool(sample_mode),
        exe_path=runtime_lock["exe_path"],
        chrome_profile_dir=runtime_paths.chrome_profile_dir,
        owner=owner,
        logger=app.logger,
        expected_lock=runtime_lock,
    )


def app_main(
    *,
    anchor_file: str,
    argv=None,
    deps: Optional[EntryPointDeps] = None,
) -> int:
    if deps is None:
        deps = _default_deps()

    raw_argv = sys.argv[1:] if argv is None else list(argv)
    runtime_dir = runtime_base_dir(anchor_file=anchor_file)
    args = _parse_cli_args(raw_argv, runtime_dir=runtime_dir)
    if args is None:
        return 2
    if args.runtime_stop:
        return int(deps.stop_runtime_from_dir(args.runtime_stop, stop_aps_chrome=args.stop_aps_chrome))

    set_active_data_root(args.data_root)
    try:
        if args.sample_inject:
            from web.sample_suite.sample_injection import main as inject_complex_sample

            return int(inject_complex_sample(runtime_dir, data_root=args.data_root, sample_mode=args.sample_mode))

        # 开发重载父进程在触库、写秘密、注册备份、拿锁、绑定端口之前直接进入 reloader 监督。
        startup_debug = bool(deps.resolve_startup_debug_flag())
        if not deps.should_own_runtime_resources(startup_debug):
            return supervise_reloader()

        prelaunch_log_dir = deps.resolve_prelaunch_log_dir(runtime_dir)
        # 源码默认运行时，对外 contract 固定发布到 runtime_dir/logs；显式 --data-root 或冻结态则锚定各自数据根日志目录。
        lock_scope_target, lock_scope_log_dir = (
            (prelaunch_log_dir, prelaunch_log_dir)
            if any((getattr(sys, "frozen", False), args.data_root))
            else (runtime_dir, None)
        )
        runtime_owner = deps.current_runtime_owner()
        # 双开防线：运行时锁必须先于 create_app_core 的一切共享库副作用（schema 初始化与结构校验、退出备份注册）。
        runtime_lock_state: Dict[str, Any] = {}
        rc = _acquire_runtime_lock_before_app(
            deps,
            runtime_dir=runtime_dir,
            lock_scope_target=lock_scope_target,
            lock_scope_log_dir=lock_scope_log_dir,
            runtime_owner=runtime_owner,
            prelaunch_log_dir=prelaunch_log_dir,
            runtime_lock_state=runtime_lock_state,
        )
        if rc is not None:
            return rc

        app = None
        try:
            deps.clear_launch_error(prelaunch_log_dir)
            try:
                app = deps.create_host(runtime_dir, sample_mode=args.sample_mode)
            except Exception as e:
                public_message = str(e) if isinstance(e, SchemaVersionMismatchError) else PUBLIC_LAUNCH_ERROR_MESSAGE
                write_launch_error(
                    None,
                    "应用启动失败：%s",
                    e,
                    state_dir=prelaunch_log_dir,
                    runtime_dir=runtime_dir,
                    public_message=public_message,
                )
                return 14
            return _serve_created_app(
                deps,
                app,
                anchor_file=anchor_file,
                data_root=args.data_root,
                sample_mode=args.sample_mode,
                runtime_dir=runtime_dir,
                lock_scope_target=lock_scope_target,
                prelaunch_log_dir=prelaunch_log_dir,
                runtime_owner=runtime_owner,
                runtime_lock_state=runtime_lock_state,
            )
        finally:
            # 拿锁成功后的唯一停机入口：app 未建成时只需释锁，建成后由 _serve_created_app 的 finally 收尾。
            if app is None:
                release_runtime_after_jobs(deps, runtime_lock_state, lock_scope_target)
    finally:
        set_active_data_root(None)


def _serve_created_app(
    deps: EntryPointDeps,
    app: Any,
    *,
    anchor_file: str,
    data_root: str,
    sample_mode: bool,
    runtime_dir: str,
    lock_scope_target: str,
    prelaunch_log_dir: str,
    runtime_owner: str,
    runtime_lock_state: Dict[str, Any],
) -> int:
    debug = app.config["DEBUG"]
    prepared_server = None
    exit_code = 0
    restart_after_release = False
    try:
        try:
            runtime_started = time.perf_counter()
            launcher_log_warning(
                app.logger,
                "启动阶段 runtime_recovery_begin pid=%s。",
                os.getpid(),
                cfg_log_dir=app.config["LOG_DIR"],
                logger_level="info",
            )
            install_run_lifecycle(deps, app, runtime_lock_state)
            launcher_log_warning(
                app.logger,
                "启动阶段 runtime_recovery_complete pid=%s duration=%.3fs。",
                os.getpid(),
                time.perf_counter() - runtime_started,
                cfg_log_dir=app.config["LOG_DIR"],
                logger_level="info",
            )
        except Exception as exc:
            write_launch_error(
                app.logger,
                "排产运行恢复检查失败：%s",
                exc,
                state_dir=prelaunch_log_dir,
                runtime_dir=runtime_dir,
                public_message=PUBLIC_LAUNCH_ERROR_MESSAGE,
            )
            return 14

        use_reloader = (
            deps.should_use_runtime_reloader(debug) and app.config.get("WORKBENCH_RUN_RUNTIME_REASON") != RECOVERY
        )
        restart_supported = not use_reloader
        app.config["APS_RUNTIME_RESTART_SUPPORTED"] = restart_supported
        raw_host = os.environ.get("APS_HOST")
        requested_host = deps.pick_bind_host(raw_host, logger=app.logger)
        try:
            prepared_server = deps.prepare_runtime_server(
                app,
                requested_host,
                _preferred_listen_port(logger=app.logger),
                restart_supported=restart_supported,
            )
            host, port = prepared_server.server_address[:2]
        except Exception as exc:
            write_launch_error(
                app.logger,
                "监听端口绑定失败：%s",
                exc,
                state_dir=prelaunch_log_dir,
                runtime_dir=runtime_dir,
                public_message=PUBLIC_LAUNCH_ERROR_MESSAGE,
            )
            return 16
        if host != requested_host:
            app.logger.warning("APS_HOST=%s 不可绑定，已回退到 %s（port=%s）", requested_host, host, port)
        os.environ["APS_HOST"] = str(host)
        os.environ["APS_PORT"] = str(port)

        rc = _publish_runtime_contract(
            deps,
            app,
            runtime_dir=runtime_dir,
            host=host,
            port=port,
            runtime_owner=runtime_owner,
            lock_state=runtime_lock_state,
            sample_mode=sample_mode,
        )
        if rc is not None:
            return rc

        if use_reloader:
            exit_code = serve_with_reloader(deps.serve_runtime_app, prepared_server=prepared_server)
        else:
            deps.serve_runtime_app(server=prepared_server)
            exit_code = 0
            restart_after_release = bool(prepared_server.host_stop_transport.restart_requested)
    finally:
        # 唯一停机顺序：关监听 → 排空请求与后台作业 → 关内核会话 → 退出备份 → 删契约 → 释双锁。
        try:
            if prepared_server is not None:
                prepared_server.server_close()
        finally:
            try:
                stop_run_runtime(runtime_lock_state.get("runtime"))
                close_default_kernel_session()
                _factory.run_exit_backup_now()
            finally:
                release_runtime_after_jobs(deps, runtime_lock_state, lock_scope_target)
    if restart_after_release:
        restarted_argv = [
            *(["--data-root", data_root] if data_root else []),
            *(["--sample-mode"] if sample_mode else []),
        ]
        spawn_restarted_process(anchor_file=anchor_file, raw_argv=restarted_argv, logger=app.logger)
    return exit_code


def _preferred_listen_port(*, logger) -> int:
    raw_port = os.environ.get("APS_PORT")
    preferred_port = 5000
    if raw_port is not None and str(raw_port).strip() != "":
        try:
            preferred_port = int(str(raw_port).strip())
        except ValueError as exc:
            preferred_port = 5000
            logger.warning("APS_PORT=%r 非法，已回退到默认候选端口 5000：%s", raw_port, exc)
    return preferred_port


def _acquire_runtime_lock_before_app(
    deps,
    *,
    runtime_dir,
    lock_scope_target,
    lock_scope_log_dir,
    runtime_owner,
    prelaunch_log_dir,
    runtime_lock_state: Dict[str, Any],
) -> Optional[int]:
    # 锁先于 create_app_core（双开防线）；13=同壳活跃实例复用、12=其余失败；db_path 与 factory 同源。
    try:
        runtime_db_path = deps.resolve_runtime_db_path(runtime_dir)
        acquired = deps.acquire_runtime_lock(
            lock_scope_target,
            lock_scope_log_dir,
            owner=runtime_owner,
            exe_path=current_process_executable(),
            db_path=runtime_db_path,
        )
    except ReusableRuntimeInstance:
        return 13
    except Exception as e:
        launcher_log_warning(None, "获取运行时锁失败：%s", e, state_dir=prelaunch_log_dir, runtime_dir=runtime_dir)
        return 12
    runtime_lock_state["payload"] = acquired
    return None


def _publish_runtime_contract(
    deps,
    app,
    *,
    runtime_dir,
    host,
    port,
    runtime_owner,
    lock_state: Dict[str, Any],
    sample_mode: bool = False,
) -> Optional[int]:
    # 契约失败用 app.logger（区别于锁/create_host 失败用 None），文案不统一化。返回 None=成功继续；15=契约失败。
    try:
        publication = configure_runtime_contract(
            app,
            runtime_dir,
            host,
            port,
            runtime_owner,
            deps=deps,
            runtime_lock=lock_state["payload"],
            sample_mode=sample_mode,
        )
        lock_state["contract"] = publication["payload"]
    except Exception as e:
        write_launch_error(
            app.logger,
            "写入运行时契约失败：%s",
            e,
            state_dir=app.config["LOG_DIR"],
            runtime_dir=runtime_dir,
            public_message=PUBLIC_LAUNCH_ERROR_MESSAGE,
        )
        return 15
    # 停机 finally 在退出备份之后按这里记录的目录删除契约。
    lock_state["contract_cleanup_dir"] = os.path.dirname(publication["path"])
    return None
