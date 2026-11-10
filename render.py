"""Cover rendering for ebook-cover-maker: fonts, wrapping, auto-size, saving.

Everything the GUI and the CLI share lives here. ``render(opts)`` returns a
Pillow image plus warnings; ``save_cover`` writes it without ever
overwriting an existing file.
"""
from __future__ import annotations

import io
import math
import os
import re
import sys
import tempfile
import threading
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field

import presets
import templates
from i18n import resource_dir


class _Deferred:
    """Stands in for a Pillow module until it is first used; that first attribute read calls
    load_heavy(), which puts the real module in its place."""

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, attr: str):
        load_heavy()
        return getattr(globals()[self._name], attr)


# Pillow takes a noticeable part of the start-up (and its DLLs even more in the exe), yet the
# window itself needs none of it: it is loaded in the background once the window is up
# (gui.launch), and anything that draws waits for it in load_heavy().
Image = _Deferred("Image")
ImageDraw = _Deferred("ImageDraw")
ImageFilter = _Deferred("ImageFilter")
ImageFont = _Deferred("ImageFont")
ImageOps = _Deferred("ImageOps")
_heavy_lock = threading.Lock()
_heavy_loaded = False


def load_heavy() -> None:
    """Import Pillow and replace the stand-ins. Safe from any thread: a second caller waits
    until the first is done. A failed import is raised to the caller and tried again next time."""
    global Image, ImageDraw, ImageFilter, ImageFont, ImageOps, _heavy_loaded
    if _heavy_loaded:
        return
    with _heavy_lock:
        if not _heavy_loaded:
            from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps
            _heavy_loaded = True


def preload_heavy() -> None:
    """For a background thread right after the window is shown. An error is left for the
    first real use, which reports it."""
    try:
        load_heavy()
    except Exception:
        pass


FONT_DIR = os.path.join(resource_dir(), "fonts")
LINE_SPACING = 1.25            # line height as a multiple of the font size
SHRINK_STEP = 0.92             # auto-size shrinks by this factor per attempt
DARKEN = 0.45                  # how much a background photo is darkened (0..1)
BG_LUM_MAX = 0.11              # after darkening, 90% of the photo has at most this relative luminance (0..1)
MIN_PUBLISHER_PX = 14          # a publisher name smaller than this is reported
BG_CACHE_SIZE = 3
MAX_TEXT = 1000              # characters kept per text field (a book title is never longer)
HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

# One token per CJK/Hangul/kana character, whitespace runs, or other runs.
_CJK = (
    "\u1100-\u11ff\u3040-\u30ff\u3130-\u318f\u3400-\u4dbf\u4e00-\u9fff"
    "\uac00-\ud7af\uf900-\ufaff\U00020000-\U0002ebef\u3000-\u303f\uff00-\uffef"
)
TOKEN_RE = re.compile(rf"\s+|[{_CJK}]|[^\s{_CJK}]+")
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_HANGUL_RE = re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]")
_HAN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002ebef]")
_CJK_CHAR_RE = re.compile(rf"[{_CJK}]")


class RenderError(Exception):
    """Something needed for rendering is missing (fonts, background image)."""


class FontMissing(RenderError):
    pass


class BackgroundOpenError(RenderError):
    pass


# ---------------------------------------------------------------- options
@dataclass
class Options:
    title: str = ""
    subtitle: str = ""
    author: str = ""
    publisher: str = ""
    series: str = ""
    volume: str = ""
    preset: str = presets.DEFAULT_PRESET
    width: int = 800
    height: int = 1200
    template: int = presets.DEFAULT_TEMPLATE
    color: int = presets.DEFAULT_COLOR
    bg_color: str = ""            # "#rrggbb" overrides the scheme, "" keeps it
    fg_color: str = ""
    bg_image: str = ""
    font: str = presets.DEFAULT_FONT
    fmt: str = presets.DEFAULT_FORMAT

    def validated(self) -> "Options":
        s = clean_text

        def path_s(v) -> str:
            return v.strip() if isinstance(v, str) else ""

        hexcolor = parse_color

        preset = self.preset if self.preset in presets.SIZE_PRESETS else presets.DEFAULT_PRESET
        size = presets.SIZE_PRESETS[preset]
        if size is None:
            width = _clamp_int(self.width, presets.MIN_SIDE, presets.MAX_SIDE, 800)
            height = _clamp_int(self.height, presets.MIN_SIDE, presets.MAX_SIDE, 1200)
        else:
            width, height = size
        try:
            template = int(self.template)
        except (TypeError, ValueError):
            template = presets.DEFAULT_TEMPLATE
        if template not in presets.TEMPLATE_IDS:
            template = presets.DEFAULT_TEMPLATE
        color = _clamp_int(self.color, 1, len(presets.COLOR_SCHEMES), presets.DEFAULT_COLOR)
        return Options(
            title=s(self.title), subtitle=s(self.subtitle), author=s(self.author),
            publisher=s(self.publisher), series=s(self.series), volume=s(self.volume),
            preset=preset, width=width, height=height, template=template, color=color,
            bg_color=hexcolor(self.bg_color), fg_color=hexcolor(self.fg_color),
            bg_image=path_s(self.bg_image),
            font=self.font if self.font in presets.FONT_FILES else presets.DEFAULT_FONT,
            fmt=self.fmt if self.fmt in presets.FORMATS else presets.DEFAULT_FORMAT,
        )

    def colors(self) -> tuple[str, str, str]:
        bg, fg, accent = presets.COLOR_SCHEMES[self.color - 1]
        return (self.bg_color or bg, self.fg_color or fg, accent)


