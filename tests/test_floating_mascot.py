"""Offline geometry checks for the optional desktop artwork and neutral fallback."""
import json
from pathlib import Path
import re
import unittest


WEB = Path(__file__).resolve().parents[1] / "web"


class FloatingMascotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.css = (WEB / "telemetry-rail.css").read_text(encoding="utf-8")
        spec = json.loads((WEB / "rig/saber-knight-rig.json").read_text(encoding="utf-8"))
        cls.torso = spec["peekingTorso"]

    def test_both_layers_meet_the_rim_at_every_panel_size(self):
        rim = re.search(r"--tr-rim:\s*calc\(var\(--tr-mascot-height\)\s*\*\s*(\d+)\s*/\s*(\d+)\)", self.css)
        self.assertIsNotNone(rim, "Anchor the panel to the original wrist line")
        numerator, height = map(int, rim.groups())
        self.assertEqual((numerator, height), (self.torso["rimY"], self.torso["canvasSize"][1]))
        self.assertRegex(self.css, r"\.tr-mascot,\s*\.tr-paws\s*\{[^}]*height:\s*var\(--tr-mascot-height\)")
        self.assertRegex(self.css, r"\.tr-rail\s*\{[^}]*padding:\s*var\(--tr-rim\)")
        size = re.search(r"--tr-mascot-height:\s*calc\(([\d.]+)px\s*\*\s*var\(--tr-mascot-scale\)\)", self.css)
        self.assertIsNotNone(size)
        scales = re.findall(r"--tr-mascot-scale:\s*([\d.]+);", self.css)
        self.assertGreaterEqual(len(scales), 5)
        hands = self.torso["pawsBounds512"]
        for scale in scales:
            with self.subTest(scale=scale):
                unit = float(size.group(1)) * float(scale) / height
                edge = numerator * unit
                self.assertLessEqual(hands["minY"] * unit, edge)
                self.assertLess(edge, hands["maxY"] * unit)

    def test_neutral_badge_stays_above_the_panel_without_a_second_image(self):
        self.assertRegex(self.css, r"\.tr-paws\s*\{[^}]*visibility:\s*hidden")
        self.assertRegex(self.css, r'\[data-brand-assets-mode="full"\][^{]*\.tr-paws:not\(\.is-minimal-brand-mark\)\s*\{[^}]*visibility:\s*visible')
        badge = re.search(r'\[data-brand-assets-mode="minimal"\][^{]*\.tr-still[^{]*\{[^}]*height:\s*([\d.]+)%', self.css)
        self.assertIsNotNone(badge)
        self.assertLess(float(badge.group(1)) / 100, self.torso["rimY"] / self.torso["canvasSize"][1])
