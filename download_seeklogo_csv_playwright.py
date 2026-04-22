from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse

from selenium import webdriver
from selenium.webdriver import ChromeOptions
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.common.by import By
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.selenium_manager import SeleniumManager
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait


DEFAULT_REMOTE_DEBUGGING_PORT = 9222
DEFAULT_DEBUG_ENDPOINT = f"http://127.0.0.1:{DEFAULT_REMOTE_DEBUGGING_PORT}"
DEFAULT_TIMEOUT_SECONDS = 30
NO_RESULTS_TEXT = "SORRY! We did not find results for"
READY_TEXT = "Your download is ready."
CAPTCHA_TEXT = "Please check the captcha form."
MANUAL_CAPTCHA_TIMEOUT_SECONDS = 1800


@dataclass(slots=True)
class BrandRow:
    category: str
    brand: str


@dataclass(slots=True)
class DownloadResult:
    category: str
    brand: str
    status: str
    detail_page: str | None = None
    saved_path: str | None = None
    note: str | None = None


@dataclass(slots=True)
class BrowserSession:
    driver: webdriver.Chrome
    downloads_dir: Path
    original_window_handle: str | None = None
    workspace_tab_handle: str | None = None


def normalize_text(value: str) -> str:
    cleaned = (value or "").strip().lower()
    cleaned = cleaned.replace("&", " and ")
    cleaned = re.sub(r"[^\w]+", " ", cleaned, flags=re.UNICODE)
    return re.sub(r"\s+", " ", cleaned).strip()


def slugify_for_path(value: str, fallback: str = "item") -> str:
    cleaned = re.sub(r"[^\w\-.]+", "_", (value or "").strip(), flags=re.UNICODE).strip("._")
    return cleaned or fallback


def read_rows(csv_path: Path) -> list[BrandRow]:
    rows: list[BrandRow] = []
    seen: set[tuple[str, str]] = set()

    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = {"category", "brand"} - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"CSV must contain columns: category, brand. Missing: {sorted(missing)}")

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


def _cdp_version_url(endpoint_url: str) -> str:
    endpoint = endpoint_url.rstrip("/")
    if not endpoint.startswith("http://") and not endpoint.startswith("https://"):
        endpoint = f"http://{endpoint}"
    return endpoint + "/json/version"


def _get_cdp_ws_url(endpoint_url: str) -> str:
    with urllib.request.urlopen(_cdp_version_url(endpoint_url), timeout=10) as response:
        payload = json.loads(response.read().decode("utf-8"))

    ws_url = payload.get("webSocketDebuggerUrl")
    if not ws_url:
        raise RuntimeError(f"No webSocketDebuggerUrl returned by {_cdp_version_url(endpoint_url)}")
    return str(ws_url)


def cdp_endpoint_is_available(endpoint_url: str) -> bool:
    try:
        _get_cdp_ws_url(endpoint_url)
        return True
    except Exception:
        return False


def _endpoint_to_debugger_address(endpoint_url: str) -> str:
    if not endpoint_url.startswith("http://") and not endpoint_url.startswith("https://"):
        endpoint_url = f"http://{endpoint_url}"

    parsed = urlparse(endpoint_url)
    if parsed.netloc:
        return parsed.netloc
    if parsed.path:
        return parsed.path

    raise ValueError(f"Invalid CDP endpoint: {endpoint_url}")


def _build_path_without_chromedriver() -> str | None:
    current_path = os.environ.get("PATH", "")
    if not current_path:
        return None

    filtered_entries: list[str] = []
    changed = False

    for entry in current_path.split(os.pathsep):
        if not entry:
            continue

        if (Path(entry).expanduser() / "chromedriver").exists():
            changed = True
            continue

        filtered_entries.append(entry)

    if not changed:
        return None

    return os.pathsep.join(filtered_entries)


def _build_filtered_path_without_chromedriver() -> str | None:
    # Backwards-compatible name used by tests.
    return _build_path_without_chromedriver()


