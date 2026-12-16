"""Pixel and label contracts for generated playlist covers."""

from io import BytesIO
from random import Random

import pytest
from PIL import Image, ImageChops, ImageDraw, ImageFont

from music_assistant.providers.lastfm_recommendations_enhanced.cover_art import (
    CANVAS_SIZE,
    PLACEHOLDER_COLORS,
    TOP_INSET_HEIGHT,
    _draw_genre_motifs,
    _draw_seasonal_motif,
    _genre_symbols,
    _load_material_font,
    build_circle_with_motifs_cover_png,
    build_multiple_circles_with_motifs_cover_png,
    build_split_cover_png,
    fit_cover_text,
)


def image_bytes(color: str) -> bytes:
    """Return a small real PNG for an artwork tile."""
    with Image.new("RGB", (30, 20), color) as image, BytesIO() as buffer:
        image.save(buffer, format="PNG")
        return buffer.getvalue()


@pytest.mark.parametrize("is_dark", [False, True])
def test_cover_layers_three_cropped_circles(is_dark: bool) -> None:
    """Crop three circles at the bottom and let the lead rise above the sides."""
    portraits = (image_bytes("red"), image_bytes("green"), image_bytes("blue"))
    with Image.open(
        BytesIO(
            build_multiple_circles_with_motifs_cover_png("Indie Rock", portraits, is_dark=is_dark)
        )
    ) as cover:
        background = cover.getpixel((0, 0))
        with cover.crop((80, 85, 1120, 300)) as title:
            assert _contains_neutral_title_ink(title, is_dark)
        with cover.crop((80, 250, 1120, 445)) as second_line:
            assert not _contains_neutral_title_ink(second_line, is_dark)
        assert cover.getpixel((200, 860)) == (0, 128, 0)
        assert cover.getpixel((1000, 860)) == (0, 0, 255)
        assert cover.getpixel((400, 900)) == (255, 0, 0)
        assert cover.getpixel((800, 900)) == (255, 0, 0)
        assert cover.getpixel((600, 630)) == (255, 0, 0)
        assert cover.getpixel((226, 685)) == background
        assert cover.getpixel((974, 685)) == background
        assert cover.getpixel((226, 730)) == (0, 128, 0)
        assert cover.getpixel((974, 730)) == (0, 0, 255)
        assert cover.getpixel((0, 989)) == (0, 128, 0)
        assert cover.getpixel((CANVAS_SIZE - 1, 989)) == (0, 0, 255)
        bottom = CANVAS_SIZE - 1
        assert cover.getpixel((226, bottom)) == (0, 128, 0)
        assert cover.getpixel((600, bottom)) == (255, 0, 0)
        assert cover.getpixel((974, bottom)) == (0, 0, 255)
        for point in ((0, 810), (1199, 810), (100, 620), (1100, 620)):
            assert cover.getpixel(point) == background


def test_layered_portrait_cover_wraps_long_title_above_portraits() -> None:
    """Keep both lines legible without letting the title touch the portrait band."""
    payload = build_multiple_circles_with_motifs_cover_png(
        "Alternative Progressive Rock", (None, None, None)
    )
    with Image.open(BytesIO(payload)) as cover:
        for top, bottom in ((75, 250), (250, 425)):
            with cover.crop((80, top, 1120, bottom)) as title:
                assert _contains_neutral_title_ink(title, is_dark=False)
        with cover.crop((0, 425, CANVAS_SIZE, 445)) as gap:
            assert gap.getcolors(maxcolors=1) == [(CANVAS_SIZE * 20, cover.getpixel((0, 0)))]


@pytest.mark.parametrize("is_dark", [False, True])
def test_portrait_circles_have_no_border(is_dark: bool) -> None:
    """Show portrait color just inside each arc and along the cropped bottom edge."""
    portrait = image_bytes("red")
    title = "Jazz Mix"
    examples = (
        (
            build_circle_with_motifs_cover_png(
                title, season_seed="", portrait=portrait, is_dark=is_dark
            ),
            ((600, 605),),
        ),
        (
            build_multiple_circles_with_motifs_cover_png(
                title, (portrait, portrait, portrait), is_dark=is_dark
            ),
            ((600, 605), (226, 709), (974, 709)),
        ),
    )
    for payload, tops in examples:
        with Image.open(BytesIO(payload)) as cover:
            for center, top in tops:
                assert cover.getpixel((center, top + 1)) == (255, 0, 0)
                assert cover.getpixel((center, CANVAS_SIZE - 1)) == (255, 0, 0)


