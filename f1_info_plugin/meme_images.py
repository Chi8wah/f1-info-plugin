"""准备能装进单个 MaiBot 插件 RPC 帧的 Meme 图片。"""

from __future__ import annotations

from io import BytesIO
from math import sqrt

import base64
import os
import re


MAX_BATCH_IMAGES = 9


def _rpc_content_limit() -> int:
    version = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", os.getenv("MAIBOT_HOST_VERSION", ""))
    # 1.4.6 开发期从 16 MiB 升为 32 MiB，版本有歧义时采用较早的上限。
    frame_mib = 32 if version and tuple(map(int, version.groups())) >= (1, 4, 7) else 16
    return frame_mib * 1024 * 1024 - 64 * 1024  # 预留消息段和 RPC 信封的开销。


def image_send_limits(caption: str, sizes: list[int]) -> list[int]:
    """图片已能直发时返回原大小，否则优先为小图保留原始字节。"""
    remaining = _rpc_content_limit() - len(caption.encode("utf-8"))
    if sum(4 * ((size + 2) // 3) for size in sizes) <= remaining:
        return sizes

    limits = sizes.copy()
    for position, index in enumerate(sorted(range(len(sizes)), key=sizes.__getitem__)):
        base64_groups = remaining // (len(sizes) - position) // 4
        limits[index] = min(sizes[index], base64_groups * 3)
        remaining -= 4 * ((limits[index] + 2) // 3)
    if not limits or min(limits) <= 0:
        raise ValueError("Meme 正文过长，RPC 帧无法容纳图片")
    return limits


def _compress_image(raw: bytes, limit: int) -> bytes:
    from PIL import Image, ImageOps

    with Image.open(BytesIO(raw)) as source:
        has_alpha = "A" in source.getbands() or "transparency" in source.info
        # 保留透明图的透明通道，并将手机照片的 EXIF 方向应用到发送副本。
        image = ImageOps.exif_transpose(source).convert("RGBA" if has_alpha else "RGB")
    image.info.clear()
    format_name = "PNG" if has_alpha else "JPEG"
    options = {} if has_alpha else {"quality": 85, "optimize": True}
    while True:
        with BytesIO() as output:
            image.save(output, format=format_name, **options)
            size = output.tell()
            if size <= limit:
                return output.getvalue()
        if image.size == (1, 1):
            raise ValueError("Meme 图片压缩后仍超过 RPC 帧预算")
        scale = min(0.85, sqrt(limit / size))
        dimensions = (max(1, int(image.width * scale)), max(1, int(image.height * scale)))
        image = image.resize(dimensions, Image.Resampling.LANCZOS)


def encode_meme_image(raw: bytes, limit: int) -> str:
    if len(raw) > limit:
        raw = _compress_image(raw, limit)
    return base64.b64encode(raw).decode("ascii")
