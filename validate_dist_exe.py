"""
打包后 exe 冷启动验收脚本（用于 Win7/离线交付验收与跨平台源码探针）。

用法：
  python validate_dist_exe.py "dist\\排产系统\\排产系统.exe"
  python validate_dist_exe.py "/tmp/aps_probe/app.py" [--chrome "/path/to/chrome"]

验证点（同实例端到端闭环）：
  - 静态资源闭包（static/workbench/asset-manifest.json + CSS 引用字体等资源）全部存在且非空
  - 冻结态计算内核 tools/solver/aps-solver.exe 为 Win7 x64 控制台 PE（OS/Subsystem <= 6.1）
  - 进程启动并在启动期限内发布完整运行时契约（aps_host/port/db_path + aps_runtime.json）
  - 健康检查身份强一致（p.pid == contract.pid == health.pid、非空 instance_id、db_path、owner、版本）
  - 全部 16 个工作台视图（派生自 VIEW_TITLES）与 /workbench/trial 的 HTML 引导及跨标签静态资源顺序一致
  - 值班台接口真实读出业务数据（GET /api/workbench/v1/dashboard）
  - 已下线旧入口返回 404
  - HTML 与 CSS 实际引用的静态资源去重后逐一核对 HTTP 200、无重定向、非空、非 HTML 冒充及字体魔数
  - 在同一运行实例上启动无头 Chrome CDP 验证 #root[data-workbench-boot="ready"]、
    网络静默且字体就绪后 #wb-view-panel 自身及子元素真实可见非空、零网络 >=400/加载失败、零脚本异常
    （Win7 便携包仅认内置 Chrome 109）
  - 正常关停（HTTP 202 且进程在 8 秒内返回 0）与隔离目录清理全部通过才判验收通过
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from core.infrastructure.kernel_session import PORTABLE_SOLVER_REL_PATH
from core.infrastructure.runtime_paths import is_portable_runtime
from core.infrastructure.safe_files import read_fixed_text, write_fixed_text
from core.models.workbench_dashboard import CATEGORIES as _DASHBOARD_CATEGORIES
from scripts.portable_release import WorkbenchStaticClosure, admit_workbench_static_assets
from tools.verify_ui_cdp_smoke import (
    CdpClient,
    CdpProtocolError,
    PageEventTracker,
    find_chrome_binary,
    pick_free_port,
    wait_for_cdp_target,
)
from web.bootstrap.launcher_observability import LAUNCHER_LOG_FILE
from web.bootstrap.launcher_paths import RUNTIME_SHUTDOWN_PATH, current_runtime_owner
from web.local_http import urlopen_local
from web.routes.workbench.navigation_metadata import VIEW_TITLES

_EXPECTED_CONTRACT_VERSION = 1
_BUNDLED_CHROME_REL_PATH = os.path.join("tools", "chrome109", "chrome.exe")
_BUNDLED_CHROME_REQUIRED_MAJOR = 109
_WORKBENCH_VIEWS = tuple(VIEW_TITLES.keys())
_RETIRED_PAGE_PATHS = ("/personnel/", "/equipment/", "/process/", "/scheduler/", "/system/backup")
_TTF_MAGIC = b"\x00\x01\x00\x00"
_HTML_CONTENT_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_HTML_PAYLOAD_PREFIXES = (b"<!doctype html", b"<html", b"<head", b"<body")


class _StaticAssetError(RuntimeError):
    """静态资源 HTTP 验收失败（统一触发退出码 6）。"""


@dataclass(frozen=True)
class RuntimeContractSnapshot:
    host: str
    port: int
    db_path: str
    pid: int
    instance_id: str
    owner: str
    shutdown_token: str
    shutdown_path: str


def _http_get_text(url: str, timeout: float = 2.5) -> str:
    req = urllib.request.Request(url, method="GET")
    with urlopen_local(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8")


def _http_get_bytes(url: str, timeout: float = 2.5) -> bytes:
    """GET 静态资源原始字节并核对 200、无重定向、非空、非 HTML 冒充及字体魔数。"""
    req = urllib.request.Request(url, method="GET")
    try:
        with urlopen_local(req, timeout=timeout) as resp:
            status = int(resp.status)
            final_url = resp.geturl()
            content_type = (resp.headers.get_content_type() or "").lower()
            payload = resp.read()
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        exc.close()
        raise _StaticAssetError(f"静态关键载荷不可访问：{url} -> HTTP {status}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise _StaticAssetError(f"静态关键载荷不可访问：{url}（{exc}）") from exc

    if status != 200:
        raise _StaticAssetError(f"静态关键载荷状态码异常：{url} -> {status}")
    if final_url != url:
        raise _StaticAssetError(f"静态关键载荷发生重定向：{url} -> {final_url}")
    if not payload:
        raise _StaticAssetError(f"静态关键载荷返回空内容：{url}")
    if content_type in _HTML_CONTENT_TYPES:
        raise _StaticAssetError(f"静态关键载荷返回了 HTML 响应类型（{content_type}）：{url}")
    head = payload.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if head.startswith(_HTML_PAYLOAD_PREFIXES):
        raise _StaticAssetError(f"静态关键载荷返回了 HTML 页面内容：{url}")
    if urllib.parse.urlsplit(url).path.lower().endswith(".ttf") and payload[:4] != _TTF_MAGIC:
        raise _StaticAssetError(f"字体静态关键载荷头部魔数不正确：{url}")
    return payload


def _http_get_page(url: str, timeout: float = 3.0) -> Tuple[int, str, str]:
    req = urllib.request.Request(url, method="GET")
    try:
        response = urlopen_local(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        response = exc
    with response:
        return int(response.code), response.read().decode("utf-8"), response.geturl()


class _PageMarkup(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.workbench_body = False
        self.root_count = 0
        self.boot_count = 0
        self.boot_parts: List[str] = []
        self.in_boot = False
        self.assets: List[Tuple[str, str]] = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "body" and "aps-workbench" in values.get("class", "").split():
            self.workbench_body = True
        if tag == "div" and values.get("id") == "root":
            self.root_count += 1
        if tag == "script" and values.get("id") == "workbench-boot":
            self.boot_count += 1
            self.in_boot = values.get("type") == "application/json" and not values.get("src")
        if tag == "script" and values.get("src"):
            self.assets.append(("script", values["src"]))
        if tag == "link" and values.get("rel") == "stylesheet" and values.get("href"):
            self.assets.append(("style", values["href"]))

    def handle_data(self, data):
        if self.in_boot:
            self.boot_parts.append(data)

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_boot = False


def _assert_workbench_page(
    base_url: str, path: str, view: str, static_closure: WorkbenchStaticClosure
) -> Tuple[str, ...]:
    status, body, final_url = _http_get_page(base_url + path)
    print(f"[validate] GET {path} -> {status}")
    target, origin = urllib.parse.urlsplit(final_url), urllib.parse.urlsplit(base_url)
    if (
        status != 200
        or (target.scheme, target.netloc) != (origin.scheme, origin.netloc)
        or target.path not in ("/workbench", "/workbench/trial")
    ):
        raise RuntimeError(f"工作台入口响应不正确：{path} -> {status} {final_url}")
    markup = _PageMarkup()
    markup.feed(body)
    markup.close()
    if not markup.workbench_body or markup.root_count != 1 or markup.boot_count != 1:
        raise RuntimeError(f"工作台 HTML 缺少唯一挂载节点或引导配置：{path}")
    try:
        boot = json.loads("".join(markup.boot_parts))
    except ValueError as exc:
        raise RuntimeError(f"工作台引导配置不是有效 JSON：{path}") from exc
    if (
        not isinstance(boot, dict)
        or boot.get("schema_version") != 1
        or boot.get("view") != view
        or not isinstance(boot.get("enabled_views"), list)
        or view not in boot["enabled_views"]
    ):
        raise RuntimeError(f"工作台引导配置与请求视图不一致：{path}")
    actual_assets: List[Tuple[str, str]] = []
    raw_urls: List[str] = []
    for kind, asset in markup.assets:
        parts = urllib.parse.urlsplit(asset)
        if parts.scheme or parts.netloc or not parts.path.startswith("/static/workbench/"):
            raise RuntimeError(f"工作台引用了非本机交付资源：{asset}")
        actual_assets.append((kind, parts.path))
        raw_urls.append(asset)
    if tuple(actual_assets) != static_closure.expected_page_assets:
        raise RuntimeError(
            f"工作台 HTML 静态资源清单或顺序不匹配：{path} "
            f"expected={static_closure.expected_page_assets} actual={tuple(actual_assets)}"
        )
    return tuple(raw_urls)


def _assert_workbench_dashboard_api(base_url: str, timeout: float = 5.0) -> None:
    """值班台数据区要真正读库：页面壳 200 不代表仓储查询可用（Win7 缺 JSON1 时壳正常、数据区读取失败）。"""
    path = "/api/workbench/v1/dashboard"
    url = base_url + path
    status, body, final_url = _http_get_page(url, timeout=timeout)
    if status != 200 or final_url != url:
        raise RuntimeError(f"值班台数据读取失败：GET {path} -> {status}，请核对响应状态和最终地址。")
    payload = json.loads(body)
    if not isinstance(payload, dict) or payload.get("ok") is not True or payload.get("schema_version") != 1:
        raise RuntimeError(f"值班台接口响应外壳不正确：{path}")
    data = payload.get("data")
    if not isinstance(data, dict) or "analysis_error" not in data or data["analysis_error"] is not None:
        raise RuntimeError(f"值班台分析没有正常读取：{path}")
    categories = data.get("categories")
    if not isinstance(categories, dict) or not set(_DASHBOARD_CATEGORIES).issubset(categories.keys()):
        raise RuntimeError(f"值班台分类计数不完整：{path}")
    print(f"[validate] GET {path} -> 200")


def _assert_retired_page(base_url: str, path: str) -> None:
    status, _body, final_url = _http_get_page(base_url + path)
    print(f"[validate] GET {path} -> {status} (expected 404)")
    if status != 404 or final_url != base_url + path:
        raise RuntimeError(f"已下线旧入口未返回 404：{path}")


def _normalize_db_path(path: str) -> str:
    if not path:
        return ""
    if not os.path.isabs(path):
        raise RuntimeError(f"运行时 DB 路径不是绝对路径：{path}")
    return os.path.normcase(os.path.abspath(path))


def _runtime_contract_paths(log_dir: str) -> Tuple[str, str, str, str]:
    return (
        os.path.join(log_dir, "aps_host.txt"),
        os.path.join(log_dir, "aps_port.txt"),
        os.path.join(log_dir, "aps_db_path.txt"),
        os.path.join(log_dir, "aps_runtime.json"),
    )


def _try_read_runtime_contract(log_dir: str) -> Tuple[Optional[RuntimeContractSnapshot], str]:
    host_file, port_file, db_file, json_file = _runtime_contract_paths(log_dir)
    if not all(os.path.lexists(path) for path in (host_file, port_file, db_file, json_file)):
        return None, ""

    try:
        text_host = read_fixed_text(host_file).strip()
        text_port = int(read_fixed_text(port_file).strip())
        text_db = _normalize_db_path(read_fixed_text(db_file).strip())
        raw_json = read_fixed_text(json_file)
        payload = json.loads(raw_json)
    except (OSError, ValueError, RuntimeError) as exc:
        return None, f"运行时契约文件尚未写完或解析失败：{exc}"

    if not text_host or text_port <= 0 or text_port > 65535 or not text_db:
        return None, "运行时文本契约文件字段不完整"
    if not isinstance(payload, dict):
        return None, "aps_runtime.json 不是 JSON 对象"

    contract_version = payload.get("contract_version")
    if type(contract_version) is not int or contract_version != _EXPECTED_CONTRACT_VERSION:
        raise RuntimeError(f"aps_runtime.json 契约版本不正确：{contract_version!r}")
    pid = payload.get("pid")
    if type(pid) is not int or pid <= 0:
        raise RuntimeError(f"aps_runtime.json pid 无效：{pid!r}")
    port = payload.get("port")
    if type(port) is not int or port <= 0 or port > 65535:
        raise RuntimeError(f"aps_runtime.json port 无效：{port!r}")
    host = str(payload.get("host") or "").strip()
    if not host:
        raise RuntimeError("aps_runtime.json host 为空")
    db_path = _normalize_db_path(str(payload.get("db_path") or "").strip())
    if not db_path:
        raise RuntimeError("aps_runtime.json db_path 为空")
    instance_id = str(payload.get("instance_id") or "").strip()
    if not instance_id:
        raise RuntimeError("aps_runtime.json instance_id 为空")
    owner = str(payload.get("owner") or "").strip()
    if not owner:
        raise RuntimeError("aps_runtime.json owner 为空")
    shutdown_token = str(payload.get("shutdown_token") or "").strip()
    if not shutdown_token:
        raise RuntimeError("aps_runtime.json shutdown_token 为空")
    shutdown_path = str(payload.get("shutdown_path") or RUNTIME_SHUTDOWN_PATH).strip() or RUNTIME_SHUTDOWN_PATH
    if not shutdown_path.startswith("/"):
        shutdown_path = "/" + shutdown_path

    if host != text_host or port != text_port or db_path != text_db:
        raise RuntimeError(
            "运行时文本契约与 aps_runtime.json 不一致："
            f"text=({text_host}:{text_port}, {text_db}) json=({host}:{port}, {db_path})"
        )

    return (
        RuntimeContractSnapshot(
            host=host,
            port=port,
            db_path=db_path,
            pid=pid,
            instance_id=instance_id,
            owner=owner,
            shutdown_token=shutdown_token,
            shutdown_path=shutdown_path,
        ),
        "",
    )


def _assert_process_running(p: subprocess.Popen, context: str) -> None:
    exit_code = p.poll()
    if exit_code is not None:
        raise RuntimeError(f"进程提前退出（exit_code={exit_code}），{context}")


def _preserve_startup_error(log_dir: str) -> None:
    """隔离目录清理前，只保留 launcher 记录的第一条启动错误，构建输出仅公开文件位置。"""
    try:
        lines = read_fixed_text(os.path.join(log_dir, LAUNCHER_LOG_FILE)).splitlines()
    except FileNotFoundError:
        return
    except (OSError, UnicodeError) as exc:
        print(f"[validate] 无法读取本次启动诊断：{exc}")
        return
    for line in lines:
        if " [ERROR] " in line:
            diagnostic_path = os.path.join(tempfile.gettempdir(), "aps-validate-startup-error.log")
            try:
                write_fixed_text(diagnostic_path, line + "\n", append=False)
            except OSError as exc:
                print(f"[validate] 无法保存本次启动诊断：{exc}")
            else:
                print(f"[validate] 本次启动首错已保存：{diagnostic_path}")
            break


def _wait_for_runtime_contract(log_dir: str, p: subprocess.Popen, timeout_s: float = 20.0) -> RuntimeContractSnapshot:
    t0 = time.monotonic()
    last_detail = ""
    while time.monotonic() - t0 < timeout_s:
        _assert_process_running(p, "未生成完整运行时契约文件（含 aps_runtime.json）。")
        contract, detail = _try_read_runtime_contract(log_dir)
        if contract is not None:
            return contract
        if detail:
            last_detail = detail
        time.sleep(0.15)
    suffix = f"（最后状态：{last_detail}）" if last_detail else ""
    raise TimeoutError("超时：未生成完整运行时契约文件（含 aps_runtime.json）。" + suffix)


def _wait_for_health(base_url: str, p: subprocess.Popen, timeout_s: float = 20.0) -> Dict[str, Any]:
    t0 = time.monotonic()
    last_detail = ""
    while True:
        _assert_process_running(p, f"服务健康检查未就绪：{base_url}/system/health")
        remaining = timeout_s - (time.monotonic() - t0)
        if remaining <= 0:
            break
        try:
            return _assert_health(base_url, timeout=min(3.0, remaining))
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, OSError) as exc:
            last_detail = str(exc)
        _assert_process_running(p, f"服务健康检查未就绪：{base_url}/system/health")
        remaining = timeout_s - (time.monotonic() - t0)
        if remaining <= 0:
            break
        time.sleep(min(0.15, remaining))
    suffix = f"（最后错误：{last_detail}）" if last_detail else ""
    raise TimeoutError(f"超时：健康检查未就绪：{base_url}/system/health" + suffix)


def _assert_health(base_url: str, timeout: float = 3.0) -> Dict[str, Any]:
    text = _http_get_text(base_url + "/system/health", timeout=timeout)
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise RuntimeError(f"健康检查响应不是 JSON 对象：{payload!r}")
    if payload.get("app") != "aps":
        raise RuntimeError(f"健康检查返回的 app 标识不正确：{payload!r}")
    if payload.get("status") != "ok":
        raise RuntimeError(f"健康检查状态不正确：{payload!r}")
    contract_version = payload.get("contract_version")
    if type(contract_version) is not int or contract_version != _EXPECTED_CONTRACT_VERSION:
        raise RuntimeError(f"健康检查契约版本不正确：{payload!r}")
    return payload


def _assert_runtime_identity(
    contract: RuntimeContractSnapshot,
    health: Dict[str, Any],
    *,
    expected_pid: int,
    expected_db_path: str,
    expected_owner: Optional[str] = None,
) -> None:
    if contract.db_path != expected_db_path:
        raise RuntimeError(f"运行时数据库偏离交付目录配置：expected={expected_db_path} actual={contract.db_path}")
    health_pid = health.get("pid")
    if type(health_pid) is not int or expected_pid != contract.pid or contract.pid != health_pid:
        raise RuntimeError(
            f"运行时进程 PID 身份不一致：spawned={expected_pid} contract={contract.pid} health={health_pid!r}"
        )
    health_instance_id = str(health.get("instance_id") or "").strip()
    if not health_instance_id or health_instance_id != contract.instance_id:
        raise RuntimeError(
            f"运行时 instance_id 不一致：contract={contract.instance_id!r} health={health_instance_id!r}"
        )
    health_db = _normalize_db_path(str(health.get("db_path") or "").strip())
    if health_db != contract.db_path:
        raise RuntimeError(f"健康检查 db_path 与契约不一致：contract={contract.db_path} health={health_db}")
    health_owner = str(health.get("owner") or "").strip()
    if not health_owner or health_owner.lower() != contract.owner.lower():
        raise RuntimeError(f"健康检查 owner 与契约不一致：contract={contract.owner!r} health={health_owner!r}")
    if expected_owner and contract.owner.lower() != expected_owner.lower():
        raise RuntimeError(f"运行时契约 owner 与当前用户不一致：expected={expected_owner!r} actual={contract.owner!r}")


def _assert_solver_bundled(exe_dir: str) -> None:
    """确认离线包带着能在 Win7 x64 上运行的计算内核：冻结态只在主程序同级的 tools/solver 下找它。

    读 PE 头的四项与 gatecheck 对同一编译配置的 ABI 门禁一致：x64、操作系统与子系统版本不高于 6.1（Win7）、控制台子系统。
    """
    path = Path(exe_dir).joinpath(*PORTABLE_SOLVER_REL_PATH.split("/"))
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"离线包缺少计算内核或为空文件：{PORTABLE_SOLVER_REL_PATH}")
    data = path.read_bytes()
    (pe_offset,) = struct.unpack_from("<I", data, 0x3C)
    if data[:2] != b"MZ" or data[pe_offset : pe_offset + 4] != b"PE\0\0":
        raise RuntimeError(f"计算内核不是 PE 可执行文件：{PORTABLE_SOLVER_REL_PATH}")
    (machine,) = struct.unpack_from("<H", data, pe_offset + 4)
    optional_header = pe_offset + 24
    os_major, os_minor = struct.unpack_from("<HH", data, optional_header + 40)
    subsystem_major, subsystem_minor = struct.unpack_from("<HH", data, optional_header + 48)
    (subsystem,) = struct.unpack_from("<H", data, optional_header + 68)
    problems = []
    if machine != 0x8664:
        problems.append(f"Machine=0x{machine:04x}，应为 0x8664（x64）")
    if (os_major, os_minor) > (6, 1):
        problems.append(f"操作系统版本 {os_major}.{os_minor} 高于 6.1（Win7）")
    if (subsystem_major, subsystem_minor) > (6, 1):
        problems.append(f"子系统版本 {subsystem_major}.{subsystem_minor} 高于 6.1（Win7）")
    if subsystem != 3:
        problems.append(f"Subsystem={subsystem}，应为 3（控制台）")
    if problems:
        raise RuntimeError(
            f"计算内核不能在 Win7 x64 上运行：{PORTABLE_SOLVER_REL_PATH}："
            + "；".join(problems)
            + "。请用 Win7 兼容 Go 1.27 工具链按 GOOS=windows GOARCH=amd64 重新运行 build_win7_onedir.bat。"
        )


def _assert_static_bundled(exe_dir: str, *, require_solver_pe: bool = True) -> WorkbenchStaticClosure:
    """确认离线包内含完整 static 静态闭包（manifest + 样式/脚本/许可 + CSS 引用字体等）与计算内核。"""
    try:
        closure = admit_workbench_static_assets(Path(exe_dir))
    except ValueError as exc:
        raise RuntimeError(f"离线包内 static 静态闭包校验失败：{exc}") from exc
    if require_solver_pe:
        _assert_solver_bundled(exe_dir)
    return closure


def _assert_runtime_db_path(db_path: str) -> None:
    if not os.path.exists(db_path):
        raise RuntimeError(f"运行时 DB 文件不存在：{db_path}")


def _build_isolated_env(shared_data_root: Optional[str] = None, *, source_mode: bool = False) -> Dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("APS_")}
    if shared_data_root is not None:
        env["APS_SHARED_DATA_ROOT"] = shared_data_root
    if source_mode:
        env["APS_ENV"] = "production"
        for key in ("APS_SOLVER_BIN", "APS_GO_WIN7_BIN"):
            value = os.environ.get(key)
            if value:
                env[key] = value
    return env


def _request_graceful_shutdown(contract: RuntimeContractSnapshot) -> Tuple[bool, str]:
    url = f"http://{contract.host}:{contract.port}{contract.shutdown_path}"
    req = urllib.request.Request(url, method="POST", data=b"")
    req.add_header("X-APS-Shutdown-Token", contract.shutdown_token)
    req.add_header("Content-Type", "application/json")
    try:
        with urlopen_local(req, timeout=3.0) as resp:
            status = int(resp.status)
            final_url = resp.geturl()
            if status != 202:
                return False, f"关停接口返回非预期状态码：{status}（预期 202）"
            if final_url != url:
                return False, f"关停接口发生重定向：{url} -> {final_url}"
            return True, ""
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        exc.close()
        return False, f"关停接口返回 HTTP {status}"
    except (urllib.error.URLError, OSError) as exc:
        return False, f"关停请求失败：{exc}"


def _resolve_chrome_binary(cwd: str, *, portable: bool, explicit: Optional[str] = None) -> Tuple[str, Optional[int]]:
    bundled = os.path.join(cwd, _BUNDLED_CHROME_REL_PATH)
    if portable:
        if not os.path.isfile(bundled):
            raise RuntimeError(f"便携包缺少内置 Chrome 109：{bundled}")
        return bundled, _BUNDLED_CHROME_REQUIRED_MAJOR
    if explicit:
        resolved = find_chrome_binary(explicit)
        if not resolved:
            raise RuntimeError(f"指定的浏览器可执行文件不存在：{explicit}")
        return resolved, None
    if os.path.isfile(bundled):
        return bundled, _BUNDLED_CHROME_REQUIRED_MAJOR
    resolved = find_chrome_binary()
    if resolved:
        return resolved, None
    raise RuntimeError("未找到可用的 Chrome/Chromium 浏览器，无法执行同实例浏览器联验。")


def _parse_browser_major_version(product: str) -> Optional[int]:
    match = re.search(r"/(\d+)\.", str(product or ""))
    return int(match.group(1)) if match else None


def _stop_chrome_process(chrome_proc: subprocess.Popen, client: Optional[CdpClient]) -> None:
    if client is not None:
        try:
            client.call("Browser.close", timeout=2.0)
        except (CdpProtocolError, OSError):
            pass
        client.close()
    if chrome_proc.poll() is None:
        try:
            chrome_proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            pass
    if chrome_proc.poll() is None:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(chrome_proc.pid), "/F", "/T"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            chrome_proc.terminate()
        try:
            chrome_proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            chrome_proc.kill()
            chrome_proc.wait(timeout=5.0)
    if chrome_proc.stderr is not None:
        chrome_proc.stderr.close()


def _drain_into_tracker(client: CdpClient, tracker: PageEventTracker, wait_seconds: float) -> None:
    client.drain_events(wait_seconds)
    if not client.events:
        return
    now = time.monotonic()
    for event in client.events:
        tracker.consume(event, now=now)
    client.events.clear()


_CDP_READY_PROBE_JS = """
(() => {
  const root = document.getElementById('root');
  const boot = root ? (root.getAttribute('data-workbench-boot') || '') : '';
  return {
    readyState: document.readyState,
    boot,
    busy: document.querySelectorAll('[aria-busy="true"]').length,
    preview: root ? (root.innerText || '').trim().slice(0, 120) : '',
  };
})()
"""

_CDP_FINAL_SNAPSHOT_JS = """
(async () => {
  if (document.fonts && document.fonts.ready) {
    await document.fonts.ready;
  }
  const root = document.getElementById('root');
  const boot = root ? (root.getAttribute('data-workbench-boot') || '') : '';
  const busy = document.querySelectorAll('[aria-busy="true"]').length;
  const alerts = Array.from(document.querySelectorAll('[role="alert"]'))
    .map((el) => (el.textContent || '').trim())
    .filter(Boolean);
  const isVisibleBox = (el) => {
    if (!el) return false;
    const rect = el.getBoundingClientRect();
    const style = getComputedStyle(el);
    return rect.width > 0
      && rect.height > 0
      && style.visibility === 'visible'
      && Number(style.opacity) > 0;
  };
  const panel = document.getElementById('wb-view-panel');
  let ancestorsVisible = Boolean(panel);
  for (let cur = panel; cur && cur !== document.documentElement; cur = cur.parentElement) {
    const style = getComputedStyle(cur);
    if (style.visibility !== 'visible' || !(Number(style.opacity) > 0)) {
      ancestorsVisible = false;
      break;
    }
  }
  const panelVisible = ancestorsVisible && isVisibleBox(panel);
  const childVisible = panelVisible && Array.from(panel.children).some((el) => isVisibleBox(el));
  const text = panel ? panel.innerText.trim() : '';
  return {
    readyState: document.readyState,
    boot,
    busy,
    alerts,
    hasPanel: Boolean(panel),
    panelVisible,
    childVisible,
    textLen: text.length,
    preview: text.slice(0, 120),
  };
})()
"""


def _wait_for_stable_panel_snapshot(
    client: CdpClient,
    tracker: PageEventTracker,
    app_proc: subprocess.Popen,
    *,
    timeout_s: float = 15.0,
    quiet_s: float = 0.3,
) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    ready_since: Optional[float] = None
    last_snapshot: Optional[Dict[str, Any]] = None
    while time.monotonic() < deadline:
        _assert_process_running(app_proc, "浏览器联验期间 APS 主进程意外退出。")
        _drain_into_tracker(client, tracker, min(0.1, max(0.0, deadline - time.monotonic())))
        if not tracker.navigated or tracker.in_flight:
            ready_since = None
            continue
        probe = client.eval_js(_CDP_READY_PROBE_JS)
        _drain_into_tracker(client, tracker, 0.0)
        if not isinstance(probe, dict):
            ready_since = None
            continue
        if probe.get("boot") == "failed":
            raise RuntimeError(f"浏览器工作台挂载失败（data-workbench-boot=failed）：{probe.get('preview')!r}")
        if (
            probe.get("readyState") != "complete"
            or probe.get("boot") != "ready"
            or probe.get("busy") != 0
            or tracker.in_flight
        ):
            ready_since = None
            continue
        now = time.monotonic()
        if ready_since is None:
            ready_since = now
        if now - max(tracker.last_activity_at, ready_since) < quiet_s:
            continue

        activity_before = tracker.last_activity_at
        request_count_before = len(tracker.requests)
        state = client.eval_js(_CDP_FINAL_SNAPSHOT_JS)
        _drain_into_tracker(client, tracker, 0.0)
        if (
            tracker.in_flight
            or tracker.last_activity_at != activity_before
            or len(tracker.requests) != request_count_before
        ):
            ready_since = None
            continue
        if not isinstance(state, dict):
            ready_since = None
            continue
        if state.get("boot") == "failed":
            raise RuntimeError(f"浏览器工作台挂载失败（data-workbench-boot=failed）：{state.get('preview')!r}")
        if state.get("readyState") != "complete" or state.get("boot") != "ready" or state.get("busy") != 0:
            ready_since = None
            continue
        last_snapshot = state
        if state.get("panelVisible") and state.get("childVisible") and int(state.get("textLen") or 0) > 0:
            return state
    detail = ""
    if last_snapshot is not None:
        detail = (
            f"（最后快照：hasPanel={last_snapshot.get('hasPanel')} "
            f"panelVisible={last_snapshot.get('panelVisible')} "
            f"childVisible={last_snapshot.get('childVisible')} "
            f"textLen={last_snapshot.get('textLen')}）"
        )
    raise RuntimeError("浏览器在 15 秒内未达到网络静默且 #wb-view-panel 真实可见非空状态。" + detail)


def _verify_chrome_cdp(
    base_url: str,
    chrome_path: str,
    *,
    required_major: Optional[int],
    app_proc: subprocess.Popen,
) -> None:
    debug_port = pick_free_port()
    # Keep a space + non-ASCII path segment so Windows path quoting is exercised on every build validation.
    profile_dir = tempfile.mkdtemp(prefix="aps chrome 排产 ")
    try:
        cmd = [
            chrome_path,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-default-apps",
            "--disable-background-networking",
            "--disable-extensions",
            f"--remote-debugging-port={debug_port}",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={profile_dir}",
        ]
        if os.name != "nt":
            cmd.extend(["--no-sandbox", "--disable-dev-shm-usage"])
        cmd.append("about:blank")

        chrome_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        client: Optional[CdpClient] = None
        try:
            ws_url = wait_for_cdp_target(debug_port, chrome_proc, timeout=15.0)
            client = CdpClient(ws_url, timeout=15.0)
            version_info = client.call("Browser.getVersion", timeout=5.0)
            product = str(version_info.get("product") or "")
            major = _parse_browser_major_version(product)
            if required_major is not None and major != required_major:
                raise RuntimeError(f"内置 Chrome 主版本不符合要求：expected={required_major} actual={product!r}")

            client.call("Page.enable")
            client.call("Runtime.enable")
            client.call("Network.enable")
            client.events.clear()
            nav = client.call("Page.navigate", {"url": base_url + "/workbench"})
            if nav.get("errorText"):
                raise RuntimeError(f"浏览器导航失败：{nav['errorText']}")
            tracker = PageEventTracker(
                frame_id=str(nav.get("frameId") or ""),
                loader_id=str(nav.get("loaderId") or ""),
                started_at=time.monotonic(),
            )
            _drain_into_tracker(client, tracker, 0.0)
            snapshot = _wait_for_stable_panel_snapshot(client, tracker, app_proc)

            if tracker.http_errors:
                raise RuntimeError(
                    "浏览器联验出现 HTTP >=400 响应："
                    + "; ".join(f"{item.status} {item.url}" for item in tracker.http_errors)
                )
            if tracker.failed_requests:
                raise RuntimeError("浏览器联验出现资源加载失败：" + "; ".join(tracker.failed_requests))
            if tracker.external_urls:
                raise RuntimeError("浏览器联验出现外部网络请求：" + "; ".join(tracker.external_urls))
            if tracker.page_errors:
                raise RuntimeError("浏览器联验出现未捕获脚本异常：" + "; ".join(tracker.page_errors))
            if tracker.console_errors:
                raise RuntimeError("浏览器联验出现控制台错误：" + "; ".join(tracker.console_errors))
            if snapshot.get("alerts"):
                raise RuntimeError("浏览器联验主页面出现错误提示：" + "; ".join(snapshot["alerts"]))

            print(
                f"[validate] CDP browser -> product={product} boot=ready "
                f"panel_chars={snapshot['textLen']} requests={len(tracker.requests)}"
            )
        finally:
            _stop_chrome_process(chrome_proc, client)
    finally:
        for attempt in range(3):
            if not os.path.lexists(profile_dir):
                break
            try:
                shutil.rmtree(profile_dir)
                break
            except OSError:
                if attempt == 2:
                    print(f"[validate] 警告：浏览器临时目录清理失败：{profile_dir}")
                else:
                    time.sleep(0.5)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", help='目标程序路径（如 "dist\\排产系统\\排产系统.exe" 或源码副本 app.py）')
    parser.add_argument("--chrome", default=None, help="非便携模式下可选的 Chrome/Chromium 可执行文件路径")
    args = parser.parse_args(argv)

    exe_path = os.path.abspath(args.target)
    if not os.path.exists(exe_path):
        print(f"[validate] exe 不存在：{exe_path}")
        return 2

    is_source_script = exe_path.lower().endswith(".py")
    print(f"[validate] 启动：{exe_path}")
    cwd = os.path.dirname(exe_path)
    portable = is_portable_runtime(cwd)
    portable_user_data = os.path.abspath(os.path.join(cwd, "user-data"))
    if portable and os.path.lexists(portable_user_data):
        print(f"[validate] 验收失败：便携目录已存在 user-data，拒绝覆盖或清理既有数据：{portable_user_data}")
        return 5

    completed_checks: List[str] = []
    try:
        static_closure = _assert_static_bundled(cwd, require_solver_pe=not is_source_script)
    except Exception as e:
        print(f"[validate] 验收失败：{e}")
        return 7
    completed_checks.append("完整静态闭包")
    if not is_source_script:
        completed_checks.append("计算内核 Win7 PE")

    explicit_chrome = args.chrome or os.environ.get("APS_CHROME_PATH")
    try:
        chrome_path, required_chrome_major = _resolve_chrome_binary(cwd, portable=portable, explicit=explicit_chrome)
    except Exception as e:
        print(f"[validate] 验收失败：{e}")
        return 7

    temp_shared_dir: Optional[str] = None
    p: Optional[subprocess.Popen] = None
    contract: Optional[RuntimeContractSnapshot] = None
    checks_passed = False
    shutdown_passed = False
    failure_exit_code = 5
    exit_code = 5
    data_root = portable_user_data
    log_dir = os.path.join(data_root, "logs")
    try:
        if portable:
            child_env = _build_isolated_env(source_mode=is_source_script)
        else:
            temp_shared_dir = os.path.abspath(tempfile.mkdtemp(prefix="aps-validate-dist-"))
            data_root = temp_shared_dir
            child_env = _build_isolated_env(data_root, source_mode=is_source_script)

        log_dir = os.path.join(data_root, "logs")
        expected_db_path = _normalize_db_path(os.path.join(data_root, "db", "aps.db"))
        cmd = [sys.executable, exe_path] if is_source_script else [exe_path]

        p = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=child_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )

        contract = _wait_for_runtime_contract(log_dir, p, timeout_s=20.0)
        _assert_runtime_db_path(contract.db_path)

        base = f"http://{contract.host}:{contract.port}"
        health = _wait_for_health(base, p, timeout_s=20.0)
        _assert_runtime_identity(
            contract,
            health,
            expected_pid=p.pid,
            expected_db_path=expected_db_path,
            expected_owner=current_runtime_owner(),
        )
        _assert_process_running(p, "健康检查通过后进程已退出。")
        completed_checks.extend(["冷启动", "完整运行时身份契约"])
        print(f"[validate] runtime -> {contract.host}:{contract.port} pid={contract.pid} db={contract.db_path}")
        print(
            "[validate] health -> "
            f"app={health.get('app')} status={health.get('status')} "
            f"contract={health.get('contract_version')} instance_id={contract.instance_id}"
        )

        referenced_urls: List[str] = []
        referenced_urls.extend(_assert_workbench_page(base, "/", "dashboard", static_closure))
        referenced_urls.extend(_assert_workbench_page(base, "/workbench", "dashboard", static_closure))
        _assert_workbench_dashboard_api(base, timeout=5.0)
        completed_checks.append("值班台数据读取")
        for view in _WORKBENCH_VIEWS:
            referenced_urls.extend(_assert_workbench_page(base, "/workbench?view=" + view, view, static_closure))
        referenced_urls.extend(_assert_workbench_page(base, "/workbench/trial", "trial", static_closure))
        completed_checks.append(f"{len(_WORKBENCH_VIEWS)} 视图+试调 HTML")
        for path in _RETIRED_PAGE_PATHS:
            _assert_retired_page(base, path)
        completed_checks.append("旧入口退役")

        unique_asset_urls = list(dict.fromkeys([*referenced_urls, *static_closure.css_asset_urls]))
        for static_url in unique_asset_urls:
            payload = _http_get_bytes(base + static_url, timeout=3.0)
            print(f"[validate] GET {static_url} -> 200 ({len(payload)} bytes)")
        completed_checks.append("静态资源 HTTP 核验")

        _verify_chrome_cdp(base, chrome_path, required_major=required_chrome_major, app_proc=p)
        _assert_process_running(p, "同实例浏览器联验通过后进程已退出。")
        completed_checks.append("同实例 Chrome CDP 联验")
        checks_passed = True
    except _StaticAssetError as e:
        print(f"[validate] 验收失败：{e}")
        failure_exit_code = 6
    except Exception as e:
        print(f"[validate] 验收失败：{e}")
        if p is not None and p.poll() is not None:
            _preserve_startup_error(log_dir)
        failure_exit_code = 5
    finally:
        child_alive = False
        cleanup_failed = False
        if p is not None:
            if p.poll() is not None:
                if checks_passed:
                    print(f"[validate] 验收失败：请求有序关停前子进程已自行退出（exit_code={p.returncode}）。")
            elif contract is not None:
                shutdown_ok, shutdown_detail = _request_graceful_shutdown(contract)
                if shutdown_ok:
                    try:
                        rc = p.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        if checks_passed:
                            print("[validate] 验收失败：关停接口已返回 202，但子进程在 8 秒内未退出。")
                    else:
                        if rc == 0:
                            shutdown_passed = True
                        elif checks_passed:
                            print(
                                f"[validate] 验收失败：关停接口已返回 202，但子进程以非零退出码结束（exit_code={rc}）。"
                            )
                elif checks_passed:
                    print(f"[validate] 验收失败：有序关停失败（{shutdown_detail}）。")

            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=5)
                except Exception as e:
                    print(f"[validate] 警告：terminate 失败：{e}")
                    try:
                        p.kill()
                        p.wait(timeout=5)
                    except Exception as kill_e:
                        print(f"[validate] 警告：kill 失败：{kill_e}")
            child_alive = p.poll() is None
            if child_alive:
                print(f"[validate] 验收失败：子进程未能终止（pid={p.pid}），保留隔离数据目录：{data_root}")

        if not child_alive:
            cleanup_target: Optional[str] = None
            cleanup_label = ""
            if portable and os.path.lexists(portable_user_data):
                cleanup_target = portable_user_data
                cleanup_label = "便携目录 user-data"
            elif not portable and temp_shared_dir is not None and os.path.lexists(temp_shared_dir):
                cleanup_target = temp_shared_dir
                cleanup_label = "临时隔离目录"
            if cleanup_target is not None:
                try:
                    shutil.rmtree(cleanup_target)
                except Exception as cleanup_e:
                    cleanup_failed = True
                    if checks_passed and shutdown_passed:
                        print(f"[validate] 验收失败：{cleanup_label}清理失败：{cleanup_e}")
                    else:
                        print(f"[validate] 警告：{cleanup_label}清理失败：{cleanup_e}")

        exit_code = (
            0 if (checks_passed and shutdown_passed and not child_alive and not cleanup_failed) else failure_exit_code
        )
    if exit_code == 0:
        completed_checks.append("正常关停清理")
        summary = "、".join(completed_checks)
        note = "（源码态未执行冻结计算内核 PE 检查）" if is_source_script else ""
        print(f"[validate] 验收通过：{summary}均正常。{note}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
