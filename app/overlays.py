"""Static Hindi header / footer overlay rendering (HarfBuzz-shaped)."""
from PIL import Image, ImageDraw

from . import config, shaping

_HEADER_BG = (12, 12, 14, 225)
_HEADER_FG = (255, 255, 255, 255)
_HEADER_ACCENT = (255, 196, 0, 255)
_FOOTER_BG = (10, 10, 12, 215)
_FOOTER_FG = (255, 255, 255, 255)
_FOOTER_ACCENT = (0, 200, 255, 255)


def _font_path():
    for candidates in (
        config.DEVANAGARI_BOLD_CANDIDATES,
        config.LATIN_BOLD_CANDIDATES,
        config.DEVANAGARI_REGULAR_CANDIDATES,
        config.LATIN_REGULAR_CANDIDATES,
    ):
        path = config.find_font(candidates)
        if path:
            return path
    raise RuntimeError("No usable TrueType font found for overlay text.")


def _fit(text, width, max_font, padding_x, padding_y, max_height, fg, bg, accent):
    text = " ".join(text.split())
    font_path = _font_path()
    max_text_w = width - 2 * padding_x - 20

    size = max_font
    shaper = shaping.Shaper(font_path, size)
    lines = shaper.wrap(text, max_text_w)
    while size > 24:
        candidate = shaping.Shaper(font_path, size)
        lines = candidate.wrap(text, max_text_w)
        line_h = candidate.line_metrics()
        if (
            len(lines) * line_h + 2 * padding_y <= max_height
            and all(candidate.measure(ln) <= max_text_w for ln in lines)
        ):
            shaper = candidate
            break
        size -= 2
        shaper = candidate

    line_h = shaper.line_metrics()
    band_h = min(len(lines) * line_h + 2 * padding_y, max_height)

    band = Image.new("RGBA", (width, band_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(band)
    draw.rectangle([0, 0, width, band_h], fill=bg)
    draw.rectangle([0, band_h - 5, width, band_h], fill=accent)
    draw.rectangle([0, 0, 10, band_h], fill=accent)

    y = (band_h - 5 - len(lines) * line_h) // 2
    for ln in lines:
        line_img = shaper.render_line(ln, color=fg)
        shadow = shaper.render_line(ln, color=(0, 0, 0, 150))
        x = int((width - line_img.width) / 2) + 5
        band.alpha_composite(shadow, (x + 2, y + 2))
        band.alpha_composite(line_img, (x, y))
        y += line_h
    return band


def render_header(text, width=1080):
    return _fit(
        text, width, config.HEADER_FONT_MAX, config.OVERLAY_PADDING_X,
        config.OVERLAY_PADDING_Y, config.MAX_OVERLAY_HEIGHT,
        _HEADER_FG, _HEADER_BG, _HEADER_ACCENT,
    )


def render_footer(text, width=1080):
    return _fit(
        text, width, config.FOOTER_FONT_MAX, config.OVERLAY_PADDING_X,
        config.OVERLAY_PADDING_Y, config.MAX_OVERLAY_HEIGHT,
        _FOOTER_FG, _FOOTER_BG, _FOOTER_ACCENT,
    )
