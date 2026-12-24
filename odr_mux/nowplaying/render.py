"""Now-playing slides: draw a 320x240 slide for a song and encode it to the station's size budget.

Layouts are plain data (size, background, layers with positions, fonts and colours) and are drawn the
way the SwiftLink slide renderer draws them. One design is code: the one ported from mrwish7's
DAB-SLS-Generator (https://github.com/mrwish7/DAB-SLS-Generator, GPL-3.0), credited where it is chosen.

Fonts are looked up in the uploaded fonts folder first (``<state_dir>/fonts``), then in the bundled
ones. Most layouts use Proxima Nova (``font1.ttf``, ``font2.ttf``), which is not bundled: until an admin
uploads it, those layers are drawn in Poppins and the slide reports a warning.
"""
from __future__ import annotations

import io
import math
import re
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import text as T

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
    HAVE_PIL = True
except ImportError:          # the app still runs; slides say what is missing
    HAVE_PIL = False

W, H = 320, 240
BUNDLED = Path(__file__).parent / 'fonts'
MAX_BYTES = 50_000           # the largest slide every receiver must decode (TS 101 499 9.1.2)
DEFAULT_BUDGET = 20_000
REQUIRED_FONTS = {'font1.ttf': 'Proxima Nova (regular)', 'font2.ttf': 'Proxima Nova (bold)'}
FALLBACK_FONTS = {'font1.ttf': 'poppins-regular.ttf', 'font2.ttf': 'poppins-bold.ttf'}
P, PB = 'poppins-regular.ttf', 'poppins-bold.ttf'


class RenderError(Exception):
    pass


