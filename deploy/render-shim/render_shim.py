#!/usr/bin/env python3
"""AstrBot T2I 协议 → browserless /screenshot 的适配层。

AstrBot 的远端渲染策略用 ``POST /generate``（``{tmpl, json, tmpldata, options}``）
取回一个图片 URL；而复用的 ``browserless/chrome`` 容器只提供 ``/screenshot``
（``{html, options, viewport, gotoOptions}``）。本服务负责把两边接起来：

1. 收到 ``/generate``，按 AstrBot 的方式对 ``tmpl`` 做 Jinja2 渲染；
2. 把渲染后的 HTML 转成 browserless 的截图请求；
3. 图片落盘后按 AstrBot 期望的结构返回 ``{"data": {"id": "data/xxx.png"}}``；
4. 由 ``GET /text2img/data/xxx.png`` 提供下载（AstrBot 会用 ``端点/id`` 拼 URL）。

只依赖标准库与 Jinja2，不引入额外运行时。

部署（家服 4790 为例）::

    scp render_shim.py render-shim.service u4790:/tmp/
    sudo mkdir -p /opt/render-shim && sudo cp /tmp/render_shim.py /opt/render-shim/
    sudo cp /tmp/render-shim.service /etc/systemd/system/
    sudo systemctl daemon-reload && sudo systemctl enable --now render-shim

然后把 AstrBot 的 ``t2i_endpoint``（``data/cmd_config.json`` 顶层）指向
``http://172.20.0.1:18800/text2img`` 并重启 AstrBot。
渲染引擎复用 rsshub 的 ``browserless/chrome`` 容器，需在 ``mynet`` 上给它一个
静态地址（默认 ``172.20.0.31``），与 ``BROWSERLESS_URL`` 保持一致。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import jinja2

BIND_ADDRESS = os.environ.get("SHIM_BIND", "172.20.0.1")
BIND_PORT = int(os.environ.get("SHIM_PORT", "18800"))
BROWSERLESS_URL = os.environ.get("BROWSERLESS_URL", "http://172.20.0.31:3000")
CACHE_DIR = Path(os.environ.get("SHIM_CACHE_DIR", "/var/lib/render-shim"))
REMOTE_FALLBACK = os.environ.get("REMOTE_FALLBACK", "1") not in {"0", "false", "off"}
"""本地渲染失败时是否回退到官方公共端点。"""
OFFICIAL_ENDPOINT_API = "https://api.soulter.top/astrbot/t2i-endpoints"
FALLBACK_ENDPOINTS = (
    "https://t2i.soulter.top/text2img",
    "https://t2i.rcfortress.site/text2img",
)
MAX_BODY_BYTES = 32 * 1024 * 1024
FILE_TTL_SECONDS = 3600.0
"""渲染产物保留时长，超时文件在下次请求时顺带清理。"""

ASSET_CACHE_DIR = CACHE_DIR / "assets"
"""外部图片本地缓存目录。"""
ASSET_PUBLIC_BASE = os.environ.get(
    "SHIM_ASSET_BASE", f"http://{BIND_ADDRESS}:{BIND_PORT}/text2img/assets"
)
"""回写给页面的图片地址前缀，必须是 browserless 容器可达的地址。"""
ASSET_TTL_SECONDS = 7 * 24 * 3600.0
"""图片缓存有效期。立绘基本不变，一周足够。"""
ASSET_TIMEOUT_SECONDS = 8.0
"""单张图片下载超时。宁可丢图，也不能拖死整页渲染。"""
ASSET_WORKERS = 8
"""并发下载线程数，重页面通常带 8-20 张外链图。"""
IMAGE_MIRRORS = (
    ("fastly.jsdelivr.net", "cdn.jsdmirror.com"),
    ("cdn.jsdelivr.net", "cdn.jsdmirror.com"),
)
"""镜像替换表：fastly.jsdelivr.net 在国内 TCP 握手就要 18s，必须换掉。"""
BLANK_PIXEL = (
    "data:image/gif;base64,"
    "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
)
"""1x1 透明图，下载失败时顶替原图，保证渲染不被外链卡住。"""

_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
_HTTP_HEADERS = {
    # soulter 的接口对 Python-urllib 默认 UA 直接返回 403，必须伪装浏览器。
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 AstrBot-RenderShim/1.0"
    ),
    "Content-Type": "application/json",
}
_image_magic = {
    "png": (b"\x89PNG", "image/png"),
    "jpeg": (b"\xff\xd8", "image/jpeg"),
}
_cleanup_lock = threading.Lock()
_last_cleanup = 0.0
_endpoint_cache: tuple[float, tuple[str, ...]] = (0.0, ())
_endpoint_lock = threading.Lock()


def _render_html(tmpl: str, tmpldata: dict) -> str:
    """按 AstrBot 的方式渲染模板，失败时退回原始字符串。

    AstrBot 下发的 ``tmpl`` 已由插件完成一次 Jinja2 渲染，但框架可能再次注入
    Shiki 运行时并用 ``{% raw %}`` 包裹，因此这里仍要跑一遍 Jinja2 才能把标记
    消化掉；空数据且不含 Jinja 标记时直接返回原文，避免正文里的花括号被误解析。

    Args:
        tmpl: 模板字符串。
        tmpldata: 模板变量。

    Returns:
        str: 最终 HTML。
    """
    if not tmpldata and not re.search(r"\{[{%#]", tmpl):
        return tmpl
    try:
        return jinja2.Template(tmpl).render(**tmpldata)
    except Exception:  # noqa: BLE001 - 模板异常不应让渲染整体失败
        return tmpl


_IMAGE_URL_RE = re.compile(
    r"""https?://[^\s"'()<>\\]+?\.(?:png|jpe?g|webp|gif|bmp)""",
    re.IGNORECASE,
)
_MIME_BY_SUFFIX = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}


