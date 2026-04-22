from __future__ import annotations

import argparse
import asyncio
import base64
import csv
import json
import os
import re
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse

from openai import AsyncOpenAI
from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    Response,
    async_playwright,
)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/144.0.0.0 Safari/537.36"
)

SEARCH_SITES: list[tuple[str, str]] = [
    ("worldvectorlogo", "worldvectorlogo.com"),
    ("vectorseek", "vectorseek.com"),
    ("logo.wine", "logo.wine"),
    ("brandslogos", "brandslogos.com"),
    ("logos-world", "logos-world.net"),
    ("freelogovectors", "freelogovectors.net"),
    ("iconape", "iconape.com"),
    ("vectorlogozone", "vectorlogo.zone"),
    ("pngwing", "pngwing.com"),
    ("kindpng", "kindpng.com"),
    ("pngitem", "pngitem.com"),
]

IGNORED_RESULT_HOST_PATTERNS = {
    "duckduckgo.com", "google.com", "bing.com", "yahoo.com",
    "youtube.com", "facebook.com", "instagram.com", "linkedin.com",
    "pinterest.com", "x.com", "twitter.com", "tiktok.com",
}

POSITIVE_TERMS = {
    "logo", "brand", "png", "transparent", "download", "original",
    "media", "assets", "brand assets", "wordmark", "logotype",
    "high resolution", "high quality",
}

LOGO_INTENT_TERMS = {
    "logo", "logos", "brand assets", "media kit", "press kit",
    "download logo", "logo download",
}

DEFAULT_TIMEOUT_MS = 20_000
DEFAULT_CHROME_DEBUG_PROFILE_DIR = ".chrome-debug-profile"
DEFAULT_OPENAI_MODEL = "gpt-4o"

MIN_PNG_BYTES = 10_000
MIN_PNG_DIMENSION = 256

PLANNER_INSTRUCTIONS = """
You are deciding the NEXT Playwright action to find the official high-quality PNG logo for a brand.

Rules:
- Use ONLY candidate ids from the provided state.
- Prefer exact brand + logo matches.
- Prefer pages on known logo sites; avoid search engine hosts, social media, and unrelated domains.
- Avoid icons/favicons/thumbnails; prefer high-resolution PNG downloads.
- Click into a relevant result/detail page first, then find a real download button.
- Use "try_candidate_asset" only when the candidate URL is a direct PNG (or clearly leads to a PNG) AND it matches the brand.
- Use "click" for links, result pages, or download buttons.
- Use "back" if stuck or on an irrelevant page.
- Use "finish" if nothing useful is left.

Return ONLY valid JSON:
{
  "action": "try_candidate_asset" | "click" | "back" | "finish",
  "candidate_id": "string or null",
  "reason": "short string"
}
""".strip()

@dataclass(slots=True)
class BrandRow:
    category: str
    brand: str

@dataclass(slots=True)
class DownloadResult:
    category: str
    brand: str
    status: str
    source_site: str | None = None
    source_page: str | None = None
    saved_path: str | None = None
    note: str | None = None

@dataclass(slots=True)
class PageScanContext:
    brand: str
    page_url: str
    page_title: str
    headings: list[str]
    candidate_text: str = ""
    candidate_context: str = ""
    openai_client: AsyncOpenAI | None = None
    openai_model: str | None = None

class AssetTracker:
    def __init__(self):
        self._urls: list[str] = []

    def on_response(self, response: Response):
        if response.status != 200: return
        content_type = response.headers.get("content-type", "")
        url_lower = response.url.lower()
        if url_lower.split("?")[0].endswith(".png") or "image/png" in content_type.lower() or "format=png" in url_lower:
            self._urls.append(response.url)

    def last_urls(self) -> list[str]: return self._urls

def require_openai_api_key() -> str:
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        print("Error: OPENAI_API_KEY is not set.")
        sys.exit(1)
    return key

def normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().lower()

def truncate_text(value: str, limit: int) -> str:
    return value[:limit] + "..." if len(value) > limit else value

