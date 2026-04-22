# SVG logo downloader

This script reads a CSV with columns:
- `category`
- `brand`

For each brand it:
1. searches these domains in order:
   - `worldvectorlogo.com`
   - `logo.wine`
   - `vectorseek.com`
   - `seeklogo.com`
2. opens the best matching page in Playwright
3. tries to download an SVG directly, or extract it from ZIP if the site gives a ZIP
4. saves the final SVG to:
   - `output/<category>/<brand>.svg`
5. writes a status log to:
   - `output/download_results.csv`

## Install

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r logo_scraper_requirements.txt
playwright install chromium
```

## Run

```bash
python download_svg_logos.py --csv brands.csv --output logos_output
```

For a small test:

```bash
python download_svg_logos.py --csv brands.csv --output logos_output --limit 10 --headed
```

## Notes

- `--headed` opens the real browser so you can watch what it is doing.
- For `--connect-cdp`, first confirm that `http://127.0.0.1:9222/json/version` is reachable.
- If you launch Chrome manually for CDP, use a fresh `--user-data-dir` such as `$HOME/chrome-cdp-profile`; reusing `~/Library/Application Support/Google/Chrome` or `--profile-directory=Default` can leave the debugging port unavailable.
- `--chrome-debug` is the easiest way to let the script launch its own debuggable Chrome profile.
- Some sites may change layout or block automation. When that happens, run headed first and inspect the failing brand.
- `vectorseek.com` often downloads ZIP files. The script extracts the first SVG from the ZIP automatically.
- The script uses DuckDuckGo site-restricted search per domain because site search UIs change often.