@pytest.mark.parametrize(
    ("tag", "glyph"),
    [
        ("Progressive Metal", "\uea0b"),
        ("indie-rock", "\uea0b"),
        ("alternative hip-hop", "\uf16a"),
        ("hip hop", "\uf16a"),
        ("grime", "\uf16a"),
        ("trap", "\uf16a"),
        ("rap", "\uf16a"),
        ("jazz", "\uea62"),
        ("delta blues", "\ue019"),
        ("R&B", "\ue87e"),
        ("ambient electronic", "\uf15c"),
        ("synthpop", "\ue1b8"),
        ("deep house", "\ue1b8"),
        ("classical", "\ue521"),
        ("dance pop", "\ue03e"),
    ],
)
def test_genre_motifs_use_real_material_glyphs(tag: str, glyph: str) -> None:
    """Use a bundled Material Symbol rather than the missing-glyph shape."""
    font = _load_material_font(110)
    assert _genre_symbols(tag) == (glyph,)
    assert font.getmask(glyph).getbbox() is not None
    assert bytes(font.getmask(glyph)) != bytes(font.getmask("\uffff"))


@pytest.mark.parametrize(
    "tag",
    [
        "roots reggae",
        "ska punk",
        "indie folk",
        "folk metal",
        "dream pop",
        "dreampop",
        "shoegaze",
        "experimental",
        "",
    ],
)
def test_genre_motifs_use_music_note_choices_for_default_tags(tag: str) -> None:
    """Use both bundled note glyphs instead of a generic matching genre symbol."""
    glyphs = _genre_symbols(tag)
    assert glyphs == ("\ue405", "\U000fffd8")
    font = _load_material_font(110)
    for glyph in glyphs:
        assert font.getmask(glyph).getbbox() is not None
        assert bytes(font.getmask(glyph)) != bytes(font.getmask("\uffff"))


def test_genre_motifs_use_the_same_random_stream_for_different_glyphs() -> None:
    """Keep glyph selection and available space from changing the layout draws."""
    metal_layout = Random(31)  # noqa: S311
    fallback_layout = Random(31)  # noqa: S311
    with Image.new("RGB", (CANVAS_SIZE, CANVAS_SIZE)) as canvas:
        draw = ImageDraw.Draw(canvas)
        _draw_genre_motifs(draw, metal_layout, "metal", 300, "red")
        _draw_genre_motifs(draw, fallback_layout, "folk", 460, "blue")
    assert metal_layout.getstate() == fallback_layout.getstate()


def test_genre_motifs_randomize_three_positions_without_changing_between_themes() -> None:
    """Place three different-sized motifs above the lead portrait with clear gaps."""
    layouts = []
    for seed in ("first artist", "second artist"):
        theme_layouts = []
        for is_dark in (False, True):
            payload = build_multiple_circles_with_motifs_cover_png(
                "Progressive Symphonic Metal",
                (None, None, None),
                genre_tag="metal",
                motif_seed=seed,
                is_dark=is_dark,
            )
            with Image.open(BytesIO(payload)) as cover, cover.crop((0, 425, 1200, 600)) as band:
                with (
                    Image.new("RGB", band.size, cover.getpixel((0, 0))) as background,
                    ImageChops.difference(band, background) as difference,
                ):
                    positions = []
                    for start, end in ((0, 382), (418, 782), (818, 1200)):
                        with difference.crop((start, 0, end, 175)) as zone:
                            bounds = zone.getbbox()
                            assert bounds is not None
                            assert 20 <= bounds[1] < bounds[3] <= 144
                            positions.append(bounds)
                    for start, end in ((382, 418), (782, 818)):
                        with difference.crop((start, 0, end, 175)) as gap:
                            assert gap.getbbox() is None
                heights = sorted(bottom - top for _, top, _, bottom in positions)
                assert heights[1] - heights[0] >= 8
                assert heights[2] - heights[1] >= 8
                theme_layouts.append(positions)
        assert theme_layouts[0] == theme_layouts[1]
        layouts.append(theme_layouts[0])
    assert all(first != second for first, second in zip(*layouts, strict=True))