def build_chrome_service(browser_binary: str | None = None) -> tuple[ChromeService, str | None]:
    """Build a Chrome `Service` with a resolved chromedriver path.

    Resolution order:
    1) `CHROMEDRIVER` env var, if it points to an existing file.
    2) Selenium Manager resolution (optionally with `--browser-path`).

    Returns `(service, filtered_path)` for compatibility with older call sites.
    `filtered_path` is always `None` because PATH filtering is applied only temporarily.
    """

    explicit_driver = (os.environ.get("CHROMEDRIVER") or "").strip()
    if explicit_driver and Path(explicit_driver).expanduser().exists():
        return ChromeService(executable_path=str(Path(explicit_driver).expanduser())), None

    original_path = os.environ.get("PATH")
    filtered_path = _build_filtered_path_without_chromedriver()

    args: list[str] = []
    if browser_binary:
        args.extend(["--browser-path", browser_binary])

    try:
        if filtered_path is not None:
            os.environ["PATH"] = filtered_path
        paths = SeleniumManager().binary_paths(args)
        driver_path = paths.get("driver_path")
        if not driver_path:
            raise RuntimeError("Selenium Manager did not return a driver_path")
        return ChromeService(executable_path=str(driver_path)), None
    finally:
        if filtered_path is not None:
            if original_path is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = original_path


def create_chrome_driver(options: ChromeOptions) -> webdriver.Chrome:
    original_path = os.environ.get("PATH")
    filtered_path = _build_path_without_chromedriver()
    original_chromedriver = os.environ.pop("CHROMEDRIVER", None)
    original_se_chromedriver = os.environ.pop("SE_CHROMEDRIVER", None)

    try:
        if filtered_path is not None:
            os.environ["PATH"] = filtered_path
        return webdriver.Chrome(options=options)
    finally:
        if filtered_path is not None:
            if original_path is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = original_path

        if original_chromedriver is not None:
            os.environ["CHROMEDRIVER"] = original_chromedriver
        if original_se_chromedriver is not None:
            os.environ["SE_CHROMEDRIVER"] = original_se_chromedriver


def configure_download_behavior(driver: webdriver.Chrome, downloads_dir: Path) -> None:
    downloads_dir.mkdir(parents=True, exist_ok=True)

    commands = [
        (
            "Browser.setDownloadBehavior",
            {
                "behavior": "allow",
                "downloadPath": str(downloads_dir.resolve()),
                "eventsEnabled": False,
            },
        ),
        (
            "Page.setDownloadBehavior",
            {
                "behavior": "allow",
                "downloadPath": str(downloads_dir.resolve()),
            },
        ),
    ]

    for command, params in commands:
        try:
            driver.execute_cdp_cmd(command, params)
            return
        except Exception:
            continue


def wait_for(driver: webdriver.Chrome, condition: Any, timeout: int = DEFAULT_TIMEOUT_SECONDS):
    return WebDriverWait(driver, timeout).until(condition)


def wait_ready_state_complete(driver: webdriver.Chrome, timeout_seconds: int = 30) -> None:
    WebDriverWait(driver, timeout_seconds).until(
        lambda d: d.execute_script("return document.readyState") == "complete"
    )


def get_page_text(driver: webdriver.Chrome) -> str:
    try:
        return driver.execute_script("return document.body ? document.body.innerText : '';") or ""
    except Exception:
        return ""


def captcha_present(driver: webdriver.Chrome) -> bool:
    return CAPTCHA_TEXT.lower() in get_page_text(driver).lower()


def recaptcha_response_present(driver: webdriver.Chrome) -> bool:
    try:
        value = driver.execute_script(
            """
            const el =
                document.querySelector('textarea[name="g-recaptcha-response"]') ||
                document.querySelector('#g-recaptcha-response');
            return el ? (el.value || '').trim() : '';
            """
        )
        return bool(value)
    except Exception:
        return False


def recaptcha_checkbox_checked(driver: webdriver.Chrome) -> bool:
    try:
        frames = driver.find_elements(By.CSS_SELECTOR, "iframe[title*='reCAPTCHA'], iframe[src*='recaptcha']")
    except Exception:
        frames = []

    for frame in frames:
        try:
            driver.switch_to.frame(frame)

            checked_nodes = driver.find_elements(
                By.CSS_SELECTOR,
                "[role='checkbox'][aria-checked='true'], .recaptcha-checkbox[aria-checked='true']",
            )
            if checked_nodes:
                driver.switch_to.default_content()
                return True

            checkmarks = driver.find_elements(By.CSS_SELECTOR, ".recaptcha-checkbox-checkmark")
            if checkmarks:
                for mark in checkmarks:
                    style = (mark.get_attribute("style") or "").strip().lower()
                    classes = (mark.get_attribute("class") or "").strip().lower()
                    if "recaptcha-checkbox-checkmark" in classes and "display: none" not in style:
                        driver.switch_to.default_content()
                        return True
        except Exception:
            pass
        finally:
            try:
                driver.switch_to.default_content()
            except Exception:
                pass

    return False


