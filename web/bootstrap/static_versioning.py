from __future__ import annotations

import os
from typing import Any, Callable, Dict

from flask import Flask
from flask import url_for as flask_url_for

EXT_KEY_TEMPLATE_URL_FOR = "aps.template_url_for"


def _normalize_filename(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip().replace("\\", "/")
    while text.startswith("/"):
        text = text[1:]
    return text


def _warn_once(app: Flask, code: str, message: str) -> None:
    seen_key = "aps.static_versioning.warnings"
    seen = app.extensions.setdefault(seen_key, set())
    if code in seen:
        return
    seen.add(code)
    app.logger.warning(message)


def build_versioned_url_for(app: Flask, static_dir: str) -> Callable[..., str]:
    fixed_version = os.environ.get("APS_STATIC_VERSION", "").strip()

    def _mtime_version(filename: Any) -> str:
        rel = _normalize_filename(filename)
        if not rel:
            return ""
        file_path = os.path.join(static_dir, rel.replace("/", os.sep))
        cache_key = f"static|{rel}"
        try:
            mtime = int(os.path.getmtime(file_path))
        except OSError as exc:
            _warn_once(app, f"mtime:{cache_key}", f"静态资源版本号读取失败，已使用原始 URL：{rel}（{exc}）")
            return ""
        return str(mtime)

    def _versioned_url_for(endpoint: str, **values: Any) -> str:
        if endpoint == "static" and "v" not in values:
            version = fixed_version or _mtime_version(values.get("filename"))
            if version:
                values["v"] = version
        return flask_url_for(endpoint, **values)

    return _versioned_url_for


def install_versioned_url_for(app: Flask, static_dir: str) -> None:
    versioned_url_for = build_versioned_url_for(app, static_dir)
    app.extensions[EXT_KEY_TEMPLATE_URL_FOR] = versioned_url_for

    @app.context_processor
    def _inject_url_for() -> Dict[str, Callable[..., str]]:
        return {"url_for": versioned_url_for}

    app.jinja_env.globals["url_for"] = versioned_url_for
