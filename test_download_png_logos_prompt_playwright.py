from __future__ import annotations

import struct
import unittest

import download_png_logos_prompt_playwright as png_prompt


def make_fake_png(width: int, height: int, payload_len: int) -> bytes:
    signature = b"\x89PNG\r\n\x1a\n"

    ihdr_data = (
        struct.pack(">I", width)
        + struct.pack(">I", height)
        + b"\x08\x06\x00\x00\x00"  # bit depth 8, color type 6 (RGBA)
    )
    ihdr = struct.pack(">I", 13) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"

    idat_data = b"\x00" * payload_len
    idat = struct.pack(">I", payload_len) + b"IDAT" + idat_data + b"\x00\x00\x00\x00"

    iend = struct.pack(">I", 0) + b"IEND" + b"" + b"\x00\x00\x00\x00"
    return signature + ihdr + idat + iend


class DuckDuckGoDecodingTests(unittest.TestCase):
    def test_decode_duckduckgo_href_uddg_is_unwrapped(self) -> None:
        href = "https://duckduckgo.com/l/?uddg=https%3A%2F%2Fpngwing.com%2Fen%2Ffree-png-abc%3Fq%3Dx"
        self.assertEqual(
            png_prompt.decode_duckduckgo_href(href),
            "https://pngwing.com/en/free-png-abc?q=x",
        )


class SearchQueryTests(unittest.TestCase):
    def test_build_search_queries_include_category_and_sites(self) -> None:
        queries = png_prompt.build_search_queries("Acme", "Sewing Machines")
        self.assertTrue(queries)

        # Category should be present in all site-restricted queries.
        site_queries = [q for q in queries if q.lower().startswith("site:")]
        self.assertTrue(site_queries)
        self.assertTrue(all("sewing machines" in q.lower() for q in site_queries))

        for _, domain in png_prompt.SEARCH_SITES:
            self.assertTrue(any(f"site:{domain}" in q for q in site_queries), msg=domain)


class PngParsingTests(unittest.TestCase):
    def test_parse_png_dimensions_reads_ihdr(self) -> None:
        b = make_fake_png(512, 384, payload_len=10)
        self.assertEqual(png_prompt.parse_png_dimensions(b), (512, 384))

    def test_is_plausible_png_rejects_small_dimensions(self) -> None:
        payload_len = png_prompt.MIN_PNG_BYTES
        b = make_fake_png(64, 64, payload_len=payload_len)
        self.assertFalse(png_prompt.is_plausible_png(b))

    def test_is_plausible_png_accepts_large_enough_image(self) -> None:
        # Ensure total byte size exceeds MIN_PNG_BYTES.
        overhead = 8 + (4 + 4 + 13 + 4) + (4 + 4 + 0 + 4)  # signature + IHDR + IEND (no IDAT)
        payload_len = max(0, png_prompt.MIN_PNG_BYTES - overhead + 100)
        b = make_fake_png(
            png_prompt.MIN_PNG_DIMENSION,
            png_prompt.MIN_PNG_DIMENSION,
            payload_len=payload_len,
        )
        self.assertTrue(png_prompt.is_plausible_png(b))


if __name__ == "__main__":
    unittest.main()
