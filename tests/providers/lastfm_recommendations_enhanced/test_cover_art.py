"""Pixel and label contracts for generated playlist covers."""

from collections import Counter
from io import BytesIO
from random import Random
from unittest.mock import Mock

import pytest
from PIL import Image, ImageChops, ImageDraw, ImageFont

from music_assistant.providers.lastfm_recommendations_enhanced import cover_art
from music_assistant.providers.lastfm_recommendations_enhanced.cover_art import (
    _SEASONAL_SYMBOLS,
    _SHARED_SEASONAL_SYMBOLS,
    CANVAS_SIZE,
    PLACEHOLDER_COLORS,
    TOP_INSET_HEIGHT,
    _draw_seasonal_motif,
    _load_material_font,
    _scattered_motif_layout,
    build_circle_with_motifs_cover_png,
    build_split_cover_png,
    build_three_circle_cover_png,
    fit_cover_text,
)


def image_bytes(color: str) -> bytes:
    """Return a small real PNG for an artwork tile."""
    with Image.new("RGB", (30, 20), color) as image, BytesIO() as buffer:
        image.save(buffer, format="PNG")
        return buffer.getvalue()


@pytest.mark.parametrize("is_dark", [False, True])
@pytest.mark.parametrize("title", ["Ft. Muse", "Ft. Queens of the Stone Age"])
def test_cover_centers_the_three_framed_circles(title: str, is_dark: bool) -> None:
    """Center the lead and verify the raised side circles and their balanced crop."""
    lead_color = (255, 0, 0)
    portraits = (image_bytes("red"), image_bytes("green"), image_bytes("blue"))
    with Image.open(
        BytesIO(build_three_circle_cover_png(title, portraits, is_dark=is_dark))
    ) as cover:
        background = cover.getpixel((0, 0))
        lead_pixels = [
            row for row in range(CANVAS_SIZE) if cover.getpixel((600, row)) == lead_color
        ]
        lead_top, lead_bottom = lead_pixels[0], lead_pixels[-1] + 1
        center = (lead_top + lead_bottom) // 2
        with (
            cover.crop((0, 0, CANVAS_SIZE, lead_top - 4)) as heading,
            Image.new("RGB", heading.size, background) as plain,
            ImageChops.difference(heading, plain) as ink,
        ):
            bounds = ink.getbbox()
            assert bounds is not None
            assert abs((lead_top - bounds[3]) - (CANVAS_SIZE - lead_bottom)) <= 4
        assert cover.getpixel((0, center + 139)) == (0, 128, 0)
        assert cover.getpixel((CANVAS_SIZE - 1, center + 139)) == (0, 0, 255)
        for center_x, center_y, radius, color in (
            (600, center, 360, lead_color),
            (113, center + 54, 258, (0, 128, 0)),
            (1087, center + 54, 258, (0, 0, 255)),
        ):
            assert cover.getpixel((center_x, center_y - radius + 1)) == color
            assert cover.getpixel((center_x, center_y + radius - 2)) == color
            assert cover.getpixel((center_x, center_y - radius - 4)) == background
            assert cover.getpixel((center_x, center_y + radius + 4)) == background
        side_axis = center + 54
        for color in ((0, 128, 0), (0, 0, 255)):
            visible_width = sum(
                cover.getpixel((column, side_axis)) == color for column in range(CANVAS_SIZE)
            )
            outer_crop = 258 - 113
            inner_crop = 516 - outer_crop - visible_width
            assert abs(inner_crop - outer_crop) <= 6
        for offset in range(227, 236):
            assert cover.getpixel((offset, center)) == background
            assert cover.getpixel((CANVAS_SIZE - 1 - offset, center)) == background
        assert cover.getpixel((215, center)) == (0, 128, 0)
        assert cover.getpixel((984, center)) == (0, 0, 255)
        assert cover.getpixel((246, center)) == lead_color


@pytest.mark.parametrize("is_dark", [False, True])
@pytest.mark.parametrize("cover_type", ["featuring", "seasonal"])
def test_cover_colors_repeat_only_after_twenty_distinct_backgrounds(
    is_dark: bool, cover_type: str
) -> None:
    """Cycle evenly through all colors independently of the title."""
    backgrounds = []
    for color_index in range(43):
        if cover_type == "seasonal":
            payload = build_circle_with_motifs_cover_png(
                "Winter Mix", season_seed="winter", color_index=color_index, is_dark=is_dark
            )
        else:
            payload = build_three_circle_cover_png(
                "Ft. Muse", (None, None, None), color_index=color_index, is_dark=is_dark
            )
        with Image.open(BytesIO(payload)) as cover:
            backgrounds.append(cover.getpixel((0, 0)))
    assert len(set(backgrounds[:20])) == 20
    assert backgrounds[20:40] == backgrounds[:20]
    assert sorted(Counter(backgrounds).values()) == [2] * 17 + [3] * 3