# ------------------------------------------------------------------------------------------------ layouts
# The seven now-playing layouts (numbers as on the contact sheet), unchanged.
LAYOUTS: Dict[str, dict] = {
    'default': {  # 1
        'name': 'Default (art, blurred background, text bar)', 'background': {'type': 'blurred_art', 'blur': 8, 'color': '#101014'},
        'layers': [
            {'type': 'art', 'x': 90, 'y': 22, 'w': 140, 'h': 140, 'fit': 'cover', 'border': 2, 'border_color': '#373834b4', 'src': 'station:square'},
            {'type': 'rect', 'x': 0, 'y': 185, 'w': 320, 'h': 55, 'color': '#000000b4'},
            {'type': 'image', 'src': 'station:square', 'x': 0, 'y': 185, 'w': 55, 'h': 55, 'fit': 'contain'},
            {'type': 'text', 'text': '{Artist}', 'x': 65, 'y': 204, 'size': 20, 'font': 'font2.ttf', 'color': '#ffffff', 'max_width': 250, 'uppercase': True, 'group': 'nowplaying', 'stroke': 1},
            {'type': 'text', 'text': '{Title}', 'x': 65, 'y': 223, 'size': 20, 'font': 'font1.ttf', 'color': '#ffffff', 'max_width': 250, 'group': 'nowplaying', 'stroke': 1},
        ]},
    'simple': {  # 2
        'name': 'Simple (art fills the frame)', 'background': {'type': 'solid', 'color': '#000000'},
        'layers': [{'type': 'art', 'x': 0, 'y': 0, 'w': 320, 'h': 240, 'fit': 'height', 'src': 'station:logo'}]},
    'art_centred': {  # 5
        'name': 'Album art centred (no logo)', 'background': {'type': 'blurred_art', 'blur': 14, 'dim': '#00000055', 'color': '#26211e'},
        'layers': [
            {'type': 'art', 'x': 82, 'y': 8, 'w': 156, 'h': 156, 'fit': 'cover', 'border': 2, 'border_color': '#00000066', 'src': 'station:square'},
            {'type': 'rect', 'x': 0, 'y': 170, 'w': 320, 'h': 70, 'color': '#1e1a18d9'},
            {'type': 'text', 'text': '{Title}', 'x': 160, 'y': 192, 'size': 22, 'font': 'font2.ttf', 'color': '#ffffff', 'align': 'center', 'max_width': 300, 'min_size': 13},
            {'type': 'text', 'text': '{Artist}', 'x': 160, 'y': 222, 'size': 19, 'font': 'font1.ttf', 'color': '#e8e8e8', 'align': 'center', 'max_width': 300, 'min_size': 12},
        ]},
    'art_large_logo': {  # 6
        'name': 'Large album art, logo in the bar', 'background': {'type': 'blurred_art', 'blur': 14, 'dim': '#ffffff33', 'color': '#d9d9d9'},
        'layers': [
            {'type': 'art', 'x': 78, 'y': 6, 'w': 164, 'h': 164, 'fit': 'cover', 'border': 1, 'border_color': '#00000055', 'src': 'station:square'},
            {'type': 'rect', 'x': 0, 'y': 178, 'w': 320, 'h': 62, 'color': '#2b2b2be6'},
            {'type': 'image', 'src': 'station:square', 'x': 5, 'y': 183, 'w': 52, 'h': 52, 'fit': 'contain'},
            {'type': 'text', 'text': '{Title}', 'x': 66, 'y': 199, 'size': 17, 'font': 'font2.ttf', 'color': '#ffffff', 'max_width': 246, 'min_size': 11},
            {'type': 'text', 'text': '{Artist}', 'x': 66, 'y': 222, 'size': 15, 'font': 'font1.ttf', 'color': '#dddddd', 'max_width': 246, 'min_size': 10},
        ]},
    'grey_bands': {  # 10
        'name': 'Grey, boxed cover, black bands', 'background': {'type': 'solid', 'color': '#4a4a4a'},
        'layers': [
            {'type': 'image', 'src': 'station:logo', 'x': 8, 'y': 8, 'w': 96, 'h': 50, 'fit': 'contain'},
            {'type': 'rect', 'x': 148, 'y': 6, 'w': 166, 'h': 164, 'color': '#000000'},
            {'type': 'art', 'x': 152, 'y': 10, 'w': 158, 'h': 156, 'fit': 'cover', 'src': 'station:square'},
            {'type': 'rect', 'x': 6, 'y': 146, 'w': 136, 'h': 24, 'color': '#000000'},
            {'type': 'text', 'text': 'NOW PLAYING:', 'x': 10, 'y': 158, 'size': 15, 'font': P, 'color': '#ffffff', 'max_width': 128},
            {'type': 'rect', 'x': 0, 'y': 176, 'w': 320, 'h': 32, 'color': '#000000'},
            {'type': 'text', 'text': '{Artist}', 'x': 8, 'y': 192, 'size': 20, 'font': PB, 'color': '#ffffff', 'max_width': 304, 'min_size': 11},
            {'type': 'text', 'text': '{Title}', 'x': 8, 'y': 223, 'size': 17, 'font': P, 'color': '#ffffff', 'max_width': 304, 'min_size': 10},
        ]},
    'centred_on_colour': {  # 24
        'name': 'Cover centred on a colour, names below', 'accent': '#127b94', 'background': {'type': 'solid', 'color': '#127b94'},
        'layers': [
            {'type': 'art', 'x': 85, 'y': 8, 'w': 150, 'h': 150, 'fit': 'cover', 'src': 'station:square'},
            {'type': 'text', 'text': '{Artist}', 'x': 160, 'y': 188, 'size': 25, 'font': P, 'color': '#ffffff', 'uppercase': True, 'align': 'center', 'max_width': 300, 'min_size': 13},
            {'type': 'text', 'text': '{Title}', 'x': 160, 'y': 218, 'size': 17, 'font': P, 'color': '#e6f4f8', 'align': 'center', 'max_width': 300, 'min_size': 10},
        ]},
    'cover_and_logo': {  # 26
        'name': 'Cover and logo only (no text)', 'background': {'type': 'blurred_art', 'blur': 14, 'dim': '#00000033', 'color': '#3b1f6b'},
        'layers': [
            {'type': 'rect', 'x': 0, 'y': 0, 'w': 320, 'h': 240, 'color': '#e1003c40', 'color2': '#1e3cb440'},
            {'type': 'art', 'x': 20, 'y': 20, 'w': 200, 'h': 200, 'fit': 'cover', 'src': 'station:square'},
            {'type': 'image', 'src': 'station:square', 'x': 236, 'y': 20, 'w': 68, 'h': 68, 'fit': 'contain'},
        ]},
    'mrwish': {
        'name': 'Cover left, logo right, names in a black bar',
        'credit': {'by': 'mrwish7', 'text': 'Design from DAB SLS Generator by mrwish7 (GPL-3.0)',
                   'url': 'https://github.com/mrwish7/DAB-SLS-Generator'},
        'options': {'colour': '#ffffff'}, 'code': True},
}