def _mirror_candidates(url: str) -> tuple[str, ...]:
    """给出下载候选地址，命中已知不通的域名时优先走镜像。

    ``fastly.jsdelivr.net`` 在国内实测 TCP 建连就要 18s，把原地址排在前面
    等于每张图白等一个超时，因此镜像优先、原地址兜底。

    Args:
        url: 原始图片地址。

    Returns:
        候选地址元组，可直接使用的地址排在最前。
    """
    for bad, good in IMAGE_MIRRORS:
        if bad in url:
            return (url.replace(bad, good), url)
    return (url,)


def _cache_image(url: str) -> str | None:
    """把单张外链图片落到本地缓存，返回缓存文件名。

    Args:
        url: 外链图片地址。

    Returns:
        成功时返回缓存文件名（形如 ``<sha1>.png``）；下载失败返回 ``None``。
    """
    suffix = Path(urlparse(url).path).suffix.lower() or ".png"
    if suffix not in _MIME_BY_SUFFIX:
        suffix = ".png"
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:24]
    cached = ASSET_CACHE_DIR / f"{digest}{suffix}"
    try:
        if cached.exists() and time.time() - cached.stat().st_mtime < ASSET_TTL_SECONDS:
            if cached.stat().st_size > 128:
                return cached.name
    except OSError:
        pass

    for candidate in _mirror_candidates(url):
        try:
            request = urllib.request.Request(candidate, headers=_HTTP_HEADERS)
            with urllib.request.urlopen(request, timeout=ASSET_TIMEOUT_SECONDS) as resp:
                data = resp.read()
        except Exception:  # noqa: BLE001 - 单张失败不影响整体渲染
            continue
        if not data or len(data) < 128:
            continue
        try:
            ASSET_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            cached.write_bytes(data)
        except OSError:
            return None
        return cached.name
    return None