def test_layered_portrait_cover_wraps_long_title_above_portraits() -> None:
    """Keep both lines legible without letting the title touch the portrait band."""
    payload = build_three_circle_cover_png("Ft. Queens of the Stone Age", (None, None, None))
    with Image.open(BytesIO(payload)) as cover:
        for top, bottom in ((75, 233), (233, 400)):
            with cover.crop((80, top, 1120, bottom)) as title:
                assert _contains_neutral_title_ink(title, is_dark=False)


@pytest.mark.parametrize("is_dark", [False, True])
def test_seasonal_portrait_has_no_border(is_dark: bool) -> None:
    """Keep the seasonal portrait flush with its arc and the cropped bottom edge."""
    portrait = image_bytes("red")
    payload = build_circle_with_motifs_cover_png(
        "Jazz Mix", season_seed="", portrait=portrait, is_dark=is_dark
    )
    with Image.open(BytesIO(payload)) as cover:
        assert cover.getpixel((600, 540)) == cover.getpixel((0, 0))
        assert cover.getpixel((600, 546)) == (255, 0, 0)
        assert cover.getpixel((600, CANVAS_SIZE - 1)) == (255, 0, 0)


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
    payload = build_circle_with_motifs_cover_png(title, season_seed="christmas", is_dark=is_dark)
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
    for color_index in range(4):
        theme_layouts = []
        for is_dark in (False, True):
            payload = build_circle_with_motifs_cover_png(
                "Christmas Jazz",
                season_seed="christmas",
                portrait=portrait,
                color_index=color_index,
                layout_seed=color_index,
                is_dark=is_dark,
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
                    assert cover.getpixel((middle + offset, 600)) == background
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


def test_seasonal_motif_layout_ignores_title_text_with_same_heading_bounds() -> None:
    """Keep the same decoration when only the heading's glyph order changes."""
    first = build_circle_with_motifs_cover_png("METAL", season_seed="winter", layout_seed=4)
    second = build_circle_with_motifs_cover_png("LAMET", season_seed="winter", layout_seed=4)
    with (
        Image.open(BytesIO(first)) as first_cover,
        Image.open(BytesIO(second)) as second_cover,
        ImageChops.difference(first_cover, second_cover) as difference,
    ):
        bounds = difference.getbbox()
        assert bounds is not None
        assert bounds[3] < 250


def test_seasonal_cover_motif_depends_on_seed_not_title() -> None:
    """Vary the decoration across seeds while keeping it two-tone."""
    motifs = set()
    for seed in range(4):
        payload = build_circle_with_motifs_cover_png(
            "Jazz Mix", season_seed="spring", layout_seed=seed
        )
        with (
            Image.open(BytesIO(payload)) as cover,
            cover.crop((0, 550, CANVAS_SIZE, CANVAS_SIZE)) as decoration,
        ):
            assert len(decoration.getcolors(maxcolors=2) or ()) == 2
            motifs.add(decoration.tobytes())
    assert len(motifs) == 4


@pytest.mark.parametrize("has_portrait", [False, True])
@pytest.mark.parametrize(
    "seed", ["christmas", "new year", "winter", "spring", "summer", "autumn", "halloween"]
)
def test_seasonal_motifs_keep_clear_of_title_portrait_and_edges(
    seed: str, has_portrait: bool
) -> None:
    """Leave 80 pixels below the title and 36 around portraits and edges."""
    portrait = image_bytes("black") if has_portrait else None
    title = "Jazz Mix"
    plain = build_circle_with_motifs_cover_png(title, season_seed="", portrait=portrait)
    decorated = build_circle_with_motifs_cover_png(
        title, season_seed=seed, portrait=portrait, layout_seed=7
    )
    with (
        Image.open(BytesIO(plain)) as base,
        Image.open(BytesIO(decorated)) as cover,
        Image.new("RGB", base.size, base.getpixel((0, 0))) as background,
        ImageChops.difference(base, background) as content,
        ImageChops.difference(base, cover) as motifs,
        content.crop((0, 0, CANVAS_SIZE, 520)) as heading,
    ):
        bounds = motifs.getbbox()
        title_bounds = heading.getbbox()
        assert bounds is not None
        assert title_bounds is not None
        left, top, right, bottom = bounds
        assert min(left, top, CANVAS_SIZE - right, CANVAS_SIZE - bottom) >= 36
        assert top - title_bounds[3] >= 80
        zones = [(0, 300), (900, CANVAS_SIZE)]
        if not has_portrait:
            zones.append((300, 900))
        for start, end in zones:
            with motifs.crop((start, 0, end, CANVAS_SIZE)) as zone:
                assert zone.getbbox() is not None
        if has_portrait:
            with Image.new("RGB", base.size) as photo_clearance:
                ImageDraw.Draw(photo_clearance).ellipse((174, 509, 1026, 1361), fill="white")
                with ImageChops.multiply(motifs, photo_clearance) as overlap:
                    assert overlap.getbbox() is None


@pytest.mark.parametrize(("title_bottom", "count"), [(180, 3), (400, 3), (420, 3), (460, 2)])
def test_seasonal_motifs_retry_without_shrinking(title_bottom: int, count: int) -> None:
    """Recover a third motif around the portrait when the middle strip is too short."""
    for seed in range(100):
        motifs = _scattered_motif_layout(
            Random(seed),  # noqa: S311
            title_bottom=title_bottom,
            has_single_title_line=title_bottom == 180,
            has_portrait=True,
        )
        assert len(motifs) == count
        assert all(radius >= 54 for _, radius in motifs)


@pytest.mark.parametrize("has_portrait", [True, False])
def test_single_line_cover_motifs_can_use_the_extra_space(has_portrait: bool) -> None:
    """Use the space above the two-line motif zone without touching the heading."""
    title = "METAL"
    payload = build_circle_with_motifs_cover_png(
        title,
        season_seed="christmas",
        portrait=image_bytes("red") if has_portrait else None,
        layout_seed=7,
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


def test_seasonal_symbol_pools() -> None:
    """Keep the seasonal and common selections explicit, without duplicate weighting."""
    assert _SHARED_SEASONAL_SYMBOLS == ("\ue405", "\uf09a", "\uf31d", None)
    assert _SEASONAL_SYMBOLS == {
        "spring": ("\ueb4c", "\ue406", "\uea35", "\ue81a", "\ue123"),
        "summer": ("\ue81a", "\ue515", "\uea69"),
        "autumn": ("\uf15c", "\uf8ca", "\uefd8", "\uf34f"),
        "halloween": ("\uf34f",),
        "winter": ("\ued5b", "\ueb3b", "\ue513", "\ue512"),
        "christmas": ("\ued5b", "\ueb3b", "\uef91"),
        "new year": ("\uea65",),
    }


def test_seasonal_cover_repeats_one_motif_across_both_themes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeat a single pool choice in each position and keep it across themes."""
    draw_motif = Mock()
    monkeypatch.setattr(cover_art, "_draw_seasonal_motif", draw_motif)
    selected = set()
    for seed in range(4):
        draw_motif.reset_mock()
        for is_dark in (False, True):
            build_circle_with_motifs_cover_png(
                "Jazz Mix", season_seed="spring", layout_seed=seed, is_dark=is_dark
            )
        assert draw_motif.call_count == 6
        motifs = {call.args[1] for call in draw_motif.call_args_list}
        assert len(motifs) == 1
        selected.update(motifs)
    assert len(selected) > 1


@pytest.mark.parametrize(
    "glyph",
    sorted(
        {glyph for pool in _SEASONAL_SYMBOLS.values() for glyph in pool}
        | {glyph for glyph in _SHARED_SEASONAL_SYMBOLS if glyph is not None}
    ),
)
def test_seasonal_motif_uses_requested_material_symbol(glyph: str) -> None:
    """Use the expected glyph rather than a substitute or missing-glyph outline."""
    center = (128, 128)
    radius = 96
    font = _load_material_font(2 * radius, optical_size=24)
    assert bytes(font.getmask(glyph)) != bytes(font.getmask("\uffff"))
    if glyph == "\uf09a":
        outline = ImageFont.truetype(font.path, size=2 * radius)
        outline.set_variation_by_axes([0, 0, 24, 400])
        assert bytes(font.getmask(glyph)) != bytes(outline.getmask(glyph))
    with Image.new("1", (256, 256)) as actual, Image.new("1", (256, 256)) as expected:
        _draw_seasonal_motif(ImageDraw.Draw(actual), glyph, center, radius, "white")
        ImageDraw.Draw(expected).text(center, glyph, font=font, anchor="mm", fill="white")
        assert actual.tobytes() == expected.tobytes()


def test_shared_sparkle_preserves_the_drawn_shape() -> None:
    """Use the existing four-point silhouette for the one non-font motif."""
    with Image.new("1", (256, 256)) as sparkle:
        _draw_seasonal_motif(ImageDraw.Draw(sparkle), None, (128, 128), 96, "white")
        assert sparkle.getbbox() == (32, 32, 225, 225)
        assert sparkle.getpixel((170, 170)) == 0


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
        assert bounds[3] - bounds[1] > 70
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
