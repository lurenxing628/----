"""交付资源离线自包含检查。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import List

from tests._support.paths import REPO_ROOT

# 随包交付的网页资源根，来源 build_win7_onedir.bat:45-46。
DELIVERED_WEB_ROOTS = (
    REPO_ROOT / "templates",
    REPO_ROOT / "static",
)

FRONTEND_SUFFIXES = {".html", ".css", ".js", ".md"}

EXTERNAL_RESOURCE_PATTERNS = [
    re.compile(r"<script\b[^>]*\bsrc\s*=\s*['\"]?(?:https?:)?//", re.IGNORECASE),
    re.compile(r"<link\b[^>]*\bhref\s*=\s*['\"]?(?:https?:)?//", re.IGNORECASE),
    re.compile(r"<(?:img|source|video|audio|track|iframe|embed)\b[^>]*\bsrc\s*=\s*['\"]?(?:https?:)?//", re.IGNORECASE),
    re.compile(r"<object\b[^>]*\bdata\s*=\s*['\"]?(?:https?:)?//", re.IGNORECASE),
    re.compile(
        r"<(?:img|source)\b[^>]*\bsrcset\s*=\s*(?:['\"][^'\"]*(?:https?:)?//|[^>\s]*(?:https?:)?//)", re.IGNORECASE
    ),
    re.compile(r"@import\s+url\(\s*['\"]?https?://", re.IGNORECASE),
    re.compile(r"@import\s+url\(\s*['\"]?//", re.IGNORECASE),
    re.compile(r"@import\s+['\"]https?://", re.IGNORECASE),
    re.compile(r"@import\s+['\"]//", re.IGNORECASE),
    re.compile(r"\bimport\s*\(\s*['\"]https?://", re.IGNORECASE),
    re.compile(r"\bimport\s*\(\s*['\"]//", re.IGNORECASE),
    re.compile(r"\bimport\b[\s\S]{0,400}?\bfrom\s*['\"]https?://", re.IGNORECASE),
    re.compile(r"\bimport\b[\s\S]{0,400}?\bfrom\s*['\"]//", re.IGNORECASE),
    re.compile(r"\bimport\s*['\"]https?://", re.IGNORECASE),
    re.compile(r"\bimport\s*['\"]//", re.IGNORECASE),
    re.compile(r"@font-face[\s\S]{0,400}?url\(\s*['\"]?https?://", re.IGNORECASE),
    re.compile(r"@font-face[\s\S]{0,400}?url\(\s*['\"]?//", re.IGNORECASE),
    re.compile(r"\burl\(\s*['\"]?(?:https?:)?//", re.IGNORECASE),
]

CDN_MARKERS = [
    "cdn.jsdelivr.net",
    "cdnjs.cloudflare.com",
    "unpkg.com",
    "stackpath.bootstrapcdn.com",
    "maxcdn.bootstrapcdn.com",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
]


def _frontend_files() -> List[Path]:
    return [
        path
        for root in DELIVERED_WEB_ROOTS
        for path in root.rglob("*")
        if path.is_file() and path.suffix.lower() in FRONTEND_SUFFIXES
    ]


def _line_no(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def _collect_external_resource_violations_from_text(rel: str, text: str) -> List[str]:
    violations: List[str] = []
    lower = text.lower()

    for pattern in EXTERNAL_RESOURCE_PATTERNS:
        for match in pattern.finditer(text):
            violations.append(f"{rel}:{_line_no(text, match.start())}: 前端资源不能使用外链脚本、样式或字体")

    for marker in CDN_MARKERS:
        index = lower.find(marker)
        if index >= 0:
            violations.append(f"{rel}:{_line_no(text, index)}: 前端资源不能引用 CDN 或外链字体域名 {marker}")

    return violations


def _collect_external_resource_violations() -> List[str]:
    violations: List[str] = []
    for path in _frontend_files():
        rel = path.relative_to(REPO_ROOT)
        text = path.read_text(encoding="utf-8")
        violations.extend(_collect_external_resource_violations_from_text(str(rel), text))

    return violations


def test_frontend_static_assets_are_offline_local() -> None:
    violations = _collect_external_resource_violations()
    assert not violations, "\n".join(violations)


def test_workbench_favicons_are_empty_and_need_no_static_files():
    from html.parser import HTMLParser
    from urllib.parse import unquote
    from xml.etree import ElementTree

    from flask import Flask, render_template

    class Icons(HTMLParser):
        def __init__(self):
            super().__init__()
            self.urls = []

        def handle_starttag(self, tag, attrs):
            link = dict(attrs)
            if tag == "link" and "icon" in (link.get("rel") or "").split():
                self.urls.append(link["href"])

    app = Flask(
        "favicon-render-contract",
        template_folder=str(REPO_ROOT / "templates"),
        static_folder=str(REPO_ROOT / "static"),
    )
    app.secret_key = "favicon-render-contract"
    app.add_url_rule("/workbench", endpoint="workbench.index", view_func=lambda: "")

    cases = (
        (
            "workbench/index.html",
            {
                "boot": {"titles": {"dashboard": "值班台"}, "view": "dashboard"},
                "assets": {"theme_script": "workbench/theme.js", "styles": [], "scripts": []},
            },
        ),
        ("workbench/page_base.html", {"title": "基础页"}),
        ("workbench/unavailable.html", {"title": "暂不可用", "message": "维护中"}),
        (
            "workbench/recovery.html",
            {
                "uncertain": False,
                "operation": None,
                "host": None,
                "reference": "",
                "rows": [],
                "history_loaded": False,
                "action_origin": "test",
                "source_facts": [],
                "error": None,
                "result": None,
                "history_error": None,
            },
        ),
        (
            "workbench/manual.html",
            {
                "title": "使用说明",
                "back_url": "/workbench",
                "back_button_label": "返回工作台",
                "download_url": "/help/download",
                "download_button_label": "下载完整说明书",
                "manual_mode": "full",
                "full_manual_section_url": None,
                "current_manual": None,
                "manual_mtime": "2026-12-01 08:00",
                "manual_available": True,
                "outline": [],
                "blocks": [],
                "related_manuals": [],
            },
        ),
    )

    with app.test_request_context("/workbench"):
        for template_name, context in cases:
            rendered = render_template(template_name, **context)
            icons = Icons()
            icons.feed(rendered)
            assert len(icons.urls) == 1, template_name
            mime, svg = icons.urls[0].split(",", 1)
            assert mime == "data:image/svg+xml", template_name
            root = ElementTree.fromstring(unquote(svg))
            assert root.tag == "{http://www.w3.org/2000/svg}svg" and len(root) == 0, template_name


def test_workbench_entry_has_few_requests_and_all_bundled_css_targets_exist():
    from scripts.portable_release import admit_workbench_static_assets

    static = REPO_ROOT / "static"
    closure = admit_workbench_static_assets(REPO_ROOT)
    assert len(closure.scripts) <= 4 and len(closure.styles) <= 2
    assert "workbench/app/main.js" in closure.scripts
    for relative in closure.styles:
        text = (static / relative).read_text(encoding="utf-8")
        assert not re.search(r"@import\s", re.sub(r"/\*.*?\*/", "", text, flags=re.S))


def test_style_bundle_preserves_cascade_rebases_urls_and_rejects_nested_imports():
    import pytest

    from scripts.workbench.entry_bundle import bundle_styles

    payload = {
        "workbench/app/styles/type.css": b'@font-face { src: url("../assets/font.ttf"); } .x { color:red; }',
        "workbench/app/assets/font.ttf": b"font",
        "workbench/app/styles/live.css": b'.x { color:blue; background:url("data:image/png;base64,AA=="); }',
    }
    result = bundle_styles(
        payload, ["workbench/app/styles/type.css", "workbench/app/styles/live.css"], "workbench/app/workbench.css"
    ).decode()
    assert "@import" not in result
    assert 'url("assets/font.ttf")' in result
    assert result.index("color:red") < result.index("color:blue")
    assert 'url("data:image/png;base64,AA==")' in result

    for snippet in (
        b'@import "./type.css"; .x { color:red; }',
        b'@import "./type.css" print; .x { color:red; }',
        b'@import url("./type.css") screen; .x { color:red; }',
    ):
        nested = {
            **payload,
            "workbench/app/styles/base.css": snippet,
        }
        with pytest.raises(ValueError, match="Nested stylesheet @import is disallowed"):
            bundle_styles(
                nested,
                ["workbench/app/styles/base.css", "workbench/app/styles/live.css"],
                "workbench/app/workbench.css",
            )
