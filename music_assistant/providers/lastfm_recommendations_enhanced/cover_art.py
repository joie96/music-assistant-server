"""Playlist cover rendering off the event loop."""

from colorsys import hls_to_rgb, rgb_to_hls
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from math import cos, pi, sin
from pathlib import Path
from random import Random
from re import findall

from PIL import Image, ImageDraw, ImageFont, ImageOps

CANVAS_SIZE = 1200
_MOTIF_GAP = 36
_TITLE_MOTIF_GAP = 80

TOP_INSET_HEIGHT = 210
PLACEHOLDER_COLORS = ("#2C2C2C", "#1F1F1F", "#151515", "#080808")


def build_split_cover_png(text_left: str, cover_images: list[bytes], text_right: str) -> bytes:
    """Render four artwork tiles and a curved title inset, filling missing tiles neutrally."""
    unique_images = list(dict.fromkeys(image for image in cover_images if image))[:4]
    canvas = Image.new("RGB", (CANVAS_SIZE, CANVAS_SIZE), "black")
    draw = ImageDraw.Draw(canvas)
    tile_width = CANVAS_SIZE // 2
    tile_height = (CANVAS_SIZE - TOP_INSET_HEIGHT) // 2
    for index in range(4):
        left = (index % 2) * tile_width
        top = TOP_INSET_HEIGHT + (index // 2) * tile_height
        draw.rectangle(
            (left, top, left + tile_width - 1, top + tile_height - 1),
            fill=PLACEHOLDER_COLORS[index],
        )
        if index < len(unique_images):
            with Image.open(BytesIO(unique_images[index])) as image:
                fitted = ImageOps.fit(
                    image.convert("RGB"),
                    (tile_width, tile_height),
                    method=Image.Resampling.LANCZOS,
                )
            canvas.paste(fitted, (left, top))
            fitted.close()
    points: list[tuple[float, float]] = [(0, 0), (CANVAS_SIZE, 0)]
    for step in range(65):
        progress = step / 64
        points.append(
            (
                CANVAS_SIZE * (1 - progress),
                TOP_INSET_HEIGHT + 132 * progress * (1 - progress),
            )
        )
    points.append((0, 0))
    draw.polygon(points, fill="black")
    left_font = _load_font(110)
    left_position = (70, 50)
    has_secondary = bool(text_right.strip())
    left_width = 520 if has_secondary else CANVAS_SIZE - 2 * left_position[0]
    left_label = fit_cover_text(text_left, left_font, left_width)
    draw.text(left_position, left_label, fill="white", font=left_font)
    if has_secondary:
        right_font = _load_font(78)
        right_label = fit_cover_text(text_right, right_font, 480)
        left_bounds = _text_ink_bounds(left_label, left_font)
        right_bounds = _text_ink_bounds(right_label, right_font)
        draw.text(
            (
                CANVAS_SIZE - left_position[0] - left_bounds[0] - right_bounds[2],
                left_position[1] + left_bounds[1] - right_bounds[1],
            ),
            right_label,
            fill="white",
            font=right_font,
        )
    with BytesIO() as buffer:
        canvas.save(buffer, format="PNG", optimize=True)
        result = buffer.getvalue()
    canvas.close()
    return result


SEASONAL_COLORS = (
    ("#FD4C3D", "#521307"),
    ("#FDFF75", "#54500D"),
    ("#2335B0", "#B5C9FF"),
    ("#FF9633", "#582809"),
    ("#FFCB25", "#593A00"),
    ("#A9EA37", "#264900"),
    ("#1BC978", "#00452E"),
    ("#16D6BD", "#004846"),
    ("#1BC8ED", "#003D55"),
    ("#408CFF", "#092C6E"),
    ("#8660F7", "#25125C"),
    ("#DB68F4", "#480D5F"),
    ("#FF67AF", "#600D3B"),
    ("#FF685E", "#671E25"),
)


def build_circle_with_motifs_cover_png(
    title: str, *, season_seed: str, portrait: bytes | None = None, is_dark: bool = False
) -> bytes:
    """Render a heading and scattered motifs around an optional bottom circle."""
    words = title.upper().split()
    lines = [" ".join(words)]
    if len(words) > 1:
        split = min(
            range(1, len(words)),
            key=lambda index: abs(len(" ".join(words[:index])) - len(" ".join(words[index:]))),
        )
        lines = [" ".join(words[:split]), " ".join(words[split:])]
    background, foreground = _select_cover_colors(title, SEASONAL_COLORS, is_dark)
    title_color = _contrasting_title_color(background)
    with Image.new("RGB", (CANVAS_SIZE, CANVAS_SIZE), background) as canvas, BytesIO() as buffer:
        draw = ImageDraw.Draw(canvas)
        font = _load_font(170)
        widest = max(font.getlength(line) for line in lines)
        if widest > 1040:
            font = _load_font(max(32, int(170 * 1040 / widest)))
        title_bottom = 0
        for index, line in enumerate(lines):
            label = fit_cover_text(line, font, 1040)
            position = (80, 85 + 187 * index)
            draw.text(position, label, font=font, fill=title_color, anchor="lt")
            title_bottom = max(
                title_bottom, draw.textbbox(position, label, font=font, anchor="lt")[3]
            )
        layout = Random(f"{season_seed}:{title}")  # noqa: S311
        if portrait is not None:
            _paste_bottom_circle(canvas, portrait, accent_color=foreground)
        draw.fontmode = "1"
        for center, radius in _scattered_motif_layout(
            layout,
            title_bottom=title_bottom,
            has_single_title_line=len(lines) == 1,
            has_portrait=portrait is not None,
        ):
            _draw_seasonal_motif(draw, season_seed, center, radius, foreground)
        canvas.save(buffer, format="PNG", optimize=True)
        return buffer.getvalue()


ARTIST_COVER_COLORS = (
    ("#CF9CFA", "#46225C"),
    ("#A9B1FB", "#262D65"),
    ("#C8FAF8", "#20524F"),
    ("#FEFF9E", "#505115"),
    ("#FD794C", "#5D2515"),
    ("#FFBDD9", "#602741"),
    ("#F8B3AE", "#632C31"),
    ("#FFC39D", "#633821"),
    ("#FFE29A", "#614819"),
    ("#D7EAA5", "#40501D"),
    ("#AEE6BB", "#265237"),
    ("#A5E6DC", "#20564C"),
    ("#AFDCF9", "#284A65"),
    ("#E8B6EA", "#572A59"),
)


def build_multiple_circles_with_motifs_cover_png(
    title: str,
    portraits: tuple[bytes | None, bytes | None, bytes | None],
    *,
    genre_tag: str = "",
    motif_seed: str = "",
    is_dark: bool = False,
) -> bytes:
    """Render a heading and genre motifs above three overlapping circular portraits."""
    background, foreground = _select_cover_colors(title, ARTIST_COVER_COLORS, is_dark)
    lead, left, right = portraits
    with Image.new("RGB", (CANVAS_SIZE, CANVAS_SIZE), background) as canvas, BytesIO() as buffer:
        draw = ImageDraw.Draw(canvas)
        font = _load_font(170)
        lines = _wrap_title_if_needed(title, font)
        widest = max(font.getlength(line) for line in lines)
        if widest > 1040:
            font = _load_font(max(32, int(170 * 1040 / widest)))
        title_color = _contrasting_title_color(background)
        title_bottom = 0
        for index, line in enumerate(lines):
            position = (80, 75 + 175 * index)
            label = fit_cover_text(line, font, 1040)
            draw.text(position, label, font=font, fill=title_color, anchor="lt")
            title_bottom = max(
                title_bottom, draw.textbbox(position, label, font=font, anchor="lt")[3]
            )
        layout = Random(motif_seed)  # noqa: S311
        motif_top = title_bottom + _TITLE_MOTIF_GAP
        if len(lines) > 1:
            motif_top = max(445, motif_top)
        _draw_genre_motifs(draw, layout, genre_tag, motif_top, foreground)
        side_diameter = 560
        side_top = CANVAS_SIZE - side_diameter + 69
        side_bleed = 54
        _paste_ellipse(
            canvas,
            left,
            (-side_bleed, side_top, side_diameter, side_diameter),
            accent_color=foreground,
        )
        _paste_ellipse(
            canvas,
            right,
            (CANVAS_SIZE + side_bleed - side_diameter, side_top, side_diameter, side_diameter),
            accent_color=foreground,
        )
        _paste_bottom_circle(canvas, lead, accent_color=foreground)
        canvas.save(buffer, format="PNG", optimize=True)
        return buffer.getvalue()


MOOD_COLORS = {
    "relax": (("#E3F2EC", "#1D9060"), ("#183429", "#77E4B6")),
    "focus": (("#E4EDF2", "#21698D"), ("#192B33", "#7BBEE0")),
    "energy": (("#F2ECE3", "#92611C"), ("#352918", "#E5B776")),
    "melancholy": (("#E4E7F1", "#223C8B"), ("#192033", "#7C95DF")),
    "love": (("#F1E4E7", "#89243D"), ("#331A20", "#DD7E96")),
    "party": (("#EEE4F2", "#72218C"), ("#2D1933", "#C77BE0")),
    "happy": (("#F2F0E3", "#907D1D"), ("#343018", "#E4D177")),
    "nostalgic": (("#F1EAE4", "#8A4E24"), ("#33241A", "#DDA57D")),
    "angry": (("#F2E3E3", "#911C1C"), ("#341818", "#E57676")),
    "epic": (("#F1E7E4", "#893925"), ("#321F1A", "#DC917F")),
}
_MOOD_SYMBOLS = {
    "relax": "\uea78",
    "focus": "\uf6e0",
    "energy": "\ue63c",
    "melancholy": "\uf6a3",
    "love": "\ue87e",
    "party": "\uea65",
    "happy": "\uf6a5",
    "nostalgic": "\ueb44",
    "angry": "\uf194",
    "epic": "\uf16a",
}


def build_mood_cover_png(mood_key: str, *, is_dark: bool = False) -> bytes:
    """Render the mood's original Material Symbol without artwork or localized text."""
    background, foreground = MOOD_COLORS[mood_key][is_dark]
    with Image.new("RGB", (CANVAS_SIZE, CANVAS_SIZE), background) as canvas, BytesIO() as buffer:
        draw = ImageDraw.Draw(canvas)
        draw.fontmode = "1"
        center = CANVAS_SIZE // 2
        draw.text(
            (center, center),
            _MOOD_SYMBOLS[mood_key],
            font=_load_material_font(round(CANVAS_SIZE * 0.44)),
            fill=foreground,
            anchor="mm",
        )
        canvas.save(buffer, format="PNG", optimize=True)
        return buffer.getvalue()


def fit_cover_text(
    value: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont, max_width: int
) -> str:
    """Keep a title on one line within its pixel budget, truncating only when necessary."""
    label = " ".join(value.split())
    if font.getlength(label) <= max_width:
        return label
    while label and font.getlength(label.rstrip() + "...") > max_width:
        label = label[:-1]
    return label.rstrip() + "..."


_BOTTOM_CIRCLE_DIAMETER = 720
_BOTTOM_CIRCLE_LEFT = (CANVAS_SIZE - _BOTTOM_CIRCLE_DIAMETER) // 2
_BOTTOM_CIRCLE_TOP = CANVAS_SIZE - _BOTTOM_CIRCLE_DIAMETER + 125


def _paste_bottom_circle(canvas: Image.Image, portrait: bytes | None, *, accent_color: str) -> None:
    """Place a circular portrait with a small crop at the bottom edge."""
    diameter = _BOTTOM_CIRCLE_DIAMETER
    _paste_ellipse(
        canvas,
        portrait,
        (_BOTTOM_CIRCLE_LEFT, _BOTTOM_CIRCLE_TOP, diameter, diameter),
        accent_color=accent_color,
    )


def _paste_ellipse(
    canvas: Image.Image,
    artwork: bytes | None,
    frame: tuple[int, int, int, int],
    *,
    accent_color: str,
) -> None:
    left, top, width, height = frame
    with Image.new("L", (width * 2, height * 2)) as outline:
        bounds = (0, 0, outline.width - 1, outline.height - 1)
        draw = ImageDraw.Draw(outline)
        draw.ellipse(bounds, fill=255)
        with outline.resize((width, height), Image.Resampling.LANCZOS) as mask:
            region = (left, top, left + width, top + height)
            if artwork is None:
                canvas.paste(accent_color, region, mask)
            else:
                with (
                    Image.open(BytesIO(artwork)) as image,
                    image.convert("RGB") as rgb,
                    ImageOps.fit(rgb, mask.size, Image.Resampling.LANCZOS) as fitted,
                ):
                    canvas.paste(fitted, (left, top), mask)


_GENRE_SYMBOLS = (
    ("\uea0b", {"metal", "metalcore", "rock", "punk"}),
    ("\uf16a", {"rap", "hiphop", "grime", "trap"}),
    ("\uea62", {"jazz", "bebop", "swing"}),
    ("\ue019", {"blues", "rockabilly"}),
    ("\ue87e", {"rnb", "soul", "funk", "gospel"}),
    ("\ue521", {"classical", "baroque", "orchestral", "piano"}),
    ("\uf15c", {"ambient", "downtempo", "chillout"}),
    ("\ue1b8", {"electronic", "electronica", "edm", "techno", "house", "synthpop"}),
    ("\ue03e", {"pop", "dancepop", "kpop", "jpop"}),
)


_DEFAULT_GENRE_SYMBOLS = ("\ue405", "\U000fffd8")
_DEFAULT_GENRE_TAGS = {
    "reggae",
    "dub",
    "ska",
    "dancehall",
    "rocksteady",
    "ragga",
    "dubwise",
    "folk",
    "neofolk",
    "folktronica",
    "country",
    "bluegrass",
    "americana",
    "dreampop",
    "shoegaze",
    "shoegazing",
    "etherealwave",
}


def _genre_symbols(genre_tag: str) -> tuple[str, ...]:
    words = set(findall(r"[^\W_]+", genre_tag.casefold().replace("r&b", "rnb")))
    if {"hip", "hop"} <= words:
        words.add("hiphop")
    if {"dream", "pop"} <= words or not _DEFAULT_GENRE_TAGS.isdisjoint(words):
        return _DEFAULT_GENRE_SYMBOLS
    return next(
        ((glyph,) for glyph, tags in _GENRE_SYMBOLS if not tags.isdisjoint(words)),
        _DEFAULT_GENRE_SYMBOLS,
    )


def _draw_genre_motifs(
    draw: ImageDraw.ImageDraw, layout: Random, genre_tag: str, top: int, color: str
) -> None:
    glyphs = _genre_symbols(genre_tag)
    glyph = glyphs[int(layout.random() * len(glyphs))]
    gap = _MOTIF_GAP
    bottom = _BOTTOM_CIRCLE_TOP - gap
    third = CANVAS_SIZE // 3
    draw.fontmode = "1"
    sizes = [layout.randint(58, 66), layout.randint(80, 88), layout.randint(102, 114)]
    layout.shuffle(sizes)
    zones = (
        (80, third - gap // 2),
        (third + gap // 2, 2 * third - gap // 2),
        (2 * third + gap // 2, CANVAS_SIZE - 80),
    )
    for (left, right), requested_size in zip(zones, sizes, strict=True):
        size = requested_size
        font = _load_material_font(size)
        ink_left, ink_top, ink_right, ink_bottom = draw.textbbox(
            (0, 0), glyph, font=font, anchor="lt"
        )
        while ink_bottom - ink_top > bottom - top:
            size -= 1
            font = _load_material_font(size)
            ink_left, ink_top, ink_right, ink_bottom = draw.textbbox(
                (0, 0), glyph, font=font, anchor="lt"
            )
        horizontal_slack = right - left - (ink_right - ink_left)
        vertical_slack = bottom - top - (ink_bottom - ink_top)
        horizontal = left - ink_left + round(layout.random() * horizontal_slack)
        vertical = top - ink_top + round(layout.random() * vertical_slack)
        draw.text((horizontal, vertical), glyph, font=font, fill=color, anchor="lt")


def _scattered_motif_layout(
    layout: Random, *, title_bottom: int, has_single_title_line: bool, has_portrait: bool
) -> list[tuple[tuple[int, int], int]]:
    gap = _MOTIF_GAP
    radii = [layout.randint(108, 118), layout.randint(78, 96), layout.randint(54, 68)]
    layout.shuffle(radii)
    side_right = _BOTTOM_CIRCLE_LEFT - gap
    motif_top = title_bottom + _TITLE_MOTIF_GAP
    side_top = motif_top if has_single_title_line else max(600, motif_top)
    middle_top = (
        motif_top if has_single_title_line else max(445 if has_portrait else 650, motif_top)
    )
    middle_bottom = _BOTTOM_CIRCLE_TOP - gap if has_portrait else 1040
    zones = (
        (gap, side_top, side_right, CANVAS_SIZE - gap),
        (CANVAS_SIZE - side_right, side_top, CANVAS_SIZE - gap, CANVAS_SIZE - gap),
        (350, middle_top, CANVAS_SIZE - 350, middle_bottom),
    )
    motifs = []
    # Account for the snowflake's stroke extending beyond its nominal radius.
    stroke_padding = 8
    for (left, top, right, bottom), requested_radius in zip(zones, radii, strict=True):
        radius_limit = (min(right - left, bottom - top) - 1) // 2 - stroke_padding
        if radius_limit <= 0:
            continue
        radius = min(requested_radius, radius_limit)
        extent = radius + stroke_padding
        center = (
            layout.randint(left + extent, right - extent - 1),
            layout.randint(top + extent, bottom - extent - 1),
        )
        motifs.append((center, radius))
    return motifs


_SEASONAL_SYMBOLS = {
    "new year": "\uea65",
    "spring": "\ue545",
    "summer": "\ue81a",
    "autumn": "\uefd8",
    "halloween": "\uf31d",
}


def _draw_seasonal_motif(
    draw: ImageDraw.ImageDraw, season_seed: str, center: tuple[int, int], radius: int, color: str
) -> None:
    if glyph := _SEASONAL_SYMBOLS.get(season_seed):
        draw.text(center, glyph, font=_load_material_font(2 * radius), fill=color, anchor="mm")
        return

    center_x, center_y = center

    def point(horizontal: float, vertical: float) -> tuple[float, float]:
        return center_x + radius * horizontal, center_y + radius * vertical

    def stroke(points: list[tuple[float, float]]) -> None:
        draw.line([point(*position) for position in points], fill=color, width=max(2, radius // 9))

    match season_seed:
        case "weihnachten" | "christmas":
            draw.polygon(
                [
                    point(0, -1),
                    point(0.23, -0.23),
                    point(1, 0),
                    point(0.23, 0.23),
                    point(0, 1),
                    point(-0.23, 0.23),
                    point(-1, 0),
                    point(-0.23, -0.23),
                ],
                fill=color,
            )
        case "winter":
            for index in range(6):
                angle = index * pi / 3
                horizontal, vertical = cos(angle), sin(angle)
                stroke([(0, 0), (horizontal, vertical)])
                stroke(
                    [
                        (horizontal * 0.78 - vertical * 0.24, vertical * 0.78 + horizontal * 0.24),
                        (horizontal * 0.5, vertical * 0.5),
                        (horizontal * 0.78 + vertical * 0.24, vertical * 0.78 - horizontal * 0.24),
                    ]
                )


def _wrap_title_if_needed(
    title: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont
) -> tuple[str, ...]:
    words = title.split()
    label = " ".join(words)
    if len(words) < 2 or font.getlength(label) <= 1040:
        return (label,)
    pairs = ((" ".join(words[:index]), " ".join(words[index:])) for index in range(1, len(words)))
    return min(pairs, key=lambda pair: max(map(font.getlength, pair)))


def _select_cover_colors(
    title: str, palette: tuple[tuple[str, str], ...], is_dark: bool
) -> tuple[str, str]:
    background, foreground = palette[sha256(title.encode()).digest()[0] % len(palette)]
    if not is_dark:
        return background, foreground
    hue, _, saturation = rgb_to_hls(*(channel / 255 for channel in bytes.fromhex(background[1:])))
    dark_background = hls_to_rgb(hue, 0.15, saturation * 0.55)
    light_foreground = hls_to_rgb(hue, 0.76, saturation)
    return (
        "#" + bytes(round(channel * 255) for channel in dark_background).hex(),
        "#" + bytes(round(channel * 255) for channel in light_foreground).hex(),
    )


def _contrasting_title_color(background: str) -> str:
    channels = [channel / 255 for channel in bytes.fromhex(background[1:])]
    linear = [
        channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
        for channel in channels
    ]
    luminance = sum(
        channel * weight for channel, weight in zip(linear, (0.2126, 0.7152, 0.0722), strict=True)
    )
    return "black" if luminance >= 0.179 else "white"


def _text_ink_bounds(
    label: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont
) -> tuple[int, int, int, int]:
    """Return visible glyph bounds, excluding padding in the font's layout box."""
    ink_bounds = font.getmask(label, mode="L").getbbox()
    if ink_bounds is None:
        return (0, 0, 0, 0)
    font_bounds = font.getbbox(label)
    return (
        font_bounds[0] + ink_bounds[0],
        font_bounds[1] + ink_bounds[1],
        font_bounds[0] + ink_bounds[2],
        font_bounds[1] + ink_bounds[3],
    )


FONT_CANDIDATES = (
    "tahomabd.ttf",
    "Tahoma Bold.ttf",
    "arialbd.ttf",
    "Arial Bold.ttf",
    "DejaVuSans-Bold.ttf",
    "LiberationSans-Bold.ttf",
    "NotoSans-Bold.ttf",
)


@lru_cache(maxsize=8)
def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load the same bold font candidates as the ListenBrainz cover renderer."""
    for name in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(name, size=size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


@lru_cache(maxsize=32)
def _load_material_font(size: int) -> ImageFont.FreeTypeFont:
    font = ImageFont.truetype(Path(__file__).with_name("material_mood_symbols.ttf"), size=size)
    font.set_variation_by_axes([1, 0, 48, 400])
    return font