def captcha_is_solved(driver: webdriver.Chrome) -> bool:
    if captcha_present(driver):
        return False
    if recaptcha_response_present(driver):
        return True
    if recaptcha_checkbox_checked(driver):
        return True
    return True


def wait_for_manual_captcha_resolution(
    driver: webdriver.Chrome,
    timeout_seconds: int = MANUAL_CAPTCHA_TIMEOUT_SECONDS,
) -> None:
    if not captcha_present(driver) and not recaptcha_response_present(driver):
        return

    print(
        "\nCaptcha detected.\n"
        "Solve the Google reCAPTCHA manually in the opened Chrome tab.\n"
        "Waiting until it is solved..."
    )

    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        if captcha_is_solved(driver):
            print("Captcha solved. Resuming automation.")
            time.sleep(1.0)
            return
        time.sleep(1.0)

    raise RuntimeError("Captcha was not solved in time.")


def safe_click(driver: webdriver.Chrome, element: Any) -> None:
    time.sleep(random.uniform(1.0, 3.0))
    driver.execute_script("arguments[0].scrollIntoView({block:'center', inline:'center'});", element)
    try:
        size = element.size
        w = size.get('width', 0)
        h = size.get('height', 0)
        if w > 0 and h > 0:
            offset_x = random.randint(int(w * 0.2), int(w * 0.8))
            offset_y = random.randint(int(h * 0.2), int(h * 0.8))
            ActionChains(driver).move_to_element_with_offset(element, offset_x, offset_y).click().perform()
        else:
            element.click()
    except Exception:
        try:
            element.click()
        except Exception:
            driver.execute_script("arguments[0].click();", element)
    time.sleep(random.uniform(1.0, 4.0))


def dismiss_cookie_popup(driver: webdriver.Chrome) -> None:
    selectors = [
        (By.XPATH, "//button[normalize-space()='Accept']"),
        (By.XPATH, "//button[normalize-space()='Accept all']"),
        (By.XPATH, "//button[contains(., 'Accept')]"),
        (By.XPATH, "//button[contains(., 'I agree')]"),
    ]

    for by, selector in selectors:
        try:
            elements = driver.find_elements(by, selector)
            if elements:
                safe_click(driver, elements[0])
                time.sleep(random.uniform(0.5, 1.5))
                return
        except Exception:
            continue


def search_has_no_results(driver: webdriver.Chrome) -> bool:
    return NO_RESULTS_TEXT in get_page_text(driver)


def wait_for_search_results_or_no_results(driver: webdriver.Chrome, timeout_seconds: int = 20) -> str:
    deadline = time.time() + timeout_seconds

    while time.time() < deadline:
        wait_for_manual_captcha_resolution(driver)

        try:
            items = driver.find_elements(By.CSS_SELECTOR, ".logoGroupWp .logoGroupCt li.logoPartWp")
            if items:
                return "results"
        except Exception:
            pass

        if search_has_no_results(driver):
            return "no_results"

        time.sleep(0.3)

    if search_has_no_results(driver):
        return "no_results"

    return "timeout"


def score_logo_title(title: str, brand: str) -> tuple[int, int, int]:
    title_norm = normalize_text(title)
    brand_norm = normalize_text(brand)
    expected = f"{brand_norm} logo".strip()

    if not title_norm:
        return (0, 0, 0)
    if title_norm == expected:
        return (5, 0, -len(title_norm))
    if title_norm.startswith(expected):
        return (4, 0, -len(title_norm))
    if brand_norm in title_norm and "logo" in title_norm:
        return (3, -abs(len(title_norm) - len(expected)), -len(title_norm))
    if brand_norm in title_norm:
        return (2, -abs(len(title_norm) - len(brand_norm)), -len(title_norm))
    return (0, -9999, -len(title_norm))


