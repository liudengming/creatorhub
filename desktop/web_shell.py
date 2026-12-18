"""Loopback-only, CSRF-protected shell host and WebView2 desktop wrapper."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import hmac
import json
import logging
import os
import secrets
import sys
import threading

from desktop.controller import Controller
from desktop.installer_assets import APP_DISPLAY_NAME
from desktop.launcher import InstanceLock, resources
from desktop.platform_support import webview_options

SHELL_ASSET_TYPES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "icons.svg": "image/svg+xml; charset=utf-8",
    "app.js.LEGAL.txt": "text/plain; charset=utf-8",
}


class ShellServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, controller, port=0):
        self.controller = controller
        self.token = secrets.token_urlsafe(32)
        self.assets = resources() / "desktop" / "web"
        super().__init__(("127.0.0.1", port), ShellHandler)
        self.origin = f"http://127.0.0.1:{self.server_port}"


class ShellHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, status, body, kind="application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def json(self, status, value):
        self.send(status, json.dumps(value, ensure_ascii=False).encode("utf-8"))

    def valid(self, api=False):
        if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
            return False
        if self.headers.get("Origin", self.server.origin) != self.server.origin:
            return False
        return not api or hmac.compare_digest(self.headers.get("X-Desktop-Token", ""), self.server.token)

    def do_GET(self):
        if not self.valid(self.path.startswith("/api/")):
            self.json(403, {"error": "访问校验失败，请重新打开启动中心。"})
            return
        if self.path == "/api/state":
            self.json(200, self.server.controller.state())
            return
        filename = "index.html" if self.path == "/" else self.path.lstrip("/")
        content_type = SHELL_ASSET_TYPES.get(filename)
        if not content_type:
            self.json(404, {"error": "页面不存在。"})
            return
        path = self.server.assets / filename
        if not path.is_file():
            self.json(503, {"error": "界面资源尚未构建，请运行 npm run build:desktop。"})
            return
        body = path.read_bytes()
        if filename == "index.html":
            body = body.replace(b"__DESKTOP_TOKEN__", self.server.token.encode())
        self.send(200, body, content_type)

    def do_POST(self):
        if self.path != "/api/action" or not self.valid(True):
            self.json(403, {"error": "访问校验失败，请重新打开启动中心。"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError("请求大小无效。")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict) or not isinstance(payload.get("data", {}), dict):
                raise ValueError("请求格式无效。")
            result = self.server.controller.action(payload.get("name"), payload.get("data", {}))
            self.json(200, result)
        except (ValueError, TypeError) as exc:
            self.json(400, {"error": str(exc)})
        except Exception:
            self.json(500, {"error": "操作未完成，请检查本机权限或稍后重试。"})


def run_desktop(home, *, autostart=False, install_browser=True):
    import webview
    import pystray
    from webview.menu import Menu, MenuAction
    from desktop.ui import brand_image
    lock = InstanceLock(home)
    controller = Controller(home, install_browser=install_browser)
    server = ShellServer(controller)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    webview.settings["ALLOW_DOWNLOADS"] = True
    tray = None
    allow_close = threading.Event()
    initialized = threading.Event()
    navigation_lock = threading.Lock()
    workbench_url = None

    def restore():
        window.restore()
        window.show()

    def open_workbench(url):
        nonlocal workbench_url
        with navigation_lock:
            if allow_close.is_set() or controller.phase != "ready" or controller.url != url:
                raise ValueError("本地服务尚未就绪，请先启动或等待连接恢复。")
            if workbench_url != url:
                window.load_url(url)
                workbench_url = url
        restore()

    def close_workbench():
        nonlocal workbench_url
        with navigation_lock:
            if workbench_url is not None:
                try:
                    window.load_url(server.origin)
                except Exception:
                    logging.getLogger(__name__).exception("返回启动中心失败")
                    return False
                workbench_url = None
        return True

    def show_launcher():
        restore()
        if workbench_url is not None and not window.create_confirmation_dialog(
            "返回启动中心", "切换页面可能丢失未保存的编辑。后台任务会继续运行。是否切换？",
        ):
            return False
        return close_workbench()

    def open_from_menu():
        try:
            controller.action("open_panel", {})
        except ValueError:
            restore()

    def request_exit():
        if controller.installing_update:
            return
        restore()
        if workbench_url is None:
            controller.close_requested = True
        elif window.create_confirmation_dialog(
            "停止服务并退出？", "确认后将停止本地服务，正在进行的本地任务会中断。",
        ):
            controller.stop(exiting=True)

    def tray_action(action):
        def dispatch():
            threading.Thread(target=action, daemon=True).start()
        return dispatch

    def hide_to_tray():
        nonlocal tray
        if not tray:
            tray = pystray.Icon("CreatorHub", brand_image(), APP_DISPLAY_NAME, menu=pystray.Menu(
                pystray.MenuItem(f"显示{APP_DISPLAY_NAME}", tray_action(restore), default=True),
                pystray.MenuItem("打开启动中心", tray_action(show_launcher)),
                pystray.MenuItem("打开工作台", tray_action(open_from_menu)),
                pystray.MenuItem("停止并退出", tray_action(request_exit))))
            tray.run_detached()
        window.hide()

    def hide():
        if sys.platform == "darwin":
            from PyObjCTools import AppHelper
            AppHelper.callAfter(hide_to_tray)
        else:
            threading.Thread(target=hide_to_tray, daemon=True).start()

    def finish():
        allow_close.set()
        if tray:
            tray.stop()
        window.destroy()

    def closing():
        if allow_close.is_set():
            return True
        if controller.installing_update:
            return False
        if workbench_url is not None:
            hide()
        else:
            controller.close_requested = True
            window.show()
        return False

    def export(summary):
        selected = window.create_file_dialog(webview.FileDialog.SAVE, save_filename="creatorhub-diagnostics.json", file_types=("JSON (*.json)",))
        if not selected:
            return False
        path = selected if isinstance(selected, str) else selected[0]
        Path(path).write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        return True

    def on_loaded():
        if initialized.is_set():
            return
        initialized.set()
        if autostart:
            controller.start()
        controller.updates.start_monitor()

    menu = [Menu("工作台", [MenuAction("打开工作台", open_from_menu),
                           MenuAction("返回启动中心", show_launcher)])]
    window = webview.create_window(
        APP_DISPLAY_NAME, server.origin, width=1200, height=820, min_size=(740, 580),
        background_color="#f4f5f8", text_select=True, menu=menu,
        localization={"global.ok": "确认", "global.cancel": "继续使用"},
    )
    controller.hide_window, controller.exit_window, controller.export_file = hide, finish, export
    controller.open_workbench, controller.close_workbench = open_workbench, close_workbench
    window.events.closing += closing
    window.events.loaded += on_loaded
    try:
        webview.start(**webview_options(), private_mode=False,
                      storage_path=str(home / "runtime" / "shell-browser"))
    finally:
        controller.updates.stop_monitor()
        controller.updates.cancel_download()
        if controller.updates.worker:
            controller.updates.worker.join(timeout=20)
        controller.stop()
        if controller.worker:
            controller.worker.join(timeout=50)
        server.shutdown()
        server.server_close()
        lock.close()
