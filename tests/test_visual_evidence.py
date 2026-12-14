"""Tests for the visual-evidence skill scripts.

The ffmpeg tests skip without ffmpeg and ffprobe. The render tests skip
without node.
"""

import base64
import importlib.util
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
import zipfile

from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "visual-evidence" / "scripts"
TOOL = SCRIPTS / "visual_evidence.py"
RENDER = SCRIPTS / "render_stl.mjs"
PR_CHECK = SCRIPTS / "pr-evidence-check.sh"
WHITE = b"\xff\xff\xff"

GROUND_CENTRE = (251, 250, 247)  # the renderer's ground at its centre
GROUND_EDGE = (234, 231, 225)  # the renderer's ground at its corners
CUT_FACE = (236, 166, 112)  # the renderer's colour for the inside of a cut

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
HAVE_NODE = shutil.which("node") is not None
HAVE_RSVG = shutil.which("rsvg-convert") is not None
HAVE_PDFTOPPM = shutil.which("pdftoppm") is not None

spec = importlib.util.spec_from_file_location("visual_evidence", TOOL)
ve = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ve)


def run_tool(*args):
    return subprocess.run(
        [sys.executable, str(TOOL), *args], capture_output=True, text=True
    )


def make_png(folder, name, width, height, color):
    path = os.path.join(folder, name)
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s={width}x{height}",
            "-frames:v",
            "1",
            path,
        ],
        check=True,
    )
    return path


def decode_rgb(path):
    """Decode a PNG that ffmpeg wrote, which read_png cannot. Return (width, height, rows)."""
    width, height = ve.probe(path)
    raw = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            path,
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        check=True,
    ).stdout
    stride = width * 3
    return width, height, [raw[y * stride : (y + 1) * stride] for y in range(height)]


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg and ffprobe")
class FontTests(unittest.TestCase):
    def test_bold_title_resolves_to_the_bold_file(self):
        self.assertTrue(ve.font_file(ve.FONTS["title"]).endswith("Bold.ttf"))

    def test_unknown_family_stops_instead_of_substituting(self):
        with self.assertRaises(SystemExit):
            ve.font_file("No Such Font Xyz")


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg and ffprobe")
class WrapTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder)
        self.face = ve.font_file(ve.FONTS["caption"])

    def fits(self, line, width):
        return ve.ink_width(line, self.face, 22, self.folder) <= width

    def test_wrap_breaks_long_text_and_keeps_newlines(self):
        text = "Save button moves to the bottom bar, so it stays visible on phones"
        lines = ve.wrap(text, 300, self.face, 22, self.folder)
        self.assertGreater(len(lines), 1)
        self.assertTrue(all(self.fits(line, 300) for line in lines))
        self.assertEqual(
            ve.wrap("one\ntwo", 1000, self.face, 22, self.folder), ["one", "two"]
        )

    def test_wrap_cuts_wide_letters_to_fit(self):
        lines = ve.wrap("W" * 40, 400, self.face, 22, self.folder)
        self.assertEqual("".join(lines), "W" * 40)
        self.assertTrue(all(self.fits(line, 400) for line in lines))


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg and ffprobe")
class PixelDiffTests(unittest.TestCase):
    def test_percent_never_rounds_to_none_or_all(self):
        self.assertEqual(ve.format_percent(0, 10**7), "0.00%")
        self.assertEqual(ve.format_percent(1, 10**7), "<0.01%")
        self.assertEqual(ve.format_percent(1234, 10000), "12.34%")
        self.assertEqual(ve.format_percent(10**7 - 1, 10**7), ">99.99%")
        self.assertEqual(ve.format_percent(10, 10), "100.00%")

    def test_one_changed_channel_counts_one_pixel(self):
        for channel in range(3):
            changed = bytearray(12)
            changed[3 + channel] = 1
            self.assertEqual(
                ve.pixel_diff((bytes(12), 2, 2), (bytes(changed), 2, 2)), (1, 4)
            )

    def test_area_in_neither_image_is_not_counted(self):
        # 4 x 1 and 1 x 3 share 1 pixel. The union holds 6, not the 12 of a 4 x 3 box.
        self.assertEqual(ve.pixel_diff((bytes(12), 4, 1), (bytes(9), 1, 3)), (5, 6))