def test_cover_has_four_real_tiles_and_listenbrainz_title_inset() -> None:
    """Keep all four artwork tiles and the curved black inset in stable positions."""
    colors = ("red", "green", "blue", "yellow")
    payload = build_split_cover_png("Genre", [image_bytes(color) for color in colors], "Jazz")
    with Image.open(BytesIO(payload)) as cover:
        assert cover.size == (CANVAS_SIZE, CANVAS_SIZE)
        assert cover.format == "PNG"
        for point, color in zip(
            [(300, 450), (900, 450), (300, 950), (900, 950)], colors, strict=True
        ):
            assert cover.getpixel(point) == Image.new("RGB", (1, 1), color).getpixel((0, 0))
        assert cover.getpixel((600, TOP_INSET_HEIGHT + 15)) == (0, 0, 0)
        assert cover.getpixel((10, TOP_INSET_HEIGHT - 3)) == (0, 0, 0)
        assert cover.getpixel((10, TOP_INSET_HEIGHT + 15)) == (255, 0, 0)
        assert max(cover.crop((70, 50, 590, 185)).convert("L").getextrema()) == 255
        assert max(cover.crop((650, 100, 1130, 185)).convert("L").getextrema()) == 255


@pytest.mark.parametrize("title", ["Jazzy Christmas", "Weihnachten Jazz"])
@pytest.mark.parametrize("is_dark", [False, True])
def test_seasonal_cover_uses_two_title_lines_and_stars(title: str, is_dark: bool) -> None:
    """Keep the heading and graphic separate on a square PNG without external art."""
    payload = build_circle_with_motifs_cover_png(title, season_seed="weihnachten", is_dark=is_dark)
    with Image.open(BytesIO(payload)) as cover:
        assert cover.size == (CANVAS_SIZE, CANVAS_SIZE)
        assert cover.format == "PNG"
        background = cover.getpixel((0, 0))
        for top in (85, 272):
            with cover.crop((80, top, 1120, top + 175)) as heading:
                assert _contains_neutral_title_ink(heading, is_dark)
        with cover.crop((0, 500, CANVAS_SIZE, CANVAS_SIZE)) as decoration:
            assert len(decoration.getcolors(maxcolors=2) or ()) == 2
            assert decoration.getpixel((0, 0)) == background


def test_seasonal_portrait_keeps_original_color_and_has_variable_surrounding_motifs() -> None:
    """Crop the centered portrait at the bottom and keep motifs stable across themes."""
    portrait = image_bytes("black")
    layouts = set()
    for title in ("Christmas Jazz", "Christmas Rock", "Christmas Soul", "Christmas Pop"):
        theme_layouts = []
        for is_dark in (False, True):
            payload = build_circle_with_motifs_cover_png(
                title, season_seed="weihnachten", portrait=portrait, is_dark=is_dark
            )
            with Image.open(BytesIO(payload)) as cover:
                middle = CANVAS_SIZE // 2
                edge = CANVAS_SIZE - 1
                background = cover.getpixel((0, 0))
                for offset in (-320, 320):
                    assert cover.getpixel((middle + offset, 965)) == (0, 0, 0)
                    assert cover.getpixel((middle + offset, edge)) == background
                for offset in (-255, 255):
                    assert cover.getpixel((middle + offset, edge)) == (0, 0, 0)
                    assert cover.getpixel((middle + offset, 650)) == background
                with cover.crop((0, 500, CANVAS_SIZE, CANVAS_SIZE)) as decoration:
                    colors = decoration.getcolors(maxcolors=1024) or ()
                _, accent = max(
                    (count, color)
                    for count, color in colors
                    if color not in (background, (0, 0, 0))
                )
                probes = tuple(
                    cover.getpixel((x, row)) == accent
                    for row in range(500, CANVAS_SIZE, 11)
                    for x in range(0, CANVAS_SIZE, 11)
                )
                theme_layouts.append(probes)
        assert theme_layouts[0] == theme_layouts[1]
        layouts.add(theme_layouts[0])
    assert len(layouts) == 4


def test_seasonal_cover_motif_depends_on_seed_not_title() -> None:
    """Give every season a distinct motif even when the playlist name is identical."""
    motifs = set()
    for seed in ("weihnachten", "new year", "winter", "spring", "summer", "autumn", "halloween"):
        payload = build_circle_with_motifs_cover_png("Jazz Mix", season_seed=seed)
        with (
            Image.open(BytesIO(payload)) as cover,
            cover.crop((0, 550, CANVAS_SIZE, CANVAS_SIZE)) as decoration,
        ):
            assert decoration.getcolors(maxcolors=2) is not None
            assert len(decoration.getcolors(maxcolors=2) or ()) == 2
            motifs.add(decoration.tobytes())
    assert len(motifs) == 7


