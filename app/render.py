"""Composite uploaded page PNGs into one stitched PNG."""

from __future__ import annotations

import io

from PIL import Image


# Conservative safety caps for the composed canvas.  Translations come from
# integer constraints whose tolerance is user supplied, so an extreme value
# could otherwise request a canvas of 10^12 px and crash the C renderer with
# OverflowError.  Exceeding these is reported as a recoverable "出图失败".
MAX_CANVAS_SIDE = 30000          # px per dimension
MAX_CANVAS_PIXELS = 120_000_000  # total pixels (~480 MB RGBA worst case)


class RenderError(ValueError):
    """Raised when a montage cannot be rendered for a recoverable reason."""


def render_montage(page_images, translations, order=None):
    """Render a montage PNG.

    page_images: dict page_id -> PIL.Image (RGBA)
    translations: dict page_id -> (dx, dy) integer pixel translation
                   relative to the first page's origin (its top-left).
    order: page ids in paint order (later ids overlay earlier ones).
           Defaults to lexicographic id order.

    Returns (png_bytes, bounds) where bounds is (min_x, min_y, width,
    height) of the produced canvas.
    """
    if not translations:
        raise RenderError("没有可拼入的页（所有页都还是待拼）")

    paint_order = order if order is not None else sorted(translations)
    widths = {pid: img.width for pid, img in page_images.items()}
    heights = {pid: img.height for pid, img in page_images.items()}

    xs = []
    ys = []
    for pid, (dx, dy) in translations.items():
        xs.extend((dx, dx + widths[pid]))
        ys.extend((dy, dy + heights[pid]))
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    canvas_w = max_x - min_x
    canvas_h = max_y - min_y
    if canvas_w <= 0 or canvas_h <= 0:
        raise RenderError(f"拼画画布尺寸非法：{canvas_w} × {canvas_h}")
    if (
        canvas_w > MAX_CANVAS_SIDE
        or canvas_h > MAX_CANVAS_SIDE
        or canvas_w * canvas_h > MAX_CANVAS_PIXELS
    ):
        raise RenderError(
            f"拼画画布过大（{canvas_w} × {canvas_h} px，"
            f"共 {canvas_w * canvas_h:,} 像素），超过安全上限 "
            f"单边 {MAX_CANVAS_SIDE} px / 总像素 {MAX_CANVAS_PIXELS:,}；"
            "请调小容差，或把固定坐标、点对位置改到合理范围后重试"
        )

    canvas = Image.new("RGBA", (canvas_w, canvas_h), (255, 255, 255, 0))
    # paint in the given (upload) order so later pages overlay earlier ones
    for pid in paint_order:
        if pid not in translations:
            continue
        dx, dy = translations[pid]
        canvas.alpha_composite(page_images[pid], (dx - min_x, dy - min_y))

    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue(), (min_x, min_y, canvas_w, canvas_h)
