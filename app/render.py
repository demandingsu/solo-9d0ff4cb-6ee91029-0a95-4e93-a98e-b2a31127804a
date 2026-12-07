"""Composite uploaded page PNGs into one stitched PNG."""

from __future__ import annotations

import io

from PIL import Image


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
        raise ValueError("没有可拼入的页")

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
