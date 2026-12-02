"""启动器依赖的运行时接口：健康探针与本机关停，端点名保持 system.health / system.runtime_shutdown。"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone

from flask import Blueprint, current_app, request

from web.runtime_host import (
    is_local_shutdown_peer,
    request_shutdown,
    resolve_bound_host,
    runtime_identity,
)

bp = Blueprint("system", __name__)

_APP_ID = "aps"
_CONTRACT_VERSION = 1


@bp.get("/system/health")
def health():
    payload = {
        "app": _APP_ID,
        "status": "ok",
        "contract_version": _CONTRACT_VERSION,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    payload.update(runtime_identity(current_app))
    return current_app.response_class(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
        mimetype="application/json",
    )


@bp.post("/system/runtime/shutdown")
def runtime_shutdown():
    bound_host = resolve_bound_host(request.environ)
    expected_token = str(current_app.config.get("APS_RUNTIME_SHUTDOWN_TOKEN") or "").strip()
    provided_token = str(request.headers.get("X-APS-Shutdown-Token") or "").strip()
    if (
        not is_local_shutdown_peer(request.remote_addr, bound_host=bound_host)
        or not expected_token
        or not provided_token
        or not secrets.compare_digest(expected_token, provided_token)
    ):
        payload = {"app": _APP_ID, "status": "forbidden"}
        return current_app.response_class(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
            status=403,
            mimetype="application/json",
        )

    if not request_shutdown(current_app, logger=current_app.logger):
        payload = {"app": _APP_ID, "status": "shutdown_unavailable"}
        return current_app.response_class(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
            status=503,
            mimetype="application/json",
        )

    payload = {"app": _APP_ID, "status": "shutting_down"}
    return current_app.response_class(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
        status=202,
        mimetype="application/json",
    )