def _localize_external_images(html: str) -> tuple[str, int, int]:
    """把 HTML 里的外链图片改写到 shim 自己的本地缓存地址。

    外链图片是渲染超时的头号杀手：``waitUntil=networkidle2`` 会一直等网络空闲，
    只要有一张图卡住（如 ``fastly.jsdelivr.net`` 在国内要 18s 才建连），整页就会
    拖到 navigation timeout。改写成本地地址后，browserless 走 docker 内网取图，
    毫秒级完成，渲染链路与公网 CDN 彻底解耦。

    不用 base64 内联的原因：真实报告有 8 张立绘，内联会把 HTML 从 2.6MB 推到
    6MB+，直接触发 browserless 的 ``413 Payload Too Large``。

    Args:
        html: 模板渲染后的 HTML。

    Returns:
        ``(处理后的 HTML, 成功本地化数, 降级为透明图像数)``。
    """
    urls = {m.group(0) for m in _IMAGE_URL_RE.finditer(html)}
    if not urls:
        return html, 0, 0

    ordered = sorted(urls)
    with ThreadPoolExecutor(max_workers=ASSET_WORKERS) as pool:
        resolved = list(pool.map(_cache_image, ordered))

    ok = 0
    degraded = 0
    for url, name in zip(ordered, resolved):
        if name is None:
            degraded += 1
            html = html.replace(url, BLANK_PIXEL)
            continue
        ok += 1
        html = html.replace(url, f"{ASSET_PUBLIC_BASE}/{name}")
    return html, ok, degraded


def _screenshot_payload(html: str, options: dict) -> dict:
    """把 AstrBot 的渲染选项翻译成 browserless 的截图请求体。

    Args:
        html: 渲染完成的 HTML。
        options: AstrBot 下发的选项（``type`` / ``quality`` / ``full_page`` /
            ``viewport_width`` / ``viewport_height`` / ``device_scale_factor_level``
            / ``timeout``）。

    Returns:
        dict: browserless ``/screenshot`` 的请求体。
    """
    shot_type = str(options.get("type") or "png").lower()
    if shot_type not in _image_magic:
        shot_type = "png"

    shot: dict[str, object] = {
        "fullPage": bool(options.get("full_page", True)),
        "type": shot_type,
    }
    if shot_type == "jpeg":
        quality = options.get("quality")
        shot["quality"] = int(quality) if isinstance(quality, (int, float)) else 80

    scale_level = str(options.get("device_scale_factor_level") or "normal").lower()
    scale = {"high": 2, "ultra": 3}.get(scale_level, 1)
    timeout_ms = int(options.get("timeout") or 60000)

    return {
        "html": html,
        "options": shot,
        "viewport": {
            "width": int(options.get("viewport_width") or 1080),
            "height": int(options.get("viewport_height") or 900),
            "deviceScaleFactor": scale,
        },
        "gotoOptions": {"waitUntil": "networkidle2", "timeout": timeout_ms},
        "waitFor": 300,
        "_timeout_ms": timeout_ms,
    }


def _post_browserless(payload: dict) -> tuple[bytes, str]:
    """调用 browserless 截图。

    Args:
        payload: 已构造好的请求体。

    Returns:
        tuple[bytes, str]: 图片字节与类型（``png`` / ``jpeg``）。

    Raises:
        RuntimeError: browserless 拒绝、超时或返回非图片内容时抛出。
    """
    timeout_ms = int(payload.pop("_timeout_ms", 60000))
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        f"{BROWSERLESS_URL}/screenshot",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_ms / 1000 + 15) as resp:
            data = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:300].decode("utf-8", "replace")
        raise RuntimeError(f"browserless HTTP {exc.code}: {detail}") from exc
    except Exception as exc:  # noqa: BLE001 - 网络异常统一转成渲染失败
        raise RuntimeError(f"browserless 请求失败: {exc}") from exc

    for kind, (magic, _mime) in _image_magic.items():
        if data.startswith(magic):
            return data, kind
    raise RuntimeError(f"browserless 返回非图片内容: {data[:120]!r}")


