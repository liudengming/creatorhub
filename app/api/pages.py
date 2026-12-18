"""前端单页工作台 HTML 入口与服务健康检查接口。"""
from __future__ import annotations

import json
import logging
import os
from html import escape

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

from app import runtime as app_runtime

router = APIRouter()
logger = logging.getLogger(__name__)


def _workbench_routes(client: str) -> str:
    try:
        config = json.loads((app_runtime.WEB_DIR / "routes.json").read_text(encoding="utf-8"))
        if not isinstance(config, dict) or any(
            not isinstance(rule, dict) or not isinstance(rule.get("enabled"), bool)
            for rule in config.values()
        ):
            raise ValueError("each route must have a boolean enabled field")
    except (OSError, ValueError) as exc:
        logger.warning("Unable to load workbench routes configuration: %s", exc)
        return "{}"
    routes = {}
    for tab, rule in config.items():
        route = {"enabled": rule["enabled"]}
        label = rule.get("label")
        override = rule.get(client)
        if isinstance(override, dict):
            enabled = override.get("enabled")
            if isinstance(enabled, bool):
                route["enabled"] = enabled
            override_label = override.get("label")
            if isinstance(override_label, str) and override_label.strip():
                label = override_label
        if isinstance(label, str) and label.strip():
            route["label"] = label.strip()
        routes[tab] = route
    return escape(json.dumps(routes), quote=True)


# ─────────── 前端 ───────────
@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    html = (app_runtime.WEB_DIR / "index.html").read_text(encoding="utf-8")
    desktop = os.environ.get("CREATORHUB_DESKTOP") == "1"
    routes = _workbench_routes("desktop" if desktop else "web")
    html = html.replace('<body>', f'<body data-workbench-routes="{routes}">', 1)
    if desktop:
        if getattr(request.app.state, "desktop_guide", False):
            html = html.replace('data-guide-base="https://3441293738.github.io/creatorhub/guide/"',
                                'data-guide-base="/guide/"')
        html = html.replace("<title>创作者中心</title>", "<title>会火创作者中心</title>")
        html = html.replace('<h1>创作者中心<span class="badge-lite">',
                            '<h1>会火创作者中心<span class="badge-lite">')
    # Version all local UI assets, including pre-paint appearance boot and CSS.
    try:
        for asset in ("app.js", "submissions.js", "appearance.js", "appearance.css", "workspace-ui.js", "workbench.js", "workbench.css", "agent.css", "sidebar-groups.js", "sidebar-groups.css", "favicon.svg", "favicon.ico"):
            ver = int((app_runtime.WEB_DIR / asset).stat().st_mtime)
            html = html.replace(f"/static/{asset}", f"/static/{asset}?v={ver}")
    except Exception:
        pass
    # 首页(含内联 CSS)禁缓存:否则 webview 缓存旧 HTML,改了样式也不生效
    return HTMLResponse(html, headers={
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache", "Expires": "0"})


@router.get("/favicon.ico", include_in_schema=False)
async def favicon_ico():
    path = app_runtime.WEB_DIR / "favicon.ico"
    if path.is_file():
        return FileResponse(path, media_type="image/x-icon")
    return Response(status_code=404)


@router.get("/favicon.svg", include_in_schema=False)
async def favicon_svg():
    path = app_runtime.WEB_DIR / "favicon.svg"
    if path.is_file():
        return FileResponse(path, media_type="image/svg+xml")
    return Response(status_code=404)


@router.get("/health")
async def health():
    return {"status": "ok"}