CAPTCHA_MARKERS = (
    "captcha",
    "recaptcha",
    "hcaptcha",
    "cf-challenge",
    "cloudflare",
    "verify you are human",
    "verification required",
    "security check",
    "press and hold",
    "unusual traffic",
    "complete the challenge",
    "please check the captcha form.",
)

async def page_has_captcha(page: Page) -> bool:
    parts: list[str] = []
    try: parts.append(page.url)
    except: pass
    try: parts.append(await page.title())
    except: pass
    try:
        body = await page.locator("body").inner_text(timeout=1500)
        parts.append(body)
    except: pass
    combined = " ".join(parts).lower()
    return any(marker in combined for marker in CAPTCHA_MARKERS)

async def wait_for_captcha(page: Page, timeout_seconds: int = 1800) -> None:
    if not await page_has_captcha(page):
        return
    print(f"\nCaptcha or human verification detected on {page.url}. Solve it manually in the browser. Waiting until it disappears...")
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        await page.wait_for_timeout(2000)
        try:
            if not await page_has_captcha(page):
                print("Captcha resolved. Resuming automation.")
                return
        except: continue
    raise RuntimeError("Captcha was not solved in time.")

def score_text_against_brand(text: str, brand: str) -> float:
    text, brand = normalize_text(text), normalize_text(brand)
    if not brand: return 0.0
    if brand in text: return 10.0
    return 0.0

def page_or_candidate_has_brand_logo_intent(page_url: str, brand: str, *texts: str) -> bool:
    full_text = (" ".join(texts) + " " + page_url).lower()
    return brand.lower() in full_text and any(term in full_text for term in LOGO_INTENT_TERMS)

def slugify_for_path(value: str, fallback: str = "item") -> str:
    s = re.sub(r"[^a-zA-Z0-9_\-]+", "_", value).strip("_")
    return s or fallback


def decode_duckduckgo_href(href: str) -> str:
    try:
        parsed = urlparse(href)
        if "duckduckgo.com" not in parsed.netloc.lower():
            return href
        query = parse_qs(parsed.query)
        if "uddg" in query and query["uddg"]:
            return unquote(query["uddg"][0])
    except Exception:
        return href
    return href


def is_allowed_source_page(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.netloc.lower().removeprefix("www.")
    return any(host.endswith(domain) for _, domain in SEARCH_SITES)


def identify_source_site(url: str) -> str:
    host = urlparse(url).netloc.lower().removeprefix("www.")
    if not host:
        return "web"
    for site_name, domain in SEARCH_SITES:
        if host.endswith(domain):
            return site_name
    return host

def is_direct_asset_url(url: str) -> bool:
    return url.lower().split("?")[0].endswith(".png")

def build_search_queries(brand: str, category: str) -> list[str]:
    brand = brand.strip()
    category = (category or "").strip()
    base_terms = "logo png transparent"

    queries: list[str] = []
    for _, domain in SEARCH_SITES:
        queries.append(f'site:{domain} "{brand}" {category} {base_terms} high quality')
        queries.append(f'site:{domain} "{brand}" {category} {base_terms} download')

    # Generic fallbacks (still keep category in the query when available).
    if category:
        queries.append(f'"{brand}" {category} {base_terms} high resolution')
        queries.append(f'"{brand}" {category} brand assets logo png')
    else:
        queries.append(f'"{brand}" {base_terms} high resolution')
        queries.append(f'"{brand}" brand assets logo png')
    return queries


def parse_png_dimensions(png_bytes: bytes) -> tuple[int | None, int | None]:
    if not png_bytes or len(png_bytes) < 24:
        return None, None
    if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return None, None
    # PNG chunk layout: length(4) type(4) data(length) crc(4)
    # IHDR must be the first chunk and contains width/height as big-endian u32.
    try:
        ihdr_type = png_bytes[12:16]
        if ihdr_type != b"IHDR":
            return None, None
        width = struct.unpack(">I", png_bytes[16:20])[0]
        height = struct.unpack(">I", png_bytes[20:24])[0]
        if width <= 0 or height <= 0:
            return None, None
        return int(width), int(height)
    except Exception:
        return None, None

def is_plausible_png(png_bytes: bytes, source_url: str | None = None) -> bool:
    if not png_bytes or len(png_bytes) < MIN_PNG_BYTES:
        return False
    if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    w, h = parse_png_dimensions(png_bytes)
    if not w or not h:
        return False
    if w < MIN_PNG_DIMENSION or h < MIN_PNG_DIMENSION:
        return False
    return True

async def verify_png_with_gpt(
    client: AsyncOpenAI,
    model: str,
    brand: str,
    png_bytes: bytes,
    ctx: PageScanContext,
    source_url: str | None,
) -> bool:
    data_url = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
    prompt = (
        f"You are verifying whether an image is the correct brand logo. "
        f"Brand: {brand}. "
        f"Page title: {ctx.page_title}. "
        f"Candidate text: {ctx.candidate_text}. "
        f"Source URL: {source_url}.\n\n"
        "Answer ONLY with YES or NO."
    )
    try:
        resp = await client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }
            ],
            max_tokens=5,
        )
        content = (resp.choices[0].message.content or "").strip().upper()
        if content.startswith("YES"):
            return True
        if content.startswith("NO"):
            return False
        return False
    except Exception:
        # Fail closed when verification is configured; caller may choose a heuristic-only path by not providing a client.
        return False