@pytest.mark.parametrize("has_portrait", [False, True])
@pytest.mark.parametrize(
    "seed", ["weihnachten", "new year", "winter", "spring", "summer", "autumn", "halloween"]
)
def test_seasonal_motifs_keep_clear_of_title_portrait_and_edges(
    seed: str, has_portrait: bool
) -> None:
    """Leave 80 pixels below the title and 36 around portraits and edges."""
    portrait = image_bytes("black") if has_portrait else None
    title = "Jazz Mix"
    plain = build_circle_with_motifs_cover_png(title, season_seed="", portrait=portrait)
    decorated = build_circle_with_motifs_cover_png(title, season_seed=seed, portrait=portrait)
    with (
        Image.open(BytesIO(plain)) as base,
        Image.open(BytesIO(decorated)) as cover,
        Image.new("RGB", base.size, base.getpixel((0, 0))) as background,
        ImageChops.difference(base, background) as content,
        ImageChops.difference(base, cover) as motifs,
        content.crop((0, 0, CANVAS_SIZE, 600)) as heading,
    ):
        bounds = motifs.getbbox()
        title_bounds = heading.getbbox()
        assert bounds is not None
        assert title_bounds is not None
        left, top, right, bottom = bounds
        assert min(left, top, CANVAS_SIZE - right, CANVAS_SIZE - bottom) >= 36
        assert top - title_bounds[3] >= 80
        for start, end in ((0, 300), (300, 900), (900, CANVAS_SIZE)):
            with motifs.crop((start, 0, end, CANVAS_SIZE)) as zone:
                assert zone.getbbox() is not None
        if has_portrait:
            with content.crop((0, 600, CANVAS_SIZE, CANVAS_SIZE)) as photo:
                photo_bounds = photo.getbbox()
            assert photo_bounds is not None
            with motifs.crop(
                (
                    photo_bounds[0] - 36,
                    600 + photo_bounds[1] - 36,
                    photo_bounds[2] + 36,
                    CANVAS_SIZE,
                )
            ) as photo_clearance:
                assert photo_clearance.getbbox() is None


@pytest.mark.parametrize("layout", ["genre", "season_with_portrait", "season_without_portrait"])
def test_single_line_cover_motifs_can_use_the_extra_space(layout: str) -> None:
    """Use the space above the two-line motif zone without touching the heading."""
    title = "METAL"
    portrait = image_bytes("red")
    if layout == "genre":
        payload = build_multiple_circles_with_motifs_cover_png(
            title, (portrait, portrait, portrait), genre_tag="metal"
        )
    else:
        payload = build_circle_with_motifs_cover_png(
            title,
            season_seed="weihnachten",
            portrait=portrait if layout == "season_with_portrait" else None,
        )
    with (
        Image.open(BytesIO(payload)) as cover,
        cover.crop((0, 0, CANVAS_SIZE, 230)) as heading,
        cover.crop((0, 230, CANVAS_SIZE, 445)) as motif_band,
        Image.new("RGB", heading.size, cover.getpixel((0, 0))) as heading_background,
        Image.new("RGB", motif_band.size, cover.getpixel((0, 0))) as motif_background,
        ImageChops.difference(heading, heading_background) as heading_ink,
        ImageChops.difference(motif_band, motif_background) as motif_ink,
    ):
        heading_bounds = heading_ink.getbbox()
        motif_bounds = motif_ink.getbbox()
        assert heading_bounds is not None
        assert motif_bounds is not None
        assert 230 + motif_bounds[1] - heading_bounds[3] >= 80


@pytest.mark.parametrize(
    ("seed", "glyph"),
    [
        ("new year", "\uea65"),
        ("spring", "\ue545"),
        ("summer", "\ue81a"),
        ("autumn", "\uefd8"),
        ("halloween", "\uf31d"),
    ],
)
def test_seasonal_motif_uses_requested_material_symbol(seed: str, glyph: str) -> None:
    """Use the expected glyph rather than a substitute or missing-glyph outline."""
    center = (128, 128)
    radius = 96
    font = _load_material_font(2 * radius)
    assert bytes(font.getmask(glyph)) != bytes(font.getmask("\uffff"))
    with Image.new("1", (256, 256)) as actual, Image.new("1", (256, 256)) as expected:
        _draw_seasonal_motif(ImageDraw.Draw(actual), seed, center, radius, "white")
        ImageDraw.Draw(expected).text(center, glyph, font=font, anchor="mm", fill="white")
        assert actual.tobytes() == expected.tobytes()