def diff_width(folder, percent):
    """Canvas width when the difference line is wider than the panels."""
    face = ve.font_file(ve.FONTS["label"])
    line = f"{percent} of pixels differ"
    return ve.ink_width(line, face, ve.LABEL_PX, folder) + ve.PAD + 2 * ve.MARGIN


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg and ffprobe")
class PairDiffTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder)
        self.out = os.path.join(self.folder, "pair.png")

    def image(self, name, size, box=None):
        """A white PNG, with an optional black box given as (x, y, width, height)."""
        path = make_png(self.folder, name, *size, "white")
        if box:
            x, y, w, h = box
            boxed = os.path.join(self.folder, "boxed-" + name)
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", path, "-vf",
                 f"format=rgb24,drawbox=x={x}:y={y}:w={w}:h={h}:color=black:t=fill",
                 "-frames:v", "1", boxed],
                check=True,
            )
            return boxed
        return path

    def diff_line(self, before, after, *extra):
        result = run_tool(
            "pair", before, after, "--caption", "OK", *extra, "--out", self.out
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        wrote, diff = result.stdout.splitlines()
        self.assertRegex(wrote, r"^wrote .+ \d+x\d+ bytes=\d+$")
        return diff

    def test_identical_images(self):
        image = self.image("a.png", (40, 20))
        self.assertEqual(
            self.diff_line(image, image), "pixel_diff=0.00% differing=0 compared=800"
        )

    def test_partial_difference(self):
        before = self.image("a.png", (40, 20))
        after = self.image("b.png", (40, 20), (0, 0, 10, 10))
        self.assertEqual(
            self.diff_line(before, after),
            "pixel_diff=12.50% differing=100 compared=800",
        )

    def test_different_sizes(self):
        before = self.image("a.png", (40, 20))
        after = self.image("b.png", (20, 40))
        # Union: 800 + 800 - 400 = 1200. The 800 px outside the shared square differ.
        self.assertEqual(
            self.diff_line(before, after),
            "pixel_diff=66.67% differing=800 compared=1200",
        )

    def test_crop_limits_the_comparison(self):
        before = self.image("a.png", (40, 20))
        after = self.image("b.png", (40, 20), (0, 0, 10, 10))
        self.assertEqual(
            self.diff_line(before, after, "--crop", "10:10:20:5"),
            "pixel_diff=0.00% differing=0 compared=100",
        )
        # An odd offset: columns 9 to 18 hold one changed column.
        self.assertEqual(
            self.diff_line(before, after, "--crop", "10:10:9:0"),
            "pixel_diff=10.00% differing=10 compared=100",
        )

    def test_tiny_difference(self):
        before = self.image("a.png", (400, 300))
        after = self.image("b.png", (400, 300), (7, 7, 1, 1))
        self.assertEqual(
            self.diff_line(before, after),
            "pixel_diff=<0.01% differing=1 compared=120000",
        )

    def test_line_is_drawn_below_narrow_panels_without_clipping(self):
        image = self.image("a.png", (10, 20))
        self.diff_line(image, image)
        width, height, rows = decode_rgb(self.out)
        # The line is wider than the 56 px panel row, so the picture grows.
        self.assertGreater(width, 56 + 48)
        # Content starts at y 84. Label strip 40 and frame 22: the line strip starts at y 146.
        strip = rows[146 : height - 24]
        self.assertEqual(len(strip), 40)
        ground = bytes(pixel(rows, 0, 0))
        inked = [
            x for row in strip for x in range(width) if bytes(pixel([row], x, 0)) != ground
        ]
        self.assertGreater(len(inked), 100)
        self.assertGreaterEqual(min(inked), 24)
        self.assertLess(max(inked), width - 24)


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg and ffprobe")
class VisualEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder)

    def test_pair_joins_panels_and_adds_caption_band(self):
        before = make_png(self.folder, "before.png", 64, 40, "red")
        after = make_png(self.folder, "after.png", 32, 40, "blue")
        out = os.path.join(self.folder, "pair.png")
        result = run_tool("pair", before, after, "--caption", "OK", "--out", out)
        self.assertEqual(result.returncode, 0, result.stderr)
        # Panels framed: 66 and 34 px, 32 px apart: 132. The difference line is wider,
        # so it sets the width.
        # Caption at y 24, one 34 px line, 26 px gap: the content starts at y 84.
        # Label strip 40 px (24 px label, 8 px pad each side), then the 42 px frame: 82.
        # Difference line strip 40 px. Bottom margin 24: 84 + 82 + 40 + 24 = 230.
        self.assertEqual(ve.probe(out), (diff_width(self.folder, "100.00%"), 230))

    def test_pair_title_sits_above_caption(self):
        before = make_png(self.folder, "before.png", 64, 40, "red")
        after = make_png(self.folder, "after.png", 32, 40, "blue")
        out = os.path.join(self.folder, "pair.png")
        result = run_tool(
            "pair", before, after, "--title", "T", "--caption", "OK", "--out", out
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # Title 44 px, hairline, 14 px gaps: 24 + 44 + 14 + 1 + 14 = 97. Caption at y 97, 34 px line,
        # 26 px gap: content starts at y 157. Row 82, difference line 40, bottom margin 24: 303.
        self.assertEqual(ve.probe(out), (diff_width(self.folder, "100.00%"), 303))

    def test_pair_crop_takes_the_same_region_from_both_panels(self):
        before = make_png(self.folder, "before.png", 64, 40, "red")
        after = make_png(self.folder, "after.png", 64, 40, "blue")
        out = os.path.join(self.folder, "pair.png")
        result = run_tool(
            "pair",
            before,
            after,
            "--crop",
            "40:30:4:5",
            "--caption",
            "OK",
            "--out",
            out,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # Each crop is 40 x 30, framed 42 x 32. The difference line sets the width.
        # Caption line 34 px: content starts at y 84. Label strip 40 px + 32 px frame = 72.
        # Difference line 40, bottom 24: 84 + 72 + 40 + 24 = 220.
        self.assertEqual(ve.probe(out), (diff_width(self.folder, "100.00%"), 220))

    def test_crop_outside_the_image_stops_with_message(self):
        before = make_png(self.folder, "before.png", 64, 40, "red")
        after = make_png(self.folder, "after.png", 64, 40, "blue")
        out = os.path.join(self.folder, "pair.png")
        result = run_tool(
            "pair",
            before,
            after,
            "--crop",
            "100:30:0:0",
            "--caption",
            "OK",
            "--out",
            out,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--crop is outside the 64x40 image", result.stderr)
        self.assertFalse(os.path.exists(out))

    def test_caption_with_percent_sign_renders(self):
        before = make_png(self.folder, "before.png", 64, 40, "red")
        after = make_png(self.folder, "after.png", 32, 40, "blue")
        out = os.path.join(self.folder, "pair.png")
        result = run_tool(
            "pair", before, after, "--caption", "Save is 50% faster", "--out", out
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(os.path.exists(out))

    def test_sheet_label_with_percent_sign_renders(self):
        before = make_png(self.folder, "before.png", 60, 40, "gray")
        after = make_png(self.folder, "after.png", 60, 40, "blue")
        out = os.path.join(self.folder, "sheet.png")
        result = run_tool(
            "sheet",
            f"{before}=Save 50% faster",
            after,
            "--title",
            "Part",
            "--out",
            out,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(os.path.exists(out))

    @unittest.skipUnless(HAVE_RSVG, "needs rsvg-convert")
    def test_pair_mark_draws_on_the_after_panel_and_adds_a_legend(self):
        before = make_png(self.folder, "before.png", 64, 40, "red")
        after = make_png(self.folder, "after.png", 400, 300, "0x2a6fdb")
        plain = os.path.join(self.folder, "plain.png")
        marked = os.path.join(self.folder, "marked.png")
        self.assertEqual(
            run_tool("pair", before, after, "--caption", "Box", "--out", plain).returncode,
            0,
        )
        result = run_tool(
            "pair",
            before,
            after,
            "--caption",
            "Box",
            "--mark",
            "100",
            "75",
            "Corner",
            "--out",
            marked,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ve.probe(marked)[0], ve.probe(plain)[0])
        self.assertGreater(ve.probe(marked)[1], ve.probe(plain)[1])
        # Image origin in the output: x = 24 + (64 + 2) + 32 + 1 = 123. y = 24 + 34 + 26 + 40 + 1 = 125.
        # The dot sits at (100, 75) of the image, so it is at (223, 200). Paper title ink is #1f2733.
        ink = (31, 39, 51)
        _, _, rows = decode_rgb(marked)
        _, _, plain_rows = decode_rgb(plain)
        self.assertTrue(all(abs(c - k) <= 10 for c, k in zip(pixel(rows, 223, 200), ink)))
        self.assertFalse(
            all(abs(c - k) <= 10 for c, k in zip(pixel(plain_rows, 223, 200), ink))
        )

    @unittest.skipUnless(HAVE_RSVG, "needs rsvg-convert")
    def test_pair_mark_leaves_the_after_panel_as_before(self):
        before = make_png(self.folder, "before.png", 64, 40, "red")
        after = make_png(self.folder, "after.png", 400, 300, "0x2a6fdb")
        plain = os.path.join(self.folder, "plain.png")
        marked = os.path.join(self.folder, "marked.png")
        self.assertEqual(
            run_tool("pair", before, after, "--caption", "Box", "--out", plain).returncode,
            0,
        )
        result = run_tool(
            "pair",
            before,
            after,
            "--caption",
            "Box",
            "--mark",
            "100",
            "75",
            "Corner",
            "--out",
            marked,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        _, _, rows = decode_rgb(marked)
        _, _, plain_rows = decode_rgb(plain)
        # Rows above the After frame (y 124) hold the caption and the label strip. They must match.
        self.assertEqual(rows[:124], plain_rows[:124])
        # Frame corner at (122, 124), and an image pixel away from the mark.
        self.assertEqual(pixel(rows, 122, 124), pixel(plain_rows, 122, 124))
        self.assertEqual(pixel(rows, 300, 300), pixel(plain_rows, 300, 300))

    @unittest.skipUnless(HAVE_RSVG, "needs rsvg-convert")
    def test_pair_mark_outside_the_picture_stops_with_its_coordinates(self):
        before = make_png(self.folder, "before.png", 64, 40, "red")
        after = make_png(self.folder, "after.png", 64, 40, "blue")
        out = os.path.join(self.folder, "pair.png")
        result = run_tool(
            "pair", before, after, "--caption", "OK", "--mark", "100", "10", "Far", "--out", out
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("mark 1 at (100, 10) is outside the picture", result.stderr)
        self.assertFalse(os.path.exists(out))

    @unittest.skipUnless(HAVE_RSVG, "needs rsvg-convert")
    def test_pair_mark_outside_the_crop_stops(self):
        before = make_png(self.folder, "before.png", 400, 300, "red")
        after = make_png(self.folder, "after.png", 400, 300, "blue")
        out = os.path.join(self.folder, "pair.png")
        result = run_tool(
            "pair", before, after, "--caption", "OK", "--crop", "100:80:0:0",
            "--mark", "150", "40", "Outside", "--out", out,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("mark 1 at (150, 40) is outside the picture", result.stderr)

    @unittest.skipUnless(HAVE_RSVG, "needs rsvg-convert")
    def test_pair_mark_whose_badge_would_pass_the_edge_stops(self):
        before = make_png(self.folder, "before.png", 64, 40, "red")
        after = make_png(self.folder, "after.png", 400, 300, "blue")
        out = os.path.join(self.folder, "pair.png")
        result = run_tool(
            "pair", before, after, "--caption", "OK", "--mark", "390", "150", "Edge", "--out", out
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("its badge would pass the edge of the picture", result.stderr)

    def test_gif_keeps_width_and_adds_caption_band(self):
        src = make_png(self.folder, "src.png", 240, 120, "green")
        out = os.path.join(self.folder, "demo.gif")
        result = run_tool(
            "gif", src, "--caption", "Tap Save", "--width", "120", "--out", out
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # 120 wide scales to 60 high. Canvas margin 24 each side: 168 wide, 24 px above the image.
        # At 34 px, "Tap Save" is wider than 120 px, so it wraps to two lines: 2 * 34 + 6 = 74.
        # Band 74 + 2 * 24 = 122. Total 24 + 60 + 122 = 206.
        self.assertEqual(ve.probe(out), (168, 206))

    def test_sheet_grid_and_title_band(self):
        views = [make_png(self.folder, f"v{i}.png", 60, 40, "gray") for i in range(4)]
        out = os.path.join(self.folder, "sheet.png")
        result = run_tool(
            "sheet",
            *views,
            "--title",
            "Part",
            "--cols",
            "2",
            "--tile-width",
            "60",
            "--out",
            out,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # Tiles of 60 x 40 framed: 62 x 42. Label strip 40 px above each: cell 82.
        # Two across, 24 px apart: 148. Two down, 24 px apart: 188. Canvas margin 24: 196 wide.
        # Title 44 px, hairline, gaps: content starts at y 97. Bottom 24: 97 + 188 + 24 = 309.
        self.assertEqual(ve.probe(out), (196, 309))

    def test_sheet_defaults_to_the_first_image_width(self):
        views = [make_png(self.folder, f"v{i}.png", 60, 40, "gray") for i in range(4)]
        out = os.path.join(self.folder, "sheet.png")
        result = run_tool(
            "sheet", *views, "--title", "Part", "--cols", "2", "--out", out
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # No --tile-width: the tiles keep the 60 px width of the first image, so the size matches
        # the explicit --tile-width test above.
        self.assertEqual(ve.probe(out), (196, 309))

    @unittest.skipUnless(HAVE_NODE, "needs node")
    def test_stl_before_and_after_sheet_is_two_rows_of_eight(self):
        before = os.path.join(self.folder, "before.stl")
        after = os.path.join(self.folder, "after.stl")
        write_stl(before, box(0, 10, 0, 10, 0, 10))
        write_stl(after, box(0, 10, 0, 10, 0, 20))
        out = os.path.join(self.folder, "stl.png")
        result = run_tool(
            "stl",
            after,
            "--before",
            before,
            "--title",
            "Box",
            "--tile-width",
            "120",
            "--out",
            out,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # Eight 122 px frames (120 px tile + border), 24 px apart: 8*122 + 7*24 = 1144.
        # Canvas margin 24 each side: 1192. Each row is a 73 px heading band (44 px heading,
        # 14 px gap, hairline, 14 px gap), a 40 px label strip and a 122 px frame: 235 px.
        # Two rows 24 px apart: 494. Title 44 px, hairline and gaps: content starts at y 97.
        # Bottom margin 24: 97 + 494 + 24 = 615.
        self.assertEqual(ve.probe(out), (1192, 615))

    @unittest.skipUnless(HAVE_NODE, "needs node")
    def test_3mf_before_and_after_sheet_renders(self):
        before = write_3mf(os.path.join(self.folder, "before.3mf"))
        after = write_3mf(os.path.join(self.folder, "after.3mf"))
        out = os.path.join(self.folder, "3mf.png")
        result = run_tool(
            "stl",
            after,
            "--before",
            before,
            "--title",
            "Parts",
            "--tile-width",
            "60",
            "--out",
            out,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ve.probe(out), (712, 495))

    @unittest.skipUnless(HAVE_NODE, "needs node")
    def test_palette_repeats_its_colours_and_differs_from_another(self):
        part = os.path.join(self.folder, "part.stl")
        write_stl(part, box(0, 10, 0, 10, 0, 10))

        def render(palette, name):
            out = os.path.join(self.folder, name)
            result = run_tool(
                "stl",
                part,
                "--palette",
                palette,
                "--title",
                "Box",
                "--tile-width",
                "60",
                "--out",
                out,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            with open(out, "rb") as handle:
                return handle.read()

        # Same palette, same file. Another palette, so the bytes differ.
        self.assertEqual(render("sea", "a.png"), render("sea", "b.png"))
        self.assertNotEqual(render("sea", "c.png"), render("sunset", "d.png"))

    @unittest.skipUnless(HAVE_NODE, "needs node")
    def test_unknown_palette_stops_and_lists_the_names(self):
        part = os.path.join(self.folder, "part.stl")
        write_stl(part, box(0, 10, 0, 10, 0, 10))
        result = run_tool(
            "stl",
            part,
            "--palette",
            "neon",
            "--title",
            "Box",
            "--out",
            os.path.join(self.folder, "x.png"),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "rainbow, sunset, sea, meadow, berry, emerald, orchard, pine, straw",
            result.stderr,
        )

    @unittest.skipUnless(HAVE_NODE, "needs node")
    def test_palette_file_with_the_sea_colours_matches_the_sea_palette(self):
        part = os.path.join(self.folder, "part.stl")
        write_stl(part, box(0, 10, 0, 10, 0, 10))
        spec = os.path.join(self.folder, "sea.json")
        with open(spec, "w", encoding="utf-8") as handle:
            handle.write('{"anchors": ["#7FD3CF", "#9CC8EE", "#EED9A4"]}')

        def render(args, name):
            out = os.path.join(self.folder, name)
            result = run_tool(
                "stl", part, *args, "--title", "Box", "--tile-width", "60", "--out", out
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            with open(out, "rb") as handle:
                return handle.read()

        self.assertEqual(
            render(["--palette-file", spec], "a.png"),
            render(["--palette", "sea"], "b.png"),
        )

    @unittest.skipUnless(HAVE_NODE, "needs node")
    def test_bad_palette_file_and_both_flags_stop(self):
        part = os.path.join(self.folder, "part.stl")
        write_stl(part, box(0, 10, 0, 10, 0, 10))
        spec = os.path.join(self.folder, "two.json")
        with open(spec, "w", encoding="utf-8") as handle:
            handle.write('{"anchors": ["#FFF", "#000"]}')
        out = os.path.join(self.folder, "x.png")

        bad = run_tool(
            "stl", part, "--palette-file", spec, "--title", "Box", "--out", out
        )
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn('"anchors": [3 hex colours]', bad.stderr)

        both = run_tool(
            "stl",
            part,
            "--palette",
            "sea",
            "--palette-file",
            spec,
            "--title",
            "Box",
            "--out",
            out,
        )
        self.assertNotEqual(both.returncode, 0)
        self.assertIn("not both", both.stderr)

    def test_missing_input_stops_with_message(self):
        result = run_tool(
            "gif",
            os.path.join(self.folder, "nope.mp4"),
            "--caption",
            "x",
            "--out",
            os.path.join(self.folder, "x.gif"),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("input not found", result.stderr)

    def test_each_command_refuses_the_wrong_output_type(self):
        src = make_png(self.folder, "src.png", 64, 40, "green")
        before = make_png(self.folder, "before.png", 64, 40, "red")
        after = make_png(self.folder, "after.png", 64, 40, "blue")
        cases = [
            (["pair", before, after, "--caption", "OK"], "pair.gif", ".png"),
            (["gif", src, "--caption", "OK"], "demo.png", ".gif"),
            (["sheet", src, src, "--title", "OK"], "sheet.gif", ".png"),
        ]
        for command, name, ext in cases:
            with self.subTest(command=command[0]):
                out = os.path.join(self.folder, name)
                result = run_tool(*command, "--out", out)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"--out must end in {ext}", result.stderr)
                self.assertFalse(os.path.exists(out))

    def test_caption_longer_than_four_lines_stops_with_message(self):
        before = make_png(self.folder, "before.png", 64, 40, "red")
        after = make_png(self.folder, "after.png", 32, 40, "blue")
        out = os.path.join(self.folder, "pair.png")
        result = run_tool(
            "pair", before, after, "--caption", "word " * 400, "--out", out
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Shorten it", result.stderr)
        self.assertFalse(os.path.exists(out))

    @unittest.skipUnless(HAVE_NODE, "needs node")
    def test_every_theme_renders_and_changes_the_sheet(self):
        part = os.path.join(self.folder, "part.stl")
        write_stl(part, box(0, 10, 0, 10, 0, 10))
        sheets = {}
        for name in ve.THEMES:
            with self.subTest(theme=name):
                out = os.path.join(self.folder, f"{name}.png")
                result = run_tool(
                    "stl",
                    part,
                    "--theme",
                    name,
                    "--title",
                    "Box",
                    "--tile-width",
                    "60",
                    "--out",
                    out,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                with open(out, "rb") as handle:
                    sheets[name] = handle.read()
        # Each theme changes the ground, ink, cut face or palette, so no two sheets match.
        self.assertEqual(len(set(sheets.values())), len(ve.THEMES))


class ThemeTests(unittest.TestCase):
    PALETTES = {
        "rainbow",
        "sunset",
        "sea",
        "meadow",
        "berry",
        "emerald",
        "orchard",
        "pine",
        "straw",
    }

    def test_every_theme_has_every_colour_and_a_known_palette(self):
        keys = {
            "canvas",
            "frame",
            "rule",
            "title",
            "caption",
            "label",
            "ground_centre",
            "ground_edge",
            "cut",
            "palette",
        }
        self.assertIn("paper", ve.THEMES)
        for name, theme in ve.THEMES.items():
            with self.subTest(theme=name):
                self.assertEqual(set(theme), keys)
                self.assertIn(theme["palette"], self.PALETTES)
                for key, value in theme.items():
                    if key != "palette":
                        self.assertRegex(value, r"^#[0-9a-fA-F]{6}$")


def box(x0, x1, y0, y1, z0, z1):
    """Twelve triangles for an axis-aligned box. Every face points outward."""
    faces = [
        ((x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0)),
        ((x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)),
        ((x0, y0, z0), (x1, y0, z0), (x1, y0, z1), (x0, y0, z1)),
        ((x0, y1, z0), (x1, y1, z0), (x1, y1, z1), (x0, y1, z1)),
        ((x0, y0, z0), (x0, y1, z0), (x0, y1, z1), (x0, y0, z1)),
        ((x1, y0, z0), (x1, y1, z0), (x1, y1, z1), (x1, y0, z1)),
    ]
    centre = ((x0 + x1) / 2, (y0 + y1) / 2, (z0 + z1) / 2)
    tris = []
    for a, b, c, d in faces:
        for tri in ((a, b, c), (a, c, d)):
            u = [q - p for p, q in zip(tri[0], tri[1])]
            v = [q - p for p, q in zip(tri[0], tri[2])]
            normal = (
                u[1] * v[2] - u[2] * v[1],
                u[2] * v[0] - u[0] * v[2],
                u[0] * v[1] - u[1] * v[0],
            )
            mid = [sum(axis) / 3 for axis in zip(*tri)]
            if sum(n * (m - c0) for n, m, c0 in zip(normal, mid, centre)) < 0:
                tri = (tri[0], tri[2], tri[1])
            tris.append(tri)
    return tris


# A long arm along +X at low Y, a tall arm along +Y at low X, and a tab on top
# of the long arm at high X. Each view then shows a known shape.
L_SOLID = box(0, 40, 0, 8, 0, 15) + box(0, 12, 8, 20, 0, 15) + box(30, 40, 0, 8, 15, 25)


def write_stl(path, triangles):
    with open(path, "wb") as handle:
        handle.write(b"test".ljust(80, b"\0"))
        handle.write(struct.pack("<I", len(triangles)))
        for tri in triangles:
            handle.write(struct.pack("<3f", 0, 0, 0))
            for vertex in tri:
                handle.write(struct.pack("<3f", *vertex))
            handle.write(b"\0\0")


def write_3mf(path):
    triangles = box(0, 10, 0, 10, 0, 10)
    vertices = []
    indices = {}
    for tri in triangles:
        for point in tri:
            key = tuple(point)
            if key not in indices:
                indices[key] = len(vertices)
                vertices.append(key)
    vertex_xml = "".join(
        f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in vertices
    )
    triangle_xml = "".join(
        f'<triangle v1="{indices[tri[0]]}" v2="{indices[tri[1]]}" '
        f'v3="{indices[tri[2]]}" pid="1" p1="0"/>'
        for tri in triangles
    )
    blue_triangles = "".join(
        f'<triangle v1="{indices[tri[0]]}" v2="{indices[tri[1]]}" '
        f'v3="{indices[tri[2]]}"/>'
        for tri in triangles
    )
    model = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'unit="millimeter" xml:lang="en-US">'
        '<resources><basematerials id="1">'
        '<base name="Red" displaycolor="#FF0000"/>'
        '<base name="Blue" displaycolor="#0000FF"/>'
        '</basematerials>'
        '<object id="1" type="model"><mesh><vertices>'
        + vertex_xml
        + '</vertices><triangles>'
        + triangle_xml
        + '</triangles></mesh></object>'
        '<object id="2" type="model" pid="1" pindex="1"><mesh><vertices>'
        + vertex_xml
        + '</vertices><triangles>'
        + blue_triangles
        + '</triangles></mesh></object>'
        '<object id="3" type="model"><components><component objectid="2" '
        'transform="1 0 0 0 1 0 0 0 1 20 0 0"/>'
        '</components></object></resources>'
        '<build><item objectid="1"/><item objectid="3"/></build></model>'
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
            '</Types>',
        )
        archive.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rel0" Target="/3D/3dmodel.model" '
            'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
            '</Relationships>',
        )
        archive.writestr("3D/3dmodel.model", model)
    return path


def write_3mf_mesh(
    path,
    triangles,
    build_offsets,
    material_colors=None,
    object_material=None,
    triangle_materials=None,
):
    vertices = []
    indices = {}
    for tri in triangles:
        for point in tri:
            key = tuple(point)
            if key not in indices:
                indices[key] = len(vertices)
                vertices.append(key)
    vertex_xml = "".join(
        f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in vertices
    )
    triangle_xml = "".join(
        f'<triangle v1="{indices[tri[0]]}" v2="{indices[tri[1]]}" '
        f'v3="{indices[tri[2]]}"'
        + (
            f' pid="1" p1="{triangle_materials[index]}"'
            if triangle_materials is not None
            else ""
        )
        + "/>"
        for index, tri in enumerate(triangles)
    )
    materials_xml = ""
    if material_colors is not None:
        materials_xml = (
            '<basematerials id="1">'
            + "".join(
                f'<base name="Material {index}" displaycolor="{colour}"/>'
                for index, colour in enumerate(material_colors)
            )
            + "</basematerials>"
        )
    object_properties = (
        f' pid="1" pindex="{object_material}"'
        if object_material is not None
        else ""
    )
    build_xml = "".join(
        f'<item objectid="1" transform="1 0 0 0 1 0 0 0 1 {offset} 0 0"/>'
        for offset in build_offsets
    )
    model = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        f"<resources>{materials_xml}<object id=\"1\" type=\"model\"{object_properties}>"
        f"<mesh><vertices>{vertex_xml}</vertices><triangles>{triangle_xml}</triangles>"
        "</mesh></object></resources>"
        f"<build>{build_xml}</build></model>"
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
            "</Types>",
        )
        archive.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rel0" Target="/3D/3dmodel.model" '
            'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
            "</Relationships>",
        )
        archive.writestr("3D/3dmodel.model", model)
    return path


def read_png(path):
    """Check every chunk CRC, inflate the pixels, and return (width, height, rows).

    The renderer writes filter type 0 only, so each row is raw RGB bytes.
    """
    data = Path(path).read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"{path}: bad PNG signature")
    pos, idat, width, height = 8, b"", 0, 0
    while pos < len(data):
        (length,) = struct.unpack(">I", data[pos : pos + 4])
        kind = data[pos + 4 : pos + 8]
        body = data[pos + 8 : pos + 8 + length]
        (crc,) = struct.unpack(">I", data[pos + 8 + length : pos + 12 + length])
        if zlib.crc32(kind + body) != crc:
            raise ValueError(f"{path}: bad CRC in chunk {kind!r}")
        if kind == b"IHDR":
            width, height = struct.unpack(">II", body[:8])
        elif kind == b"IDAT":
            idat += body
        pos += 12 + length
    raw = zlib.decompress(idat)
    stride = width * 3 + 1
    if len(raw) != height * stride:
        raise ValueError(f"{path}: pixel data has the wrong length")
    rows = [raw[y * stride + 1 : (y + 1) * stride] for y in range(height)]
    return width, height, rows


def pixel(rows, x, y):
    return rows[y][x * 3 : x * 3 + 3]


def ground(x, y, size):
    """The renderer's ground colour at a pixel. It runs from GROUND_CENTRE to GROUND_EDGE."""
    t = min(
        1.0,
        math.hypot(x + 0.5 - size / 2, y + 0.5 - size / 2) / (size * math.sqrt(0.5)),
    )
    s = t * t * (3 - 2 * t)
    return tuple(round(c + (e - c) * s) for c, e in zip(GROUND_CENTRE, GROUND_EDGE))


def is_ground(rows, x, y):
    """True when the pixel is the ground, within 2 levels per channel."""
    return all(
        abs(a - b) <= 2 for a, b in zip(pixel(rows, x, y), ground(x, y, len(rows)))
    )


@unittest.skipUnless(HAVE_NODE, "needs node")
class RenderStlTests(unittest.TestCase):
    VIEWS = [
        "iso",
        "iso-cutaway",
        "plus-x",
        "minus-x",
        "plus-y",
        "minus-y",
        "plus-z",
        "minus-z",
    ]

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.folder)
        stl = os.path.join(cls.folder, "L.stl")
        write_stl(stl, L_SOLID)
        cls.out = os.path.join(cls.folder, "out")
        result = subprocess.run(
            ["node", str(RENDER), stl, cls.out, "--size", "200"],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise AssertionError(result.stderr)

    def test_writes_eight_valid_pngs_at_requested_size(self):
        for view in self.VIEWS:
            with self.subTest(view=view):
                width, height, _ = read_png(os.path.join(self.out, f"L-{view}.png"))
                self.assertEqual((width, height), (200, 200))

    def test_top_view_has_tall_arm_on_the_left(self):
        # Top view: +X points right, +Y points up. The tall arm is at low X and high Y.
        _, _, rows = read_png(os.path.join(self.out, "L-plus-z.png"))
        self.assertFalse(is_ground(rows, 40, 80))
        self.assertTrue(is_ground(rows, 160, 80))

    def test_front_view_has_tab_on_the_right(self):
        # Front view: +X points right, +Z points up. The tab is at high X and high Z.
        _, _, rows = read_png(os.path.join(self.out, "L-minus-y.png"))
        self.assertFalse(is_ground(rows, 164, 68))
        self.assertTrue(is_ground(rows, 40, 68))

    def test_ground_follows_the_centre_to_corner_gradient(self):
        _, _, rows = read_png(os.path.join(self.out, "L-plus-z.png"))
        self.assertTrue(is_ground(rows, 0, 0))
        self.assertTrue(is_ground(rows, 100, 2))
        self.assertTrue(is_ground(rows, 20, 180))

    def test_3mf_material_colours_and_component_transform_render(self):
        model = write_3mf(os.path.join(self.folder, "parts.3mf"))
        out = os.path.join(self.folder, "3mf")
        result = subprocess.run(
            ["node", str(RENDER), model, out, "--size", "200"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        _, _, rows = read_png(os.path.join(out, "parts-plus-z.png"))
        red = pixel(rows, 43, 100)
        blue = pixel(rows, 157, 100)
        self.assertGreater(red[0], red[2] * 2)
        self.assertGreater(blue[2], blue[0] * 2)
        self.assertTrue(is_ground(rows, 100, 100))

    def test_3mf_material_colours_keep_visible_face_shading(self):
        model = write_3mf_mesh(
            os.path.join(self.folder, "shaded.3mf"),
            box(0, 10, 0, 10, 0, 10),
            [0],
            material_colors=["#C47A50"],
            object_material=0,
        )
        out = self.render_3mf(model, "shaded")
        _, _, rows = read_png(os.path.join(out, "shaded-iso.png"))
        faces = [pixel(rows, 100, 57), pixel(rows, 63, 122), pixel(rows, 137, 122)]
        brightness = [sum(colour) / 3 for colour in faces]
        self.assertGreater(max(brightness) - min(brightness), 35)

    def test_3mf_repeated_materials_and_missing_colours_get_distinct_piece_tints(self):
        for label, colour in (("same", "#C47A50"), ("missing", None)):
            with self.subTest(label=label):
                materials = [colour] if colour else None
                model = write_3mf_mesh(
                    os.path.join(self.folder, f"{label}-pieces.3mf"),
                    box(0, 10, 0, 10, 0, 10),
                    [20 * index for index in range(8)],
                    material_colors=materials,
                    object_material=0 if colour else None,
                )
                out = self.render_3mf(model, label)
                _, _, rows = read_png(os.path.join(out, f"{label}-pieces-plus-z.png"))
                scale = 0.86 * 200 / 150
                colours = [
                    pixel(rows, round(100 + (20 * index + 5 - 75) * scale), 100)
                    for index in range(8)
                ]
                for index, left in enumerate(colours):
                    for right in colours[index + 1 :]:
                        distance = sum(abs(a - b) for a, b in zip(left, right))
                        self.assertGreater(distance, 24, (label, left, right))

    def test_3mf_inlay_material_colours_remain_distinct(self):
        model = write_3mf_mesh(
            os.path.join(self.folder, "inlay.3mf"),
            box(0, 10, 0, 10, 0, 10) + box(10, 20, 0, 10, 0, 10),
            [0],
            material_colors=["#FF0000", "#0000FF"],
            triangle_materials=[0] * 12 + [1] * 12,
        )
        out = self.render_3mf(model, "inlay")
        _, _, rows = read_png(os.path.join(out, "inlay-plus-z.png"))
        red = pixel(rows, 57, 100)
        blue = pixel(rows, 143, 100)
        self.assertGreater(red[0], red[2] * 1.4)
        self.assertGreater(blue[2], blue[0] * 1.4)

    def render_3mf(self, model, name):
        out = os.path.join(self.folder, name)
        result = subprocess.run(
            ["node", str(RENDER), model, out, "--size", "200"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return out


    def test_3mf_without_a_model_fails_with_a_clear_error(self):
        model = os.path.join(self.folder, "empty.3mf")
        with zipfile.ZipFile(model, "w") as archive:
            archive.writestr("unexpected.txt", "")
        result = subprocess.run(
            ["node", str(RENDER), model, os.path.join(self.folder, "invalid")],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("parse_3mf: package has no 3D model", result.stderr)

    def test_frame_keeps_one_scale_for_before_and_after(self):
        short = os.path.join(self.folder, "short.stl")
        tall = os.path.join(self.folder, "tall.stl")
        write_stl(short, box(0, 10, 0, 10, 0, 10))
        write_stl(tall, box(0, 10, 0, 10, 0, 20))

        def filled_rows(folder):
            # Count the rows that are not ground at column 100 of the front view.
            _, _, rows = read_png(os.path.join(folder, "short-minus-y.png"))
            return sum(1 for y in range(len(rows)) if not is_ground(rows, 100, y))

        alone = os.path.join(self.folder, "alone")
        framed = os.path.join(self.folder, "framed")
        for folder, extra in ((alone, []), (framed, ["--frame", tall])):
            subprocess.run(
                ["node", str(RENDER), short, folder, "--size", "200", *extra],
                check=True,
                capture_output=True,
            )
        # Alone, the short part fills the frame. Framed with the tall part, it is
        # 10 of 20 units high, so about half of 200 px.
        self.assertGreater(filled_rows(alone), 160)
        self.assertTrue(80 <= filled_rows(framed) <= 92, filled_rows(framed))


def count_near(rows, colour, tolerance):
    """Count pixels whose red, green and blue are each within tolerance of colour."""
    return sum(
        1
        for row in rows
        for x in range(len(row) // 3)
        if all(abs(c - k) <= tolerance for c, k in zip(row[3 * x : 3 * x + 3], colour))
    )


def count_darker(rows, shade, margin):
    """Count pixels whose average channel is more than margin below shade."""
    return sum(
        1
        for row in rows
        for x in range(len(row) // 3)
        if sum(row[3 * x : 3 * x + 3]) / 3 < shade - margin
    )


@unittest.skipUnless(HAVE_NODE, "needs node")
class RenderLookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.folder)
        parts = {
            "cube": box(0, 10, 0, 10, 0, 10),
            "boss": box(0, 10, 0, 10, 0, 10) + box(4, 6, 4, 6, 10, 14),
        }
        for name, triangles in parts.items():
            stl = os.path.join(cls.folder, f"{name}.stl")
            write_stl(stl, triangles)
            result = subprocess.run(
                [
                    "node",
                    str(RENDER),
                    stl,
                    os.path.join(cls.folder, name),
                    "--size",
                    "200",
                ],
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                raise AssertionError(result.stderr)

    def rows(self, name, view):
        return read_png(os.path.join(self.folder, name, f"{name}-{view}.png"))[2]

    def test_only_the_iso_cutaway_shows_the_cut_face(self):
        # The cube is cut through its centre, so the iso cutaway shows the inside of its far walls.
        self.assertEqual(count_near(self.rows("cube", "iso"), CUT_FACE, 10), 0)
        self.assertEqual(count_near(self.rows("cube", "plus-x"), CUT_FACE, 10), 0)
        self.assertGreater(
            count_near(self.rows("cube", "iso-cutaway"), CUT_FACE, 10), 300
        )

    def test_a_boss_darkens_the_floor_around_it(self):
        # Top view. The centre pixel is the boss top. A flat cube has no pixel darker than
        # its top. The floor beside the boss is in its shadow, so some pixels are darker.
        # Only the centre window is counted. The ink line on the cube outline is outside it.
        def darker(name):
            rows = self.rows(name, "plus-z")
            window = [row[60 * 3 : 140 * 3] for row in rows[60:140]]
            return count_darker(window, sum(pixel(rows, 100, 100)) / 3, 6)

        self.assertEqual(darker("cube"), 0)
        self.assertGreater(darker("boss"), 100)


def write_dxf(path, entities):
    """Write a DXF whose ENTITIES section holds entities, one code or value per list item."""
    lines = ["0", "SECTION", "2", "ENTITIES", *entities, "0", "ENDSEC", "0", "EOF"]
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    return path


def rect_entities(width):
    """LINE entities for a width x 50 rectangle on the CUT layer."""
    corners = [(0, 0), (width, 0), (width, 50), (0, 50)]
    out = []
    for (x1, y1), (x2, y2) in zip(corners, corners[1:] + corners[:1]):
        out += [
            "0",
            "LINE",
            "8",
            "CUT",
            "10",
            str(x1),
            "20",
            str(y1),
            "11",
            str(x2),
            "21",
            str(y2),
        ]
    return out


class DrawingTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.folder)

    def test_closed_polyline_keeps_its_layer_and_closed_flag(self):
        path = write_dxf(
            os.path.join(self.folder, "poly.dxf"),
            [
                "0",
                "LWPOLYLINE",
                "8",
                "LABELS",
                "90",
                "3",
                "70",
                "1",
                "10",
                "0",
                "20",
                "0",
                "10",
                "5",
                "20",
                "0",
                "10",
                "0",
                "20",
                "5",
            ],
        )
        ((layer, points, closed),) = ve.dxf_paths(path)
        self.assertEqual((layer, len(points), closed), ("LABELS", 3, True))

    def test_unsupported_dxf_entity_stops_with_its_name(self):
        path = write_dxf(
            os.path.join(self.folder, "circle.dxf"),
            ["0", "CIRCLE", "8", "CUT", "10", "0", "20", "0", "40", "5"],
        )
        with self.assertRaises(SystemExit) as caught:
            ve.dxf_paths(path)
        self.assertIn("DXF entity CIRCLE is not supported", str(caught.exception))

    def test_svg_without_viewbox_stops(self):
        with self.assertRaises(SystemExit) as caught:
            ve.svg_view('<svg width="10" height="10"></svg>')
        self.assertIn("no viewBox", str(caught.exception))

    def test_fit_view_gives_one_viewbox_and_no_size(self):
        text = '<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="50mm" viewBox="0 0 100 50"></svg>'
        self.assertEqual(ve.svg_view(text), (0.0, 0.0, 100.0, 50.0))
        fitted = ve.fit_view(text, "0 0 120 50")
        self.assertIn('viewBox="0 0 120 50"', fitted)
        self.assertNotIn("mm", fitted)

    @unittest.skipUnless(HAVE_RSVG and HAVE_FFMPEG, "needs rsvg-convert and ffmpeg")
    def test_dxf_pair_is_two_tiles_at_one_scale(self):
        before = write_dxf(os.path.join(self.folder, "before.dxf"), rect_entities(100))
        after = write_dxf(os.path.join(self.folder, "after.dxf"), rect_entities(120))
        out = os.path.join(self.folder, "drawing.png")
        result = run_tool(
            "drawing",
            after,
            "--before",
            before,
            "--title",
            "Rect",
            "--tile-width",
            "300",
            "--out",
            out,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # Two 302 px frames (300 px tile + border), 24 px apart, with 24 px margins: 302*2 + 24 + 48 = 676.
        self.assertEqual(ve.probe(out)[0], 676)

    def test_mark_svg_puts_dot_leader_and_badge_on_the_point(self):
        svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"></svg>'
        marked = ve.mark_svg(
            svg, [(40, 50)], (0, 0, 100, 100), ve.THEMES["paper"], flip=False
        )
        self.assertIn('<g id="marks">', marked)
        self.assertIn('cx="40.0000" cy="50.0000"', marked)
        self.assertEqual(marked.count("<text"), 1)
        self.assertTrue(marked.endswith("</svg>"))

    def test_mark_svg_negates_y_for_dxf(self):
        svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 -100 100 100"></svg>'
        marked = ve.mark_svg(
            svg, [(40, 20)], (0, -100, 100, 100), ve.THEMES["paper"], flip=True
        )
        self.assertIn('cx="40.0000" cy="-20.0000"', marked)

    def test_mark_outside_the_drawing_stops_with_its_coordinates(self):
        with self.assertRaises(SystemExit) as caught:
            ve.check_marks((0, 0, 100, 100), [(150, 50)], flip=False)
        self.assertIn("mark 1 at (150, 50) is outside", str(caught.exception))

    def test_mark_view_grows_so_the_badge_fits_past_the_edge(self):
        left, top, width, height = ve.mark_view((0, 0, 100, 100), [(100, 50)], False)
        self.assertEqual((left, top), (0, 0))
        # The room is 0.125 of the span, and the span includes the room:
        # right = 100 + 0.125 * right, so right = 100 / 0.875.
        self.assertAlmostEqual(left + width, 100 / 0.875, places=3)
        self.assertEqual(height, 100)

    @unittest.skipUnless(HAVE_RSVG and HAVE_FFMPEG, "needs rsvg-convert and ffmpeg")
    def test_marks_add_a_legend_below_at_the_same_width(self):
        after = write_dxf(os.path.join(self.folder, "after.dxf"), rect_entities(120))
        plain = os.path.join(self.folder, "plain.png")
        marked = os.path.join(self.folder, "marked.png")
        base = ["drawing", after, "--title", "Rect", "--tile-width", "300"]
        self.assertEqual(run_tool(*base, "--out", plain).returncode, 0)
        result = run_tool(
            *base,
            "--mark",
            "0",
            "0",
            "Corner",
            "--mark",
            "120",
            "50",
            "Far corner",
            "--out",
            marked,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ve.probe(marked)[0], ve.probe(plain)[0])
        self.assertGreater(ve.probe(marked)[1], ve.probe(plain)[1])


def write_pdf(path, sizes):
    """Write a PDF with one page per (width, height) in points. Each page has a black square."""
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(len(sizes)))
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {len(sizes)} >>",
    ]
    for i, (width, height) in enumerate(sizes):
        content = f"0 0 0 rg 20 20 {width - 40} {height - 40} re f"
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] /Contents {4 + 2 * i} 0 R >>"
        )
        objects.append(f"<< /Length {len(content)} >>\nstream\n{content}\nendstream")
    data = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(data))
        data += f"{number} 0 obj\n{body}\nendobj\n".encode()
    xref = len(data)
    data += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    data += "".join(f"{offset:010d} 00000 n \n" for offset in offsets).encode()
    data += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    with open(path, "wb") as handle:
        handle.write(data)
    return path


@unittest.skipUnless(HAVE_PDFTOPPM and HAVE_FFMPEG, "needs pdftoppm and ffmpeg")
class PdfTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.folder)

    def test_pdf_pages_are_one_tile_each(self):
        after = write_pdf(
            os.path.join(self.folder, "after.pdf"), [(300, 200), (300, 200)]
        )
        out = os.path.join(self.folder, "pdf.png")
        result = run_tool(
            "pdf", after, "--title", "Print", "--tile-width", "300", "--out", out
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # Two 302 px frames, 24 px apart, with 24 px margins: 302*2 + 24 + 48 = 676.
        self.assertEqual(ve.probe(out)[0], 676)

    def test_pdf_pair_with_different_page_sizes_is_one_row_each(self):
        before = write_pdf(os.path.join(self.folder, "before.pdf"), [(300, 200)])
        after = write_pdf(os.path.join(self.folder, "after.pdf"), [(400, 200)])
        out = os.path.join(self.folder, "pdf.png")
        result = run_tool(
            "pdf",
            after,
            "--before",
            before,
            "--title",
            "Print",
            "--tile-width",
            "300",
            "--out",
            out,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # One page per row. Pages are padded to the larger size, so one 302 px frame: 302 + 48 = 350.
        self.assertEqual(ve.probe(out)[0], 350)

    def test_one_page_pdf_without_before_renders(self):
        after = write_pdf(os.path.join(self.folder, "after.pdf"), [(300, 200)])
        out = os.path.join(self.folder, "pdf.png")
        result = run_tool(
            "pdf", after, "--title", "Print", "--tile-width", "300", "--out", out
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # One 302 px frame with 24 px margins: 302 + 48 = 350.
        self.assertEqual(ve.probe(out)[0], 350)

    def test_pdf_page_counts_must_match(self):
        before = write_pdf(os.path.join(self.folder, "before.pdf"), [(300, 200)])
        after = write_pdf(
            os.path.join(self.folder, "after.pdf"), [(300, 200), (300, 200)]
        )
        result = run_tool(
            "pdf",
            after,
            "--before",
            before,
            "--title",
            "Print",
            "--out",
            os.path.join(self.folder, "pdf.png"),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("different page counts", result.stderr)


FAKE_GH = """#!BASH
# Stub gh for pr-evidence-check.sh. Answers from files in FAKE_GH_DIR.
d=$FAKE_GH_DIR
args="$*"
case "$args" in
  *"pr view"*"--json reviews"*) cat "$d/review.txt" ;;
  *"pr view"*"--json body"*) cat "$d/body.txt" ;;
  *"pr view"*) cat "$d/files.txt" ;;
  *"/issues/"*"/comments"*) cat "$d/comments.txt" ;;
  *"/commits/"*) cat "$d/files.txt" ;;
  *"/pulls/"*"/commits"*) echo abc123 ;;
  *) echo "fake gh: unexpected call: $args" >&2; exit 1 ;;
esac
"""

UPLOAD_1 = "![A](https://github.com/user-attachments/assets/1)"
UPLOAD_2 = "![B](https://github.com/user-attachments/assets/2)"


@unittest.skipUnless(shutil.which("bash"), "needs bash")
def make_fake_gh(testcase):
    """Return a folder that holds a stub gh, and the environment that finds it."""
    folder = tempfile.mkdtemp()
    testcase.addCleanup(shutil.rmtree, folder)
    stub = Path(folder) / "gh"
    # The nix sandbox has no /usr/bin/env, so the shebang names bash directly.
    stub.write_text(FAKE_GH.replace("#!BASH", "#!" + shutil.which("bash")))
    stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": folder + os.pathsep + os.environ["PATH"],
        "FAKE_GH_DIR": folder,
        "GH_TOKEN": "test-token",
    }
    return folder, env


class PrEvidenceCheckTests(unittest.TestCase):
    def setUp(self):
        self.folder, self.env = make_fake_gh(self)

    def set_pr(self, files, comments, body="User impact: none.\n"):
        # The script reads each comment as base64, so each body is encoded alone.
        bodies = [comments] if isinstance(comments, str) else comments
        encoded = "".join(base64.b64encode(c.encode()).decode() + "\n" for c in bodies if c)
        for name, text in (("files.txt", files), ("comments.txt", encoded), ("body.txt", body)):
            Path(self.folder, name).write_text(text)

    def check(self):
        return subprocess.run(
            ["bash", str(PR_CHECK), "--repo", "owner/repo", "5"],
            capture_output=True,
            text=True,
            env=self.env,
        )

    def test_raw_local_picture_line_fails(self):
        self.set_pr(
            "src/lupin/serve.py\n",
            f"{UPLOAD_1}\n{UPLOAD_2}\nevidence/5/before.png\n",
        )
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("local-picture-path-not-embedded=1-line(s)", result.stdout)

    def test_embedded_pictures_and_prose_names_pass(self):
        self.set_pr(
            "src/lupin/serve.py\n",
            f"{UPLOAD_1}\n{UPLOAD_2}\nSee after-overview.png for the layout.\n",
        )
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("ok    #5 pictures=2", result.stdout)

    def test_local_embed_with_no_upload_fails(self):
        self.set_pr("src/lupin/serve.py\n", "![Before](./evidence/5/before.png)\n")
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("pictures-on-the-PR=0", result.stdout)
        self.assertIn("local-picture-path-not-embedded=1-line(s)", result.stdout)

    def test_pr_without_visual_files_is_not_checked(self):
        self.set_pr("README.md\n", "")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("n/a   #5", result.stdout)

    def test_each_raw_picture_form_fails(self):
        forms = [
            "evidence/5/before.png",
            "Before: ./evidence/5/before.png",
            "**evidence/5/before.png**",
            '<img src="./evidence/5/before.png">',
            '![Before](./evidence/5/before.png "Before")',
            "![Before](./my shots/before.png)",
            "[before](./evidence/5/before.png)",
            "before.png",
            "![Before](before.png)",
        ]
        for form in forms:
            with self.subTest(form=form):
                self.set_pr("src/lupin/serve.py\n", f"{UPLOAD_1}\n{UPLOAD_2}\n{form}\n")
                result = self.check()
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("local-picture-path-not-embedded=1-line(s)", result.stdout)

    def test_code_fences_code_spans_and_hosted_urls_pass(self):
        comment = (
            "Syntax: `![before](./evidence/123/before.png)`\n\n"
            "```\n![Before](./evidence/5/before.png)\n```\n\n"
            "![Hosted](https://example.com/shots/before.png)\n"
            f"{UPLOAD_1}\n{UPLOAD_2}\n"
        )
        self.set_pr("src/lupin/serve.py\n", comment)
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("ok    #5 pictures=3", result.stdout)

    def test_open_fence_in_one_comment_does_not_hide_the_next(self):
        self.set_pr(
            "src/lupin/serve.py\n",
            ["```\nnot closed", f"{UPLOAD_1}\n{UPLOAD_2}\n![Before](./evidence/5/before.png)\n"],
        )
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("local-picture-path-not-embedded=1-line(s)", result.stdout)

    def test_bold_bare_name_line_fails(self):
        self.set_pr("src/lupin/serve.py\n", f"{UPLOAD_1}\n{UPLOAD_2}\n**before.png**\n")
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("local-picture-path-not-embedded=1-line(s)", result.stdout)

    def test_upload_syntax_in_code_does_not_count_as_a_picture(self):
        quoted = "Example: `![x](https://github.com/user-attachments/assets/1)`\n"
        self.set_pr("src/lupin/serve.py\n", [quoted, quoted])
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("pictures-on-the-PR=0", result.stdout)

    def test_longer_fence_holds_a_shorter_fence_line(self):
        comment = "````\n```\n![x](./evidence/1/a.png)\n````\n" f"{UPLOAD_1}\n{UPLOAD_2}\n"
        self.set_pr("src/lupin/serve.py\n", comment)
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_tilde_fence_holds_a_backtick_line(self):
        comment = "~~~\n```\n![x](./evidence/1/a.png)\n~~~\n" f"{UPLOAD_1}\n{UPLOAD_2}\n"
        self.set_pr("src/lupin/serve.py\n", comment)
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_fence_closes_only_on_a_bare_fence_line(self):
        comment = "```\n```python\n![x](./a.png)\n```\n" f"{UPLOAD_1}\n{UPLOAD_2}\n"
        self.set_pr("src/lupin/serve.py\n", comment)
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_multi_backtick_code_span_passes(self):
        comment = (
            "Use ``a `b` c`` and `` `![x](./evidence/5/before.png)` ``.\n"
            f"{UPLOAD_1}\n{UPLOAD_2}\n"
        )
        self.set_pr("src/lupin/serve.py\n", comment)
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_unclosed_backtick_is_text_so_its_picture_fails(self):
        self.set_pr(
            "src/lupin/serve.py\n",
            f"a `unclosed ![x](./evidence/5/before.png)\n{UPLOAD_1}\n{UPLOAD_2}\n",
        )
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("local-picture-path-not-embedded=1-line(s)", result.stdout)

    def test_crlf_fence_passes_and_crlf_raw_line_fails(self):
        self.set_pr(
            "src/lupin/serve.py\n",
            f"```\r\n![x](./evidence/5/before.png)\r\n```\r\n{UPLOAD_1}\r\n{UPLOAD_2}\r\n",
        )
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.set_pr("src/lupin/serve.py\n", f"{UPLOAD_1}\r\n{UPLOAD_2}\r\nevidence/5/before.png\r\n")
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("local-picture-path-not-embedded=1-line(s)", result.stdout)

    def test_quoted_and_indented_fences_pass_and_quoted_raw_line_fails(self):
        quoted = "> ```\n> ![x](./evidence/5/before.png)\n> ```\n"
        indented = "- item\n  ```\n  ![x](./evidence/5/before.png)\n  ```\n"
        for comment in (quoted, indented):
            with self.subTest(comment=comment):
                self.set_pr("src/lupin/serve.py\n", f"{comment}{UPLOAD_1}\n{UPLOAD_2}\n")
                result = self.check()
                self.assertEqual(result.returncode, 0, result.stdout)
        self.set_pr("src/lupin/serve.py\n", f"> ![x](./evidence/5/before.png)\n{UPLOAD_1}\n{UPLOAD_2}\n")
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)

    def test_scheme_less_url_with_a_picture_name_passes(self):
        self.set_pr(
            "src/lupin/serve.py\n",
            f"see github.com/org/repo/blob/main/docs/shot.png\n{UPLOAD_1}\n{UPLOAD_2}\n",
        )
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_unclosed_fence_does_not_hide_a_raw_path(self):
        self.set_pr(
            "src/lupin/serve.py\n",
            [f"{UPLOAD_1}\n{UPLOAD_2}\n", "Before:\n```\nAfter: ./evidence/5/after.png\n"],
        )
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("local-picture-path-not-embedded=1-line(s)", result.stdout)

    def test_unclosed_fence_does_not_count_its_pictures(self):
        self.set_pr("src/lupin/serve.py\n", f"```\n{UPLOAD_1}\n{UPLOAD_2}\n")
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("pictures-on-the-PR=0", result.stdout)

    def test_dotted_folder_in_a_local_path_fails(self):
        forms = [
            "Before: ./evidence/2026.11.29/before.png",
            "![Before](./evidence/v1.2/before.png)",
            "Shot: evidence/v1.2/before.png",
        ]
        for form in forms:
            with self.subTest(form=form):
                self.set_pr("src/lupin/serve.py\n", f"{UPLOAD_1}\n{UPLOAD_2}\n{form}\n")
                result = self.check()
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("local-picture-path-not-embedded=1-line(s)", result.stdout)

    def test_plain_links_to_attachments_are_not_pictures(self):
        comment = (
            "[zip](https://github.com/user-attachments/assets/1)\n"
            "[log](https://github.com/user-attachments/assets/2)\n"
        )
        self.set_pr("src/lupin/serve.py\n", comment)
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("pictures-on-the-PR=0", result.stdout)

    def test_bare_upload_line_and_img_upload_count_as_pictures(self):
        comment = (
            "https://github.com/user-attachments/assets/1\n"
            '<img src="https://github.com/user-attachments/assets/2">\n'
        )
        self.set_pr("src/lupin/serve.py\n", comment)
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("ok    #5 pictures=2", result.stdout)

    def test_backticked_local_picture_alone_on_a_line_fails(self):
        forms = [
            "Before: `./evidence/5/before.png`",
            "- `./evidence/5/before.png`",
            "**`./evidence/5/before.png`**",
            "> `before.png`",
            "``./evidence/5/before.png``",
            "`./my shots/before.png`",
        ]
        for form in forms:
            with self.subTest(form=form):
                self.set_pr("src/lupin/serve.py\n", f"{UPLOAD_1}\n{UPLOAD_2}\n{form}\n")
                result = self.check()
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("local-picture-path-not-embedded=1-line(s)", result.stdout)

    def test_code_span_in_a_sentence_table_or_quoted_syntax_passes(self):
        lines = [
            "Use `./evidence/5/before.png` for the layout.",
            "`![x](./evidence/5/before.png)`",
            '`<img src="./evidence/5/before.png">`',
            "`[before](./evidence/5/before.png)`",
            "| `./evidence/5/before.png` | Before |",
            "`https://example.com/shot.png`",
            "Use `before.png`",
            "```\n`./evidence/5/before.png`\n```",
        ]
        for line in lines:
            with self.subTest(line=line):
                self.set_pr("src/lupin/serve.py\n", f"{line}\n{UPLOAD_1}\n{UPLOAD_2}\n")
                result = self.check()
                self.assertEqual(result.returncode, 0, result.stdout)


FAKE_CURL = """#!BASH
printf '%s\\n' "$*" >> "$FAKE_GH_DIR/curl-args.txt"
config=$(cat)
while [ $# -gt 0 ]; do
  [ "$1" = -o ] && out=$2
  shift
done
case "$config" in
  *broken*) printf '404 text/html'; exit 22 ;;
esac
echo data > "$out"
printf '200 image/png'
"""
SIGNED = "https://private-user-images.githubusercontent.com/1/{}.png?jwt=secret&amp;x=1"


class PrEvidenceFetchTests(unittest.TestCase):
    def setUp(self):
        self.folder, self.env = make_fake_gh(self)
        curl = Path(self.folder, "curl")
        curl.write_text(FAKE_CURL.replace("#!BASH", "#!" + shutil.which("bash")))
        curl.chmod(0o755)
        self.out = Path(self.folder, "out")

    def fetch(self, *names):
        # The fake gh prints comments.txt, which stands for the body_html output.
        html = "".join(
            f'<p><a href="{SIGNED.format(n)}"><img src="{SIGNED.format(n)}" '
            'data-canonical-src="https://example.com/no.png"></a></p>\n'
            for n in names
        )
        Path(self.folder, "comments.txt").write_text(html)
        return subprocess.run(
            ["bash", str(PR_CHECK), "--repo", "owner/repo", "--fetch", str(self.out), "5"],
            capture_output=True,
            text=True,
            env=self.env,
        )

    def test_each_picture_is_saved_once_and_no_secret_is_shown(self):
        result = self.fetch("before", "after")
        self.assertEqual(result.returncode, 0, result.stderr)
        paths = [str(self.out / "pr5-1.png"), str(self.out / "pr5-2.png")]
        self.assertEqual(result.stdout.split(), paths)
        self.assertNotIn("secret", result.stdout + result.stderr)
        args = Path(self.folder, "curl-args.txt").read_text()
        self.assertNotIn("test-token", args)
        self.assertNotIn("secret", args)

    def test_failed_download_fails_loudly(self):
        result = self.fetch("before", "broken")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("picture 2 not downloaded (curl exit 22, HTTP 404)", result.stderr)
        self.assertNotIn("secret", result.stdout + result.stderr)

    def test_no_picture_fails(self):
        result = self.fetch()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("no picture", result.stderr)


REVIEW_LINT = SCRIPTS.parents[1] / "code-review" / "scripts" / "review-lint.sh"
REVIEW_BODY = (
    "Round 1. LEVEL: size-s. Target: owner/repo PR #5 at abc123\n"
    "Summary: The change is small.\n"
    "Model: claude-haiku-5-5\n"
    "Verdict: Approved.\n"
    "Probe: grep -rn foo found no hits.\n"
    "Callers checked: grep found none.\n"
    "Not checked: nothing.\n"
)


class ReviewLintTests(unittest.TestCase):
    def setUp(self):
        self.folder, self.env = make_fake_gh(self)
        Path(self.folder, "files.txt").write_text("src/lupin/serve.py\n")
        Path(self.folder, "body.txt").write_text("User impact: none.\n")
        Path(self.folder, "review.txt").write_text("APPROVED\n" + REVIEW_BODY)

    def lint(self):
        return subprocess.run(
            ["bash", str(REVIEW_LINT), "--repo", "owner/repo", "5"],
            capture_output=True,
            text=True,
            env=self.env,
        )

    def test_approval_passes_when_the_evidence_check_passes(self):
        Path(self.folder, "comments.txt").write_text(
            base64.b64encode(f"{UPLOAD_1}\n{UPLOAD_2}\n".encode()).decode() + "\n"
        )
        result = self.lint()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("ok   visual evidence check", result.stdout)

    def test_approval_fails_when_the_evidence_check_fails(self):
        Path(self.folder, "comments.txt").write_text(
            base64.b64encode(f"{UPLOAD_1}\n{UPLOAD_2}\nevidence/5/before.png\n".encode()).decode()
            + "\n"
        )
        result = self.lint()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL visual evidence check", result.stdout)

    def test_approval_fails_when_the_comments_cannot_be_read(self):
        # No comments.txt: the stub's cat fails, as a failed gh read would.
        result = self.lint()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("FAIL visual evidence check", result.stdout)


if __name__ == "__main__":
    unittest.main()