def pick_best_seeklogo_result(driver: webdriver.Chrome, brand: str) -> tuple[str, str] | None:
    state = wait_for_search_results_or_no_results(driver, 20)
    if state != "results":
        return None

    items = driver.find_elements(By.CSS_SELECTOR, ".logoGroupWp .logoGroupCt li.logoPartWp")
    best: tuple[tuple[int, int, int], str, str] | None = None

    for item in items:
        try:
            title = item.find_element(By.CSS_SELECTOR, ".logoTitleWp .logoTitle").text.strip()
            href = item.find_element(By.CSS_SELECTOR, ".logoTitleWp a, .logoPartCt a.logoImageWp").get_attribute("href")
        except Exception:
            continue

        if not title or not href:
            continue

        score = score_logo_title(title, brand)
        if score[0] == 0:
            continue

        if best is None or score > best[0]:
            best = (score, title, href)

    if best is None:
        return None

    return best[1], best[2]


def get_form_submit_element(driver: webdriver.Chrome, form_css: str, submit_value: str):
    form = driver.find_element(By.CSS_SELECTOR, form_css)

    submit_input = None
    label = None

    try:
        submit_input = form.find_element(
            By.CSS_SELECTOR,
            f"input[type='submit'][value='{submit_value}'][name='DownloadForm.ButtonDownload']",
        )
    except Exception:
        try:
            submit_input = form.find_element(
                By.CSS_SELECTOR,
                f"input[type='submit'][value='{submit_value}']",
            )
        except Exception:
            submit_input = None

    if submit_input is not None:
        try:
            submit_id = submit_input.get_attribute("id")
            if submit_id:
                label = form.find_element(By.CSS_SELECTOR, f"label[for='{submit_id}']")
        except Exception:
            label = None

    if label is None:
        try:
            label = form.find_element(By.CSS_SELECTOR, "label.triggerSubmit")
        except Exception:
            label = None

    return form, submit_input, label


def scroll_to_form_submit(driver: webdriver.Chrome, form_css: str, submit_value: str) -> None:
    form, submit_input, label = get_form_submit_element(driver, form_css, submit_value)
    target = submit_input or label or form
    driver.execute_script(
        "arguments[0].scrollIntoView({block:'center', inline:'center'});",
        target,
    )
    time.sleep(random.uniform(0.5, 1.5))


def submit_form_button(driver: webdriver.Chrome, form_css: str, submit_value: str) -> str:
    time.sleep(random.uniform(1.0, 3.0))
    result = driver.execute_script(
        """
        const form = document.querySelector(arguments[0]);
        const submitValue = arguments[1];

        if (!form) return "form-not-found";

        const submitInput =
            form.querySelector(`input[type="submit"][value="${submitValue}"][name="DownloadForm.ButtonDownload"]`) ||
            form.querySelector(`input[type="submit"][value="${submitValue}"]`);

        let label = null;
        if (submitInput && submitInput.id) {
            label = form.querySelector(`label[for="${submitInput.id}"]`);
        }
        if (!label) {
            label = form.querySelector("label.triggerSubmit");
        }

        const clickNode = (node) => {
            if (!node) return false;
            try { node.scrollIntoView({block: "center", inline: "center"}); } catch (e) {}
            try {
                const rect = node.getBoundingClientRect();
                if (rect.width > 0 && rect.height > 0) {
                    const x = rect.width * (0.2 + Math.random() * 0.6);
                    const y = rect.height * (0.2 + Math.random() * 0.6);
                    node.dispatchEvent(new MouseEvent("click", {
                        bubbles: true,
                        cancelable: true,
                        view: window,
                        clientX: rect.left + x,
                        clientY: rect.top + y
                    }));
                    return true;
                }
            } catch (e) {}
            try { node.click(); return true; } catch (e) {}
            return false;
        };

        if (clickNode(submitInput)) return "submit-click";
        if (clickNode(label)) return "label-click";

        if (typeof form.requestSubmit === "function" && submitInput) {
            form.requestSubmit(submitInput);
            return "requestSubmit-submitter";
        }

        if (typeof form.requestSubmit === "function") {
            form.requestSubmit();
            return "requestSubmit";
        }

        form.submit();
        return "form-submit";
        """,
        form_css,
        submit_value,
    )

    if result == "form-not-found":
        raise RuntimeError(f"Form not found: {form_css}")

    time.sleep(random.uniform(1.0, 4.0))
    return str(result)