def layout_list() -> List[dict]:
    out = []
    for k, l in LAYOUTS.items():
        d = {'id': k, 'name': l['name'], 'fonts': sorted({x.get('font') for x in l.get('layers', []) if x.get('font')})}
        if l.get('credit'):
            d['credit'] = l['credit']
        if l.get('accent'):
            d['accent'] = l['accent']
        if l.get('options'):
            d['options'] = l['options']
        out.append(d)
    return out


# ------------------------------------------------------------------------------------------------ helpers
_HEX = re.compile(r'^#([0-9a-f]{3}|[0-9a-f]{6}|[0-9a-f]{8})$', re.I)


def rgba(c: Optional[str], fallback=(0, 0, 0, 0)) -> Tuple[int, int, int, int]:
    if not c or not _HEX.match(c):
        return fallback
    t = c[1:]
    if len(t) == 3:
        t = ''.join(ch * 2 for ch in t)
    if len(t) == 6:
        t += 'ff'
    return tuple(int(t[i:i + 2], 16) for i in (0, 2, 4, 6))


def load_image(data: bytes) -> 'Image.Image':
    try:
        img = Image.open(io.BytesIO(data))
        if img.width * img.height > 40_000_000:
            raise RenderError('the picture is too big')
        img.load()
        return img.convert('RGBA')
    except RenderError:
        raise
    except Exception as e:
        raise RenderError(f'cannot read the picture: {e}')


def _over(canvas: 'Image.Image', img: 'Image.Image', x: int, y: int):
    """Alpha-composite ``img`` onto ``canvas`` at (x, y), clipping at the edges."""
    x, y = int(x), int(y)
    left, top = max(0, -x), max(0, -y)
    if left or top:
        img = img.crop((left, top, img.width, img.height))
        x, y = x + left, y + top
    if x >= canvas.width or y >= canvas.height or img.width <= 0 or img.height <= 0:
        return
    img = img.crop((0, 0, min(img.width, canvas.width - x), min(img.height, canvas.height - y)))
    canvas.alpha_composite(img, (x, y))


def _rect(canvas, x, y, w, h, colour, colour2=None, radius=0):
    if w <= 0 or h <= 0:
        return
    layer = Image.new('RGBA', (int(w), int(h)), (0, 0, 0, 0))
    if colour2:
        a, b = rgba(colour), rgba(colour2)
        grad = Image.new('RGBA', (1, int(h)))
        for i in range(int(h)):
            f = i / max(1, h - 1)
            grad.putpixel((0, i), tuple(round(a[k] + (b[k] - a[k]) * f) for k in range(4)))
        layer = grad.resize((int(w), int(h)))
        if radius:
            mask = Image.new('L', layer.size, 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius, fill=255)
            layer.putalpha(Image.composite(layer.getchannel('A'), mask, mask))
    else:
        d = ImageDraw.Draw(layer)
        if radius:
            d.rounded_rectangle((0, 0, w - 1, h - 1), radius, fill=rgba(colour))
        else:
            d.rectangle((0, 0, w - 1, h - 1), fill=rgba(colour))
    _over(canvas, layer, x, y)