async def is_brand_match(png_bytes: bytes, ctx: PageScanContext, source_url: str | None) -> bool:
    if not is_plausible_png(png_bytes, source_url): return False
    return score_text_against_brand(ctx.page_title + " " + ctx.candidate_text, ctx.brand) >= 5.0 or page_or_candidate_has_brand_logo_intent(ctx.page_url, ctx.brand, ctx.page_title, ctx.candidate_text)

async def fetch_url_bytes(context: BrowserContext, url: str) -> bytes | None:
    try:
        resp = await context.request.get(url, timeout=15000)
        return await resp.body() if resp.ok else None
    except: return None

async def save_png_bytes(target_path: Path, png_bytes: bytes, ctx: PageScanContext, source_url: str | None) -> bool:
    if not await is_brand_match(png_bytes, ctx, source_url):
        return False
    if not (is_allowed_source_page(ctx.page_url) or (source_url and is_allowed_source_page(source_url))):
        return False
    if ctx.openai_client:
        if not await verify_png_with_gpt(ctx.openai_client, ctx.openai_model, ctx.brand, png_bytes, ctx, source_url):
            return False
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_bytes(png_bytes)
    return True

async def try_save_asset_from_url(context: BrowserContext, target_path: Path, url: str, ctx: PageScanContext) -> bool:
    body = await fetch_url_bytes(context, url)
    return await save_png_bytes(target_path, body, ctx, url) if body else False

async def snapshot_prompt_candidates(page: Page, brand: str, max_candidates: int) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    locs = await page.locator("a, button, img").all()
    for i, loc in enumerate(locs[: max_candidates * 3]):
        try:
            if not await loc.is_visible():
                continue
            text = (await loc.inner_text()).strip()
            raw_href = await loc.get_attribute("href") or await loc.get_attribute("src")
            if not raw_href:
                continue

            href = decode_duckduckgo_href(raw_href)
            abs_url = urljoin(page.url, href)
            if abs_url.startswith(("javascript:", "mailto:", "tel:")):
                continue

            host = urlparse(abs_url).netloc.lower().removeprefix("www.")
            if any(host.endswith(p) for p in IGNORED_RESULT_HOST_PATTERNS):
                continue

            # Keep only direct PNGs or pages on allowed logo sites.
            if not (is_direct_asset_url(abs_url) or is_allowed_source_page(abs_url)):
                continue

            candidates.append({"id": str(i), "text": truncate_text(text, 100), "url": abs_url})
            await loc.evaluate(f"(el) => el.setAttribute('data-oa-pw-id', '{i}')")
            if len(candidates) >= max_candidates:
                break
        except Exception:
            continue
    return candidates