def wait_until_download_ready_or_captcha(driver: webdriver.Chrome, timeout_seconds: int = 90) -> str:
    deadline = time.time() + timeout_seconds

    while time.time() < deadline:
        text = get_page_text(driver)

        if READY_TEXT in text:
            time.sleep(random.uniform(2.0, 4.0))
            return "ready"

        if CAPTCHA_TEXT in text or captcha_present(driver):
            return "captcha"

        time.sleep(0.4)

    return "timeout"


def wait_until_download_ready(driver: webdriver.Chrome, timeout_seconds: int = 90) -> None:
    deadline = time.time() + timeout_seconds

    while time.time() < deadline:
        wait_for_manual_captcha_resolution(driver)

        text = get_page_text(driver)
        if READY_TEXT in text:
            time.sleep(random.uniform(2.0, 4.0))
            return

        time.sleep(0.4)

    raise RuntimeError(f"Timed out waiting for text: {READY_TEXT}")


def click_download_logo(driver: webdriver.Chrome, detail_page: str) -> None:
    last_error: str | None = None
    time.sleep(random.uniform(1.5, 4.0))

    for attempt in range(5):
        driver.get(detail_page)
        wait_ready_state_complete(driver, 30)
        dismiss_cookie_popup(driver)

        wait_for(driver, EC.presence_of_element_located((By.CSS_SELECTOR, "form#formDownload")), 30)
        scroll_to_form_submit(driver, "form#formDownload", "Download Logo")

        if captcha_present(driver) and not captcha_is_solved(driver):
            wait_for_manual_captcha_resolution(driver)

        try:
            action = submit_form_button(driver, "form#formDownload", "Download Logo")
        except Exception as exc:
            last_error = f"Download Logo submit failed: {exc}"
            time.sleep(1.0)
            continue

        state = wait_until_download_ready_or_captcha(driver, timeout_seconds=20)

        if state == "ready":
            return

        if state == "captcha":
            wait_for_manual_captcha_resolution(driver)

            try:
                scroll_to_form_submit(driver, "form#formDownload", "Download Logo")
                action = submit_form_button(driver, "form#formDownload", "Download Logo")
            except Exception as exc:
                last_error = f"Captcha solved but Download Logo resubmit failed: {exc}"
                time.sleep(1.0)
                continue

            state_after_captcha = wait_until_download_ready_or_captcha(driver, timeout_seconds=20)
            if state_after_captcha == "ready":
                return

            last_error = f"Captcha appeared after Download Logo click, action={action}"
            time.sleep(1.0)
            continue

        last_error = f"Download Logo click did not lead to ready text, action={action}"
        time.sleep(1.0)

    raise RuntimeError(last_error or "Could not complete step 3: click Download Logo")


def click_start_download(driver: webdriver.Chrome) -> None:
    time.sleep(random.uniform(1.5, 4.0))
    wait_for_manual_captcha_resolution(driver)
    wait_ready_state_complete(driver, 30)
    wait_for(driver, EC.presence_of_element_located((By.CSS_SELECTOR, "form#formDownloadStart")), 30)

    scroll_to_form_submit(driver, "form#formDownloadStart", "Start Download")
    submit_form_button(driver, "form#formDownloadStart", "Start Download")


def wait_for_new_download(downloads_dir: Path, known_files: set[str], timeout_seconds: int = 60) -> Path:
    deadline = time.time() + timeout_seconds
    latest_candidate: Path | None = None

    while time.time() < deadline:
        for candidate in downloads_dir.iterdir():
            if candidate.name in known_files:
                continue
            if candidate.name.endswith(".crdownload") or candidate.name.endswith(".tmp"):
                continue
            if candidate.is_file():
                latest_candidate = candidate
                if candidate.stat().st_size > 0:
                    return candidate
        time.sleep(0.5)

    if latest_candidate is not None:
        return latest_candidate

    raise RuntimeError("Downloaded file did not appear")


def get_existing_download_path(output_dir: Path, row: BrandRow) -> Path | None:
    category_dir = output_dir / slugify_for_path(row.category, fallback="uncategorized")
    brand_prefix = slugify_for_path(row.brand, fallback="brand")

    if not category_dir.exists():
        return None

    matches = sorted(category_dir.glob(f"{brand_prefix}.*"))
    for match in matches:
        if match.is_file():
            return match

    return None