def place(canvas, img, layer: dict):
    """Draw a picture into a layer's box: cover (crop to fill), contain, stretch, or height."""
    box_w, box_h = layer.get('w') or img.width, layer.get('h') or img.height
    x0, y0 = layer.get('x', 0), layer.get('y', 0)
    fit = layer.get('fit')
    sx, sy, sw, sh = 0.0, 0.0, float(img.width), float(img.height)
    if fit == 'stretch':
        dw, dh = box_w, box_h
    elif fit == 'height':
        dh = box_h
        dw = max(1, math.floor(img.width * (box_h / img.height)))
    else:
        ratio, target, cover = img.width / img.height, box_w / box_h, fit != 'contain'
        if (ratio > target) == cover:
            dh = box_h
            dw = max(1, math.floor(dh * ratio))
        else:
            dw = box_w
            dh = max(1, math.floor(dw / ratio))
        if cover:
            left, top = max(0, math.floor((dw - box_w) / 2)), max(0, math.floor((dh - box_h) / 2))
            sx, sy = left / dw * img.width, top / dh * img.height
            sw, sh = box_w / dw * img.width, box_h / dh * img.height
            dw, dh = box_w, box_h
    centred = fit in ('contain', 'height')
    x = x0 + math.floor((box_w - dw) / 2) if centred else x0
    y = y0 + math.floor((box_h - dh) / 2) if centred else y0
    b = layer.get('border') or 0
    radius = layer.get('radius') or 0
    if b:
        _rect(canvas, x - b, y - b, dw + 2 * b, dh + 2 * b, layer.get('border_color'), radius=radius + b if radius else 0)
    pic = img.crop((round(sx), round(sy), round(sx + sw), round(sy + sh))).resize((int(dw), int(dh)), Image.LANCZOS)
    if radius:
        mask = Image.new('L', pic.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, pic.width - 1, pic.height - 1), radius, fill=255)
        pic.putalpha(Image.composite(pic.getchannel('A'), mask, mask))
    _over(canvas, pic, max(0, x), max(0, y))


class Fonts:
    """Font files: uploaded ones (``<state_dir>/fonts``) first, then the bundled ones."""

    def __init__(self, upload_dir: Optional[Path]):
        self.dir = Path(upload_dir) if upload_dir else None
        self._cache: Dict[Tuple[str, int], object] = {}

    def path(self, name: str) -> Optional[Path]:
        for d in ([self.dir] if self.dir else []) + [BUNDLED]:
            p = d / name
            if p.is_file():
                return p
        return None

    def missing(self) -> List[str]:
        return [n for n in REQUIRED_FONTS if self.path(n) is None]

    def ascent_ratio(self, name: str, warn) -> float:
        f = self.get(name, 1000, warn)
        a, d = f.getmetrics()
        return a / (a + d) if a + d else 0.8

    def get(self, name: str, size: int, warn: Callable[[str], None]):
        p = self.path(name)
        if p is None and name in FALLBACK_FONTS:
            warn(f'{REQUIRED_FONTS[name]} ({name}) is not uploaded: drawn in Poppins. Upload it under Settings > Slide fonts.')
            p = self.path(FALLBACK_FONTS[name])
        elif p is None:
            warn(f'font {name} not found; using Poppins')
            p = BUNDLED / P
        key = (str(p), size)
        if key not in self._cache:
            try:
                self._cache[key] = ImageFont.truetype(str(p), size)
            except OSError:
                warn(f'font {name} cannot be read; using Poppins')
                self._cache[key] = ImageFont.truetype(str(BUNDLED / P), size)
        return self._cache[key]


def layer_text(template: str, values: Dict[str, str], now: Optional[float] = None) -> str:
    if not template:
        return ''
    t = time.localtime(now or time.time())
    extras = {'time': time.strftime('%H:%M', t), 'date': f'{t.tm_mday} {time.strftime("%b %Y", t)}',
              'day': time.strftime('%A', t)}
    for k, v in extras.items():
        template = template.replace('{' + k + '}', v).replace('{' + k.upper() + '}', v.upper())
    template = re.sub(r'\{([A-Za-z_][A-Za-z0-9_]*)\}', lambda m: m.group(0) if T.field_of(m.group(1)) is not None else '', template)
    try:
        return ''.join(r[0] for r in T.render(template, values))
    except T.TemplateError:
        return ''


