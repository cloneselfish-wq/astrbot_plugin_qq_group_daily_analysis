"""T2I 渲染失败诊断与重试退避的回归测试。"""

from src.infrastructure.reporting.render_diagnostics import (
    diagnose_non_image_payload,
    resolve_render_retry_backoff,
)


def test_backoff_transient_gateway_errors_wait_longer():
    """网关瞬时错误应退避 8 秒，避免立刻撞上同一批不可用实例。"""
    for text in (
        "纯文本响应 (非图片):「no available server」",
        "HTTP 502 (Bad Gateway) - T2I 反向代理网关未收到上游服务响应",
        "HTTP 504 (Gateway Timeout) - T2I 服务网关请求超时",
        "T2I 接口返回 JSON 错误: render deadline exceeded",
        "HTML 错误页:「soulter.top | 502: Bad gateway」",
        "HTTP 503",
    ):
        assert resolve_render_retry_backoff(text) == 8.0


def test_backoff_page_level_errors_wait_briefly():
    """页面级错误换参数即可，短退避足够。"""
    for text in (
        "HTML 错误页:「404 Not Found」",
        "返回数据非合法图片头",
        "渲染引擎返回空数据",
        None,
        "",
    ):
        assert resolve_render_retry_backoff(text) == 3.0


def test_backoff_recognizes_deadline_from_real_payload():
    """真实响应经诊断后应被识别为瞬时错误。"""
    raw = b'{"detail": "render deadline exceeded"}'
    diag = diagnose_non_image_payload(raw)
    assert "deadline" in diag
    assert resolve_render_retry_backoff(diag) == 8.0


def test_backoff_treats_google_font_internal_error_as_page_level():
    """字体外链拉取失败表现为 500，属于页面级问题，不应长退避。"""
    diag = diagnose_non_image_payload(b"Internal Server Error")
    assert "HTTP 500" in diag
    assert resolve_render_retry_backoff(diag) == 3.0
