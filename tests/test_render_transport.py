"""渲染结果传输层回归测试

覆盖核心缺陷：AstrBot 的 download_image_by_url 不校验 HTTP 状态码，会把
502/503 错误页当作图片落盘，导致官方多端点故障转移失效。
"""

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from src.infrastructure.reporting import generators
from src.infrastructure.reporting.generators import ReportGenerator
from src.infrastructure.reporting.render_transport import (
    fetch_rendered_image,
    image_suffix,
    is_image_payload,
    is_remote_image_reference,
    save_rendered_image,
)

_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64

_ROUTES = {
    "/ok.png": (200, _PNG),
    "/ok.jpg": (200, _JPEG),
    "/gateway": (503, b"no available server\n"),
    "/error-page": (502, b"<!DOCTYPE html><title>502 Bad gateway</title>"),
    "/markup-200": (200, b"<!DOCTYPE html><html>502 Bad gateway</html>"),
    "/empty": (200, b""),
}


class _Handler(BaseHTTPRequestHandler):
    """按固定路由返回响应的最小 HTTP 服务端。"""

    def do_GET(self) -> None:
        status, body = _ROUTES.get(self.path, (404, b"not found"))
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        """静默访问日志。"""


@pytest.fixture()
def base_url() -> str:
    """启动本地 HTTP 服务并返回基础地址。"""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


def _fetch(url: str) -> tuple[bytes | None, str | None]:
    return asyncio.run(fetch_rendered_image(url))


def test_remote_reference_detection():
    """只有 http(s) 地址才需要自行下载。"""
    assert is_remote_image_reference("https://t2i.soulter.top/a/b.jpeg")
    assert is_remote_image_reference("http://127.0.0.1:1/x.png")
    assert not is_remote_image_reference("/AstrBot/data/temp/io_temp_img_1.jpg")
    assert not is_remote_image_reference(b"\x89PNG")
    assert not is_remote_image_reference(None)


def test_image_payload_magic_detection():
    """常见图片魔数应被识别，文本与 HTML 不应被识别。"""
    assert is_image_payload(_PNG)
    assert is_image_payload(_JPEG)
    assert is_image_payload(b"GIF89a" + b"\x00" * 16)
    assert is_image_payload(b"RIFF" + b"\x00" * 4 + b"WEBP" + b"\x00" * 8)
    assert not is_image_payload(b"no available server\n")
    assert not is_image_payload(b"<!DOCTYPE html><html></html>")
    assert not is_image_payload(b"")


def test_image_suffix_follows_magic():
    """后缀应跟随实际图片格式。"""
    assert image_suffix(_PNG) == ".png"
    assert image_suffix(b"GIF89a") == ".gif"
    assert image_suffix(b"RIFF" + b"\x00" * 4 + b"WEBP") == ".webp"
    assert image_suffix(_JPEG) == ".jpg"
    assert image_suffix(b"garbage") == ".jpg"


def test_fetch_accepts_real_image(base_url: str):
    """正常图片应原样返回字节。"""
    data, error = _fetch(f"{base_url}/ok.png")
    assert error is None
    assert data == _PNG


def test_fetch_rejects_error_status(base_url: str):
    """503 必须被视为失败，不能被当成图片成功返回。"""
    data, error = _fetch(f"{base_url}/gateway")
    assert data is None
    assert error is not None and "503" in error


def test_fetch_rejects_html_error_page_with_200(base_url: str):
    """200 状态但内容是 HTML 错误页，同样必须失败。"""
    data, error = _fetch(f"{base_url}/markup-200")
    assert data is None
    assert error is not None and "502" in error


def test_fetch_rejects_empty_body(base_url: str):
    """空响应必须失败。"""
    data, error = _fetch(f"{base_url}/empty")
    assert data is None
    assert error is not None and "空" in error


def test_fetch_reports_connection_error():
    """连接失败应返回错误描述而不是抛异常。"""
    data, error = _fetch("http://127.0.0.1:1/none.png")
    assert data is None
    assert error


def test_save_rendered_image_writes_file():
    """落盘后应保留原格式后缀且内容一致。"""
    path = save_rendered_image(_PNG)
    try:
        saved = Path(path)
        assert saved.exists()
        assert saved.suffix == ".png"
        assert saved.read_bytes() == _PNG
    finally:
        Path(path).unlink(missing_ok=True)


class _StubConfig:
    """渲染链路所需的最小配置桩。"""

    def get_report_template(self) -> str:
        return "art_nouveau"

    def get_t2i_rendering_strategies(self) -> list[dict]:
        return [
            {
                "type": "png",
                "full_page": True,
                "viewport_width": 1080,
                "viewport_height": 900,
            }
        ]

    def get_t2i_max_concurrent(self) -> int:
        return 1


class _StubTemplates:
    """最小模板引擎桩。"""

    def render_template(self, *_args: object, **_kwargs: object) -> str:
        return "<!DOCTYPE html><html><head></head><body>report</body></html>"


def _build_generator() -> ReportGenerator:
    generator = object.__new__(ReportGenerator)
    generator.config_manager = _StubConfig()  # type: ignore[assignment]
    generator.html_templates = _StubTemplates()  # type: ignore[assignment]
    generator._render_semaphore = asyncio.Semaphore(1)

    async def _prepare(*_args: object, **_kwargs: object) -> dict:
        return {}

    generator._prepare_render_data = _prepare  # type: ignore[method-assign]
    return generator


def test_image_report_requests_url_then_downloads(monkeypatch: pytest.MonkeyPatch):
    """渲染调用必须走 return_url=True，并对返回地址自行下载校验。"""
    generator = _build_generator()
    calls: list[bool] = []

    async def fake_render(_html, _data, return_url, _options):
        calls.append(return_url)
        return "https://t2i.example/text2img/data/rendered_1.jpeg"

    async def fake_fetch(url: str):
        assert url.startswith("https://t2i.example/")
        return _PNG, None

    monkeypatch.setattr(generators, "fetch_rendered_image", fake_fetch)

    image_ref, html_content = asyncio.run(
        generator.generate_image_report({"topics": []}, "10000", fake_render)
    )
    assert calls == [True]
    assert html_content and "report" in html_content
    assert isinstance(image_ref, str) and image_ref.endswith(".png")
    try:
        Path(image_ref).read_bytes()
    finally:
        Path(image_ref).unlink(missing_ok=True)


def test_image_report_fails_when_download_rejected(monkeypatch: pytest.MonkeyPatch):
    """下载被判定为错误页时应整体失败，而不是把错误页当图片返回。"""
    generator = _build_generator()

    async def fake_render(_html, _data, _return_url, _options):
        return "https://t2i.example/text2img/data/rendered_1.jpeg"

    async def fake_fetch(_url: str):
        return None, "下载渲染结果失败: HTTP 503"

    monkeypatch.setattr(generators, "fetch_rendered_image", fake_fetch)

    image_ref, html_content = asyncio.run(
        generator.generate_image_report({"topics": []}, "10000", fake_render)
    )
    assert image_ref is None
    assert html_content is not None


def test_image_report_still_supports_local_path_result():
    """旧式返回本地路径的实现应保持可用。"""
    generator = _build_generator()
    local = Path(save_rendered_image(_JPEG))
    try:

        async def fake_render(_html, _data, _return_url, _options):
            return str(local)

        image_ref, _html = asyncio.run(
            generator.generate_image_report({"topics": []}, "10000", fake_render)
        )
        assert image_ref == str(local)
    finally:
        local.unlink(missing_ok=True)
