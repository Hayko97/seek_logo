from __future__ import annotations

import argparse
import asyncio
import csv
import gzip
import io
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, TypeVar
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse
from xml.etree import ElementTree as ET

from openai import AsyncOpenAI
from playwright.async_api import (
    Browser,
    BrowserContext,
    Download,
    Page,
    Playwright,
    Response,
    TimeoutError as PlaywrightTimeoutError,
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
    ("seeklogo", "seeklogo.com"),
]

IGNORED_RESULT_HOST_PATTERNS = {
    "duckduckgo.com",
    "google.com",
    "bing.com",
    "yahoo.com",
    "youtube.com",
    "facebook.com",
    "instagram.com",
    "linkedin.com",
    "pinterest.com",
    "x.com",
    "twitter.com",
    "tiktok.com",
}

STOP_WORDS = {
    "logo",
    "vector",
    "svg",
    "png",
    "brand",
    "official",
    "download",
    "free",
    "ai",
    "eps",
    "inc",
    "llc",
    "company",
    "co",
    "ltd",
    "limited",
}

POSITIVE_TERMS = {
    "logo",
    "brand",
    "svg",
    "vector",
    "download",
    "original",
    "media",
    "assets",
    "brand assets",
    "wordmark",
    "logotype",
}

LOGO_INTENT_TERMS = {
    "logo",
    "logos",
    "wordmark",
    "logotype",
}

DOWNLOAD_ACTION_TERMS = {
    "download",
    "svg",
    "vector",
    "original file",
    "full resolution",
}

NEGATIVE_TERMS = {
    "favicon",
    "icon",
    "sprite",
    "mask",
    "glyph",
    "menu",
    "arrow",
    "close",
    "search",
    "facebook",
    "instagram",
    "linkedin",
    "twitter",
    "youtube",
    "apple-touch-icon",
}

GENERIC_ASSET_PATTERNS = [
    "/favicon",
    "favicon.",
    "apple-touch-icon",
    "/icon/",
    "/icons/",
    "/sprite/",
    "/sprites/",
    "mask-icon",
    "bootstrap-icons",
    "fontawesome",
    "feather-icons",
]

COOKIE_BUTTON_LABELS = [
    "accept",
    "accept all",
    "allow all",
    "agree",
    "i agree",
    "got it",
    "ok",
    "okay",
    "close",
    "continue",
]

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

DEFAULT_TIMEOUT_MS = 20_000
DEFAULT_PAGE_WAIT_MS = 1_200
PAGE_HUNT_TIMEOUT_SECONDS = 10
DEFAULT_CHROME_DEBUG_PROFILE_DIR = ".chrome-debug-profile"
DEFAULT_PROMPT_AGENT_MAX_STEPS = 8
DEFAULT_MAX_PROMPT_CANDIDATES = 60
DEFAULT_OPENAI_MODEL = "gpt-5.2"

PLANNER_INSTRUCTIONS = """
You are deciding the NEXT Playwright action to find the official SVG logo for a brand.

Rules:
- Use ONLY candidate ids that are present in the provided state.
- Never invent CSS selectors, XPath, HTML, URLs, or DOM nodes.
- Prefer exact brand + logo matches.
- Only trust candidates when the current page, candidate text, or candidate URL explicitly matches the brand together with logo/wordmark/logotype intent.
- Never hunt for raw .svg, .eps, or other asset URLs just because they exist on the page.
- Click into a relevant result/detail page first, then click a real download button if the page clearly matches the requested brand logo.
- Avoid favicon, icon, sprite, mask, social icons, site logos, menu icons, close buttons, search buttons, and unrelated brands such as Shutterstock.
- Use "click" for promising result links, detail pages, or download buttons on an already relevant brand-logo page.
- Use "back" if the current page looks irrelevant or stuck. If one search result is not correct, go back and try ANOTHER one.
- Use "finish" only if there is nothing useful left to try on this page or search results.
- Do not use "try_candidate_asset" unless the state already proves an exact brand-logo match.
- Your goal is to keep trying relevant pages until you find the correct logo download.

Return ONLY valid JSON with this exact shape:
{
  "action": "try_candidate_asset" | "click" | "back" | "finish",
  "candidate_id": "string or null",
  "reason": "short string"
}
""".strip()

T = TypeVar("T")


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
class AssetCandidate:
    source_kind: str
    url: str | None
    text: str
    context_text: str
    score: float
    selector: str | None = None
    nth: int | None = None


@dataclass(slots=True)
class PageSignature:
    url: str
    title: str
    headings: tuple[str, ...]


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


class PageHuntTimeoutError(RuntimeError):
    pass


class AssetTracker:
    def __init__(self) -> None:
        self.responses: list[tuple[str, str]] = []

    async def on_response(self, response: Response) -> None:
        try:
            content_type = (response.headers.get("content-type") or "").lower()
            url = response.url
            if self._looks_like_asset(url, content_type):
                self.responses.append((url, content_type))
                if len(self.responses) > 100:
                    self.responses = self.responses[-100:]
        except Exception:
            return

    @staticmethod
    def _looks_like_asset(url: str, content_type: str) -> bool:
        lowered = url.lower()
        if lowered.endswith((".svg", ".svgz", ".zip")):
            return True
        return (
            "image/svg+xml" in content_type
            or "application/zip" in content_type
            or "octet-stream" in content_type
        )

    def last_urls(self) -> list[str]:
        return [url for url, _ in self.responses[-20:]]


def require_openai_api_key() -> str:
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is required")
    return api_key


def normalize_text(value: str) -> str:
    value = (value or "").lower().strip()
    value = value.replace("&", " and ")
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def tokenize_brand(value: str) -> list[str]:
    return [token for token in normalize_text(value).split() if token and token not in STOP_WORDS]


def truncate_text(value: str, limit: int) -> str:
    cleaned = re.sub(r"\s+", " ", value or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3].rstrip() + "..."


def score_text_against_brand(text: str, brand: str) -> float:
    brand_norm = normalize_text(brand)
    text_norm = normalize_text(text)
    if not text_norm:
        return 0.0

    brand_tokens = set(tokenize_brand(brand))
    text_tokens = set(tokenize_brand(text))
    common = brand_tokens.intersection(text_tokens)

    score = 0.0
    if brand_norm and brand_norm == text_norm:
        score += 10.0
    if brand_norm and brand_norm in text_norm:
        score += 6.0
    score += len(common) * 2.0
    if brand_tokens and common == brand_tokens:
        score += 3.0
    return score


def score_positive_terms(text: str) -> float:
    lowered = normalize_text(text)
    score = 0.0
    for term in POSITIVE_TERMS:
        if term in lowered:
            score += 1.5
    return score


def contains_negative_terms(text: str) -> bool:
    lowered = normalize_text(text)
    return any(term in lowered for term in NEGATIVE_TERMS)


def likely_generic_asset(url: str | None, text: str = "") -> bool:
    lowered_url = (url or "").lower()
    lowered_text = normalize_text(text)
    if any(pattern in lowered_url for pattern in GENERIC_ASSET_PATTERNS):
        return True
    if lowered_text in {"home", "menu", "search", "close", "facebook", "instagram", "twitter", "x"}:
        return True
    return False


def contains_logo_intent(text: str) -> bool:
    lowered = normalize_text(text)
    return any(term in lowered for term in LOGO_INTENT_TERMS)


def has_brand_logo_intent(text: str, brand: str) -> bool:
    brand_norm = normalize_text(brand)
    text_norm = normalize_text(text)
    if not brand_norm or not text_norm:
        return False
    if brand_norm not in text_norm:
        return False
    if not contains_logo_intent(text_norm):
        return False

    brand_tokens = tokenize_brand(brand)
    text_tokens = set(tokenize_brand(text))
    if not brand_tokens or any(token not in text_tokens for token in brand_tokens):
        return False

    compact_text = re.sub(r"[^a-z0-9]+", "", text_norm)
    compact_brand = re.sub(r"[^a-z0-9]+", "", brand_norm)
    if compact_brand and any(
        token in compact_text
        for token in (
            f"{compact_brand}logo",
            f"logo{compact_brand}",
            f"{compact_brand}wordmark",
            f"{compact_brand}logotype",
        )
    ):
        return True

    escaped_brand = re.escape(brand_norm).replace(r"\ ", r"\s+")
    if re.search(rf"\b{escaped_brand}\b(?:\s+\w+){{0,3}}\s+(?:logo|logos|wordmark|logotype)\b", text_norm):
        return True
    if re.search(rf"(?:logo|logos|wordmark|logotype)\b(?:\s+\w+){{0,3}}\s+\b{escaped_brand}\b", text_norm):
        return True
    return False


def page_or_candidate_has_brand_logo_intent(page_url: str, brand: str, *texts: str) -> bool:
    return any(has_brand_logo_intent(text, brand) for text in (*texts, page_url))


