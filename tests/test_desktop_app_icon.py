"""Check desktop source selection, launch-page resources and native formats."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from desktop import avalon_native

try:
    from PIL import Image
except ImportError:
    Image = None


class DesktopAppIconTests(unittest.TestCase):
    def test_offline_splash_embeds_the_native_icon_and_keeps_an_inline_fallback(self):
        desktop = Path(avalon_native.__file__).parent
        config = json.loads((desktop / "src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
        self.assertIn("icons/128x128.png", config["build"]["frontendDist"])
        self.assertIn("icons/128x128.png", config["bundle"]["icon"])
        html = (desktop / "dist/index.html").read_text(encoding="utf-8")
        self.assertIn('<img id="launch-icon"', html)
        self.assertIn("<svg ", html)
        js = (desktop / "dist/splash.js").read_text(encoding="utf-8")
        self.assertIn("./128x128.png", js)
        self.assertIn("../../assets/brand/avalon/identity/logo/avalon.png", js)

    def test_gtk_uses_neutral_symbol_without_valid_source(self):
        with patch.dict(os.environ, {"AVALON_FOSS_BRAND": "1"}):
            self.assertEqual(avalon_native.ensure_local_icon(), avalon_native.LOGO_DIR / "avalon-star.svg")
        with tempfile.TemporaryDirectory() as tmp, patch.object(avalon_native, "LOGO_DIR", Path(tmp)):
            svg = Path(tmp) / "avalon-star.svg"
            svg.touch()
            self.assertEqual(avalon_native.ensure_local_icon(), svg)
            (Path(tmp) / "avalon.png").write_bytes(b"invalid PNG")
            self.assertEqual(avalon_native.ensure_local_icon(), svg)

    @unittest.skipIf(Image is None, "Pillow is required to check icon generation")
    def test_desktop_formats_reproduce_the_application_artwork(self):
        from desktop.scripts import gen_icons

        if not gen_icons.BRAND_PNG.exists():
            self.skipTest("Brand-free source distribution")
        with patch.dict(os.environ, {"AVALON_FOSS_BRAND": "0"}), tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(avalon_native.ensure_local_icon(), gen_icons.BRAND_PNG)
            with Image.open(gen_icons.BRAND_PNG) as source:
                master = source.convert("RGBA")
            self.assertTrue(gen_icons.render_avalon_master().tobytes() == master.tobytes())
            gen_icons.generate_icons(Path(tmp))
            for filename, size in (("128x128.png", 128), ("icon.png", 512), ("icon.ico", 256)):
                expected = master.resize((size, size), Image.Resampling.LANCZOS)
                with Image.open(Path(tmp) / filename) as icon:
                    self.assertTrue(icon.convert("RGBA").tobytes() == expected.tobytes(), filename)
            with Image.open(Path(tmp) / "icon.icns") as icon:
                expected_mac = gen_icons.render_macos_icns_master(master)
                self.assertTrue(icon.convert("RGBA").tobytes() == expected_mac.tobytes())

    @unittest.skipIf(Image is None, "Pillow is required to check icon generation")
    def test_missing_or_invalid_png_matches_forced_neutral_build(self):
        from desktop.scripts import gen_icons

        with patch.dict(os.environ, {"AVALON_FOSS_BRAND": "1"}):
            neutral = gen_icons.render_avalon_master(128)
            self.assertEqual(neutral.getpixel((0, 0))[3], 0)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"AVALON_FOSS_BRAND": "0"}):
            png = Path(tmp) / "avalon.png"
            with patch.object(gen_icons, "BRAND_PNG", png):
                self.assertEqual(gen_icons.render_avalon_master(128), neutral)
                png.write_bytes(b"invalid PNG")
                self.assertEqual(gen_icons.render_avalon_master(128), neutral)