# ------------------------------------------------------------------------------------------------ render
class Context:
    """What a slide is drawn from: field values, the cover's bytes, and the station's pictures."""

    def __init__(self, values: Dict[str, str], art: Optional[bytes] = None,
                 assets: Optional[Dict[str, bytes]] = None, options: Optional[dict] = None, now: Optional[float] = None):
        self.values, self.art, self.assets, self.options, self.now = values, art, assets or {}, options or {}, now


def _asset(ctx: Context, name: str, warn) -> Optional['Image.Image']:
    key = {'station:logo': 'logo', 'station:square': 'square'}.get(name, name)
    data = ctx.assets.get(key) or (ctx.assets.get('logo' if key == 'square' else 'square') if key in ('logo', 'square') else None)
    if not data:
        return None
    try:
        return load_image(data)
    except RenderError as e:
        warn(f'{key}: {e}')
        return None


def render(layout_id: str, ctx: Context, fonts: Fonts) -> Tuple['Image.Image', List[str]]:
    if not HAVE_PIL:
        raise RenderError('Slides need Pillow: install python3-pil (or pip install Pillow).')
    layout = LAYOUTS.get(layout_id) or LAYOUTS['default']
    warnings: List[str] = []

    def warn(w):
        if w not in warnings:
            warnings.append(w)
    if layout.get('code'):
        return _render_mrwish(ctx, fonts, warn), warnings
    art = None
    if ctx.art:
        try:
            art = load_image(ctx.art)
        except RenderError as e:
            warn(f'cover: {e}')
    bg = layout['background']
    colour = ctx.options.get('colour') if layout.get('accent') and ctx.options.get('colour') else None

    def col(c):
        if colour and c and layout.get('accent') and c[:7].lower() == layout['accent'].lower():
            return colour + c[7:]
        return c
    canvas = Image.new('RGBA', (W, H), rgba(col(bg.get('color')), (0, 0, 0, 255)))
    source = None
    if bg['type'] == 'blurred_art':
        source = art
        stand_in = next((l.get('src') for l in layout['layers'] if l['type'] == 'art' and l.get('src')), None)
        if source is None and stand_in:
            source = _asset(ctx, stand_in, warn)
    if source is not None:
        scratch = Image.new('RGBA', (W, H), (0, 0, 0, 0))
        place(scratch, source, {'x': 0, 'y': 0, 'w': W, 'h': H, 'fit': 'cover'})
        blur = bg.get('blur') or 0
        if blur:
            scratch = scratch.filter(ImageFilter.GaussianBlur(blur))
            scratch = scratch.resize((W + blur * 4, H + blur * 4), Image.BICUBIC)
            _over(canvas, scratch, -blur * 2, -blur * 2)
        else:
            _over(canvas, scratch, 0, 0)
        if bg.get('dim'):
            _rect(canvas, 0, 0, W, H, bg['dim'])

    # text first, so grouped layers agree on one size before any is drawn
    def fit_text(layer, txt, forced=None):
        width = layer.get('max_width') or layer.get('w') or W - layer.get('x', 0)
        size = forced or layer.get('size') or 20
        font = fonts.get(layer.get('font') or P, size, warn)
        if font.getlength(txt) <= width:
            return txt, size
        if forced is None and layer.get('overflow') != 'truncate':
            while size > (layer.get('min_size') or 8):
                size -= 1
                font = fonts.get(layer.get('font') or P, size, warn)
                if font.getlength(txt) <= width:
                    return txt, size
        cut = txt
        while cut and font.getlength(cut + '…') > width:
            cut = cut[:-1]
        return (cut.rstrip() + '…') if cut else '', size
    texts, groups = {}, {}
    for i, layer in enumerate(layout['layers']):
        if layer['type'] != 'text':
            continue
        t = layer_text(layer.get('text', ''), ctx.values, ctx.now)
        if layer.get('uppercase'):
            t = t.upper()
        texts[i] = (t, *fit_text(layer, t))
        if layer.get('group') and texts[i][1]:
            groups[layer['group']] = min(groups.get(layer['group'], texts[i][2]), texts[i][2])
    for i, layer in enumerate(layout['layers']):
        x, y = layer.get('x', 0), layer.get('y', 0)
        try:
            if layer['type'] == 'art':
                pic = art if art is not None else (_asset(ctx, layer['src'], warn) if layer.get('src') else None)
                if pic is not None:
                    place(canvas, pic, layer)
                elif layer.get('border'):
                    b = layer['border']
                    _rect(canvas, x - b, y - b, layer.get('w', 0) + 2 * b, layer.get('h', 0) + 2 * b, layer.get('border_color'))
            elif layer['type'] == 'rect':
                _rect(canvas, x, y, layer.get('w') or W, layer.get('h') or H, col(layer.get('color')),
                      col(layer.get('color2')), layer.get('radius') or 0)
            elif layer['type'] == 'image':
                pic = _asset(ctx, layer['src'], warn) if layer.get('src') else None
                if pic is not None:
                    place(canvas, pic, layer)
            elif layer['type'] == 'text':
                raw, line, size = texts[i]
                shared = groups.get(layer.get('group')) if layer.get('group') else None
                if shared is not None and shared != size:
                    line, size = fit_text(layer, raw, shared)
                if not line:
                    continue
                font = fonts.get(layer.get('font') or P, size, warn)
                h_anchor = {'center': 'm', 'right': 'r'}.get(layer.get('align'), 'l')
                # place the baseline as a canvas does: "middle" is the middle of the em box,
                # "top"/"bottom" its edges (the em box split in the font's ascent:descent ratio)
                up = fonts.ascent_ratio(layer.get('font') or P, warn)
                base = layer.get('baseline')
                y = y + size * up if base == 'top' else y - size * (1 - up) if base == 'bottom' else y + size * (up - 0.5)
                over = Image.new('RGBA', (W, H), (0, 0, 0, 0))
                d = ImageDraw.Draw(over)
                stroke = layer.get('stroke') if layer.get('stroke_color') else 0
                d.text((x, y), line, font=font, fill=rgba(col(layer.get('color')), (255, 255, 255, 255)),
                       anchor=h_anchor + 's', stroke_width=stroke or 0,
                       stroke_fill=rgba(layer.get('stroke_color')) if stroke else None)
                canvas.alpha_composite(over)
        except Exception as e:      # a slide in the wrong face beats no slide
            warn(f'layer {i + 1} ({layer["type"]}): {e}')
    return canvas, warnings