def slugify_for_path(value: str, fallback: str = "item") -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|]+", " ", value).strip()
    cleaned = re.sub(r"\s+", "_", cleaned).strip("_.")
    return cleaned or fallback


def decode_duckduckgo_href(href: str) -> str:
    try:
        parsed = urlparse(href)
        if "duckduckgo.com" not in parsed.netloc:
            return href
        query = parse_qs(parsed.query)
        if "uddg" in query and query["uddg"]:
            return unquote(query["uddg"][0])
    except Exception:
        return href
    return href


def identify_source_site(url: str) -> str:
    host = urlparse(url).netloc.lower().removeprefix("www.")
    if not host:
        return "web"
    for site_name, domain in SEARCH_SITES:
        if host.endswith(domain):
            return site_name
    return host


def is_search_results_page(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.netloc.lower().removeprefix("www.")
    return any(host.endswith(pattern) for pattern in IGNORED_RESULT_HOST_PATTERNS)


def is_source_listing_page(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.netloc.lower().removeprefix("www.")
    path = parsed.path.lower().strip("/")
    query = parse_qs(parsed.query)

    if not any(host.endswith(domain) for _, domain in SEARCH_SITES):
        return False

    if "q" in query or "query" in query or "search" in query:
        return True
    if path.startswith(("search", "tag/", "tags/", "category/", "categories/", "brands/", "brand/")):
        return True
    if host.endswith("seeklogo.com") and path == "":
        return True
    return False


def is_source_detail_page(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.netloc.lower().removeprefix("www.")
    path = parsed.path.strip("/")
    path_lower = path.lower()

    if not any(host.endswith(domain) for _, domain in SEARCH_SITES):
        return False
    if not path or is_source_listing_page(url):
        return False

    segments = [segment for segment in path_lower.split("/") if segment]
    if not segments:
        return False

    if host.endswith("seeklogo.com"):
        return len(segments) >= 3 and segments[0] == "vector-logo"

    return len(segments) >= 1 and segments[-1] not in {"svg", "eps", "ai", "pdf"}


def is_allowed_source_page(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.netloc.lower().removeprefix("www.")
    return any(host.endswith(domain) for _, domain in SEARCH_SITES)


def is_direct_asset_url(url: str) -> bool:
    if url.startswith("data:image/svg+xml"):
        return True
    parsed = urlparse(url)
    return parsed.path.lower().endswith((".svg", ".svgz", ".zip"))


def should_scan_page_for_logo(url: str) -> bool:
    return is_source_detail_page(url) or is_direct_asset_url(url)


def should_consider_candidate_on_page(page_url: str, candidate_url: str | None, brand: str, candidate_text: str = "") -> bool:
    if not candidate_url:
        return not is_search_results_page(page_url)

    brand_logo_match = page_or_candidate_has_brand_logo_intent(page_url, brand, candidate_text, candidate_url)
    direct_asset_match = has_brand_logo_intent(" ".join(part for part in [candidate_text, candidate_url] if part), brand)

    if is_source_listing_page(page_url):
        if is_direct_asset_url(candidate_url):
            return False
        return is_source_detail_page(candidate_url) and brand_logo_match

    if should_scan_page_for_logo(page_url):
        if is_direct_asset_url(candidate_url):
            return direct_asset_match
        return is_allowed_source_page(candidate_url) and brand_logo_match
    return is_allowed_source_page(candidate_url)


def can_try_candidate_asset(page_url: str, candidate_url: str) -> bool:
    del page_url
    del candidate_url
    return False


def build_search_queries(brand: str, category: str) -> list[str]:
    brand = brand.strip()
    del category
    queries: list[str] = []
    seen: set[str] = set()

    for _, domain in SEARCH_SITES:
        for query in (f'site:{domain} "{brand} logo"', f'site:{domain} "{brand}" "logo"'):
            if query not in seen:
                queries.append(query)
                seen.add(query)

    for query in (
        f'"{brand} logo"',
        f'"{brand}" "logo" "download"',
        f'"{brand}" "logo" "vector"',
        f'"{brand}" "logo" "brand assets"',
    ):
        if query not in seen:
            queries.append(query)
            seen.add(query)

    return queries


def is_valid_candidate_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https", "data"}:
        return False
    if parsed.scheme == "data":
        return True
    host = parsed.netloc.lower().removeprefix("www.")
    if any(host.endswith(pattern) for pattern in IGNORED_RESULT_HOST_PATTERNS):
        return False
    if "/search" in parsed.path.lower() or "/tag/" in parsed.path.lower() or "/category/" in parsed.path.lower():
        return False
    return True


def parse_dimension_value(value: Any) -> float | None:
    if value is None:
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", str(value))
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def extract_svg_metadata_text(root: ET.Element) -> str:
    items: list[str] = []
    interesting_attrs = {"id", "class", "aria-label", "aria-labelledby", "data-name", "name", "title"}
    for index, element in enumerate(root.iter()):
        if index >= 250:
            break
        tag = element.tag.lower().split("}")[-1]
        text = (element.text or "").strip()
        if tag in {"title", "desc", "text"} and text:
            items.append(text)
        for attr_name, attr_value in element.attrib.items():
            normalized_name = attr_name.lower().split("}")[-1]
            if normalized_name in interesting_attrs and attr_value:
                items.append(str(attr_value))
    return truncate_text(" ".join(items), 3000)


def parse_svg_stats(svg_bytes: bytes) -> dict[str, Any]:
    text = svg_bytes.decode("utf-8", errors="ignore")
    stats: dict[str, Any] = {
        "size": len(svg_bytes),
        "text": text,
        "tag_count": 0,
        "shape_count": 0,
        "has_viewbox": False,
        "width": None,
        "height": None,
        "viewbox": None,
        "metadata_text": "",
    }
    try:
        root = ET.fromstring(text)
        stats["has_viewbox"] = "viewBox" in root.attrib
        stats["width"] = root.attrib.get("width")
        stats["height"] = root.attrib.get("height")
        stats["viewbox"] = root.attrib.get("viewBox")
        elements = list(root.iter())
        stats["tag_count"] = len(elements)
        stats["shape_count"] = sum(
            1
            for el in elements
            if el.tag.lower().endswith(("path", "polygon", "circle", "rect", "ellipse", "text", "g", "use"))
        )
        stats["metadata_text"] = extract_svg_metadata_text(root)
    except Exception:
        pass
    return stats


def is_plausible_svg(svg_bytes: bytes, source_url: str | None = None) -> bool:
    if not svg_bytes:
        return False
    stripped = svg_bytes.lstrip()
    if not (stripped.startswith(b"<svg") or stripped.startswith(b"<?xml")):
        return False
    if likely_generic_asset(source_url or ""):
        return False
    stats = parse_svg_stats(svg_bytes)
    if stats["size"] < 180:
        return False
    if stats["shape_count"] < 2 and stats["tag_count"] < 4:
        return False
    return True


async def verify_svg_with_gpt(client: AsyncOpenAI, model: str, brand: str, svg_bytes: bytes) -> bool:
    try:
        svg_text = svg_bytes.decode("utf-8", errors="ignore").strip()
        if len(svg_text) > 8000:
            svg_text = svg_text[:4000] + "\n... [TRUNCATED] ...\n" + svg_text[-4000:]

        prompt = (
            f"Analyze the following SVG code and determine if it represents the LOGO for the brand '{brand}'.\n"
            "Important: Sometimes pages contain generic icons (like social media icons, search icons, arrows, etc.) that are NOT the brand's logo.\n"
            f"If the SVG represents a generic icon or something clearly NOT the '{brand}' logo, respond with 'NO'.\n"
            f"If it likely represents the '{brand}' logo (emblem or wordmark), respond with 'YES'.\n\n"
            f"SVG CONTENT:\n{svg_text}\n\n"
            "Respond only with YES or NO."
        )

        resp = await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=5,
            temperature=0.0,
        )
        answer = (resp.choices[0].message.content or "").strip().upper()
        return "YES" in answer
    except Exception:
        return True


async def is_brand_match(svg_bytes: bytes, ctx: PageScanContext, source_url: str | None) -> bool:
    if not is_plausible_svg(svg_bytes, source_url=source_url):
        return False

    stats = parse_svg_stats(svg_bytes)
    metadata = str(stats.get("metadata_text") or "")
    page_context = " ".join(
        part
        for part in [ctx.page_title, " ".join(ctx.headings), ctx.page_url, ctx.candidate_text, ctx.candidate_context]
        if part
    )
    full_context = " ".join(part for part in [page_context, metadata, source_url or ""] if part)

    page_score = score_text_against_brand(page_context, ctx.brand)
    full_score = score_text_against_brand(full_context, ctx.brand)
    metadata_score = score_text_against_brand(metadata, ctx.brand)
    source_score = score_text_against_brand(source_url or "", ctx.brand)
    candidate_score = score_text_against_brand(
        " ".join(part for part in [ctx.candidate_text, ctx.candidate_context] if part),
        ctx.brand,
    )
    strict_logo_match = page_or_candidate_has_brand_logo_intent(
        ctx.page_url,
        ctx.brand,
        ctx.page_title,
        " ".join(ctx.headings),
        ctx.candidate_text,
        ctx.candidate_context,
        metadata,
        source_url or "",
    )

    if not strict_logo_match:
        return False

    if contains_negative_terms(full_context) and full_score < 7.0 and metadata_score < 4.0:
        return False

    if is_source_listing_page(ctx.page_url) and metadata_score < 6.0 and source_score < 6.0:
        return False

    width = parse_dimension_value(stats.get("width"))
    height = parse_dimension_value(stats.get("height"))
    viewbox = str(stats.get("viewbox") or "")
    parts = [parse_dimension_value(x) for x in re.split(r"[\s,]+", viewbox) if x]
    vb_width = parts[2] if len(parts) == 4 else None
    vb_height = parts[3] if len(parts) == 4 else None
    numeric_dims = [x for x in (width, height, vb_width, vb_height) if isinstance(x, (int, float))]
    largest_dim = max(numeric_dims) if numeric_dims else None

    is_match = False
    if metadata_score >= 6.0:
        is_match = True
    elif source_score >= 6.0:
        is_match = True
    elif page_score >= 8.0 and (candidate_score >= 3.0 or source_score >= 3.0):
        is_match = True
    elif page_score >= 6.0 and full_score >= 8.0:
        is_match = True
    elif full_score < 4.0:
        is_match = False
    elif source_score < 2.0 and metadata_score < 2.0 and candidate_score < 2.0 and page_score < 8.0:
        is_match = False
    elif largest_dim is not None and largest_dim <= 64 and full_score < 7.0:
        is_match = False
    else:
        is_match = True

    if is_match and ctx.openai_client and ctx.openai_model:
        return await verify_svg_with_gpt(ctx.openai_client, ctx.openai_model, ctx.brand, svg_bytes)

    return is_match


def parse_data_svg_url(url: str) -> bytes | None:
    if not url.startswith("data:"):
        return None
    try:
        header, payload = url.split(",", 1)
    except ValueError:
        return None
    if "image/svg+xml" not in header.lower():
        return None
    try:
        if ";base64" in header.lower():
            import base64

            return base64.b64decode(payload)
        return unquote(payload).encode("utf-8")
    except Exception:
        return None


def extract_json_object(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if not raw:
        return {}

    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)

    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        pass

    match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if not match:
        return {}

    try:
        parsed = json.loads(match.group(0))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def candidate_summary_text(candidate: dict[str, Any]) -> str:
    attrs = candidate.get("attrs") or {}
    parts = [
        candidate.get("tag") or "",
        candidate.get("text") or "",
        candidate.get("context") or "",
        attrs.get("href") or "",
        attrs.get("src") or "",
        attrs.get("data") or "",
        attrs.get("download") or "",
        attrs.get("aria-label") or "",
        attrs.get("title") or "",
        attrs.get("alt") or "",
    ]
    return truncate_text(" | ".join([p for p in parts if p]), 500)


def absolute_candidate_url(page_url: str, candidate: dict[str, Any]) -> str | None:
    attrs = candidate.get("attrs") or {}
    raw = attrs.get("href") or attrs.get("src") or attrs.get("data") or attrs.get("srcset") or candidate.get("primary_url")
    if not raw:
        return None

    if isinstance(raw, str) and "," in raw and "srcset" in attrs:
        raw = raw.split(",")[0].strip().split(" ")[0]

    try:
        return decode_duckduckgo_href(urljoin(page_url, raw))
    except Exception:
        return decode_duckduckgo_href(str(raw))


def candidate_attempt_token(candidate: dict[str, Any]) -> str:
    primary_url = str(candidate.get("primary_url") or "").strip()
    if primary_url:
        return f"url::{normalize_text(primary_url)}"
    return f"text::{normalize_text(candidate_summary_text(candidate))[:400]}"


def filter_untried_candidates(candidates: list[dict[str, Any]], attempted_tokens: set[str]) -> list[dict[str, Any]]:
    if not attempted_tokens:
        return candidates
    return [candidate for candidate in candidates if candidate_attempt_token(candidate) not in attempted_tokens]


def read_rows(csv_path: Path) -> list[BrandRow]:
    rows: list[BrandRow] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = {"category", "brand"} - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"CSV must contain columns: category, brand. Missing: {sorted(missing)}")

        seen: set[tuple[str, str]] = set()
        for raw in reader:
            category = str(raw.get("category", "")).strip()
            brand = str(raw.get("brand", "")).strip().strip(",")
            if not category or not brand:
                continue
            key = (category.lower(), brand.lower())
            if key in seen:
                continue
            seen.add(key)
            rows.append(BrandRow(category=category, brand=brand))
    return rows


async def dismiss_popups(page: Page) -> None:
    for label in COOKIE_BUTTON_LABELS:
        try:
            locator = page.get_by_role("button", name=re.compile(fr"^{re.escape(label)}$", re.I))
            count = await locator.count()
            if count > 0:
                await locator.first.click(timeout=800)
                await page.wait_for_timeout(250)
        except Exception:
            continue


async def wait_for_captcha(page: Page, timeout_seconds: int = 1800) -> bool:
    """
    Checks if a captcha is present and waits until it disappears.
    Returns True if it waited for a captcha, False otherwise.
    """
    if not await page_has_captcha(page):
        return False

    print(
        f"\nCaptcha or human verification detected on {page.url}.\n"
        "Solve it manually in the browser. Waiting until it disappears..."
    )

    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        await page.wait_for_timeout(2000)
        try:
            if not await page_has_captcha(page):
                print("Captcha resolved. Resuming automation.")
                return True
        except Exception:
            # If the page is in a weird state, it might not be able to check for captcha.
            # We'll try again in the next iteration.
            continue

    raise PageHuntTimeoutError("Captcha was not solved in time.")


async def page_has_captcha(page: Page) -> bool:
    parts: list[str] = []
    try:
        parts.append(page.url)
    except Exception:
        pass
    try:
        parts.append(await page.title())
    except Exception:
        pass
    try:
        body = await page.locator("body").inner_text(timeout=1_500)
        parts.append(body)
    except Exception:
        pass
    combined = " ".join(parts).lower()
    return any(marker in combined for marker in CAPTCHA_MARKERS)


async def extract_headings(page: Page) -> list[str]:
    headings: list[str] = []
    for selector in ["h1", "h2", "h3"]:
        locator = page.locator(selector)
        count = min(await locator.count(), 8)
        for idx in range(count):
            try:
                text = (await locator.nth(idx).inner_text(timeout=500)).strip()
                if text:
                    headings.append(text)
            except Exception:
                continue
    return headings[:15]


async def extract_context_text(locator: Any, limit: int = 320) -> str:
    try:
        return truncate_text(
            await locator.evaluate(
                """
                el => {
                  const pieces = [];
                  let node = el;
                  let depth = 0;
                  while (node && depth < 5 && pieces.join(' ').length < 600) {
                    const text = (node.innerText || node.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (text) pieces.push(text);
                    node = node.parentElement;
                    depth += 1;
                  }
                  const seen = new Set();
                  const unique = [];
                  for (const piece of pieces) {
                    if (!seen.has(piece)) {
                      seen.add(piece);
                      unique.push(piece);
                    }
                  }
                  return unique.join(' | ').slice(0, 800);
                }
                """
            ),
            limit,
        )
    except Exception:
        return ""


async def safe_inner_text(locator: Any, limit: int = 160) -> str:
    try:
        text = (await locator.inner_text(timeout=400)).strip()
    except Exception:
        text = ""

    if not text:
        fallback_parts: list[str] = []
        for attr in ("aria-label", "title", "alt", "download"):
            try:
                value = await locator.get_attribute(attr)
            except Exception:
                value = None
            if value:
                fallback_parts.append(value)
        text = " ".join(fallback_parts)

    return truncate_text(text, limit)


async def fetch_url_bytes(context: BrowserContext, url: str) -> bytes | None:
    if url.startswith("data:"):
        return parse_data_svg_url(url)

    try:
        response = await context.request.get(url, timeout=45_000, fail_on_status_code=False)
        if not response.ok:
            return None
        return await response.body()
    except Exception:
        return None


async def save_svg_bytes(
    target_path: Path,
    svg_bytes: bytes,
    page_ctx: PageScanContext,
    source_url: str | None,
) -> bool:
    if not await is_brand_match(svg_bytes, page_ctx, source_url=source_url):
        return False
    temp_path = target_path.parent / f".{target_path.name}.{time.time_ns()}.tmp"
    target_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with temp_path.open("wb") as handle:
            handle.write(svg_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o644)
        os.replace(temp_path, target_path)
        os.chmod(target_path, 0o644)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
    return True


def maybe_decompress_svg_bytes(raw_bytes: bytes, source_url: str | None) -> bytes:
    if not raw_bytes:
        return raw_bytes

    looks_compressed = raw_bytes[:2] == b"\x1f\x8b" or (source_url or "").lower().endswith(".svgz")
    if not looks_compressed:
        return raw_bytes

    try:
        decompressed = gzip.decompress(raw_bytes)
    except Exception:
        return raw_bytes

    stripped = decompressed.lstrip()
    if stripped.startswith(b"<svg") or stripped.startswith(b"<?xml"):
        return decompressed
    return raw_bytes


async def try_save_asset_from_bytes(
    target_path: Path,
    raw_bytes: bytes,
    page_ctx: PageScanContext,
    source_url: str | None,
) -> bool:
    if not raw_bytes:
        return False

    raw_bytes = maybe_decompress_svg_bytes(raw_bytes, source_url)
    stripped = raw_bytes.lstrip()
    lowered_url = (source_url or "").lower()

    if lowered_url.endswith((".svg", ".svgz")) or stripped.startswith(b"<svg") or stripped.startswith(b"<?xml"):
        return await save_svg_bytes(target_path, raw_bytes, page_ctx, source_url=source_url)

    if lowered_url.endswith(".zip") or raw_bytes[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as archive:
                names = [name for name in archive.namelist() if name.lower().endswith(".svg")]
                ranked = sorted(
                    names,
                    key=lambda name: (score_text_against_brand(name, page_ctx.brand), -len(name)),
                    reverse=True,
                )
                for name in ranked[:8]:
                    svg_data = archive.read(name)
                    if await save_svg_bytes(target_path, svg_data, page_ctx, source_url=f"{source_url or ''}::{name}"):
                        return True
        except zipfile.BadZipFile:
            return False

    return False


def resolve_download_source_url(download_obj: Download, fallback_source_url: str | None = None) -> str | None:
    try:
        download_url = getattr(download_obj, "url", None)
    except Exception:
        download_url = None

    if isinstance(download_url, str) and download_url.strip():
        return download_url.strip()
    if fallback_source_url:
        return fallback_source_url

    try:
        suggested_filename = download_obj.suggested_filename
    except Exception:
        suggested_filename = None
    return suggested_filename or None


async def read_download_bytes(download_obj: Download, target_path: Path) -> bytes:
    temp_path = target_path.parent / f".{target_path.name}.{time.time_ns()}.download.tmp"
    raw = b""

    try:
        await download_obj.save_as(str(temp_path))
        if temp_path.exists() and temp_path.stat().st_size > 0:
            raw = temp_path.read_bytes()
    except Exception:
        raw = b""
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)

    if raw:
        return raw

    try:
        download_path = await download_obj.path()
    except Exception:
        download_path = None

    if download_path:
        try:
            saved_path = Path(download_path)
            if saved_path.exists() and saved_path.stat().st_size > 0:
                return saved_path.read_bytes()
        except Exception:
            return b""

    return b""


async def try_save_asset_from_download(
    context: BrowserContext,
    target_path: Path,
    download_obj: Download,
    page_ctx: PageScanContext,
    fallback_source_url: str | None = None,
) -> bool:
    source_url = resolve_download_source_url(download_obj, fallback_source_url)
    raw = await read_download_bytes(download_obj, target_path)
    if raw and await try_save_asset_from_bytes(
        target_path=target_path,
        raw_bytes=raw,
        page_ctx=page_ctx,
        source_url=source_url,
    ):
        return True

    if source_url and source_url.startswith(("http://", "https://", "data:")):
        return await try_save_asset_from_url(context, target_path, source_url, page_ctx)

    return False


async def try_save_asset_from_url(
    context: BrowserContext,
    target_path: Path,
    url: str,
    page_ctx: PageScanContext,
) -> bool:
    if likely_generic_asset(url, page_ctx.candidate_text):
        return False
    data = await fetch_url_bytes(context, url)
    if not data:
        return False
    return await try_save_asset_from_bytes(target_path, data, page_ctx, source_url=url)


async def collect_asset_urls(page: Page, brand: str) -> list[AssetCandidate]:
    candidates: list[AssetCandidate] = []
    seen: set[str] = set()

    specs = [
        ("link", "a[href]", "href"),
        ("image", "img[src]", "src"),
        ("object", "object[data]", "data"),
        ("embed", "embed[src]", "src"),
        ("image", "source[srcset]", "srcset"),
        ("image", "link[href]", "href"),
    ]

    for kind, selector, attr in specs:
        locator = page.locator(selector)
        count = min(await locator.count(), 120)
        for idx in range(count):
            try:
                node = locator.nth(idx)
                raw_value = await node.get_attribute(attr)
                if not raw_value:
                    continue
                url = raw_value.split(",")[0].strip().split(" ")[0]
                url = urljoin(page.url, url)
                if not is_valid_candidate_url(url):
                    continue
                if url in seen:
                    continue

                text = await safe_inner_text(node, 120)
                context = await extract_context_text(node, 280)
                combined = f"{text} {context} {url}"

                if likely_generic_asset(url, text):
                    continue
                if not page_or_candidate_has_brand_logo_intent(page.url, brand, text, context, url):
                    continue
                if contains_negative_terms(combined) and score_text_against_brand(combined, brand) < 5.5:
                    continue

                score = score_text_against_brand(combined, brand)
                score += score_positive_terms(combined)
                if contains_logo_intent(combined):
                    score += 4.0
                if score < 6.0:
                    continue

                seen.add(url)
                candidates.append(
                    AssetCandidate(
                        source_kind=kind,
                        url=url,
                        text=text or url,
                        context_text=context,
                        score=score,
                        selector=selector,
                        nth=idx,
                    )
                )
            except Exception:
                continue

    candidates.sort(key=lambda item: item.score, reverse=True)
    return candidates[:40]


async def save_inline_svg(
    page: Page,
    target_path: Path,
    brand: str,
    openai_client: AsyncOpenAI | None = None,
    openai_model: str | None = None,
) -> bool:
    locator = page.locator("svg")
    count = min(await locator.count(), 20)
    if count == 0:
        return False

    page_title = ""
    try:
        page_title = await page.title()
    except Exception:
        pass
    headings = await extract_headings(page)

    ranked: list[tuple[float, bytes, str]] = []
    for idx in range(count):
        try:
            node = locator.nth(idx)
            svg_html = await node.evaluate("el => el.outerHTML")
            if not isinstance(svg_html, str) or "<path" not in svg_html:
                continue
            context = await extract_context_text(node, 320)
            svg_bytes = svg_html.encode("utf-8")
            ctx = PageScanContext(
                brand=brand,
                page_url=page.url + f"#inline-svg-{idx}",
                page_title=page_title,
                headings=headings,
                candidate_text="inline svg",
                candidate_context=context,
                openai_client=openai_client,
                openai_model=openai_model,
            )
            if not await is_brand_match(svg_bytes, ctx, source_url=page.url + f"#inline-svg-{idx}"):
                continue
            stats = parse_svg_stats(svg_bytes)
            score = score_text_against_brand(f"{page_title} {' '.join(headings)} {context}", brand) + (stats["shape_count"] * 2.0)
            ranked.append((score, svg_bytes, context))
        except Exception:
            continue

    ranked.sort(key=lambda item: item[0], reverse=True)
    for _, svg_bytes, context in ranked[:5]:
        ctx = PageScanContext(
            brand=brand,
            page_url=page.url,
            page_title=page_title,
            headings=headings,
            candidate_text="inline svg",
            candidate_context=context,
            openai_client=openai_client,
            openai_model=openai_model,
        )
        if await save_svg_bytes(target_path, svg_bytes, ctx, source_url=page.url + "#inline-svg"):
            return True

    return False


def is_wikimedia_commons_page(url: str) -> bool:
    host = urlparse(url).netloc.lower().removeprefix("www.")
    return host.endswith("commons.wikimedia.org")


def is_probable_download_label(text: str) -> bool:
    lowered = (text or "").strip().lower()
    if not lowered:
        return False
    return any(term in lowered for term in DOWNLOAD_ACTION_TERMS)


async def try_wikimedia_media_viewer_download(
    page: Page,
    target_path: Path,
    brand: str,
    openai_client: AsyncOpenAI | None = None,
    openai_model: str | None = None,
) -> bool:
    if not is_wikimedia_commons_page(page.url):
        return False

    async def click_first_visible(locators: list[Any], timeout: int = 4_000) -> bool:
        for locator in locators:
            try:
                count = await locator.count()
            except Exception:
                continue
            if count == 0:
                continue
            candidate = locator.first
            try:
                if not await candidate.is_visible():
                    continue
                await candidate.click(timeout=timeout)
                return True
            except Exception:
                continue
        return False

    opened_viewer = await click_first_visible(
        [
            page.get_by_role("button", name=re.compile(r"open in media viewer", re.I)),
            page.get_by_role("link", name=re.compile(r"open in media viewer", re.I)),
            page.get_by_title(re.compile(r"open in media viewer", re.I)),
            page.locator('[title="Open in Media Viewer"]'),
        ]
    )
    if opened_viewer:
        try:
            await page.wait_for_timeout(1_000)
        except Exception:
            pass

    page_title = ""
    try:
        page_title = await page.title()
    except Exception:
        pass
    headings = await extract_headings(page)
    ctx = PageScanContext(
        brand=brand,
        page_url=page.url,
        page_title=page_title,
        headings=headings,
        candidate_text="Wikimedia download",
        candidate_context="Wikimedia Commons media viewer download action",
        openai_client=openai_client,
        openai_model=openai_model,
    )

    download_locators = [
        # Specific button mentioned in the issue
        page.locator('a.cdx-button--action-progressive:has-text("Download")'),
        page.locator('a[href*=".svg?download"]'),
        page.get_by_role("button", name=re.compile(r"download", re.I)),
        page.get_by_role("link", name=re.compile(r"download", re.I)),
        page.get_by_role("button", name=re.compile(r"svg|eps|logo|original file", re.I)),
        page.get_by_role("link", name=re.compile(r"svg|eps|logo|original file", re.I)),
        page.get_by_title(re.compile(r"download|original file", re.I)),
        page.locator('[title*="Download" i]'),
        page.locator('[aria-label*="Download" i]'),
        page.locator('a[href$=".svg" i], a[href*=".svg?" i], a[href$=".eps" i], a[href*="Special:Redirect/file/" i]'),
    ]

    async def iter_download_candidates() -> list[Any]:
        candidates: list[Any] = []
        seen: set[str] = set()
        for locator in download_locators:
            try:
                count = min(await locator.count(), 8)
            except Exception:
                continue
            for idx in range(count):
                try:
                    candidate = locator.nth(idx)
                    href = await candidate.get_attribute("href") or ""
                    title = await candidate.get_attribute("title") or ""
                    aria_label = await candidate.get_attribute("aria-label") or ""
                    text = (await safe_inner_text(candidate, 160)) or ""
                    summary = " ".join(part for part in [text, title, aria_label, href] if part)
                    if not is_probable_download_label(summary):
                        continue
                    key = summary.strip().lower()
                    if key in seen:
                        continue
                    seen.add(key)
                    candidates.append(candidate)
                except Exception:
                    continue
        return candidates

    for candidate in await iter_download_candidates():
        try:
            if not await candidate.is_visible():
                continue
        except Exception:
            continue

        href = ""
        try:
            href = await candidate.get_attribute("href") or ""
        except Exception:
            href = ""

        try:
            async with page.expect_download(timeout=4_500) as download_info:
                await candidate.click(timeout=4_000)
            download_obj = await download_info.value
        except PlaywrightTimeoutError:
            resolved_href = urljoin(page.url, href) if href else ""
            if resolved_href and await try_save_asset_from_url(page.context, target_path, resolved_href, ctx):
                return True
            continue
        except Exception:
            resolved_href = urljoin(page.url, href) if href else ""
            if resolved_href and await try_save_asset_from_url(page.context, target_path, resolved_href, ctx):
                return True
            continue

        source_url = urljoin(page.url, href) if href else page.url
        if await try_save_asset_from_download(
            context=page.context,
            target_path=target_path,
            download_obj=download_obj,
            page_ctx=ctx,
            fallback_source_url=source_url,
        ):
            return True

    return False


async def inspect_current_page_for_logo(
    page: Page,
    target_path: Path,
    brand: str,
    openai_client: AsyncOpenAI | None = None,
    openai_model: str | None = None,
) -> bool:
    if not should_scan_page_for_logo(page.url):
        return False

    if await try_wikimedia_media_viewer_download(page, target_path, brand, openai_client=openai_client, openai_model=openai_model):
        return True

    title = ""
    try:
        title = await page.title()
    except Exception:
        pass
    headings = await extract_headings(page)
    if not page_or_candidate_has_brand_logo_intent(page.url, brand, title, " ".join(headings)):
        return False

    asset_urls = await collect_asset_urls(page, brand)
    for candidate in asset_urls[:18]:
        if not candidate.url:
            continue
        ctx = PageScanContext(
            brand=brand,
            page_url=page.url,
            page_title=title,
            headings=headings,
            candidate_text=candidate.text,
            candidate_context=candidate.context_text,
            openai_client=openai_client,
            openai_model=openai_model,
        )
        if await try_save_asset_from_url(page.context, target_path, candidate.url, ctx):
            return True

    return await save_inline_svg(page, target_path, brand, openai_client=openai_client, openai_model=openai_model)


async def page_signature(page: Page) -> PageSignature:
    title = ""
    try:
        title = await page.title()
    except Exception:
        pass
    headings = await extract_headings(page)
    return PageSignature(url=page.url, title=title, headings=tuple(headings[:6]))


def attach_tracker(page: Page, tracker: AssetTracker) -> None:
    page.on("response", lambda response: asyncio.create_task(tracker.on_response(response)))


def remaining_page_hunt_seconds(page_start_time: float) -> float:
    return PAGE_HUNT_TIMEOUT_SECONDS - (time.monotonic() - page_start_time)


async def run_with_page_hunt_timeout(factory: Callable[[], Awaitable[T]], page_start_time: float) -> T:
    remaining = remaining_page_hunt_seconds(page_start_time)
    if remaining <= 0:
        raise PageHuntTimeoutError(f"Page timeout ({PAGE_HUNT_TIMEOUT_SECONDS}s)")
    try:
        return await asyncio.wait_for(factory(), timeout=remaining)
    except asyncio.TimeoutError as exc:
        raise PageHuntTimeoutError(f"Page timeout ({PAGE_HUNT_TIMEOUT_SECONDS}s)") from exc


async def snapshot_prompt_candidates(page: Page, brand: str, max_candidates: int) -> list[dict[str, Any]]:
    js = f"""
    () => {{
      const selectors = [
        'a[href]',
        'button',
        '[role="button"]',
        '[download]',
        'input[type="button"]',
        'input[type="submit"]',
        'img[src]',
        'svg',
        'object[data]',
        'embed[src]',
        'source[srcset]',
        'link[href]'
      ];

      const norm = (value) => (value || '').replace(/\\s+/g, ' ').trim();

      const isVisible = (el) => {{
        const style = window.getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        return (
          style &&
          style.display !== 'none' &&
          style.visibility !== 'hidden' &&
          rect.width > 0 &&
          rect.height > 0
        );
      }};

      const contextText = (el) => {{
        const chunks = [];
        let node = el;
        let depth = 0;

        while (node && depth < 4 && chunks.join(' ').length < 500) {{
          const text = norm(node.innerText || node.textContent || '');
          if (text) chunks.push(text);
          node = node.parentElement;
          depth += 1;
        }}

        return chunks.join(' | ').slice(0, 600);
      }};

      const out = [];
      const seen = new Set();
      let idx = 1;

      for (const selector of selectors) {{
        const nodes = Array.from(document.querySelectorAll(selector));
        for (const el of nodes) {{
          if (out.length >= {max_candidates}) break;
          if (!isVisible(el)) continue;
          if (seen.has(el)) continue;
          seen.add(el);

          const id = String(idx++);
          el.setAttribute('data-oa-pw-id', id);

          const rect = el.getBoundingClientRect();
          const attrs = {{}};
          for (const attrName of ['href', 'src', 'srcset', 'data', 'download', 'aria-label', 'title', 'alt', 'role']) {{
            const value = el.getAttribute(attrName);
            if (value) attrs[attrName] = value;
          }}

          out.push({{
            id,
            tag: el.tagName.toLowerCase(),
            text: norm(el.innerText || el.textContent || ''),
            context: contextText(el),
            attrs,
            x: Math.round(rect.x),
            y: Math.round(rect.y),
            width: Math.round(rect.width),
            height: Math.round(rect.height)
          }});
        }}
        if (out.length >= {max_candidates}) break;
      }}

      return out;
    }}
    """
    raw = await page.evaluate(js)
    if not isinstance(raw, list):
        return []

    candidates: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue

        item["primary_url"] = absolute_candidate_url(page.url, item)
        if likely_generic_asset(item.get("primary_url"), candidate_summary_text(item)):
            continue
        if not should_consider_candidate_on_page(
            page.url,
            item.get("primary_url"),
            brand,
            candidate_summary_text(item),
        ):
            continue

        candidates.append(item)

    return candidates[:max_candidates]


async def build_prompt_state(
    page: Page,
    brand: str,
    tracker: AssetTracker,
    history: list[dict[str, Any]],
    max_candidates: int,
) -> dict[str, Any]:
    title = ""
    body_excerpt = ""

    try:
        title = await page.title()
    except Exception:
        pass

    try:
        body_excerpt = truncate_text(await page.locator("body").inner_text(timeout=1_200), 1800)
    except Exception:
        body_excerpt = ""

    headings = await extract_headings(page)
    candidates = await snapshot_prompt_candidates(page, brand, max_candidates)

    compact_candidates: list[dict[str, Any]] = []
    for item in candidates:
        compact_candidates.append(
            {
                "id": item["id"],
                "tag": item.get("tag"),
                "text": truncate_text(item.get("text", ""), 180),
                "context": truncate_text(item.get("context", ""), 260),
                "primary_url": item.get("primary_url"),
                "attrs": item.get("attrs", {}),
                "box": {
                    "x": item.get("x"),
                    "y": item.get("y"),
                    "width": item.get("width"),
                    "height": item.get("height"),
                },
            }
        )

    return {
        "goal": f"Find and save the exact matching SVG logo for brand '{brand}' by opening a relevant brand-logo page and using its download action.",
        "brand": brand,
        "url": page.url,
        "title": title,
        "headings": headings[:10],
        "body_excerpt": body_excerpt,
        "recent_asset_urls": tracker.last_urls()[-10:],
        "history": history[-8:],
        "candidates": compact_candidates,
    }


async def ask_model_for_next_action(
    client: AsyncOpenAI,
    model: str,
    state: dict[str, Any],
) -> dict[str, Any]:
    response = await client.responses.create(
        model=model,
        instructions=PLANNER_INSTRUCTIONS,
        input=json.dumps(state, ensure_ascii=False),
    )

    parsed = extract_json_object(response.output_text)
    action = str(parsed.get("action") or "").strip()
    candidate_id = parsed.get("candidate_id")
    reason = str(parsed.get("reason") or "").strip()

    if action not in {"try_candidate_asset", "click", "back", "finish"}:
        return {"action": "finish", "candidate_id": None, "reason": "Invalid planner output"}

    if candidate_id is not None:
        candidate_id = str(candidate_id)

    return {
        "action": action,
        "candidate_id": candidate_id,
        "reason": reason or "No reason provided",
    }


async def try_candidate_asset(
    client: AsyncOpenAI,
    model: str,
    page: Page,
    target_path: Path,
    brand: str,
    candidate: dict[str, Any],
) -> bool:
    candidate_url = absolute_candidate_url(page.url, candidate)
    if not candidate_url:
        return False
    if not can_try_candidate_asset(page.url, candidate_url):
        return False

    if likely_generic_asset(candidate_url, candidate_summary_text(candidate)):
        return False

    page_title = ""
    try:
        page_title = await page.title()
    except Exception:
        pass

    headings = await extract_headings(page)
    ctx = PageScanContext(
        brand=brand,
        page_url=page.url,
        page_title=page_title,
        headings=headings,
        candidate_text=truncate_text(candidate.get("text", ""), 200),
        candidate_context=truncate_text(candidate.get("context", ""), 300),
        openai_client=client,
        openai_model=model,
    )
    return await try_save_asset_from_url(page.context, target_path, candidate_url, ctx)


async def prompt_click_candidate(
    client: AsyncOpenAI,
    model: str,
    page: Page,
    target_path: Path,
    brand: str,
    tracker: AssetTracker,
    candidate: dict[str, Any],
) -> tuple[bool, Page]:
    candidate_id = str(candidate.get("id") or "")
    if not candidate_id:
        return False, page

    locator = page.locator(f'[data-oa-pw-id="{candidate_id}"]').first

    try:
        if not await locator.is_visible():
            return False, page
    except Exception:
        return False, page

    page_title = ""
    try:
        page_title = await page.title()
    except Exception:
        pass

    headings = await extract_headings(page)
    strict_page_match = page_or_candidate_has_brand_logo_intent(
        page.url,
        brand,
        page_title,
        " ".join(headings),
        truncate_text(candidate.get("text", ""), 200),
        truncate_text(candidate.get("context", ""), 300),
        absolute_candidate_url(page.url, candidate) or "",
    )
    popup_page: Page | None = None
    download_obj: Download | None = None

    async def do_click() -> None:
        await locator.click(timeout=4_000)

    try:
        async with page.expect_download(timeout=3_500) as download_info:
            try:
                async with page.expect_popup(timeout=3_500) as popup_info:
                    await do_click()
                popup_page = await popup_info.value
            except PlaywrightTimeoutError:
                await do_click()
        download_obj = await download_info.value
    except PlaywrightTimeoutError:
        try:
            async with page.expect_popup(timeout=2_500) as popup_info:
                await do_click()
            popup_page = await popup_info.value
        except PlaywrightTimeoutError:
            try:
                await do_click()
            except Exception:
                return False, page
    except Exception:
        return False, page

    if download_obj is not None and strict_page_match:
        ctx = PageScanContext(
            brand=brand,
            page_url=page.url,
            page_title=page_title,
            headings=headings,
            candidate_text=truncate_text(candidate.get("text", ""), 200),
            candidate_context=truncate_text(candidate.get("context", ""), 300),
            openai_client=client,
            openai_model=model,
        )

        if await try_save_asset_from_download(
            context=page.context,
            target_path=target_path,
            download_obj=download_obj,
            page_ctx=ctx,
            fallback_source_url=absolute_candidate_url(page.url, candidate),
        ):
            return True, page

    for recent_url in reversed(tracker.last_urls()):
        if not strict_page_match:
            break
        ctx = PageScanContext(
            brand=brand,
            page_url=page.url,
            page_title=page_title,
            headings=headings,
            candidate_text=truncate_text(candidate.get("text", ""), 200),
            candidate_context=truncate_text(candidate.get("context", ""), 300),
            openai_client=client,
            openai_model=model,
        )
        if await try_save_asset_from_url(page.context, target_path, recent_url, ctx):
            return True, page

    if popup_page is not None:
        attach_tracker(popup_page, tracker)
        try:
            await popup_page.wait_for_load_state("domcontentloaded", timeout=8_000)
        except Exception:
            pass
        await dismiss_popups(popup_page)
        await popup_page.wait_for_timeout(DEFAULT_PAGE_WAIT_MS)

        if await inspect_current_page_for_logo(popup_page, target_path, brand, openai_client=client, openai_model=model):
            return True, popup_page

        return False, popup_page

    try:
        await page.wait_for_load_state("domcontentloaded", timeout=8_000)
    except Exception:
        pass

    await dismiss_popups(page)
    await page.wait_for_timeout(DEFAULT_PAGE_WAIT_MS)

    if await inspect_current_page_for_logo(page, target_path, brand, openai_client=client, openai_model=model):
        return True, page

    return False, page


async def prompt_hunt_logo_on_page(
    client: AsyncOpenAI,
    model: str,
    page: Page,
    target_path: Path,
    brand: str,
    max_steps: int,
    max_candidates: int,
) -> tuple[bool, Page, str | None]:
    tracker = AssetTracker()
    attach_tracker(page, tracker)

    initial_url = page.url
    current_page = page
    history: list[dict[str, Any]] = []
    attempted_candidate_tokens_by_page: dict[tuple[str, str, tuple[str, ...]], set[str]] = {}
    visited_signatures: set[tuple[str, str, tuple[str, ...]]] = set()
    page_start_time = time.monotonic()
    last_page_url = current_page.url

    async def abandon_stuck_page(step: int) -> tuple[bool, str | None]:
        nonlocal page_start_time, last_page_url
        timeout_note = f"Stuck on page for >{PAGE_HUNT_TIMEOUT_SECONDS}s"
        if is_search_results_page(current_page.url) or current_page.url == initial_url:
            return False, timeout_note

        history.append(
            {
                "step": step,
                "action": "forced_back_timeout",
                "reason": f"Page timeout ({PAGE_HUNT_TIMEOUT_SECONDS}s), forcing back",
            }
        )
        try:
            await current_page.go_back(wait_until="domcontentloaded", timeout=12_000)
            await current_page.wait_for_timeout(DEFAULT_PAGE_WAIT_MS)
            page_start_time = time.monotonic()
            last_page_url = current_page.url
            return True, None
        except Exception:
            return False, "Page timeout and could not go back"

    for step in range(1, max_steps + 1):
        if current_page.url != last_page_url:
            page_start_time = time.monotonic()
            last_page_url = current_page.url

        if remaining_page_hunt_seconds(page_start_time) <= 0:
            advanced, note = await abandon_stuck_page(step)
            if advanced:
                continue
            return False, current_page, note

        try:
            await run_with_page_hunt_timeout(lambda: dismiss_popups(current_page), page_start_time)

            if await wait_for_captcha(current_page):
                page_start_time = time.monotonic()

            if await run_with_page_hunt_timeout(
                lambda: inspect_current_page_for_logo(current_page, target_path, brand, openai_client=client, openai_model=model),
                page_start_time,
            ):
                return True, current_page, None

            signature = await run_with_page_hunt_timeout(lambda: page_signature(current_page), page_start_time)
        except PageHuntTimeoutError:
            advanced, note = await abandon_stuck_page(step)
            if advanced:
                continue
            return False, current_page, note

        signature_key = (signature.url, signature.title, signature.headings)
        visited_signatures.add(signature_key)

        try:
            state = await run_with_page_hunt_timeout(
                lambda: build_prompt_state(current_page, brand, tracker, history, max_candidates),
                page_start_time,
            )
        except PageHuntTimeoutError:
            advanced, note = await abandon_stuck_page(step)
            if advanced:
                continue
            return False, current_page, note

        attempted_tokens = attempted_candidate_tokens_by_page.get(signature_key, set())
        state["candidates"] = filter_untried_candidates(state.get("candidates") or [], attempted_tokens)
        if not state.get("candidates"):
            if not (is_search_results_page(current_page.url) or current_page.url == initial_url):
                try:
                    await current_page.go_back(wait_until="domcontentloaded", timeout=12_000)
                    await current_page.wait_for_timeout(DEFAULT_PAGE_WAIT_MS)
                    history.append({"step": step, "action": "forced_back_no_candidates", "reason": "No new candidates left on page"})
                    continue
                except Exception:
                    return False, current_page, "No prompt candidates on page and could not go back"
            return False, current_page, "No prompt candidates on page"

        try:
            plan = await run_with_page_hunt_timeout(
                lambda: ask_model_for_next_action(client, model, state),
                page_start_time,
            )
        except PageHuntTimeoutError:
            advanced, note = await abandon_stuck_page(step)
            if advanced:
                continue
            return False, current_page, note

        action = plan["action"]
        candidate_id = plan.get("candidate_id")
        reason = plan.get("reason")

        history.append(
            {
                "step": step,
                "action": action,
                "candidate_id": candidate_id,
                "reason": reason,
                "url": current_page.url,
            }
        )

        if action == "finish":
            if is_search_results_page(current_page.url) or current_page.url == initial_url:
                return False, current_page, "Planner finished on search results page"
            # If we are on a detail page and model wants to finish, try to go back instead to see other results
            try:
                await current_page.go_back(wait_until="domcontentloaded", timeout=12_000)
                await current_page.wait_for_timeout(DEFAULT_PAGE_WAIT_MS)
                history.append({"step": step, "action": "forced_back", "reason": "Planner finished on non-search page, forcing back to try other results"})
                continue
            except Exception:
                return False, current_page, "Planner finished and could not go back"

        if action == "back":
            try:
                await current_page.go_back(wait_until="domcontentloaded", timeout=12_000)
                await current_page.wait_for_timeout(DEFAULT_PAGE_WAIT_MS)
                continue
            except Exception:
                return False, current_page, "Could not navigate back"

        selected = None
        for item in state["candidates"]:
            if str(item.get("id")) == str(candidate_id):
                selected = item
                break

        if selected is None:
            return False, current_page, f"Planner selected unknown candidate id: {candidate_id}"

        if action == "try_candidate_asset":
            attempted_candidate_tokens_by_page.setdefault(signature_key, set()).add(candidate_attempt_token(selected))
            try:
                saved = await run_with_page_hunt_timeout(
                    lambda: try_candidate_asset(client, model, current_page, target_path, brand, selected),
                    page_start_time,
                )
            except PageHuntTimeoutError:
                advanced, note = await abandon_stuck_page(step)
                if advanced:
                    continue
                return False, current_page, note
            if saved:
                return True, current_page, None
            continue

        if action == "click":
            attempted_candidate_tokens_by_page.setdefault(signature_key, set()).add(candidate_attempt_token(selected))

            try:
                saved, next_page = await run_with_page_hunt_timeout(
                    lambda: prompt_click_candidate(
                        client=client,
                        model=model,
                        page=current_page,
                        target_path=target_path,
                        brand=brand,
                        tracker=tracker,
                        candidate=selected,
                    ),
                    page_start_time,
                )
            except PageHuntTimeoutError:
                advanced, note = await abandon_stuck_page(step)
                if advanced:
                    continue
                return False, current_page, note

            current_page = next_page

            try:
                new_signature = await run_with_page_hunt_timeout(lambda: page_signature(current_page), page_start_time)
            except PageHuntTimeoutError:
                advanced, note = await abandon_stuck_page(step)
                if advanced:
                    continue
                return False, current_page, note

            new_signature_key = (new_signature.url, new_signature.title, new_signature.headings)

            if saved:
                return True, current_page, None

            if new_signature_key in visited_signatures and new_signature_key == signature_key:
                continue

            continue

    return False, current_page, "Max planner steps reached"


async def launch_browser(playwright: Playwright, browser_name: str, headless: bool, channel: str | None) -> Browser:
    if browser_name not in {"chromium", "firefox", "webkit"}:
        raise ValueError("--browser must be one of: chromium, firefox, webkit")
    browser_type = getattr(playwright, browser_name)
    kwargs: dict[str, Any] = {"headless": headless}
    if browser_name == "chromium":
        kwargs["chromium_sandbox"] = False
        if channel:
            kwargs["channel"] = channel
    return await browser_type.launch(**kwargs)


def _cdp_http_url(endpoint_url: str) -> str:
    return endpoint_url if endpoint_url.startswith(("http://", "https://")) else f"http://{endpoint_url}"


def _cdp_version_url(endpoint_url: str) -> str:
    return urljoin(_cdp_http_url(endpoint_url), "/json/version")


def _build_cdp_connection_error_message(endpoint_url: str) -> str:
    version_url = _cdp_version_url(endpoint_url)
    return "\n".join(
        [
            f"\nError: Could not connect to browser at {endpoint_url}.",
            "Make sure Chrome is listening for remote debugging and that the endpoint is reachable.",
            f"Quick check: open {version_url} in a browser, or run: curl {version_url}",
            "If you launch Chrome manually, use a fresh user-data-dir instead of your normal Chrome profile, for example:",
            "  /Applications/Google\\ Chrome.app/Contents/MacOS/Google\\ Chrome --remote-debugging-port=9222 --user-data-dir=\"$HOME/chrome-cdp-profile\"",
            "Do not reuse ~/Library/Application Support/Google/Chrome or --profile-directory=Default; Chrome may reuse your regular session and leave the debugging port closed.",
            "Or use --chrome-debug to let the script launch its own debug instance.",
        ]
    )


async def _get_cdp_ws_url(endpoint_url: str) -> str:
    """
    Tries to resolve a CDP HTTP endpoint (like http://127.0.0.1:9222) to its actual 
    WebSocket debugger URL (ws://127.0.0.1:9222/devtools/browser/...).
    This avoids Playwright's Node.js driver triggering a url.parse() deprecation 
    warning when it does this resolution internally using deprecated Node APIs.
    """
    if endpoint_url.startswith("ws://") or endpoint_url.startswith("wss://"):
        return endpoint_url

    http_url = _cdp_http_url(endpoint_url)
    try:
        # We use a small timeout because we expect the browser to be local
        version_url = _cdp_version_url(http_url)

        def fetch_json():
            with urllib.request.urlopen(version_url, timeout=3) as response:
                return json.loads(response.read().decode())

        data = await asyncio.to_thread(fetch_json)
        ws_url = data.get("webSocketDebuggerUrl")
        if ws_url:
            return str(ws_url)
        return endpoint_url
    except (urllib.error.URLError, ConnectionRefusedError):
        # We'll handle the connection error properly in the caller
        raise
    except Exception:
        return endpoint_url


async def open_browser_context(
    playwright: Playwright,
    browser_name: str,
    headless: bool,
    channel: str | None,
    chrome_debug: bool,
    chrome_debug_profile_dir: Path | None,
    connect_cdp: str | None,
    output_dir: Path,
) -> tuple[Browser | None, BrowserContext, Page, bool]:
    downloads_dir = output_dir / ".downloads"
    downloads_dir.mkdir(parents=True, exist_ok=True)

    if connect_cdp:
        if browser_name != "chromium":
            raise ValueError("--connect-cdp requires --browser chromium")
        
        try:
            # We resolve to WS URL to avoid Node.js url.parse() deprecation warning
            ws_endpoint = await _get_cdp_ws_url(connect_cdp)
            browser = await playwright.chromium.connect_over_cdp(ws_endpoint, timeout=30_000)
        except (urllib.error.URLError, ConnectionRefusedError, Exception) as e:
            msg = str(e)
            if "ECONNREFUSED" in msg or "Connection refused" in msg or isinstance(e, (urllib.error.URLError, ConnectionRefusedError)):
                print(_build_cdp_connection_error_message(connect_cdp), file=sys.stderr)
                sys.exit(1)
            raise

        if browser.contexts:
            context = browser.contexts[0]
        else:
            context = await browser.new_context(
                accept_downloads=True,
                user_agent=USER_AGENT,
                viewport={"width": 1440, "height": 1200},
                locale="en-US",
            )
        page = await context.new_page()  # <- force NEW TAB here
        page.set_default_timeout(DEFAULT_TIMEOUT_MS)
        return browser, context, page, True

    if chrome_debug:
        if browser_name != "chromium":
            raise ValueError("--chrome-debug requires --browser chromium")
        profile_dir = chrome_debug_profile_dir or Path(DEFAULT_CHROME_DEBUG_PROFILE_DIR)
        profile_dir.mkdir(parents=True, exist_ok=True)
        context = await playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=False,
            channel=channel or "chrome",
            chromium_sandbox=False,
            user_agent=USER_AGENT,
            accept_downloads=True,
            viewport={"width": 1440, "height": 1200},
            locale="en-US",
            downloads_path=str(downloads_dir),
        )
        page = context.pages[0] if context.pages else await context.new_page()
        page.set_default_timeout(DEFAULT_TIMEOUT_MS)
        return context.browser, context, page, False

    browser = await launch_browser(playwright, browser_name, headless, channel)
    context = await browser.new_context(
        accept_downloads=True,
        user_agent=USER_AGENT,
        viewport={"width": 1440, "height": 1200},
        locale="en-US",
    )
    page = await context.new_page()
    page.set_default_timeout(DEFAULT_TIMEOUT_MS)
    return browser, context, page, False


async def download_brand_logo(
    client: AsyncOpenAI,
    model: str,
    page: Page,
    row: BrandRow,
    output_dir: Path,
    max_steps: int,
    max_candidates: int,
) -> DownloadResult:
    category_dir = output_dir / slugify_for_path(row.category, fallback="uncategorized")
    category_dir.mkdir(parents=True, exist_ok=True)

    brand_slug = slugify_for_path(row.brand, fallback="brand")
    target_path = category_dir / f"{brand_slug}.svg"
    zip_path = category_dir / f"{brand_slug}.zip"

    if (target_path.exists() and target_path.stat().st_size > 100) or (zip_path.exists() and zip_path.stat().st_size > 100):
        return DownloadResult(
            category=row.category,
            brand=row.brand,
            status="skipped_exists",
            saved_path=str(target_path if target_path.exists() else zip_path),
            note="File already exists (SVG or ZIP)",
        )

    last_note: str | None = None
    last_page: str | None = None
    last_site: str | None = None

    queries = build_search_queries(row.brand, row.category)

    for query in queries:
        search_url = f"https://duckduckgo.com/?q={quote_plus(query)}&ia=web"
        last_page = search_url
        last_site = "duckduckgo"

        try:
            await page.goto(search_url, wait_until="domcontentloaded", timeout=45_000)
            await dismiss_popups(page)
            await wait_for_captcha(page)
            await page.wait_for_timeout(DEFAULT_PAGE_WAIT_MS)
        except Exception as exc:
            last_note = str(exc)
            continue

        saved, current_page, note = await prompt_hunt_logo_on_page(
            client=client,
            model=model,
            page=page,
            target_path=target_path,
            brand=row.brand,
            max_steps=max_steps,
            max_candidates=max_candidates,
        )

        last_note = note
        last_page = current_page.url
        last_site = identify_source_site(current_page.url)

        if saved:
            return DownloadResult(
                category=row.category,
                brand=row.brand,
                status="downloaded",
                source_site=last_site,
                source_page=current_page.url,
                saved_path=str(target_path),
                note="Saved via prompt-driven Playwright navigation",
            )

    return DownloadResult(
        category=row.category,
        brand=row.brand,
        status="not_found",
        source_site=last_site,
        source_page=last_page,
        note=last_note or "Prompt-driven flow could not find a brand-matching SVG",
    )


async def process_csv(
    csv_path: Path,
    output_dir: Path,
    limit: int | None,
    headless: bool,
    browser_name: str,
    channel: str | None,
    chrome_debug: bool,
    chrome_debug_profile_dir: Path | None,
    connect_cdp: str | None,
    openai_model: str,
    max_steps: int,
    max_candidates: int,
) -> None:
    rows = read_rows(csv_path)
    if limit is not None and limit > 0:
        rows = rows[:limit]

    output_dir.mkdir(parents=True, exist_ok=True)
    results_csv = output_dir / "download_results.csv"
    failed_csv = output_dir / "failed_logos.csv"

    client = AsyncOpenAI(api_key=require_openai_api_key())

    async with async_playwright() as p:
        browser, context, page, attached_to_existing = await open_browser_context(
            playwright=p,
            browser_name=browser_name,
            headless=headless,
            channel=channel,
            chrome_debug=chrome_debug,
            chrome_debug_profile_dir=chrome_debug_profile_dir,
            connect_cdp=connect_cdp,
            output_dir=output_dir,
        )

        with (
            results_csv.open("w", encoding="utf-8", newline="") as results_file,
            failed_csv.open("w", encoding="utf-8", newline="") as failed_file,
        ):
            results_writer = csv.DictWriter(
                results_file,
                fieldnames=["category", "brand", "status", "source_site", "source_page", "saved_path", "note"],
            )
            failed_writer = csv.DictWriter(
                failed_file,
                fieldnames=["category_name", "brand", "status", "last_source_site", "last_source_page", "note"],
            )
            results_writer.writeheader()
            failed_writer.writeheader()

            total = len(rows)
            for index, row in enumerate(rows, start=1):
                print(f"[{index}/{total}] {row.category} -> {row.brand}")

                result = await download_brand_logo(
                    client=client,
                    model=openai_model,
                    page=page,
                    row=row,
                    output_dir=output_dir,
                    max_steps=max_steps,
                    max_candidates=max_candidates,
                )

                results_writer.writerow(
                    {
                        "category": result.category,
                        "brand": result.brand,
                        "status": result.status,
                        "source_site": result.source_site or "",
                        "source_page": result.source_page or "",
                        "saved_path": result.saved_path or "",
                        "note": result.note or "",
                    }
                )
                results_file.flush()

                if result.status not in {"downloaded", "skipped_exists"}:
                    failed_writer.writerow(
                        {
                            "category_name": result.category,
                            "brand": result.brand,
                            "status": result.status,
                            "last_source_site": result.source_site or "",
                            "last_source_page": result.source_page or "",
                            "note": result.note or "",
                        }
                    )
                    failed_file.flush()

        await context.close()
        if browser is not None and not attached_to_existing:
            await browser.close()


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Download SVG logos with Playwright actions chosen by OpenAI prompts.")
    parser.add_argument("--csv", required=True, help="Path to input CSV with columns: category, brand")
    parser.add_argument("--output", default="logos_output", help="Output directory")
    parser.add_argument("--limit", type=int, default=None, help="Optional row limit for testing")
    parser.add_argument("--headed", action="store_true", help="Run with visible browser window")
    parser.add_argument("--browser", default="chromium", choices=["chromium", "firefox", "webkit"])
    parser.add_argument("--channel", default=None, help="Chromium channel, for example: chrome")
    parser.add_argument("--chrome-debug", action="store_true", help="Launch persistent Chrome profile")
    parser.add_argument(
        "--chrome-debug-profile-dir",
        default=None,
        help=f"Persistent profile dir for --chrome-debug (default: {DEFAULT_CHROME_DEBUG_PROFILE_DIR})",
    )
    parser.add_argument(
        "--connect-cdp",
        default=None,
        help="Attach to an already-running Chrome debug instance, for example http://127.0.0.1:9222",
    )
    parser.add_argument(
        "--openai-model",
        default=os.getenv("OPENAI_MODEL", DEFAULT_OPENAI_MODEL),
        help=f"OpenAI model to use for action planning (default: {DEFAULT_OPENAI_MODEL})",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=DEFAULT_PROMPT_AGENT_MAX_STEPS,
        help=f"Maximum prompt-driven actions per search flow (default: {DEFAULT_PROMPT_AGENT_MAX_STEPS})",
    )
    parser.add_argument(
        "--max-candidates",
        type=int,
        default=DEFAULT_MAX_PROMPT_CANDIDATES,
        help=f"Maximum visible page candidates shown to the model per step (default: {DEFAULT_MAX_PROMPT_CANDIDATES})",
    )
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    csv_path = Path(args.csv)
    output_dir = Path(args.output)
    chrome_debug_profile_dir = Path(args.chrome_debug_profile_dir) if args.chrome_debug_profile_dir else None

    if not csv_path.exists():
        print(f"CSV file not found: {csv_path}", file=sys.stderr)
        return 1

    if args.connect_cdp and args.chrome_debug:
        print("Use either --connect-cdp or --chrome-debug, not both.", file=sys.stderr)
        return 1

    headless = not args.headed and not args.chrome_debug and not args.connect_cdp

    try:
        asyncio.run(
            process_csv(
                csv_path=csv_path,
                output_dir=output_dir,
                limit=args.limit,
                headless=headless,
                browser_name=args.browser,
                channel=args.channel,
                chrome_debug=args.chrome_debug,
                chrome_debug_profile_dir=chrome_debug_profile_dir,
                connect_cdp=args.connect_cdp,
                openai_model=args.openai_model,
                max_steps=args.max_steps,
                max_candidates=args.max_candidates,
            )
        )
    except KeyboardInterrupt:
        print("Stopped by user")
        return 130
    except Exception as exc:
        print(f"Fatal error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))