def _official_endpoints() -> tuple[str, ...]:
    """返回官方公共端点列表，带 5 分钟缓存。

    Returns:
        tuple[str, ...]: 端点基址（已含 ``/text2img``）；拉取失败时用内置列表。
    """
    global _endpoint_cache
    with _endpoint_lock:
        stamp, cached = _endpoint_cache
        if cached and time.time() - stamp < 300:
            return cached
        urls: tuple[str, ...] = ()
        try:
            request = urllib.request.Request(
                OFFICIAL_ENDPOINT_API, headers=_HTTP_HEADERS
            )
            with urllib.request.urlopen(request, timeout=8) as resp:
                payload = json.loads(resp.read())
            urls = tuple(
                ep["url"]
                for ep in payload.get("data", [])
                if ep.get("active") and ep.get("url")
            )
        except Exception as exc:  # noqa: BLE001 - 拉列表失败不影响主流程
            print(f"[render-shim] 拉取官方端点失败: {exc}", flush=True)
        result = urls or FALLBACK_ENDPOINTS
        _endpoint_cache = (time.time(), result)
        return result


def _render_remote(html: str, options: dict) -> tuple[bytes, str]:
    """本地渲染失败时回退到官方公共端点。

    Args:
        html: 渲染完成的 HTML。
        options: AstrBot 下发的渲染选项。

    Returns:
        tuple[bytes, str]: 图片字节与类型。

    Raises:
        RuntimeError: 所有公共端点均失败时抛出。
    """
    shot = _screenshot_payload(html, options)["options"]
    remote_options: dict[str, object] = {
        "full_page": shot["fullPage"],
        "type": shot["type"],
    }
    if "quality" in shot:
        remote_options["quality"] = shot["quality"]
    body = json.dumps(
        {"tmpl": html, "json": True, "tmpldata": {}, "options": remote_options},
        ensure_ascii=False,
    ).encode("utf-8")

    last_error: object = None
    for endpoint in _official_endpoints():
        try:
            request = urllib.request.Request(
                f"{endpoint}/generate",
                data=body,
                headers=_HTTP_HEADERS,
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=180) as resp:
                info = json.loads(resp.read())
            image_id = info["data"]["id"]
            download = urllib.request.Request(
                f"{endpoint}/{image_id}", headers=_HTTP_HEADERS
            )
            with urllib.request.urlopen(download, timeout=60) as resp:
                data = resp.read()
            for kind, (magic, _mime) in _image_magic.items():
                if data.startswith(magic):
                    return data, kind
            raise RuntimeError("回退响应非图片")
        except Exception as exc:  # noqa: BLE001 - 逐个端点尝试
            last_error = exc
            print(f"[render-shim] 回退端点失败 {endpoint}: {exc}", flush=True)
    raise RuntimeError(f"远端回退全部失败: {last_error}")


def _store_image(data: bytes, kind: str) -> str:
    """把图片写入缓存目录并返回相对 id。

    Args:
        data: 图片字节。
        kind: ``png`` 或 ``jpeg``。

    Returns:
        str: 形如 ``data/rendered_1794410000_ab12cd.png`` 的相对标识。
    """
    _cleanup_cache()
    name = f"rendered_{int(time.time())}_{secrets.token_hex(4)}.{kind}"
    (CACHE_DIR / name).write_bytes(data)
    return f"data/{name}"


def _cleanup_cache() -> None:
    """清理超过保留时长的渲染产物（最多每 60 秒执行一次）。"""
    global _last_cleanup
    if time.time() - _last_cleanup < 60:
        return
    with _cleanup_lock:
        if time.time() - _last_cleanup < 60:
            return
        _last_cleanup = time.time()
        deadline = time.time() - FILE_TTL_SECONDS
        for path in CACHE_DIR.glob("rendered_*"):
            try:
                if path.stat().st_mtime < deadline:
                    path.unlink()
            except OSError:
                continue


