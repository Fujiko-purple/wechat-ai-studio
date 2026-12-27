"""Bounded in-memory model images. Original assets are never changed."""

from io import BytesIO
import warnings


def prepare(data, *, max_edge=1600, max_bytes=2 * 1024 * 1024):
    from PIL import Image, ImageOps

    if not isinstance(data, bytes) or not 1 <= len(data) <= 8 * 1024 * 1024:
        raise ValueError("图片输入大小无效。")
    if type(max_edge) is not int or not 128 <= max_edge <= 4096 or type(max_bytes) is not int or not 16384 <= max_bytes <= 8 * 1024 * 1024:
        raise ValueError("图片载荷限制无效。")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(BytesIO(data)) as original:
            if original.format not in ("PNG", "JPEG", "WEBP", "GIF") or original.width * original.height > 16_000_000:
                raise ValueError("图片格式或尺寸不支持。")
            animated = getattr(original, "n_frames", 1) > 1
            original.seek(0)
            frame = ImageOps.exif_transpose(original).convert("RGBA")
            frame.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            # White background keeps transparent drawings legible in RGB-only backends.
            rgb = Image.new("RGB", frame.size, "white")
            rgb.paste(frame, mask=frame.getchannel("A"))
            frame.close()
    try:
        for _ in range(8):
            for quality in (88, 72, 55):
                output = BytesIO()
                rgb.save(output, format="JPEG", quality=quality, optimize=True)
                payload = output.getvalue()
                if len(payload) <= max_bytes:
                    return dict(data=payload, mime="image/jpeg", width=rgb.width, height=rgb.height,
                                size=len(payload), first_frame=animated)
            rgb.thumbnail((max(1, rgb.width * 3 // 4), max(1, rgb.height * 3 // 4)), Image.Resampling.LANCZOS)
        raise ValueError("图片无法在载荷限制内准备。")
    finally:
        rgb.close()