def _contains_neutral_title_ink(region: Image.Image, is_dark: bool) -> bool:
    """Detect fully opaque black or white heading pixels, ignoring antialiased edges."""
    ink = (255, 255, 255) if is_dark else (0, 0, 0)
    return any(
        color == ink for _, color in region.getcolors(maxcolors=region.width * region.height) or ()
    )


def test_secondary_text_is_larger_and_stays_inside_title_inset() -> None:
    """Render a readable secondary label without crossing into the artwork tiles."""
    with Image.open(BytesIO(build_split_cover_png("Genre", [], "Secondary"))) as cover:
        bounds = cover.crop((600, 0, CANVAS_SIZE, TOP_INSET_HEIGHT)).convert("L").getbbox()
        assert bounds is not None
        assert bounds[3] - bounds[1] > 63
        assert bounds[3] < TOP_INSET_HEIGHT


def test_split_cover_with_only_a_primary_title() -> None:
    """Leave the right half of the inset blank when the title already fits left."""
    with Image.open(BytesIO(build_split_cover_png("1980s", [], ""))) as cover:
        assert cover.crop((0, 0, 600, TOP_INSET_HEIGHT)).getbbox() is not None
        assert cover.crop((600, 0, CANVAS_SIZE, TOP_INSET_HEIGHT)).getbbox() is None


@pytest.mark.parametrize("secondary", ["", " \t"])
def test_split_cover_long_primary_title_uses_full_inset(secondary: str) -> None:
    """Let long primary text extend into the unused right half without hitting the edge."""
    with (
        Image.open(
            BytesIO(build_split_cover_png("Alternative Progressive Rock", [], secondary))
        ) as cover,
        cover.crop((0, 0, CANVAS_SIZE, TOP_INSET_HEIGHT)) as inset,
    ):
        bounds = inset.getbbox()
        assert bounds is not None
        assert 900 < bounds[2] <= CANVAS_SIZE - 65


@pytest.mark.parametrize(
    ("left_label", "right_label"),
    [
        ("Genre", "Jazz"),
        ("Mood", "gyp"),
        ("Feat.", "Tyler, The Creator"),
        ("Genre", "Very long genre name " * 30),
    ],
)
def test_cover_labels_share_visible_top_and_outer_margins(
    left_label: str, right_label: str
) -> None:
    """Align actual rendered pixels, including glyph bearings and truncated titles."""
    with Image.open(BytesIO(build_split_cover_png(left_label, [], right_label))) as cover:
        left_bounds = cover.crop((0, 0, 600, TOP_INSET_HEIGHT)).convert("L").getbbox()
        right_bounds = cover.crop((600, 0, CANVAS_SIZE, TOP_INSET_HEIGHT)).convert("L").getbbox()
        assert left_bounds is not None
        assert right_bounds is not None
        assert left_bounds[1] == right_bounds[1]
        assert left_bounds[0] == CANVAS_SIZE - 600 - right_bounds[2]
        assert left_bounds[0] > 0
        assert TOP_INSET_HEIGHT - max(left_bounds[3], right_bounds[3]) >= 30


@pytest.mark.parametrize("image_count", [0, 1, 2, 3])
def test_missing_images_use_placeholders_without_repeating_artwork(image_count: int) -> None:
    """Use a predictable four-tile layout even when fewer covers are available."""
    images = [image_bytes(color) for color in ("red", "green", "blue")[:image_count]]
    with Image.open(BytesIO(build_split_cover_png("Genre", images, "Jazz"))) as cover:
        points = [(300, 450), (900, 450), (300, 950), (900, 950)]
        for index in range(image_count, 4):
            expected = Image.new("RGB", (1, 1), PLACEHOLDER_COLORS[index]).getpixel((0, 0))
            assert cover.getpixel(points[index]) == expected


def test_duplicate_and_empty_images_do_not_fill_multiple_tiles() -> None:
    """Deduplicate by image content rather than by source URL alone."""
    red = image_bytes("red")
    images = [b"", red, red, image_bytes("blue")]
    assert build_split_cover_png("Genre", images, "Jazz") == build_split_cover_png(
        "Genre", [red, image_bytes("blue")], "Jazz"
    )


def test_long_titles_fit_their_pixel_budget_and_keep_one_line() -> None:
    """Limit both labels without trusting a character-count approximation."""
    font = ImageFont.load_default(size=64)
    fitted = fit_cover_text("Very long genre name " * 30, font, 480)
    assert fitted.endswith("...")
    assert font.getlength(fitted) <= 480
    assert fit_cover_text("  Jazz\nRock  ", font, 480) == "Jazz Rock"
