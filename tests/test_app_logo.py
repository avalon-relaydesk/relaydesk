"""Exercise the anonymous app icon route without opening a port or a database."""

import io
import os
import tempfile
import unittest
from email import message_from_bytes
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from desk import server


def get(path, host="127.0.0.1", etag=None):
    request = f"GET {path} HTTP/1.0\r\nHost: {host}\r\n"
    if etag:
        request += f"If-None-Match: {etag}\r\n"
    sock = Mock()
    sock.makefile.return_value = io.BytesIO((request + "\r\n").encode("ascii"))
    output = io.BytesIO()
    sock.sendall.side_effect = output.write
    hub = SimpleNamespace(worker_only=False, _bind_host="127.0.0.1")
    server.Handler(sock, ("127.0.0.1", 10000), hub)
    status, response = output.getvalue().split(b"\r\n", 1)
    headers, body = response.split(b"\r\n\r\n", 1)
    return int(status.split()[1]), message_from_bytes(headers), body


class AppLogoTests(unittest.TestCase):
    def test_public_icon_in_community_edition(self):
        with patch.dict(os.environ, AVALON_FOSS_BRAND="", AVALON_BRAND_ASSETS="minimal"):
            status, headers, raw = get("/brand/avalon.png")
            self.assertEqual(status, 200)
            self.assertEqual(headers["Content-Security-Policy"], server.CONTENT_SECURITY_POLICY)
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            logo = server.BRAND_ROOT / "identity/logo/avalon.png"
            if logo.is_file():
                self.assertEqual(headers["Content-Type"], "image/png")
                self.assertEqual(raw, logo.read_bytes())
            else:
                self.assertEqual(headers["Content-Type"], "image/svg+xml")
                self.assertTrue(raw.startswith(b"<svg"))
            self.assertEqual(get("/brand/avalon.png", etag=headers["ETag"])[0], 304)

    def test_neutral_icon_on_missing_or_invalid_file(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(server, "BRAND_ROOT", Path(tmp)):
            logo = Path(tmp) / "identity/logo/avalon.png"
            logo.parent.mkdir(parents=True)
            for content in (None, b"not an image"):
                if content:
                    logo.write_bytes(content)
                status, headers, raw = get("/brand/avalon.png")
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Type"], "image/svg+xml")
                self.assertTrue(raw.startswith(b"<svg"))
        with patch.dict(os.environ, AVALON_FOSS_BRAND="1"):
            self.assertEqual(get("/brand/avalon.png")[1]["Content-Type"], "image/svg+xml")

    def test_exact_route_and_host_validation(self):
        self.assertEqual(get("/brand/avalon.png", host="wrong.example")[0], 421)
        for path in ("/brand/identity/logo/avalon.png", "/brand/other.png", "/brand/../avalon.png"):
            self.assertEqual(get(path)[0], 404, path)

    def test_login_and_showcase_use_app_icon_before_hydration(self):
        for page in ("index.html", "saber-showcase.html"):
            html = (server.WEB / page).read_text(encoding="utf-8")
            self.assertIn('rel="icon" href="/brand/avalon.png"', html)
            self.assertIn('src="/brand/avalon.png"', html)
