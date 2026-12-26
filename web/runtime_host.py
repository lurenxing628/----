"""运行时宿主接缝：bootstrap 把进程级能力装进 app.extensions，routes 只从这里读取。

方向约束：web/bootstrap → web/routes 只允许 factory 装配蓝图；routes 绝不 import web.bootstrap。
两边共用的键名、恢复宿主契约和读取函数都放在这个 web 根模块里，它不依赖 routes 也不依赖 bootstrap。
"""

from __future__ import annotations

import ipaddress
import os
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, ContextManager, Dict, Mapping, Optional, TypeVar, Union

if TYPE_CHECKING:
    from core.services.workbench.facts.system_journal import SystemMaintenanceJournal
    from web.bootstrap.workbench_run_runtime import WorkbenchRunRuntime

_T = TypeVar("_T")

RUNTIME_HOST_EXTENSION = "aps.runtime_host"
RESTORE_HOST_EXTENSION = "workbench_system_restore_host"
REQUEST_LIFECYCLE_EXTENSION = "workbench_request_lifecycle"
RUN_DISPATCHER_EXTENSION = "workbench_run_dispatcher"
RUNTIME_IDENTITY_EXTENSION = "aps.runtime_identity"
WALL_CLOCK_EXTENSION = "aps.wall_clock"
# 服务端在明确尚未进入路由或尚未发布 accepted 外部维护记录的 503 拒绝边界签发此头；
# 前端仅在无 request_key 的文件维护命令（modes.maintenance）收到合法 503 失败信封且带此头时判 confirmedUncommitted=true。
MAINTENANCE_ADMISSION_HEADER = "X-Workbench-Maintenance-Admission"
MAINTENANCE_ADMISSION_REJECTED = "rejected"


def normalize_runtime_db_path(db_path: Optional[str]) -> str:
    raw = str(db_path or "").strip()
    return os.path.normcase(os.path.abspath(raw)) if raw else ""


def _parse_ip(raw: object) -> Optional[Union[ipaddress.IPv4Address, ipaddress.IPv6Address]]:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def resolve_bound_host(environ: Mapping[str, Any], *, server: Any = None) -> Optional[str]:
    """解析本次请求对应的实际监听地址：优先已绑定 server，其次 WSGI SERVER_NAME（需为 IP），最后回退 APS_HOST。"""
    if server is not None:
        return str(server.server_address[0])
    server_name = environ.get("SERVER_NAME")
    if _parse_ip(server_name) is not None:
        return str(server_name)
    return os.environ.get("APS_HOST")


def is_local_shutdown_peer(remote_addr: object, *, bound_host: Optional[str] = None) -> bool:
    """判定停机请求来源是否为本机：放行回环地址，以及监听具体单播网卡时与绑定地址一致的本机源地址。"""
    remote_ip = _parse_ip(remote_addr)
    if remote_ip is None:
        return False
    if remote_ip.is_loopback:
        return True
    bound_ip = _parse_ip(bound_host)
    if bound_ip is None or bound_ip.is_unspecified:
        return False
    return remote_ip == bound_ip


def runtime_identity(app) -> Dict[str, Any]:
    db_path = normalize_runtime_db_path(app.config["DATABASE_PATH"])
    identity = app.extensions.get(RUNTIME_IDENTITY_EXTENSION)
    if identity is None:
        identity = app.extensions.setdefault(
            RUNTIME_IDENTITY_EXTENSION,
            {
                "instance_id": uuid.uuid4().hex,
                "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            },
        )
    return {
        "pid": os.getpid(),
        "owner": str(app.config.get("APS_RUNTIME_OWNER") or ""),
        "db_path": db_path,
        "instance_id": identity["instance_id"],
        "started_at": identity["started_at"],
    }


class SystemRestoreHost(ABC):
    """系统恢复宿主的最小契约；唯一实现是 web/bootstrap/workbench_system_restore.WorkbenchSystemRestoreHost。"""

    @property
    @abstractmethod
    def status(self) -> Dict[str, Any]: ...

    @abstractmethod
    def static_status(self) -> Dict[str, Any]: ...

    @abstractmethod
    def execute(self, service, *, guard, audit, job_ref=None): ...

    @abstractmethod
    def execute_file(self, service, *, action, guard, audit, job_ref=None, note=""): ...

    @abstractmethod
    def capture_maintenance_records(self, read: Callable[[SystemMaintenanceJournal], _T]) -> _T: ...

    @abstractmethod
    def stop_unconfirmed(self) -> None: ...

    @abstractmethod
    def automatic_maintenance(self) -> ContextManager[None]: ...

    @abstractmethod
    def audit_restore_result(self, *, action, job_ref, code, state): ...


def install_runtime_host(app, *, request_shutdown: Callable[..., bool]) -> None:
    """由 factory 在建 app 时调用一次；request_shutdown(logger=None) -> bool 请求运行时 Server 关停。"""
    app.extensions[RUNTIME_HOST_EXTENSION] = request_shutdown


def install_wall_clock(app, clock: Callable[[], datetime]) -> None:
    """工作台请求与排产作业共用的工厂本地墙钟，由 factory 建 app 时装一次。

    装的是可调用对象，返回无时区的工厂本地时间，每次取时都是真实时刻；请求读快照时刻、命令落时和
    作业起止都从这里取，下游服务不再各自核对时区。测试应用照 factory 的做法装自己的钟，不另开注入口。
    """
    app.extensions[WALL_CLOCK_EXTENSION] = clock


def wall_clock(app) -> Callable[[], datetime]:
    return app.extensions[WALL_CLOCK_EXTENSION]


def request_shutdown(app, logger=None) -> bool:
    return app.extensions[RUNTIME_HOST_EXTENSION](logger=logger)


def restore_host(app) -> Optional[SystemRestoreHost]:
    """本 app 装好的恢复宿主（install_workbench_system_restore_host 装入）；返回 None 表示恢复能力不可用。"""
    return app.extensions.get(RESTORE_HOST_EXTENSION)


def run_dispatcher(app) -> Optional[WorkbenchRunRuntime]:
    """本 app 装好的排产分发器（install_workbench_run_runtime 装入）；返回 None 表示后台排产不可用。"""
    return app.extensions.get(RUN_DISPATCHER_EXTENSION)
