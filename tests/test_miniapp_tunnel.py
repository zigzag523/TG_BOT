from __future__ import annotations

import unittest

from bot.miniapp.tunnel import extract_quick_tunnel_url


class TestCloudflareQuickTunnelParsing(unittest.TestCase):
    def test_extracts_url_from_cloudflared_output(self):
        line = "Your quick Tunnel has been created! Visit it at https://quiet-forest-123.trycloudflare.com"
        self.assertEqual(
            extract_quick_tunnel_url(line),
            "https://quiet-forest-123.trycloudflare.com",
        )

    def test_rejects_non_cloudflare_urls(self):
        self.assertIsNone(extract_quick_tunnel_url("https://example.com"))
        self.assertIsNone(extract_quick_tunnel_url("Tunnel connection established"))

    def test_removes_trailing_punctuation(self):
        self.assertEqual(
            extract_quick_tunnel_url("https://quiet-forest.trycloudflare.com."),
            "https://quiet-forest.trycloudflare.com",
        )


if __name__ == "__main__":
    unittest.main()