async def ask_model_for_next_action(client: AsyncOpenAI, model: str, state: dict[str, Any]) -> dict[str, Any]:
    try:
        resp = await client.chat.completions.create(model=model, messages=[{"role":"user", "content":f"STATE: {json.dumps(state)}\n\n{PLANNER_INSTRUCTIONS}"}], response_format={"type":"json_object"})
        return json.loads(resp.choices[0].message.content)
    except: return {"action": "finish"}

async def prompt_hunt_logo_on_page(
    client: AsyncOpenAI,
    model: str,
    page: Page,
    target_path: Path,
    brand: str,
    category: str,
    max_steps: int,
) -> bool:
    tracker, history = AssetTracker(), []
    page.on("response", tracker.on_response)
    last_candidate_text = ""
    last_candidate_url = ""
    for _ in range(max_steps):
        await wait_for_captcha(page)
        candidates = await snapshot_prompt_candidates(page, brand, 60)
        state = {
            "brand": brand,
            "category": category,
            "url": page.url,
            "title": await page.title(),
            "candidates": candidates,
            "history": history[-5:],
        }
        action = await ask_model_for_next_action(client, model, state)
        history.append(action)
        act, cid = action.get("action"), action.get("candidate_id")
        if act == "click" and cid:
            try: await page.locator(f'[data-oa-pw-id="{cid}"]').click(timeout=3000); await page.wait_for_timeout(2000)
            except: pass
            try:
                c = next((c for c in candidates if c.get("id") == str(cid)), None)
                if c:
                    last_candidate_text = str(c.get("text") or "")
                    last_candidate_url = str(c.get("url") or "")
            except Exception:
                pass
        elif act == "try_candidate_asset" and cid:
            c = next((c for c in candidates if c.get("id") == str(cid)), None)
            if c and c.get("url"):
                page_ctx = PageScanContext(
                    brand,
                    page.url,
                    await page.title(),
                    [],
                    candidate_text=str(c.get("text") or ""),
                    candidate_context=str(c.get("url") or ""),
                    openai_client=client,
                    openai_model=model,
                )
                try:
                    if await try_save_asset_from_url(page.context, target_path, str(c["url"]), page_ctx):
                        return True
                except Exception:
                    pass
        elif act == "back":
            try: await page.go_back(timeout=3000)
            except: pass
        elif act == "finish": break

        best: tuple[int, int, int, str, bytes] | None = None
        # Prefer the largest plausible PNG among the assets observed on the page.
        for url in tracker.last_urls():
            try:
                body = await fetch_url_bytes(page.context, url)
                if not body or not is_plausible_png(body, url):
                    continue
                w, h = parse_png_dimensions(body)
                if not w or not h:
                    continue
                score = w * h
                candidate = (score, w, h, url, body)
                if not best or candidate[0] > best[0] or (candidate[0] == best[0] and len(body) > len(best[4])):
                    best = candidate
            except Exception:
                continue

        if best:
            _, _, _, best_url, best_bytes = best
            page_ctx = PageScanContext(
                brand,
                page.url,
                await page.title(),
                [],
                candidate_text=last_candidate_text,
                candidate_context=last_candidate_url,
                openai_client=client,
                openai_model=model,
            )
            if await save_png_bytes(target_path, best_bytes, page_ctx, best_url):
                return True
    return False

async def download_brand_logo(client: AsyncOpenAI, model: str, page: Page, row: BrandRow, output_dir: Path) -> DownloadResult:
    target_path = output_dir / slugify_for_path(row.category) / f"{slugify_for_path(row.brand)}.png"
    if target_path.exists(): return DownloadResult(row.category, row.brand, "skipped_exists", saved_path=str(target_path))
    for query in build_search_queries(row.brand, row.category):
        try:
            await page.goto(f"https://duckduckgo.com/?q={quote_plus(query)}", timeout=15000)
            await wait_for_captcha(page)
            if await prompt_hunt_logo_on_page(client, model, page, target_path, row.brand, row.category, 8):
                return DownloadResult(
                    row.category,
                    row.brand,
                    "downloaded",
                    source_site=identify_source_site(page.url),
                    source_page=page.url,
                    saved_path=str(target_path),
                )
        except: pass
    return DownloadResult(row.category, row.brand, "not_found")

