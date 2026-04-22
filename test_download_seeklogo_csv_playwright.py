from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import download_seeklogo_csv_playwright as seeklogo


class BuildChromeServiceTests(unittest.TestCase):
    def test_build_chrome_service_prefers_explicit_driver_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            explicit_driver = Path(tmp_dir) / "chromedriver"
            explicit_driver.write_text("driver", encoding="utf-8")

            with patch.dict(os.environ, {"CHROMEDRIVER": str(explicit_driver)}, clear=False):
                service, filtered_path = seeklogo.build_chrome_service()

            self.assertEqual(service.path, str(explicit_driver))
            self.assertIsNone(filtered_path)

    def test_build_chrome_service_resolves_manager_driver_before_webdriver_starts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            resolved_driver = Path(tmp_dir) / "resolved-chromedriver"
            browser_binary = Path(tmp_dir) / "Google Chrome"
            resolved_driver.write_text("driver", encoding="utf-8")
            browser_binary.write_text("browser", encoding="utf-8")
            captured: dict[str, str | None] = {}

            def fake_binary_paths(_self: object, args: list[str]) -> dict[str, str]:
                captured["path"] = os.environ.get("PATH")
                captured["browser_arg"] = args[args.index("--browser-path") + 1] if "--browser-path" in args else None
                return {
                    "driver_path": str(resolved_driver),
                    "browser_path": str(browser_binary),
                }

            with patch.dict(os.environ, {"CHROMEDRIVER": "", "SE_CHROMEDRIVER": ""}, clear=False):
                with patch.object(seeklogo, "_build_filtered_path_without_chromedriver", return_value="/filtered/path"):
                    with patch.object(seeklogo.SeleniumManager, "binary_paths", new=fake_binary_paths):
                        service, filtered_path = seeklogo.build_chrome_service(browser_binary=str(browser_binary))

            self.assertEqual(service.path, str(resolved_driver))
            self.assertEqual(captured["path"], "/filtered/path")
            self.assertEqual(captured["browser_arg"], str(browser_binary))
            self.assertIsNone(filtered_path)


if __name__ == "__main__":
    unittest.main()