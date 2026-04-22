# Logo Downloader

> **Important**: For the most reliable performance and to easily handle CAPTCHAs, it is highly recommended to run these scripts by connecting to a Google Chrome instance in debug mode. 

### Start Chrome in Debug Mode (macOS)
```bash
/Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome --remote-debugging-port=9222 --user-data-dir=".chrome-debug-profile"
```

A collection of AI-powered and specialized scripts to download official brand logos in SVG and PNG formats.

## Features

- **AI-Driven Search**: Uses OpenAI's GPT models to navigate through search results and find the best logo assets.
- **SVG & PNG Support**: Dedicated scripts for vector (SVG) and raster (PNG) formats.
- **Multiple Sources**: Searches across various logo sites like WorldVectorLogo, VectorSeek, Seeklogo, and more.
- **Handling Challenges**: Automatically handles common issues like ZIP extraction, popups, and provides a way to solve CAPTCHAs manually.
- **Browser Automation**: Powered by Playwright and Selenium.

## Installation

1. **Clone the repository**.
2. **Create a virtual environment**:
   ```bash
   python -m venv .venv
   source .venv/bin/activate  # On Windows use `.venv\Scripts\activate`
   ```
3. **Install dependencies**:
   ```bash
   pip install -r requirements.txt
   ```
4. **Install Playwright browsers**:
   ```bash
   playwright install chromium
   ```

## Configuration

Set your OpenAI API key as an environment variable:

```bash
export OPENAI_API_KEY="your-api-key-here"
```

## Usage

### 1. Download SVG Logos (AI-Powered)

This script uses OpenAI to browse the web and find SVG logos. For best results, use the Chrome Debug mode described above.

```bash
python download_svg_logos_prompt_playwright.py --csv logos.csv --output logos_output/svg --connect-cdp http://127.0.0.1:9222
```

**Key Arguments**:
- `--csv`: Path to CSV file with `category` and `brand` columns.
- `--output`: Directory where logos and results will be saved (default: `logos_output`).
- `--limit`: (Optional) Number of brands to process.
- `--headed`: Run with a visible browser window.
- `--chrome-debug`: Launch a persistent Chrome profile (useful for manual interventions).
- `--openai-model`: OpenAI model to use (default: `gpt-4o`).

### 2. Download PNG Logos (AI-Powered)

Similar to the SVG script, but optimized for finding high-resolution PNGs.

```bash
python download_png_logos_prompt_playwright.py --csv logos.csv --output logos_output/png --connect-cdp http://127.0.0.1:9222
```

If `--csv` is omitted, it automatically attempts to re-process brands that failed in previous runs by looking at existing result CSVs in `logos_output`.

### 3. Seeklogo Downloader (Specialized)

A specialized script for downloading logos specifically from Seeklogo.com. It requires an already running Chrome instance with remote debugging enabled.

1. **Start Chrome with remote debugging**:
   ```bash
   /Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome --remote-debugging-port=9222 --user-data-dir=".chrome-debug-profile"
   ```
2. **Run the script**:
   ```bash
   python download_seeklogo_csv_playwright.py --csv logos.csv --connect-cdp http://127.0.0.1:9222
   ```

*Note: Despite the name, this script uses Selenium to attach to the Chrome instance.*

## Project Structure

- `logos.csv`: Sample input file.
- `requirements.txt`: Python dependencies.
- `download_svg_logos_prompt_playwright.py`: AI-driven SVG downloader.
- `download_png_logos_prompt_playwright.py`: AI-driven PNG downloader.
- `download_seeklogo_csv_playwright.py`: Specialized Seeklogo downloader.

## Troubleshooting

- **CAPTCHA**: If you encounter a CAPTCHA, it's best to run in `--headed` mode or use `--chrome-debug` to manually solve it. The scripts are designed to wait for manual resolution.
- **Missing API Key**: Ensure `OPENAI_API_KEY` is set in your environment.