def parse_color(value) -> str:
    """'#rrggbb', 'rrggbb' or '#rgb' -> '#rrggbb'; "" for anything that is not a color."""
    if not isinstance(value, str):
        return ""
    v = value.strip()
    v = v[1:] if v.startswith("#") else v
    if len(v) == 3:
        v = "".join(c * 2 for c in v)
    if len(v) == 6 and all(c in "0123456789abcdefABCDEF" for c in v):
        return "#" + v.lower()
    return ""


def clean_text(value) -> str:
    """Make typed or pasted text safe to draw.

    * composes decomposed Hangul and kana (text from macOS arrives as NFD and
      would otherwise draw as loose jamo)
    * drops control and invisible formatting characters (they draw as boxes)
    * turns tabs, no-break and ideographic spaces into plain spaces
    * keeps at most MAX_TEXT characters
    """
    if not isinstance(value, str):
        return ""
    out: list[str] = []
    for ch in unicodedata.normalize("NFC", value):
        if ch == "\n":
            out.append(ch)
            continue
        cat = unicodedata.category(ch)
        if cat in ("Zl", "Zp"):
            out.append("\n")
        elif cat == "Zs" or ch in "\t\v\f\x85":
            out.append(" ")
        elif cat in ("Cc", "Cf", "Cs"):
            continue
        else:
            out.append(ch)
    return "".join(out).strip()[:MAX_TEXT]


