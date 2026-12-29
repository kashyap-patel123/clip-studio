"""Devanagari-correct text shaping.

Pillow on Windows ships without libraqm, so PIL alone renders Hindi
conjuncts/matras incorrectly. This module shapes with HarfBuzz
(uharfbuzz) and rasterises glyphs with FreeType, falling back to plain
PIL drawing if the optional packages are missing.
"""
import numpy as np
from PIL import Image, ImageDraw, ImageFont

try:
    import freetype
    import uharfbuzz as hb

    HAVE_SHAPING = True
except Exception:  # pragma: no cover - optional dependency
    HAVE_SHAPING = False


class Shaper:
    def __init__(self, font_path, size):
        self.font_path = font_path
        self.size = int(size)
        if HAVE_SHAPING:
            self._hb_font = hb.Font(hb.Face(hb.Blob.from_file_path(font_path)))
            self._hb_font.scale = (self.size, self.size)
            self._ft = freetype.Face(font_path)
            self._ft.set_pixel_sizes(0, self.size)
            self._upem = self._ft.units_per_EM or 2048

    # ---------------------------------------------------------------- shaping
    def shape(self, text):
        """Return (width_px, [(gid, x, y), ...]) with positions in px."""
        if not HAVE_SHAPING:
            return self._fallback_shape(text)
        buf = hb.Buffer()
        buf.add_str(text)
        buf.guess_segment_properties()
        hb.shape(self._hb_font, buf)
        glyphs, x = [], 0.0
        for info, pos in zip(buf.glyph_infos, buf.glyph_positions):
            glyphs.append((info.codepoint, x + pos.x_offset, pos.y_offset))
            x += pos.x_advance
        return x, glyphs

    def _fallback_shape(self, text):
        font = ImageFont.truetype(self.font_path, self.size)
        width = font.getlength(text)
        glyphs, x = [], 0.0
        for ch in text:
            glyphs.append((ord(ch), x, 0))
            x += font.getlength(ch)
        return width, glyphs

    # ---------------------------------------------------------------- measuring
    def measure(self, text):
        return self.shape(text)[0]

    def wrap(self, text, max_width):
        words = text.split()
        if not words:
            return [""]
        lines, cur = [], words[0]
        for word in words[1:]:
            trial = cur + " " + word
            if self.measure(trial) <= max_width:
                cur = trial
            else:
                lines.append(cur)
                cur = word
        lines.append(cur)
        return lines

    # ---------------------------------------------------------------- drawing
    def render_line(self, text, color=(255, 255, 255, 255)):
        """Render one shaped line into a tight RGBA image."""
        width, glyphs = self.shape(text)
        if not glyphs:
            return Image.new("RGBA", (1, 1), (0, 0, 0, 0))
        if not HAVE_SHAPING:
            return self._fallback_render(text, color)

        asc, desc = self._ft.size.ascender / 64.0, self._ft.size.descender / 64.0
        line_h = int((asc - desc) * 1.05) or int(self.size * 1.3)
        pad = int(self.size * 0.35) + 4
        canvas_w = max(1, int(width) + 2 * pad)
        canvas = np.zeros((line_h + 2 * pad, canvas_w, 4), dtype=np.uint8)
        baseline = pad + int(asc * 1.05)

        for gid, gx, gy in glyphs:
            self._ft.load_glyph(gid, freetype.FT_LOAD_RENDER | freetype.FT_LOAD_TARGET_NORMAL)
            glyph = self._ft.glyph
            bmp = glyph.bitmap
            if bmp.width == 0 or bmp.rows == 0:
                continue
            mask = _bitmap_to_array(bmp)
            left = int(round(gx)) + glyph.bitmap_left + pad
            top = baseline - int(round(gy)) - glyph.bitmap_top
            _blit(canvas, mask, left, top, color)

        img = Image.fromarray(canvas, "RGBA")
        return _trim(img)

    def line_metrics(self):
        if HAVE_SHAPING:
            asc = self._ft.size.ascender / 64.0
            desc = self._ft.size.descender / 64.0
            return int((asc - desc) * 1.05) or int(self.size * 1.3)
        return int(self.size * 1.35)

    def _fallback_render(self, text, color):
        font = ImageFont.truetype(self.font_path, self.size)
        w = int(self.measure(text)) + 8
        h = int(self.size * 1.5)
        img = Image.new("RGBA", (max(w, 1), h), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.text((4, 2), text, font=font, fill=color)
        return _trim(img)


def _bitmap_to_array(bmp):
    w, h, pitch = bmp.width, bmp.rows, bmp.pitch
    data = bytes(bmp.buffer)
    if pitch == w:
        return np.frombuffer(data, dtype=np.uint8).reshape(h, w)
    rows = []
    for r in range(h):
        start = r * abs(pitch)
        rows.append(data[start:start + w])
    return np.frombuffer(b"".join(rows), dtype=np.uint8).reshape(h, w)


def _blit(canvas, mask, left, top, color):
    ch, cw = canvas.shape[:2]
    h, w = mask.shape
    x0, y0 = max(0, left), max(0, top)
    x1, y1 = min(cw, left + w), min(ch, top + h)
    if x1 <= x0 or y1 <= y0:
        return
    sub = mask[y0 - top:y1 - top, x0 - left:x1 - left].astype(np.float32) / 255.0
    sub = sub * (color[3] / 255.0)
    region = canvas[y0:y1, x0:x1]
    rgb = np.array(color[:3], dtype=np.float32)
    old_a = region[..., 3].astype(np.float32) / 255.0
    out_a = sub + old_a * (1.0 - sub)
    safe = np.where(out_a > 0, out_a, 1.0)
    old_rgb = region[..., :3].astype(np.float32)
    out_rgb = (
        rgb * sub[..., None] + old_rgb * old_a[..., None] * (1.0 - sub[..., None])
    ) / safe[..., None]
    region[..., :3] = np.clip(out_rgb, 0, 255).astype(np.uint8)
    region[..., 3] = np.clip(out_a * 255, 0, 255).astype(np.uint8)


def _trim(img):
    bbox = img.getbbox()
    if bbox:
        return img.crop(bbox)
    return img
