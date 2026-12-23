"""HTML host and first read-only endpoint for the migrated workbench."""

from __future__ import annotations

import uuid

from flask import Blueprint, current_app, g, get_flashed_messages, redirect, render_template, request, url_for

from core.services.workbench import messages
from web.api_responses import encode_json_bytes, failure_payload, json_response, query_success

from .assets import WorkbenchAssetsUnavailable, read_asset_manifest
from .navigation_boot import WorkbenchNavigationInvalid, read_navigation
from .navigation_metadata import NAVIGATION_RULES, VIEW_ALIASES, VIEW_TITLES, navigation_groups
from .read_context import current_snapshot_time, unbound_snapshot

bp = Blueprint("workbench", __name__)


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
    unavailable = response.status_code == 503
    current_app.logger.warning("工作台请求被中止 status=%s request_ref=%s", response.status_code, request_ref)
    response.set_data(
        encode_json_bytes(
            failure_payload(
                "service_unavailable" if unavailable else "request_failed",
                "系统暂时不能用，可能正在维护，这次操作没有执行。请稍后重试。" if unavailable else messages.FAILURE,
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


def _host(view: str):
    if view not in VIEW_TITLES:
        return _unavailable("这个页面不存在，页面没有打开。请点「打开工作台」从侧栏进入。", 404)
    try:
        navigation = read_navigation(view, request.args)
    except WorkbenchNavigationInvalid as exc:
        return _unavailable(str(exc), 400)
    try:
        manifest = read_asset_manifest(current_app.static_folder)
    except WorkbenchAssetsUnavailable as exc:
        current_app.logger.error("工作台入口资源不可用：%s", exc, exc_info=True)
        return _unavailable(str(exc), 503)
    config = {
        "schema_version": 1,
        "view": view,
        "navigation": navigation,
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