def _clamp_int(value, lo: int, hi: int, default: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


@dataclass
class RenderResult:
    image: Image.Image
    warnings: list[tuple[str, dict]] = field(default_factory=list)
    publisher_box: tuple[int, int, int, int] | None = None
    title_size: int = 0


# ---------------------------------------------------------------- fonts
# A font choice is a key (sans, sans_bold, serif) and a face index (0 JP, 1 KR, 2 SC). The files behind it are
# layers: the exe carries a file with the KR glyphs and, for JP and SC, a small file with only the characters
# whose glyph differs (tools/subset_fonts.py). A character comes from the first layer that has it. From a
# source tree without those files the original collections in fonts/ are used (one layer, face = TTC index);
# ECM_FONT_SOURCE=ttc forces that.
FONT_DIRS = (os.path.join(resource_dir(), "fontbuild"), FONT_DIR)
_font_cache: dict[tuple[str, int, int, int], ImageFont.FreeTypeFont] = {}
_cmap_cache: dict[tuple[str, int], set[int]] = {}
_layers_cache: dict[tuple[str, int], list[tuple[str, int]]] = {}
_unpack_lock = threading.Lock()


def _unpack(xz_path: str) -> str:
    """The LZMA-packed font file as a plain file (FreeType needs one). Done once per file and run."""
    import lzma

    if getattr(sys, "frozen", False):
        out_dir = os.path.join(resource_dir(), "fonts_unpacked")
    else:
        out_dir = os.path.join(tempfile.gettempdir(), "ebook-cover-maker-fonts")
    name = os.path.basename(xz_path)[:-3]
    st = os.stat(xz_path)
    dest = os.path.join(out_dir, f"{st.st_size}-{name}")
    with _unpack_lock:
        if not os.path.isfile(dest):
            os.makedirs(out_dir, exist_ok=True)
            tmp = f"{dest}.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                with lzma.open(xz_path, "rb") as src, open(tmp, "wb") as dst:
                    while True:
                        chunk = src.read(1 << 20)
                        if not chunk:
                            break
                        dst.write(chunk)
                os.replace(tmp, dest)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
    return dest


def _find(name: str) -> str | None:
    for d in FONT_DIRS:
        p = os.path.join(d, name)
        if os.path.isfile(p):
            return p
        if os.path.isfile(p + ".xz"):
            try:
                return _unpack(p + ".xz")
            except Exception:                       # damaged archive, disk full ...: report the font as missing
                return None
    return None


def font_layers(key: str, index: int) -> list[tuple[str, int]]:
    """(file, index inside the file) for each layer of a font choice, first = own glyphs."""
    ck = (key, index)
    got = _layers_cache.get(ck)
    if got is not None:
        return got
    layers: list[tuple[str, int]] = []
    if os.environ.get("ECM_FONT_SOURCE") != "ttc" and index in presets.FACE_NAMES:
        stem = presets.FONT_STEMS[key]
        names = [presets.FACE_NAMES[index]]
        if index != presets.BASE_FACE:
            names.append(presets.FACE_NAMES[presets.BASE_FACE])
        paths = [_find(f"{stem}-{n}.otf") for n in names]
        if all(paths):
            layers = [(p, 0) for p in paths]
    if not layers:
        ttc = os.path.join(FONT_DIR, presets.FONT_FILES[key])
        if not os.path.isfile(ttc):
            raise FontMissing(ttc)
        layers = [(ttc, index)]
    _layers_cache[ck] = layers
    return layers


def font_path(key: str) -> str:
    """A file that stands for this font in messages (the KR layer)."""
    try:
        return font_layers(key, presets.BASE_FACE)[-1][0]
    except FontMissing as exc:
        return str(exc)


def fonts_available() -> list[str]:
    """Font keys whose files are missing (empty list = all present)."""
    bad = []
    for k in presets.FONT_KEYS:
        try:
            font_layers(k, presets.BASE_FACE)
        except FontMissing:
            bad.append(k)
    return bad


def face_index(text: str) -> int:
    """Pick the regional face of the Noto CJK collection from the script used.
    Every face covers all CJK characters; only glyph shapes differ."""
    if _KANA_RE.search(text):
        return 0
    if _HANGUL_RE.search(text):
        return 1
    if _HAN_RE.search(text):
        return 2
    return 1


def load_font(key: str, index: int, size: int, layer: int = 0) -> ImageFont.FreeTypeFont:
    size = max(4, int(size))
    ck = (key, index, size, layer)
    f = _font_cache.get(ck)
    if f is None:
        path, ttc_index = font_layers(key, index)[layer]
        if not os.path.isfile(path):
            raise FontMissing(path)
        try:
            f = ImageFont.truetype(path, size, index=ttc_index)
        except OSError as exc:
            raise FontMissing(path) from exc
        if len(_font_cache) > 256:
            _font_cache.clear()
        _font_cache[ck] = f
    return f


def _cmap(path: str, ttc_index: int) -> set[int]:
    ck = (path, ttc_index)
    cm = _cmap_cache.get(ck)
    if cm is None:
        try:
            from fontTools.ttLib import TTFont

            tt = TTFont(path, fontNumber=ttc_index, lazy=True)
            cm = set((tt["cmap"].getBestCmap() or {}).keys())
            tt.close()
        except Exception:
            cm = set()
        _cmap_cache[ck] = cm
    return cm


def _locate(key: str, index: int, ch: str, strict: bool = False) -> int | None:
    """Layer of this font choice that has the character. Unknown coverage counts as covered
    (FreeType then shows .notdef) unless strict."""
    for i, (path, ttc_index) in enumerate(font_layers(key, index)):
        cm = _cmap(path, ttc_index)
        if (cm and ord(ch) in cm) or (not cm and not strict):
            return i
    return None


def split_runs(text: str, key: str, index: int) -> tuple[list[tuple[str, str, int]], str]:
    """Break text into (run, font_key, layer) pieces so each character is drawn from a layer that has it,
    and from another bundled font when the chosen one lacks it. Returns the runs and the characters no
    bundled font has (they render as boxes)."""
    runs: list[tuple[str, str, int]] = []
    missing: list[str] = []
    for ch in text:
        use, layer = key, _locate(key, index, ch)
        if layer is None:
            layer = 0
            if not ch.isspace():
                for alt in presets.FONT_KEYS:
                    if alt == key:
                        continue
                    found = _locate(alt, index, ch, strict=True)
                    if found is not None:
                        use, layer = alt, found
                        break
                else:
                    if ch not in missing:
                        missing.append(ch)
        if runs and runs[-1][1] == use and runs[-1][2] == layer:
            runs[-1] = (runs[-1][0] + ch, use, layer)
        else:
            runs.append((ch, use, layer))
    return runs, "".join(missing)


class Text:
    """A font choice (key + regional face + size) with measuring and drawing."""

    def __init__(self, key: str, index: int, size: int) -> None:
        self.key, self.index, self.size = key, index, max(4, int(size))
        self.font = load_font(key, index, self.size)
        self.ascent, self.descent = self.font.getmetrics()
        self.line_height = int(round(self.size * LINE_SPACING))

    def resized(self, size: int) -> "Text":
        return Text(self.key, self.index, size)

    def width(self, s: str) -> float:
        runs, _ = split_runs(s, self.key, self.index)
        return sum(load_font(k, self.index, self.size, ly).getlength(r) for r, k, ly in runs)

    def draw(self, draw: ImageDraw.ImageDraw, x: float, y_top: float, s: str, fill: str,
             shadow: str | None = None) -> None:
        """Draw one line with its top-left at (x, y_top)."""
        runs, _ = split_runs(s, self.key, self.index)
        base = y_top + self.ascent
        for r, k, ly in runs:
            f = load_font(k, self.index, self.size, ly)
            if shadow:
                off = max(1, self.size // 40)
                draw.text((x + off, base + off), r, font=f, fill=shadow, anchor="ls")
            draw.text((x, base), r, font=f, fill=fill, anchor="ls")
            x += f.getlength(r)


# ---------------------------------------------------------------- wrapping
def wrap(text: str, measure, max_width: float) -> list[str]:
    """Greedy word wrap. CJK characters break anywhere, Latin words at spaces,
    and a single word wider than the box is split between characters."""
    lines: list[str] = []
    for para in text.replace("\r", "").split("\n"):
        cur = ""
        for tok in TOKEN_RE.findall(para):
            if tok.isspace():
                if cur:
                    cur += " "
                continue
            cand = cur + tok
            if measure(cand) <= max_width:
                cur = cand
                continue
            if cur.strip():
                lines.append(cur.rstrip())
                cur = ""
            if measure(tok) <= max_width or len(tok) == 1:
                cur = tok
                continue
            for ch in tok:                          # oversized single token
                if cur and measure(cur + ch) > max_width:
                    lines.append(cur)
                    cur = ""
                cur += ch
        lines.append(cur.rstrip())
    while len(lines) > 1 and not lines[-1]:
        lines.pop()
    return lines


def fit_block(text: str, key: str, index: int, max_w: float, max_h: float, start: int,
              min_size: int, max_lines: int) -> tuple[Text, list[str], bool]:
    """Shrink from ``start`` until the wrapped text fits the box. Returns the
    Text (font at the final size), the lines, and whether it had to stop at
    ``min_size`` without fitting."""
    size = max(int(start), int(min_size))
    while True:
        tx, lines, fits = _try_size(text, key, index, size, max_w, max_h, max_lines)
        if fits:
            return _avoid_orphan(text, key, index, size, min_size, max_w, max_h, max_lines, tx, lines)
        if size <= min_size:
            return tx, lines, True
        size = max(int(min_size), int(size * SHRINK_STEP))


def _try_size(text: str, key: str, index: int, size: int, max_w: float, max_h: float,
              max_lines: int) -> tuple[Text, list[str], bool]:
    tx = Text(key, index, size)
    lines = wrap(text, tx.width, max_w)
    fits = len(lines) <= max_lines and len(lines) * tx.line_height <= max_h \
        and all(tx.width(ln) <= max_w for ln in lines)
    return tx, lines, fits


def _avoid_orphan(text, key, index, size, min_size, max_w, max_h, max_lines, tx, lines):
    """A last line of one or two characters looks broken. If shrinking a
    little removes a line, take the smaller size."""
    if len(lines) < 2 or len(lines[-1].strip()) > 2:
        return tx, lines, False
    for _ in range(3):
        size = max(int(min_size), int(size * SHRINK_STEP))
        tx2, lines2, fits = _try_size(text, key, index, size, max_w, max_h, max_lines)
        if fits and len(lines2) < len(lines):
            return tx2, lines2, False
        if size <= min_size:
            break
    return tx, lines, False


# ---------------------------------------------------------------- canvas
class Canvas:
    """What a template gets: the image, the options, colors, and text helpers
    that record warnings. Coordinates given to helpers are absolute pixels."""

    def __init__(self, image: Image.Image, opts: Options) -> None:
        self.image = image
        self.opts = opts
        self.w, self.h = image.size
        self.bg, self.fg, self.accent = opts.colors()
        self.has_image = False
        self.warnings: list[tuple[str, dict]] = []
        self.publisher_box: tuple[int, int, int, int] | None = None
        self.title_size = 0
        self.last_size = 0                     # font size of the last block drawn
        self.draw = ImageDraw.Draw(image)
        self._missing: list[str] = []
        # Text drawn straight onto a darkened photo must be light, whatever
        # the scheme's own text color is (a dark-text scheme is made for a
        # light solid background). A color the user picked is always honored.
        if opts.fg_color:
            self.photo_fg = opts.fg_color
        else:
            lighter = max((self.bg, self.fg), key=_luminance)
            self.photo_fg = lighter if _luminance(lighter) >= 0.6 else "#ffffff"

    @property
    def text_fg(self) -> str:
        """Color for text that sits directly on the background (photo or solid)."""
        return self.photo_fg if self.has_image else self.fg

    @property
    def series_fg(self) -> str:
        """The series line: accent on a solid color, light text on a photo."""
        return self.photo_fg if self.has_image else self.accent

    # sizes as fractions of the width keep every preset looking the same
    def px(self, frac: float) -> int:
        return max(1, int(round(self.w * frac)))

    def py(self, frac: float) -> int:
        return max(1, int(round(self.h * frac)))

    def shadow(self, wanted: bool = True) -> str | None:
        if not self.has_image or not wanted:
            return None
        return "#000000" if _luminance(self.fg) > 0.5 else "#ffffff"

    def rect(self, box: tuple[int, int, int, int], color: str, alpha: int = 255) -> None:
        if alpha >= 255:
            self.draw.rectangle(box, fill=color)
            return
        overlay = Image.new("RGBA", self.image.size, (0, 0, 0, 0))
        ImageDraw.Draw(overlay).rectangle(box, fill=_rgba(color, alpha))
        self.image.alpha_composite(overlay)
        self.draw = ImageDraw.Draw(self.image)

    def _note_missing(self, chars: str) -> None:
        for ch in chars:
            if ch not in self._missing:
                self._missing.append(ch)

    def block(self, text: str, key: str, box: tuple[int, int, int, int], start: int,
              min_size: int, max_lines: int, color: str, align: str = "center",
              valign: str = "top", is_title: bool = False,
              shadow: bool = True, cut_warning: str | None = None) -> tuple[int, int, int, int] | None:
        """Wrap and auto-size ``text`` into ``box``. Returns the drawn bbox.

        A title that does not fit even at the smallest size is drawn anyway
        and reported (``warn_title_long``). Other fields that do not fit are
        cut with an ellipsis and reported with ``cut_warning``, so they can
        never run into the neighbouring text."""
        if not text:
            return None
        x0, y0, x1, y1 = box
        index = face_index(text)
        tx, lines, too_small = fit_block(text, key, index, x1 - x0, y1 - y0, start, min_size, max_lines)
        if is_title:
            self.title_size = tx.size
            if too_small:
                self.warnings.append(("warn_title_long", {}))
        elif too_small and cut_warning:
            keep = max(1, min(max_lines, int((y1 - y0) // tx.line_height)))
            lines = _ellipsize(lines, keep, tx, x1 - x0)
            self.warnings.append((cut_warning, {}))
        _, missing = split_runs(text, key, index)
        self._note_missing(missing)
        self.last_size = tx.size
        total_h = len(lines) * tx.line_height
        if valign == "middle":
            y = y0 + max(0, (y1 - y0 - total_h) // 2)
        elif valign == "bottom":
            y = y1 - total_h
        else:
            y = y0
        top = y
        widest = 0.0
        for ln in lines:
            wdt = tx.width(ln)
            widest = max(widest, wdt)
            if align == "center":
                x = x0 + (x1 - x0 - wdt) / 2
            elif align == "right":
                x = x1 - wdt
            else:
                x = x0
            tx.draw(self.draw, x, y, ln, color, self.shadow(shadow))
            y += tx.line_height
        if align == "center":
            bx0 = int(x0 + (x1 - x0 - widest) / 2)
        elif align == "right":
            bx0 = int(x1 - widest)
        else:
            bx0 = x0
        return (bx0, top, int(bx0 + widest), y)

    def vertical(self, text: str, key: str, x0: int, y0: int, max_h: int, start: int,
                 min_size: int, max_cols: int, color: str, is_title: bool = False) -> int:
        """Draw ``text`` top-to-bottom in columns starting at x0 (columns run
        right-to-left, the traditional order). Latin runs are rotated 90\u00b0.
        Returns the right edge of the drawn area."""
        if not text:
            return x0
        index = face_index(text)
        size = max(int(start), int(min_size))
        while True:
            tx = Text(key, index, size)
            cols, cell, overflow = _vertical_layout(text, tx, max_h)
            if (len(cols) <= max_cols and not overflow) or size <= min_size:
                break
            size = max(int(min_size), int(size * SHRINK_STEP))
        if overflow:
            # one unbroken word still taller than the box at the smallest
            # size: break it between characters so nothing leaves the cover
            cols, cell, overflow = _vertical_layout(text, tx, max_h, split=True)
        if is_title:
            self.title_size = size
            if len(cols) > max_cols:
                self.warnings.append(("warn_title_long", {}))
        _, missing = split_runs(text, key, index)
        self._note_missing(missing)
        colw = int(size * 1.2)
        n = len(cols)
        for ci, col in enumerate(cols):
            cx = x0 + (n - 1 - ci) * colw + colw // 2
            y = y0
            for item, length in col:
                if _CJK_CHAR_RE.match(item) or len(item) == 1:
                    tx.draw(self.draw, cx - tx.width(item) / 2, y, item, color, self.shadow())
                else:
                    self._paste_rotated(item, tx, cx, y, color)
                y += length
        return x0 + n * colw

    def _paste_rotated(self, s: str, tx: Text, cx: int, y: int, color: str) -> None:
        wdt = int(tx.width(s)) + 4
        tmp = Image.new("RGBA", (wdt, tx.line_height + 4), (0, 0, 0, 0))
        tx.draw(ImageDraw.Draw(tmp), 2, 2, s, color, self.shadow())
        rot = tmp.rotate(-90, expand=True)
        self.image.alpha_composite(rot, (int(cx - rot.width / 2), int(y)))
        self.draw = ImageDraw.Draw(self.image)

    def publisher(self, color: str, strip: str | None = None, strip_alpha: int = 255,
                  shadow: bool = True) -> None:
        """The publisher name, always inside the bottom 10% of the cover."""
        name = self.opts.publisher
        zone_top = int(self.h * (1 - presets.PUBLISHER_ZONE))
        if strip:
            self.rect((0, zone_top, self.w, self.h), strip, strip_alpha)
        if not name:
            return
        pad = self.py(0.02)
        box = (self.px(0.08), zone_top + pad, self.w - self.px(0.08), self.h - pad)
        bbox = self.block(name, "sans", box, self.py(0.03), self.py(0.012), 1, color,
                          align="center", valign="middle", shadow=shadow)
        self.publisher_box = bbox
        if self.last_size < MIN_PUBLISHER_PX:
            self.warnings.append(("warn_publisher_small", {"size": self.last_size}))

    def publisher_check(self) -> None:
        """Never trust the layout: verify the drawn publisher sits in the zone."""
        if not self.opts.publisher:
            return
        box = self.publisher_box
        zone_top = int(self.h * (1 - presets.PUBLISHER_ZONE))
        if box is None or box[1] < zone_top or box[3] > self.h:
            self.warnings.append(("warn_publisher_zone", {}))

    def finish(self) -> None:
        if self._missing:
            self.warnings.append(("warn_font_missing", {"chars": "".join(self._missing)}))


def _ellipsize(lines: list[str], keep: int, tx: Text, max_w: float) -> list[str]:
    """Keep the first ``keep`` lines; the last one ends with an ellipsis."""
    if len(lines) <= keep and all(tx.width(ln) <= max_w for ln in lines):
        return lines
    out = lines[:keep]
    last = out[-1] if out else ""
    if len(lines) > keep:
        last = last.rstrip() + "\u2026"
    while len(last) > 1 and tx.width(last) > max_w:
        last = last[:-2].rstrip() + "\u2026"
    out[-1] = last
    return out


def _vertical_layout(text: str, tx: Text, max_h: int,
                     split: bool = False) -> tuple[list[list[tuple[str, int]]], int, bool]:
    """Split text into columns of (item, length). CJK characters take one
    cell each; a Latin run takes its rotated width. Returns the columns, the
    cell size, and whether some item is taller than ``max_h`` (``split=True``
    breaks such items between characters so that never happens)."""
    cell = int(tx.size * 1.12)

    def length_of(tok: str) -> int:
        # must match how Canvas.vertical draws: CJK characters and single
        # characters stand upright in one cell; longer Latin runs are rotated
        if _CJK_CHAR_RE.match(tok) or len(tok) == 1:
            return cell
        return int(tx.width(tok)) + cell // 4

    items: list[tuple[str, int]] = []
    for tok in TOKEN_RE.findall(text.replace("\n", " ")):
        if tok.isspace():
            items.append((" ", cell // 2))
        else:
            length = length_of(tok)
            if split and length > max_h and len(tok) > 1:
                piece = ""
                for ch in tok:
                    if piece and length_of(piece + ch) > max_h:
                        items.append((piece, length_of(piece)))
                        piece = ""
                    piece += ch
                if piece:
                    items.append((piece, length_of(piece)))
            else:
                items.append((tok, length))
    cols: list[list[tuple[str, int]]] = [[]]
    used = 0
    overflow = False
    for item, length in items:
        if used + length > max_h and cols[-1]:
            cols.append([])
            used = 0
            if item == " ":
                continue
        if length > max_h:
            overflow = True
        cols[-1].append((item, length))
        used += length
    return cols, cell, overflow


def _luminance(hexcolor: str) -> float:
    r, g, b = (int(hexcolor[i:i + 2], 16) / 255 for i in (1, 3, 5))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _rgba(hexcolor: str, alpha: int) -> tuple[int, int, int, int]:
    return (int(hexcolor[1:3], 16), int(hexcolor[3:5], 16), int(hexcolor[5:7], 16), alpha)


# ---------------------------------------------------------------- background
_bg_cache: "OrderedDict[tuple, tuple[Image.Image, list]]" = OrderedDict()
_bg_lock = threading.Lock()


def load_background(path: str, w: int, h: int) -> tuple[Image.Image, list[tuple[str, dict]]]:
    """Crop the user's photo to the cover size (centered) and darken it so
    light text stays readable. Upscaled photos are blurred and reported.

    The result is cached per file (path, mtime, size) and cover size, so the
    live preview does not decode a 20 MB photo on every keystroke. Callers
    must not modify the returned image."""
    try:
        st = os.stat(path)
    except OSError as exc:
        raise BackgroundOpenError(path) from exc
    key = (os.path.abspath(path), st.st_mtime_ns, st.st_size, w, h)
    with _bg_lock:
        hit = _bg_cache.get(key)
        if hit is not None:
            _bg_cache.move_to_end(key)
            return hit[0], list(hit[1])
    img, warnings = _build_background(path, w, h)
    with _bg_lock:
        _bg_cache[key] = (img, list(warnings))
        while len(_bg_cache) > BG_CACHE_SIZE:
            _bg_cache.popitem(last=False)
    return img, warnings


_LINEAR = [(c / 255 / 12.92 if c / 255 <= 0.03928 else ((c / 255 + 0.055) / 1.055) ** 2.4) for c in range(256)]


def _luminance_p90(img: Image.Image) -> float:
    """90th percentile of WCAG relative luminance over a small copy of ``img``."""
    small = img.copy()
    small.thumbnail((96, 96))
    data = small.convert("RGB").tobytes()
    lin = _LINEAR
    lums = sorted(0.2126 * lin[data[i]] + 0.7152 * lin[data[i + 1]] + 0.0722 * lin[data[i + 2]]
                  for i in range(0, len(data), 3))
    return lums[min(len(lums) - 1, int(len(lums) * 0.9))] if lums else 0.0


def _to_rgb(img: Image.Image) -> Image.Image:
    """convert("RGB") clips 16-bit and float images to white; stretch them
    to 8 bits first so a 16-bit scan keeps its tones."""
    if img.mode in ("I", "I;16", "I;16L", "I;16B", "I;16N", "F"):
        lo, hi = img.getextrema()
        if hi > lo:
            scale = 255.0 / (hi - lo)
            if img.mode.startswith("I;16"):
                img = img.convert("I")                 # so point() accepts a scale and offset
            img = img.point(lambda v: v * scale - lo * scale)
        return img.convert("L").convert("RGB")
    return img.convert("RGB")


def _build_background(path: str, w: int, h: int) -> tuple[Image.Image, list[tuple[str, dict]]]:
    warnings: list[tuple[str, dict]] = []
    try:
        with Image.open(path) as src:
            try:
                turned = src.getexif().get(0x0112, 1) in (5, 6, 7, 8)
            except Exception:
                turned = False
            raw_w, raw_h = src.size
            sw, sh = (raw_h, raw_w) if turned else (raw_w, raw_h)
            scale = max(w / sw, h / sh)
            if scale < 1.0 and src.format == "JPEG":
                # let the JPEG decoder shrink by 1/2, 1/4 or 1/8 while reading
                tw, th = math.ceil(sw * scale), math.ceil(sh * scale)
                try:
                    src.draft("RGB", (th, tw) if turned else (tw, th))
                except Exception:
                    pass
            img = ImageOps.exif_transpose(src)
            img = _to_rgb(img)
    except Exception as exc:
        raise BackgroundOpenError(path) from exc
    img = ImageOps.fit(img, (w, h), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    if scale > 1.0:
        img = img.filter(ImageFilter.GaussianBlur(radius=min(12.0, 1.0 + scale)))
        warnings.append(("warn_bg_low_res", {"width": sw, "height": sh}))
    img = Image.blend(img, Image.new("RGB", (w, h), "#000000"), DARKEN)
    # a white photo is still far too bright for light text after a fixed
    # blend: pull it down until 90% of the pixels are dark enough that light
    # text reaches about 5:1 contrast (measured in WCAG relative luminance,
    # where saturated greens are brighter than a plain gray of equal "L")
    for _ in range(3):
        p90 = _luminance_p90(img)
        if p90 <= BG_LUM_MAX:
            break
        factor = (BG_LUM_MAX / p90) ** (1 / 2.2)
        img = img.point([int(i * factor) for i in range(256)] * 3)
    return img, warnings


# ---------------------------------------------------------------- render
def render(opts: Options) -> RenderResult:
    load_heavy()                                # pressed right after the window opened: wait for Pillow here
    opts = opts.validated()
    w, h = opts.width, opts.height
    bg, fg, accent = opts.colors()
    warnings: list[tuple[str, dict]] = []
    if opts.bg_image:
        base, warnings = load_background(opts.bg_image, w, h)
        image = base.convert("RGBA")
    else:
        image = Image.new("RGBA", (w, h), bg)
    cv = Canvas(image, opts)
    cv.has_image = bool(opts.bg_image)
    cv.warnings.extend(warnings)
    templates.LAYOUTS[opts.template](cv)
    cv.publisher_check()
    cv.finish()
    return RenderResult(image=image.convert("RGB"), warnings=cv.warnings,
                        publisher_box=cv.publisher_box, title_size=cv.title_size)


def publisher_in_zone(result: RenderResult) -> bool:
    return not any(k == "warn_publisher_zone" for k, _ in result.warnings)


# ---------------------------------------------------------------- saving
def unique_path(path: str) -> str:
    """cover.jpg -> cover(2).jpg -> cover(3).jpg while the name is taken (by
    anything, folders included)."""
    if not os.path.lexists(path):
        return path
    base, ext = os.path.splitext(path)
    n = 2
    while True:
        cand = f"{base}({n}){ext}"
        if not os.path.lexists(cand):
            return cand
        n += 1


def normalize_output(path: str, fmt: str) -> str:
    """Make the extension match the format ("cover" -> "cover.jpg")."""
    base, ext = os.path.splitext(path)
    want = ".png" if fmt == "png" else ".jpg"
    if ext.lower() in (".jpg", ".jpeg") and fmt == "jpg":
        return path
    if ext.lower() == ".png" and fmt == "png":
        return path
    return path + want if ext.lower() not in (".jpg", ".jpeg", ".png") else base + want


def to_bytes(image: Image.Image, fmt: str) -> bytes:
    buf = io.BytesIO()
    if fmt == "png":
        image.convert("RGB").save(buf, format="PNG", optimize=True)
    else:
        image.convert("RGB").save(buf, format="JPEG", quality=presets.JPEG_QUALITY, optimize=True,
                                  subsampling=0)
    return buf.getvalue()


def new_temp_file(folder: str) -> tuple[int, str]:
    """A fresh, uniquely named .part file next to the final destination."""
    return tempfile.mkstemp(dir=folder or ".", prefix=".", suffix=".part")


def move_no_overwrite(tmp: str, path: str) -> str:
    """Move ``tmp`` to ``path`` without ever replacing something that is
    already there: cover.jpg -> cover(2).jpg -> cover(3).jpg. The move itself
    refuses to overwrite, so two processes saving at once get different
    names. Returns the final path."""
    base, ext = os.path.splitext(path)
    n = 1
    cand = path
    retries = 0
    while True:
        try:
            if os.name == "nt":
                os.rename(tmp, cand)            # fails if the target exists
            else:
                os.link(tmp, cand)              # same: never replaces
                os.unlink(tmp)
            return cand
        except FileExistsError:
            pass
        except PermissionError:
            if not os.path.lexists(cand):       # a sharing violation, not a name clash
                retries += 1
                if retries > 20:
                    raise
                time.sleep(0.01)
                continue
        n += 1
        cand = f"{base}({n}){ext}"
        retries = 0


def save_bytes(data: bytes, path: str) -> str:
    """Write ``data`` to a temp file, then move it to ``path`` (numbered if
    taken). A crash or a full disk never leaves a half-written result or a
    stray .part file behind."""
    path = os.path.abspath(path)
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = new_temp_file(folder)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return move_no_overwrite(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_cover(image: Image.Image, path: str, fmt: str) -> str:
    """Save the cover; see save_bytes. Returns the final path."""
    return save_bytes(to_bytes(image, fmt), normalize_output(os.path.abspath(path), fmt))