def start_download_and_save(driver: webdriver.Chrome, row: BrandRow, output_dir: Path, downloads_dir: Path) -> Path:
    category_dir = output_dir / slugify_for_path(row.category, fallback="uncategorized")
    category_dir.mkdir(parents=True, exist_ok=True)

    known_files = {path.name for path in downloads_dir.iterdir()}

    click_start_download(driver)
    time.sleep(random.uniform(5.0, 10.0))

    downloaded_path = wait_for_new_download(downloads_dir, known_files, 90)
    extension = downloaded_path.suffix or ".bin"
    target_path = category_dir / f"{slugify_for_path(row.brand, fallback='brand')}{extension}"

    if target_path.exists():
        target_path.unlink()

    downloaded_path.replace(target_path)
    return target_path


def open_new_tab_in_attached_browser(driver: webdriver.Chrome) -> tuple[str | None, str]:
    original_handle: str | None = None
    try:
        original_handle = driver.current_window_handle
    except Exception:
        pass

    existing_handles = set(driver.window_handles)

    try:
        driver.switch_to.new_window("tab")
        return original_handle, driver.current_window_handle
    except Exception:
        driver.execute_script("window.open('about:blank', '_blank');")
        WebDriverWait(driver, 10).until(lambda d: len(d.window_handles) > len(existing_handles))
        new_handles = [h for h in driver.window_handles if h not in existing_handles]
        if not new_handles:
            raise RuntimeError("Failed to open new tab in attached Chrome")
        driver.switch_to.window(new_handles[-1])
        return original_handle, new_handles[-1]


def open_worker_tab(driver: webdriver.Chrome, return_handle: str) -> str:
    driver.switch_to.window(return_handle)
    existing_handles = set(driver.window_handles)

    try:
        driver.switch_to.new_window("tab")
        return driver.current_window_handle
    except Exception:
        driver.execute_script("window.open('about:blank', '_blank');")
        WebDriverWait(driver, 10).until(lambda d: len(d.window_handles) > len(existing_handles))
        new_handles = [h for h in driver.window_handles if h not in existing_handles]
        if not new_handles:
            raise RuntimeError("Failed to open worker tab")
        driver.switch_to.window(new_handles[-1])
        return new_handles[-1]


def close_worker_tab(driver: webdriver.Chrome, worker_handle: str, return_handle: str) -> None:
    try:
        if worker_handle in driver.window_handles:
            driver.switch_to.window(worker_handle)
            driver.close()
    finally:
        if return_handle in driver.window_handles:
            driver.switch_to.window(return_handle)


def open_browser_context(output_dir: Path, connect_cdp: str) -> BrowserSession:
    downloads_dir = output_dir / ".downloads"
    downloads_dir.mkdir(parents=True, exist_ok=True)

    options = ChromeOptions()
    options.add_experimental_option("debuggerAddress", _endpoint_to_debugger_address(connect_cdp))

    driver = create_chrome_driver(options)
    driver.set_page_load_timeout(45)

    original_handle, workspace_tab_handle = open_new_tab_in_attached_browser(driver)
    configure_download_behavior(driver, downloads_dir)

    return BrowserSession(
        driver=driver,
        downloads_dir=downloads_dir,
        original_window_handle=original_handle,
        workspace_tab_handle=workspace_tab_handle,
    )


def cleanup_browser_session(session: BrowserSession) -> None:
    driver = session.driver

    try:
        if session.workspace_tab_handle and session.workspace_tab_handle in driver.window_handles:
            driver.switch_to.window(session.workspace_tab_handle)
            driver.close()
    except Exception:
        pass

    try:
        if session.original_window_handle and session.original_window_handle in driver.window_handles:
            driver.switch_to.window(session.original_window_handle)
    except Exception:
        pass

    try:
        driver.service.stop()
    except Exception:
        pass


