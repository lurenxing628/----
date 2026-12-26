"""HTML host and first read-only endpoint for the migrated workbench."""

from __future__ import annotations

import uuid
from typing import Optional, Tuple

from flask import Blueprint, current_app, g, get_flashed_messages, redirect, render_template, request, url_for

from core.services.workbench import messages
from core.shared.refs import is_ref
from web.api_responses import encode_json_bytes, failure_payload, json_response, query_success

from .assets import WorkbenchAssetsUnavailable, read_asset_manifest
from .navigation_metadata import NAVIGATION_RULES, VIEW_ALIASES, VIEW_TITLES, navigation_groups
from .read_context import current_snapshot_time, unbound_snapshot

bp = Blueprint("workbench", __name__)
# 恢复维护页里「查看这条结果」「导出维护诊断」用的查询条件；维护结束、软件重启后这些链接会落到普通入口。
_MAINTENANCE_QUERY_KEYS = frozenset(("reference", "kind", "download"))
_ALLOWED_QUERY_KEYS = frozenset(("view", "plan_ref"))


def normalize_read_failure(response):
    if not request.path.startswith("/api/workbench/v1/"):
        return response
    if response.headers.get("Cache-Control") != "no-store":
        response.headers["Cache-Control"] = "no-store"
    if response.status_code < 400:
        return response
    payload = response.get_json(silent=True) if response.is_json else None
    if isinstance(payload, dict) and payload.get("ok") is False:
        return response
    request_ref = uuid.uuid4().hex
    if response.status_code == 503:
        code = "service_unavailable"
        message = "系统暂时不能用，可能正在维护，这次操作没有执行。请稍后重试。"
    else:
        code = "request_failed"
        message = messages.FAILURE
    current_app.logger.warning("工作台请求被中止 status=%s request_ref=%s", response.status_code, request_ref)
    response.set_data(
        encode_json_bytes(
            failure_payload(
                code,
                message,
                response.status_code,
                request_ref=request_ref,
            )
        )
    )
    response.content_type = "application/json; charset=utf-8"
    return response


@bp.record_once
def _register_api_response_boundary(state):
    # App-level registration also covers routing 404/405 before a blueprint matches.
    state.app.after_request(normalize_read_failure)


def _unavailable(message: str, status: int):
    # 404 是“这个地址没有对应页面”，标题直说页面不存在；其余情况才是工作台暂时打不开。
    title = "页面不存在" if status == 404 else "工作台暂不可用"
    response = current_app.make_response(
        (render_template("workbench/unavailable.html", message=message, title=title), status)
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def _initial_plan_ref(view: str, args) -> Tuple[Optional[str], Optional[str]]:
    keys = set(args)
    if keys & _MAINTENANCE_QUERY_KEYS and not (keys - _MAINTENANCE_QUERY_KEYS - {"view"}):
        return None, "维护已结束，这个入口只在维护期间有效。请从侧栏进入「系统管理」查看维护记录。"
    if keys - _ALLOWED_QUERY_KEYS:
        return None, "页面地址里有不支持的条件，请从侧栏重新进入。"
    for key in keys:
        if len(args.getlist(key)) != 1:
            return None, "页面地址里的条件有重复项或格式不对，请从侧栏重新进入。"
    if "view" in args and args["view"] != view:
        return None, "页面地址里的定位信息不属于当前页面，请从侧栏重新进入。"
    if "plan_ref" not in args:
        return None, None
    plan_ref = args["plan_ref"]
    if view != "gantt" or not is_ref(plan_ref):
        return None, "页面地址里的定位信息无效，请从侧栏重新进入。"
    return plan_ref, None


def _host(view: str):
    if view not in VIEW_TITLES:
        return _unavailable("这个页面不存在，页面没有打开。请点「打开工作台」从侧栏进入。", 404)
    initial_plan_ref, error = _initial_plan_ref(view, request.args)
    if error is not None:
        return _unavailable(error, 400)
    try:
        manifest = read_asset_manifest(current_app.static_folder)
    except WorkbenchAssetsUnavailable as exc:
        current_app.logger.error("工作台入口资源不可用：%s", exc, exc_info=True)
        return _unavailable(str(exc), 503)
    config = {
        "schema_version": 1,
        "view": view,
        "initial_plan_ref": initial_plan_ref,
        "messages": [
            {"category": str(category), "message": str(message)}
            for category, message in get_flashed_messages(with_categories=True)
        ],
        "titles": VIEW_TITLES,
        "enabled_views": list(VIEW_TITLES),
        "entry_url": url_for("workbench.index"),
        "trial_url": url_for("workbench.trial"),
        "nav_groups": navigation_groups(),
        "view_aliases": dict(VIEW_ALIASES),
        "navigation_rules": NAVIGATION_RULES,
        "help_url": url_for("scheduler.config_manual_page"),
        "overview_url": url_for("workbench.system_overview"),
        "instance_label": current_app.config.get("WORKBENCH_INSTANCE_LABEL", ""),
    }
    response = current_app.make_response(render_template("workbench/index.html", assets=manifest, boot=config))
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/")
def root():
    """启动器打开的站点根地址：直接进入工作台首页。"""
    return redirect(url_for("workbench.index"))


@bp.get("/workbench")
def index():
    return _host(request.args.get("view", "dashboard"))


@bp.get("/workbench/trial")
def trial():
    return _host("trial")


@bp.get("/api/workbench/v1/system/overview")
def system_overview():
    request_ref, as_of = uuid.uuid4().hex, current_snapshot_time()
    try:
        from core.infrastructure.transaction import TransactionManager
        from core.services.system.workbench_overview import build_system_overview

        with TransactionManager(g.db).transaction():
            data = build_system_overview(
                g.db,
                db_path=current_app.config["DATABASE_PATH"],
                backup_dir=current_app.config["BACKUP_DIR"],
                log_dir=current_app.config["LOG_DIR"],
                backup_keep_days_default=current_app.config["BACKUP_KEEP_DAYS"],
            )
    except Exception:
        current_app.logger.exception("工作台系统概况读取失败 request_ref=%s", request_ref)
        return json_response(
            {
                "ok": False,
                "committed": False,
                "error": {
                    "code": "system_read_failed",
                    "message": "系统概况没有读出来，页面数据没有变化。请刷新重试；仍不行请联系维护人员，并告知下方编号。",
                    "fields": [],
                    "retryable": True,
                    "request_ref": request_ref,
                },
            },
            status=500,
        )
    # 概况是一次性的本机检查，没有可回绑的读取快照。
    return query_success(data, unbound_snapshot(as_of))
