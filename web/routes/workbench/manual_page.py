"""系统使用说明页：工作台顶栏「帮助」打开的 ``/scheduler/config/manual`` 帮助页与原文下载。

端点名为 ``scheduler.config_manual_page`` / ``scheduler.config_manual_download``，工作台引导配置的
``help_url`` 由此生成；本模块自带同名蓝图，由应用工厂直接注册。

2026-09-21 “本页说明”通道改为按工作台视图 id 工作：顶栏「帮助」带 ``page=<视图 id>`` 和
``src=<返回地址>`` 打开本页时，先按 ``VIEW_MANUALS`` 登记的标题在说明书原文里截取对应
章节（标题到下一个同级或更高级标题之间的正文），并给出整本说明书的锚点链接；``page`` 没登记或
章节读不到时退化为整本说明书并用页面提示说明，不报错。
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from flask import Blueprint, current_app, flash, redirect, render_template, request, send_file, url_for

from core.services.workbench.messages import BEIJING
from web.manual_src_security import normalize_manual_src_context

from .manual_markdown import manual_blocks, manual_outline
from .navigation_metadata import VIEW_TITLES

bp = Blueprint("scheduler", __name__)

_VIEW_MANUAL_SPECS: Dict[str, Tuple[str, str, Tuple[str, ...]]] = {
    "dashboard": (
        "值班台怎么看",
        "先看 7 张卡和「需要关注」清单，再决定去哪个页面处理。",
        ("batches", "run", "analysis"),
    ),
    "process": (
        "5. 数据准备：排产前必须做的事",
        "按产能链维护工艺、物料、工种、设备、人员、供应商和工作日历，排产前先把这些资料补齐。",
        ("basedata", "batches"),
    ),
    "basedata": (
        "5.8 资料总览",
        "一页看完所有基础资料的待维护项，点「维护」直接跳到对应资料。",
        ("process", "batches"),
    ),
    "batches": (
        "6.1 批次管理",
        "新增、导入、筛选批次，进批次详情补设备、人员、工时和外协周期。",
        ("process", "run"),
    ),
    "run": (
        "6.2 执行排产",
        "选批次和日期、做排产检查、生成候选方案，再在候选方案页采用为正式计划。",
        ("batches", "analysis", "trial"),
    ),
    "analysis": (
        "6.3 选择排产方案",
        "回看运行与正式采用的保存结果、业务走势和同条件对照，再选择方案核对安排、交付风险并明确采用。",
        ("gantt", "delay", "trial"),
    ),
    "gantt": (
        "6.4 计划甘特",
        "按设备、人员或批次看计划安排，点任务看详情、前后序和初始计划对照。",
        ("analysis", "delay", "field"),
    ),
    "delay": (
        "6.5 交付风险",
        "按批次看预计超期、未排工序，再看资源负荷和资源班表。",
        ("analysis", "gantt", "run"),
    ),
    "trial": (
        "6.6 试调排产方案",
        "从正式计划或候选方案新增草稿，逐道调整设备、人员、开工时间，保存后再采用。",
        ("analysis", "run", "gantt"),
    ),
    "field": (
        "9.1 现场记录",
        "按工序登记本次报工、补齐、更正或撤销，也能用报工文件整批导入导出。",
        ("fieldgantt", "reports", "gantt"),
    ),
    "fieldgantt": (
        "9.2 现场实际甘特",
        "按设备、人员或批次看实际报工的时间分布，和计划对照。",
        ("field", "gantt", "reports"),
    ),
    "outsourcing": (
        "9.3 外协收发",
        "登记外协发出和按件分批回厂，到货时可同步生成每道外协工序的完工报工。",
        ("field", "fieldgantt", "dashboard"),
    ),
    "reports": (
        "10.1 报表中心",
        "按计划完工日期范围看工序完成情况、报工记录、设备和人员工时、数据完整性，可导出。",
        ("review", "calib", "field"),
    ),
    "review": (
        "10.2 执行复盘",
        "看计划与实际累计完工、整道完工偏差和实际资源工时的图表。",
        ("reports", "calib"),
    ),
    "calib": (
        "10.4 工时定额校准",
        "用已确认的整道完工记录给单件工时提建议，核对后采用并更新模板当前定额（后续仍可继续调整）。",
        ("reports", "process"),
    ),
    "system": (
        "11. 系统管理",
        "本机备份恢复、运行日志、自动维护配置和页面偏好。",
        ("dashboard",),
    ),
}

VIEW_MANUALS: Dict[str, Dict[str, Any]] = {
    view_id: {
        "view": view_id,
        "title": VIEW_TITLES[view_id],
        "heading": heading,
        "summary": summary,
        "related": related,
    }
    for view_id, (heading, summary, related) in _VIEW_MANUAL_SPECS.items()
}

PAGE_NOT_REGISTERED_WARNING = "这一页还没有单独的说明，已经打开整本说明书。"
PAGE_SECTION_MISSING_WARNING = "这一页的说明章节暂时读不到，已经打开整本说明书。"
FULL_MANUAL_LABEL = "阅读整本说明书"
FULL_MANUAL_TITLE = "系统使用说明"


def _resolve_scheduler_manual_md_path() -> Tuple[Optional[str], List[str]]:
    """
    解析“系统使用说明”的 md 文件路径。

    说明：
    - 事实源固定为仓库根目录下的 static/docs/scheduler_manual.md
    - 只允许 BASE_DIR 推导出的唯一路径，不再在 static_folder 等位置做首个命中式猜测
    - 返回：(命中的路径 or None, 唯一路径候选)
    """
    candidate = os.path.join(current_app.config["BASE_DIR"], "static", "docs", "scheduler_manual.md")
    normalized = [os.path.abspath(candidate)]

    if os.path.isfile(normalized[0]):
        return normalized[0], normalized

    return None, normalized


def _build_manual_page_url(raw_src: Optional[str], raw_page: Optional[str]) -> str:
    values: Dict[str, Any] = {}
    if raw_src:
        values["src"] = raw_src
    if raw_page:
        values["page"] = raw_page
    return url_for("scheduler.config_manual_page", **values)


def _build_full_manual_section_url(link_src: str, anchor: str) -> str:
    """整本说明书里对应章节的锚点链接；没有锚点时返回空串，模板据此不显示链接。"""
    if not anchor:
        return ""
    return _build_manual_page_url(link_src, None) + "#" + anchor


def _normalize_scheduler_manual_args(
    raw_src: str, raw_page: str
) -> Tuple[Optional[str], Optional[str], Optional[Dict[str, Any]], Optional[str]]:
    """返回 (安全的返回地址, 已登记的视图 id, 登记条目, 页面提示)；未登记的 page 不回显原文。"""
    safe_src = normalize_manual_src_context(raw_src)
    entry = VIEW_MANUALS.get(raw_page)
    safe_page = entry["view"] if entry else None
    page_warning = None
    if raw_page and entry is None:
        page_warning = PAGE_NOT_REGISTERED_WARNING
    return safe_src, safe_page, entry, page_warning


def _workbench_view_url(view_id: str) -> str:
    """视图 id 对应的工作台地址：试调是独立路径，其余都是 ``/workbench?view=<id>``。"""
    if view_id == "trial":
        return url_for("workbench.trial")
    return url_for("workbench.index", view=view_id)


def _format_manual_mtime(manual_path: str) -> Optional[str]:
    try:
        stamp = datetime.fromtimestamp(os.path.getmtime(manual_path), timezone.utc)
    except OSError:
        return None
    return stamp.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def _load_manual_source(manual_path: Optional[str], candidates: List[str]) -> Tuple[str, Optional[str], bool]:
    """返回 (正文或错误提示, 文件时间, 说明书是否可用)；不可用时正文就是给用户看的提示句。"""
    if not manual_path:
        current_app.logger.warning("系统使用说明文件不存在（candidates=%s）", candidates)
        return "找不到说明书文件，可能交付包里没带或文件被删了。请联系维护人员。", None, False

    try:
        with open(manual_path, encoding="utf-8") as f:
            manual_text = f.read()
        return manual_text, _format_manual_mtime(manual_path), True
    except Exception:
        current_app.logger.exception("读取系统使用说明失败")
        return "说明书加载失败。请刷新重试；仍不行请联系维护人员。", None, False


def _build_manual_download_url(
    manual_path: Optional[str], safe_src: Optional[str], safe_page: Optional[str]
) -> Optional[str]:
    if not manual_path:
        return None

    download_values: Dict[str, Any] = {}
    if safe_src:
        download_values["src"] = safe_src
    if safe_page:
        download_values["page"] = safe_page
    return url_for("scheduler.config_manual_download", **download_values)


def _manual_section_map(manual_text: str) -> Dict[str, Dict[str, Any]]:
    """把说明书按标题切块：{标题文字: {"anchor", "level", "source"}}。

    每一段的 source 从该标题起，一直收到下一个同级或更高级标题之前，所以子标题会跟着父章节一起
    显示。同名标题只认第一个。
    """
    blocks = manual_blocks(manual_text, render_html=False)
    sections: Dict[str, Dict[str, Any]] = {}
    for index, block in enumerate(blocks):
        title = block["title"]
        if not title or title in sections:
            continue
        parts = [block["source"]]
        for follower in blocks[index + 1 :]:
            if follower["level"] <= block["level"]:
                break
            parts.append(follower["source"])
        sections[title] = {"anchor": block["anchor"], "level": block["level"], "source": "".join(parts)}
    return sections


def _build_related_manual_links(
    entry: Dict[str, Any], link_src: str, sections: Dict[str, Dict[str, Any]]
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for view_id in entry["related"]:
        related = VIEW_MANUALS[view_id]
        section = sections.get(related["heading"])
        out.append(
            {
                "view": view_id,
                "title": related["title"],
                "summary": related["summary"],
                "url": _build_manual_page_url(link_src, view_id),
                "full_manual_section_url": _build_full_manual_section_url(link_src, section["anchor"])
                if section
                else "",
            }
        )
    return out


def _resolve_page_back_action(entry: Dict[str, Any], back_url: Optional[str]) -> Tuple[str, str]:
    """有站内 src 就回刚才页面；没有就回这个视图本身，按钮文字带视图名。"""
    if back_url:
        return back_url, "返回刚才页面"
    return _workbench_view_url(entry["view"]), "返回" + entry["title"]


def _build_manual_page_view_state(
    *,
    entry: Optional[Dict[str, Any]],
    manual_text: str,
    manual_available: bool,
    link_src: str,
    back_url: Optional[str],
) -> Dict[str, Any]:
    state: Dict[str, Any] = {
        "manual_mode": "full",
        "current_manual": None,
        "related_manuals": [],
        "fallback_text": manual_text,
        "full_manual_section_url": "",
        "page_title": FULL_MANUAL_TITLE,
        "download_button_label": "下载说明书原文",
        "back_button_label": "返回刚才页面",
        "back_url": back_url,
        "page_warning": None,
    }
    if entry is None:
        return state

    state["back_url"], state["back_button_label"] = _resolve_page_back_action(entry, back_url)
    sections = _manual_section_map(manual_text) if manual_available else {}
    section = sections.get(entry["heading"])
    if section is None:
        # 说明书读不到时正文已经是错误提示，不再叠加提示；能读到却找不到标题说明注册表和原文脱节，
        # 记日志并退化为整本，让用户至少能看到全文。
        if manual_available:
            current_app.logger.warning(
                "page manual heading %r for view %r not found in scheduler manual", entry["heading"], entry["view"]
            )
            state["page_warning"] = PAGE_SECTION_MISSING_WARNING
        return state

    state.update(
        {
            "manual_mode": "page",
            "current_manual": {
                "view": entry["view"],
                "title": entry["title"],
                "summary": entry["summary"],
                "heading": entry["heading"],
                "anchor": section["anchor"],
                "full_manual_label": FULL_MANUAL_LABEL,
            },
            "related_manuals": _build_related_manual_links(entry, link_src, sections),
            "fallback_text": section["source"],
            "full_manual_section_url": _build_full_manual_section_url(link_src, section["anchor"]),
            "page_title": "本页说明 - " + entry["title"],
            "download_button_label": "下载整本说明书",
        }
    )
    return state


@bp.get("/scheduler/config/manual")
def config_manual_page():
    """
    系统使用说明（面向计划/工艺新手）。
    - 页内把 Markdown 转成 HTML 后展示（转换器在 manual_markdown，不新增依赖）
    - ``page=<视图 id>`` 时先显示该视图的章节，并给整本说明书的锚点
    - 提供下载原始 md
    """
    raw_src = (request.args.get("src") or "").strip()
    raw_page = (request.args.get("page") or "").strip()
    safe_src, safe_page, entry, page_warning = _normalize_scheduler_manual_args(raw_src, raw_page)
    link_src = safe_src or ""
    manual_path, candidates = _resolve_scheduler_manual_md_path()
    manual_text, manual_mtime, manual_available = _load_manual_source(manual_path, candidates)
    download_url = _build_manual_download_url(manual_path, safe_src, safe_page)
    view_state = _build_manual_page_view_state(
        entry=entry,
        manual_text=manual_text,
        manual_available=manual_available,
        link_src=link_src,
        back_url=safe_src,
    )
    for warning in (page_warning, view_state["page_warning"]):
        if warning:
            flash(warning, "warning")

    # 整本模式下 fallback_text 就是整本原文；本页模式下是截取的章节。
    blocks = manual_blocks(view_state["fallback_text"])
    response = current_app.make_response(
        render_template(
            "workbench/manual.html",
            title=view_state["page_title"],
            manual_mode=view_state["manual_mode"],
            manual_available=manual_available,
            blocks=blocks,
            outline=manual_outline(blocks),
            manual_mtime=manual_mtime,
            download_url=download_url,
            back_url=view_state["back_url"],
            current_manual=view_state["current_manual"],
            related_manuals=view_state["related_manuals"],
            full_manual_section_url=view_state["full_manual_section_url"],
            download_button_label=view_state["download_button_label"],
            back_button_label=view_state["back_button_label"],
        )
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/scheduler/config/manual/download")
def config_manual_download():
    """
    下载原始说明书 Markdown。
    """
    raw_src = (request.args.get("src") or "").strip()
    raw_page = (request.args.get("page") or "").strip()
    safe_src, safe_page, _entry, _page_warning = _normalize_scheduler_manual_args(raw_src, raw_page)
    manual_path = _resolve_scheduler_manual_md_path()[0]
    if not manual_path:
        flash("说明书文件不在了，下载不了。请联系维护人员。", "error")
        return redirect(_build_manual_page_url(safe_src, safe_page))
    try:
        return send_file(
            manual_path,
            as_attachment=True,
            download_name="系统使用说明.md",
            mimetype="text/markdown; charset=utf-8",
            # 说明书随包更新：不套静态资源的 12 小时缓存，每次按 ETag / 修改时间向本机核对。
            max_age=0,
        )
    except Exception:
        current_app.logger.exception("下载系统使用说明失败")
        flash("下载说明书失败。请重试一次；仍不行请联系维护人员。", "error")
        return redirect(_build_manual_page_url(safe_src, safe_page))