async def open_browser_context(playwright: Playwright, args: argparse.Namespace) -> tuple[Browser | None, BrowserContext, Page, bool]:
    if args.connect_cdp:
        browser = await playwright.chromium.connect_over_cdp(args.connect_cdp)
        context = browser.contexts[0] if browser.contexts else await browser.new_context(user_agent=USER_AGENT)
        page = await context.new_page()
        return browser, context, page, True
    if args.chrome_debug:
        context = await playwright.chromium.launch_persistent_context(args.chrome_debug_profile_dir or DEFAULT_CHROME_DEBUG_PROFILE_DIR, headless=not args.headed, user_agent=USER_AGENT)
        return None, context, context.pages[0] if context.pages else await context.new_page(), False
    browser = await getattr(playwright, args.browser).launch(headless=not args.headed)
    context = await browser.new_context(user_agent=USER_AGENT)
    return browser, context, await context.new_page(), False

def get_failed_brands():
    failed = {}
    files = [('logos_output/download_results.csv', 'category', 'brand', 'status'), ('logos_output/failed_logos.csv', 'category_name', 'brand', 'status'), ('logos_output/seeklogo_failed.csv', 'category', 'brand', 'status'), ('logos_output/seeklogo_results.csv', 'category', 'brand', 'status')]
    for path, cat_col, brand_col, status_col in files:
        if not Path(path).exists(): continue
        with open(path, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            if not reader.fieldnames: continue
            r_cat = cat_col if cat_col in reader.fieldnames else ('category_name' if 'category_name' in reader.fieldnames else 'category')
            for row in reader:
                c, b, s = row.get(r_cat), row.get(brand_col), row.get(status_col)
                if c and b:
                    if s and s.lower() in ['downloaded', 'skipped_exists', 'skipped_existing', 'success']:
                        if (c,b) in failed: del failed[(c,b)]
                    else:
                        if (c,b) not in failed: failed[(c,b)] = {'category':c, 'brand':b}
    return sorted(failed.values(), key=lambda x: (x['category'], x['brand']))

async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv")
    parser.add_argument("--output", default="logos_output/png")
    parser.add_argument("--openai-model", default=DEFAULT_OPENAI_MODEL)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--browser", default="chromium")
    parser.add_argument("--chrome-debug", action="store_true")
    parser.add_argument("--chrome-debug-profile-dir")
    parser.add_argument("--connect-cdp")
    args = parser.parse_args()
    
    rows = []
    if args.csv:
        with open(args.csv, 'r') as f:
            reader = csv.DictReader(f)
            for r in reader: rows.append(BrandRow(r.get('category') or r.get('category_name'), r['brand']))
    else:
        rows = [BrandRow(b['category'], b['brand']) for b in get_failed_brands()]
        
    if not rows:
        print("No brands to process."); return

    client = AsyncOpenAI(api_key=require_openai_api_key())
    async with async_playwright() as p:
        browser, context, page, attached = await open_browser_context(p, args)
        output_dir = Path(args.output); output_dir.mkdir(parents=True, exist_ok=True)
        with open(output_dir / "png_download_results.csv", "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=["category", "brand", "status", "source_page", "saved_path"])
            writer.writeheader()
            for row in rows:
                print(f"Processing {row.brand}...")
                res = await download_brand_logo(client, args.openai_model, page, row, output_dir)
                writer.writerow({"category": res.category, "brand": res.brand, "status": res.status, "source_page": res.source_page or "", "saved_path": res.saved_path or ""})
                print(f"Result: {res.status}")
        await context.close()
        if browser and not attached: await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