class ShimHandler(BaseHTTPRequestHandler):
    """处理 AstrBot 的渲染请求与图片下载。"""

    protocol_version = "HTTP/1.1"
    server_version = "RenderShim/1.0"

    def log_message(self, fmt: str, *args: object) -> None:
        """把访问日志打到 stdout，交给 journald 收集。"""
        print(f"[render-shim] {self.address_string()} {fmt % args}", flush=True)

    def _send_json(self, status: int, payload: dict) -> None:
        """返回 JSON 响应。"""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_image(self, base: Path, name: str, cache_control: str) -> None:
        """返回 ``base`` 目录下的图片文件。

        Args:
            base: 文件所在目录。
            name: 文件名，已截取自 URL 最后一段。
            cache_control: 响应的 ``Cache-Control`` 值。
        """
        if not _SAFE_NAME.match(name):
            self._send_json(404, {"code": -1, "message": "not found"})
            return
        target = base / name
        if not target.is_file():
            self._send_json(404, {"code": -1, "message": "image expired"})
            return

        data = target.read_bytes()
        mime = _MIME_BY_SUFFIX.get(Path(name).suffix.lower(), "image/png")
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        """提供渲染产物下载、本地图片缓存与健康检查。"""
        path = self.path.split("?", 1)[0]
        if path in {"/health", "/healthz"}:
            self._send_json(200, {"ok": True, "cache_dir": str(CACHE_DIR)})
            return

        name = path.rsplit("/", 1)[-1]
        if path.startswith("/text2img/assets/"):
            self._send_image(ASSET_CACHE_DIR, name, "max-age=86400")
            return
        if path.startswith("/text2img/data/"):
            self._send_image(CACHE_DIR, name, "no-store")
            return
        self._send_json(404, {"code": -1, "message": "not found"})

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        """处理 ``/text2img/generate`` 渲染请求。"""
        path = self.path.split("?", 1)[0]
        if not path.endswith("/generate"):
            self._send_json(404, {"code": -1, "message": "not found"})
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_json(413, {"code": -1, "message": "payload size invalid"})
            return

        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError as exc:
            self._send_json(400, {"code": -1, "message": f"bad json: {exc}"})
            return

        tmpl = body.get("tmpl")
        if not isinstance(tmpl, str) or not tmpl.strip():
            self._send_json(400, {"code": -1, "message": "tmpl 为空"})
            return
        raw_tmpldata = body.get("tmpldata")
        tmpldata = raw_tmpldata if isinstance(raw_tmpldata, dict) else {}
        options = body.get("options") if isinstance(body.get("options"), dict) else {}

        started = time.perf_counter()
        html = _render_html(tmpl, tmpldata)
        try:
            html, inlined, degraded = _localize_external_images(html)
            if inlined or degraded:
                print(
                    f"[render-shim] 外链图片已本地化 {inlined} 张，降级 {degraded} 张",
                    flush=True,
                )
        except Exception as exc:  # noqa: BLE001 - 内联失败不应中断渲染
            print(f"[render-shim] 图片内联异常，按原样渲染: {exc}", flush=True)
        image: bytes | None = None
        kind = "png"
        source = "local"
        try:
            image, kind = _post_browserless(_screenshot_payload(html, options))
        except RuntimeError as exc:
            print(f"[render-shim] 本地渲染失败: {exc}", flush=True)
            if not REMOTE_FALLBACK:
                self._send_json(502, {"code": -1, "message": str(exc)})
                return
            try:
                image, kind = _render_remote(html, options)
                source = "remote"
            except RuntimeError as fallback_error:
                self._send_json(502, {"code": -1, "message": str(fallback_error)})
                return
        except Exception as exc:  # noqa: BLE001 - 兜底，避免 handler 线程静默退出
            print(f"[render-shim] 未预期异常: {exc}", flush=True)
            self._send_json(500, {"code": -1, "message": str(exc)})
            return

        try:
            image_id = _store_image(image, kind)
        except OSError as exc:
            self._send_json(500, {"code": -1, "message": f"落盘失败: {exc}"})
            return

        cost = round((time.perf_counter() - started) * 1000)
        print(
            f"[render-shim] 渲染完成({source}) {image_id} "
            f"{len(image) // 1024}KB {cost}ms",
            flush=True,
        )
        self._send_json(
            200, {"code": 0, "message": "success", "data": {"id": image_id}}
        )


def main() -> None:
    """启动适配服务。"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_cache()
    server = ThreadingHTTPServer((BIND_ADDRESS, BIND_PORT), ShimHandler)
    server.daemon_threads = True
    print(
        f"[render-shim] 监听 {BIND_ADDRESS}:{BIND_PORT} → {BROWSERLESS_URL}，"
        f"缓存目录 {CACHE_DIR}",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