def download_brand_logo(driver: webdriver.Chrome, row: BrandRow, output_dir: Path, downloads_dir: Path) -> DownloadResult:
    existing_path = get_existing_download_path(output_dir, row)
    if existing_path is not None:
        return DownloadResult(
            category=row.category,
            brand=row.brand,
            status="skipped_existing",
            saved_path=str(existing_path),
            note="Already downloaded",
        )

    search_url = f"https://seeklogo.com/search?q={quote_plus(row.brand)}"
    detail_page: str | None = None

    try:
        driver.get(search_url)
        wait_ready_state_complete(driver, 30)
        dismiss_cookie_popup(driver)
        wait_for_manual_captcha_resolution(driver)
        time.sleep(random.uniform(1.0, 3.0))

        if search_has_no_results(driver):
            return DownloadResult(
                category=row.category,
                brand=row.brand,
                status="not_found",
                detail_page=driver.current_url,
                note=NO_RESULTS_TEXT,
            )

        match = pick_best_seeklogo_result(driver, row.brand)
        if match is None:
            return DownloadResult(
                category=row.category,
                brand=row.brand,
                status="not_found",
                detail_page=driver.current_url,
                note="No matching logo result found",
            )

        matched_title, href = match
        detail_page = href

        click_download_logo(driver, detail_page)
        wait_until_download_ready(driver, 90)
        saved_path = start_download_and_save(driver, row, output_dir, downloads_dir)

        return DownloadResult(
            category=row.category,
            brand=row.brand,
            status="downloaded",
            detail_page=detail_page,
            saved_path=str(saved_path),
            note=f"Matched result: {matched_title}",
        )
    except Exception as exc:
        current_url = None
        try:
            current_url = driver.current_url
        except Exception:
            pass

        return DownloadResult(
            category=row.category,
            brand=row.brand,
            status="error",
            detail_page=detail_page or current_url,
            note=str(exc),
        )


def process_csv(csv_path: Path, output_dir: Path, limit: int | None, connect_cdp: str) -> None:
    rows = read_rows(csv_path)
    if limit is not None:
        rows = rows[:limit]

    output_dir.mkdir(parents=True, exist_ok=True)
    results_path = output_dir / "seeklogo_results.csv"
    failed_path = output_dir / "seeklogo_failed.csv"

    session = open_browser_context(output_dir=output_dir, connect_cdp=connect_cdp)
    driver = session.driver
    downloads_dir = session.downloads_dir
    workspace_handle = session.workspace_tab_handle or driver.current_window_handle

    try:
        with results_path.open("w", encoding="utf-8", newline="") as results_file, failed_path.open(
            "w", encoding="utf-8", newline=""
        ) as failed_file:
            results_writer = csv.DictWriter(
                results_file,
                fieldnames=["category", "brand", "status", "detail_page", "saved_path", "note"],
            )
            failed_writer = csv.DictWriter(
                failed_file,
                fieldnames=["category", "brand", "status", "detail_page", "note"],
            )

            results_writer.writeheader()
            failed_writer.writeheader()

            for row in rows:
                print(f"[{row.category}] {row.brand}")

                worker_handle = open_worker_tab(driver, workspace_handle)
                try:
                    result = download_brand_logo(driver, row, output_dir, downloads_dir)
                finally:
                    close_worker_tab(driver, worker_handle, workspace_handle)

                results_writer.writerow(
                    {
                        "category": result.category,
                        "brand": result.brand,
                        "status": result.status,
                        "detail_page": result.detail_page or "",
                        "saved_path": result.saved_path or "",
                        "note": result.note or "",
                    }
                )
                results_file.flush()

                if result.status not in {"downloaded", "skipped_existing"}:
                    failed_writer.writerow(
                        {
                            "category": result.category,
                            "brand": result.brand,
                            "status": result.status,
                            "detail_page": result.detail_page or "",
                            "note": result.note or "",
                        }
                    )
                    failed_file.flush()
    finally:
        cleanup_browser_session(session)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Download logos from Seeklogo using attached Chrome debug session.")
    parser.add_argument("--csv", required=True, help="Path to CSV with columns: category, brand")
    parser.add_argument("--output", default="logos_output", help="Output directory")
    parser.add_argument("--limit", type=int, default=None, help="Optional row limit")
    parser.add_argument(
        "--connect-cdp",
        default=DEFAULT_DEBUG_ENDPOINT,
        help="Chrome debug endpoint, for example http://127.0.0.1:9222",
    )
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)

    csv_path = Path(args.csv)
    output_dir = Path(args.output)

    if not csv_path.exists():
        print(f"CSV file not found: {csv_path}", file=sys.stderr)
        return 1

    if not cdp_endpoint_is_available(args.connect_cdp):
        print(f"Chrome debug endpoint is not available: {args.connect_cdp}", file=sys.stderr)
        return 1

    try:
        print(f"Detected running Chrome debug session at {args.connect_cdp}; attaching to it in a new tab.")
        process_csv(
            csv_path=csv_path,
            output_dir=output_dir,
            limit=args.limit,
            connect_cdp=args.connect_cdp,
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