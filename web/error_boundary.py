from __future__ import annotations

import html
from datetime import datetime
from typing import Optional

from flask import current_app, render_template, request


def wants_json_error_response() -> bool:
    if request.path.startswith("/api/"):
        return True
    best = request.accept_mimetypes.best
    if best and "json" in best:
        return True
    if request.is_json:
        return True
    return False


def render_minimal_error_page(
    *,
    title: str,
    message: str,
    field_label: Optional[str] = None,
) -> str:
    title_text = html.escape(str(title or "发生错误"))
    message_text = html.escape(str(message or "系统出错，这次操作没有完成。请刷新重试；仍不行请联系维护人员。"))
    # 发生时刻与日志时间戳同格式，供用户去运行日志页按时间对位定位条目
    occurred_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    extra_html = (
        f"<p><strong>需要检查的项：</strong>{html.escape(str(field_label))}</p>"
        if field_label
        else ""
    )
    return (
        "<!doctype html>"
        "<html lang=\"zh-CN\">"
        "<head>"
        "<meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{title_text}</title>"
        "<style>"
        "body{margin:0;font-family:'Segoe UI',sans-serif;background:#f5f1ea;color:#1f2933;}"
        ".shell{max-width:640px;margin:64px auto;padding:32px;background:#fff;border:1px solid #d9cbb8;"
        "border-radius:18px;box-shadow:0 20px 40px rgba(15,23,42,.08);}"
        "h1{margin:0 0 12px;font-size:28px;}.message,.hint{margin:12px 0;line-height:1.6;}"
        "pre{margin:16px 0 0;padding:16px;border-radius:12px;background:#f8fafc;overflow:auto;white-space:pre-wrap;}"
        "</style>"
        "</head>"
        "<body>"
        "<main class=\"shell\">"
        f"<h1>{title_text}</h1>"
        f"<p class=\"message\"><strong>提示：</strong>{message_text}</p>"
        f"{extra_html}"
        f"<p class=\"hint\"><strong>发生时刻：</strong>{occurred_at}</p>"
        # 本页只在 render_template 抛错后输出，不依赖 Flask 的模板与路由构建，系统管理页的入口只写裸路径文本
        "<p class=\"hint\">可打开 /workbench?view=system 的「系统管理」页，按上面的发生时刻查找报错详情；"
        "如果问题反复出现，请联系维护人员。</p>"
        "</main>"
        "</body>"
        "</html>"
    )


def render_error_template(
    *,
    title: str,
    message: str,
    field_label: Optional[str] = None,
) -> str:
    context = {
        "title": title,
        "message": message,
        "field_label": field_label,
        # 与日志时间戳同格式，供用户带着时刻去运行日志页对位条目
        "occurred_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        return render_template("error.html", **context)
    except Exception as exc:
        current_app.logger.error("错误页渲染失败，已回退最小错误页：%s", exc)
        return render_minimal_error_page(
            title=title,
            message=message,
            field_label=field_label,
        )
