"""T2I 渲染结果传输工具模块

AstrBot 的 ``download_image_by_url`` 不校验 HTTP 状态码，会把 502/503 错误页
当作图片落盘并返回“成功”，导致 ``NetworkRenderStrategy`` 内部的端点故障转移
永远不触发。本模块接管渲染结果的下载与校验，让失败可以被上层感知。
"""

from __future__ import annotations

import os
import tempfile

import aiohttp

from .render_diagnostics import diagnose_non_image_payload

# 单张渲染结果的体积上限，超过视为异常响应而非正常图片
_MAX_RENDER_BYTES = 40 * 1024 * 1024

# 单次下载的超时秒数。图片已缓存在渲染节点本地，正常在数秒内完成
_DOWNLOAD_TIMEOUT_SECONDS = 120

# 可接受的图片魔数前缀
_JPEG_MAGIC = b"\xff\xd8"
_PNG_MAGIC = b"\x89PNG"
_GIF_MAGIC = b"GIF8"
_RIFF_MAGIC = b"RIFF"
_WEBP_MAGIC = b"WEBP"


def is_remote_image_reference(value: object) -> bool:
    """判断渲染函数返回值是否为需要自行下载的远端地址。

    Args:
        value: 渲染函数返回的对象。

    Returns:
        当返回值为 ``http://`` 或 ``https://`` 开头的字符串时返回 True。
    """
    return isinstance(value, str) and value.startswith(("http://", "https://"))


def is_image_payload(data: bytes) -> bool:
    """判断字节流是否以常见图片格式的魔数开头。

    Args:
        data: 待判断的字节流。

    Returns:
        命中 JPEG/PNG/GIF/WebP 魔数时返回 True。
    """
    if data.startswith((_JPEG_MAGIC, _PNG_MAGIC, _GIF_MAGIC)):
        return True
    return data.startswith(_RIFF_MAGIC) and data[8:12] == _WEBP_MAGIC


def image_suffix(data: bytes) -> str:
    """根据图片魔数推断文件后缀。

    Args:
        data: 图片字节内容。

    Returns:
        推断出的文件后缀，无法识别时回退为 ``.jpg``。
    """
    if data.startswith(_PNG_MAGIC):
        return ".png"
    if data.startswith(_GIF_MAGIC):
        return ".gif"
    if data.startswith(_RIFF_MAGIC) and data[8:12] == _WEBP_MAGIC:
        return ".webp"
    return ".jpg"


async def fetch_rendered_image(url: str) -> tuple[bytes | None, str | None]:
    """下载远端渲染结果并校验其确实为图片。

    Args:
        url: 渲染服务返回的图片地址。

    Returns:
        元组 (图片字节, 失败原因)。成功时失败原因为 None。
    """
    try:
        timeout = aiohttp.ClientTimeout(total=_DOWNLOAD_TIMEOUT_SECONDS)
        async with (
            aiohttp.ClientSession(trust_env=True, timeout=timeout) as session,
            session.get(url) as resp,
        ):
            if resp.status != 200:
                return None, f"下载渲染结果失败: HTTP {resp.status}"
            data = await resp.read()
    except Exception as e:
        return None, f"下载渲染结果异常: {type(e).__name__}: {e}"

    if not data:
        return None, "下载渲染结果为空 (0 字节)"
    if len(data) > _MAX_RENDER_BYTES:
        return None, f"渲染结果体积异常: {len(data)} 字节"
    if not is_image_payload(data):
        return None, diagnose_non_image_payload(data[:4096])
    return data, None


def save_rendered_image(data: bytes) -> str:
    """将渲染结果写入临时文件并返回路径。

    保留下游「拿到文件路径」的既有约定，避免强制走 Base64 通道。

    Args:
        data: 图片字节内容。

    Returns:
        临时文件的绝对路径。
    """
    fd, path = tempfile.mkstemp(prefix="ggda_t2i_", suffix=image_suffix(data))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    except Exception:
        os.close(fd)
        raise
    return path