def _render_mrwish(ctx: Context, fonts: Fonts, warn) -> 'Image.Image':
    """Ported from mrwish7's DAB-SLS-Generator (GPL-3.0): blurred cover tinted with the station colour,
    the cover on the left, the logo on the right, artist and title in a black bar."""
    colour = rgba(ctx.options.get('colour') or '#ffffff', (255, 255, 255, 255))
    canvas = Image.new('RGBA', (W, H), colour[:3] + (255,))
    art = None
    if ctx.art:
        try:
            art = load_image(ctx.art)
        except RenderError as e:
            warn(f'cover: {e}')
    if art is None:
        art = _asset(ctx, 'station:square', warn)
    if art is not None:
        bg = art.resize((W, max(1, round(art.height * W / art.width))), Image.LANCZOS).filter(ImageFilter.GaussianBlur(8))
        _over(canvas, bg, 0, -40)
        _over(canvas, Image.new('RGBA', (W, 180), colour[:3] + (0xb0,)), 0, 0)
    d = ImageDraw.Draw(canvas)
    d.rectangle((0, 180, W, H), fill=(0, 0, 0, 255))
    d.rectangle((13, 18, 157, 162), fill=(66, 66, 66, 255))
    if art is not None:
        thumb = art.copy()
        thumb.thumbnail((140, 140), Image.LANCZOS)
        _over(canvas, thumb, 15, 20)
    logo = _asset(ctx, 'station:logo', warn)
    if logo is not None:
        logo.thumbnail((120, 120), Image.LANCZOS)
        _over(canvas, logo, (160 - logo.width) // 2 + 160, (180 - logo.height) // 2)
    artist_font = fonts.get('roboto-condensed-semibold.ttf', 20, warn)
    title_font = fonts.get('roboto-condensed-regular.ttf', 20, warn)

    def fit(t):
        cut = t
        while cut and artist_font.getlength(cut) > 288:
            cut = cut[:-1]
        return cut if cut == t else cut.rstrip() + '…'
    d = ImageDraw.Draw(canvas)
    d.text((10, 187), fit(ctx.values.get('artist', '')), font=artist_font, fill='white')
    d.text((10, 212), fit(ctx.values.get('title', '')), font=title_font, fill='white')
    return canvas


def render_idle(ctx: Context, warn=lambda w: None) -> 'Image.Image':
    """Between songs: the station's own picture, else its logo on its colour."""
    if not HAVE_PIL:
        raise RenderError('Slides need Pillow: install python3-pil (or pip install Pillow).')
    canvas = Image.new('RGBA', (W, H), rgba(ctx.options.get('idle_colour') or '#000000', (0, 0, 0, 255)))
    idle = ctx.assets.get('idle')
    if idle:
        try:
            place(canvas, load_image(idle), {'x': 0, 'y': 0, 'w': W, 'h': H, 'fit': 'cover'})
            return canvas
        except RenderError as e:
            warn(f'idle picture: {e}')
    logo = _asset(ctx, 'station:logo', warn)
    if logo is not None:
        place(canvas, logo, {'x': 20, 'y': 20, 'w': 280, 'h': 200, 'fit': 'contain'})
    return canvas


# ------------------------------------------------------------------------------------------------ encode
def encode(img: 'Image.Image', budget: int = DEFAULT_BUDGET) -> Tuple[bytes, str]:
    """PNG if it fits (lossless), then a palette PNG when the slide has few colours, then baseline JPEG
    at falling quality (receivers need baseline JPEG). Returns (bytes, 'png' | 'jpg')."""
    budget = max(2000, min(MAX_BYTES, int(budget or DEFAULT_BUDGET)))
    rgb = img.convert('RGB')
    if rgb.size != (W, H):
        rgb = rgb.resize((W, H), Image.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, 'PNG', optimize=True)
    if buf.tell() <= budget:
        return buf.getvalue(), 'png'
    if rgb.getcolors(256) is not None:
        buf = io.BytesIO()
        rgb.quantize(256).save(buf, 'PNG', optimize=True)
        if buf.tell() <= budget:
            return buf.getvalue(), 'png'
    best = b''
    for q in range(90, 19, -5):
        buf = io.BytesIO()
        rgb.save(buf, 'JPEG', quality=q, optimize=True, progressive=False)
        best = buf.getvalue()
        if len(best) <= budget:
            break
    return best, 'jpg'


def fit_slide(data: bytes, budget: int) -> Tuple[bytes, str]:
    """A ready-made slide from a URL: passed through when it is a 320x240 JPEG/PNG within the budget,
    otherwise resized and re-encoded."""
    kind = 'jpg' if data[:3] == b'\xff\xd8\xff' else 'png' if data[:8] == b'\x89PNG\r\n\x1a\n' else None
    if kind is None:
        raise RenderError('the slide is not a JPEG or PNG picture')
    if HAVE_PIL:
        img = load_image(data)
        progressive = kind == 'jpg' and Image.open(io.BytesIO(data)).info.get('progressive')
        if img.size == (W, H) and len(data) <= min(budget, MAX_BYTES) and not progressive:
            return data, kind
        canvas = Image.new('RGBA', (W, H), (0, 0, 0, 255))
        place(canvas, img, {'x': 0, 'y': 0, 'w': W, 'h': H, 'fit': 'contain'})
        return encode(canvas, budget)
    if len(data) > MAX_BYTES:
        raise RenderError('the slide is bigger than 50 kB')
    return data, kind


def png_bytes(img: 'Image.Image') -> bytes:
    buf = io.BytesIO()
    img.convert('RGB').save(buf, 'PNG')
    return buf.getvalue()
