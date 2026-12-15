"""Allow local workbench access and an explicit external origin for frp."""
from __future__ import annotations

from ipaddress import ip_address
import os
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse


def loopback(host: str) -> bool:
    host = str(host or "").strip("[]").lower()
    if host == "localhost":
        return True
    try:
        address = ip_address(host)
        return address.is_loopback or bool(
            getattr(address, "ipv4_mapped", None) and address.ipv4_mapped.is_loopback)
    except ValueError:
        return False


def local_request(request: Request) -> bool:
    # Both the peer and Host matter: a DNS-rebinding Host or a local reverse
    # proxy does not turn an arbitrary remote page into the local workbench.
    return bool(request.client and loopback(request.client.host)
                and loopback(request.url.hostname or ""))


def _origin_identity(value: str):
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        return None
    default_port = 443 if parsed.scheme == "https" else 80
    return parsed.scheme, parsed.hostname.lower(), parsed.port or default_port


def _same_origin(request: Request, value: str) -> bool:
    try:
        origin = _origin_identity(value)
        return origin is not None and origin == _origin_identity(str(request.base_url))
    except ValueError:
        return False


class LocalAccessMiddleware:
    """Limit workbench requests to loopback and the configured external origin."""

    def __init__(self, app):
        self.app = app
        public_origin = os.getenv("CREATORHUB_WORKBENCH_ORIGIN", "").strip()
        self.public_origin = _origin_identity(public_origin) if public_origin else None
        if public_origin and not self.public_origin:
            raise ValueError("CREATORHUB_WORKBENCH_ORIGIN 必须是完整的 HTTP 或 HTTPS 源")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive=receive)
        path = scope.get("path", "")
        if request.method in {"GET", "HEAD"} and path in {
            "/remote-login/", "/remote-login/screen.js", "/remote-login/screen.css",
        }:
            await self.app(scope, receive, send)
            return
        api = path == "/api" or path.startswith("/api/")
        error = None
        valid_local = valid_remote = False
        try:
            if len(request.headers.getlist("host")) == 1:
                request_origin = _origin_identity(str(request.base_url))
                if request_origin is not None:
                    valid_local = local_request(request)
                    valid_remote = request_origin == self.public_origin
        except ValueError:
            pass
        same_origin_required = api or (valid_remote and request.method not in {"GET", "HEAD", "OPTIONS"})
        if not (valid_local or valid_remote):
            error = "当前工作台仅供本机使用，请通过 127.0.0.1 或 localhost 访问"
            if self.public_origin:
                error = "请使用本机地址或已配置的 frp 工作台地址访问"
        elif same_origin_required and (
            request.headers.get("sec-fetch-site", "") in {"cross-site", "same-site"}
            or ("origin" in request.headers and not _same_origin(request, request.headers["origin"]))
        ):
            error = "请从 CreatorHub 同源页面发起请求"
        if error:
            await JSONResponse({"detail": error}, status_code=403,
                               headers={"Cache-Control": "no-store"})(scope, receive, send)
            return

        async def secure_send(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers += [(b"x-content-type-options", b"nosniff"),
                            (b"x-frame-options", b"DENY"),
                            (b"referrer-policy", b"no-referrer")]
                if not path.startswith("/static/"):
                    headers = [(k, v) for k, v in headers if k.lower() != b"cache-control"]
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)
        # Pure ASGI: do not buffer media, exports or SSE streams.
        await self.app(scope, receive, secure_send)
