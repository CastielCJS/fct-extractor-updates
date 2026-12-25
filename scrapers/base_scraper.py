"""Abstract base class for all scrapers."""

import re
import threading
import time
import random
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Generator
from urllib.parse import urljoin, urlparse, parse_qs

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from core.models import BusinessRecord
from core.browser_manager import BrowserManager


# Selectors that indicate a normal Google search results page
_GOOGLE_RESULTS_SELECTORS = [
    "#search",
    "#rso",
    "div.g",
    "#rcnt",
]


class BaseScraper(ABC):
    """Abstract base class that all platform scrapers inherit from."""

    def __init__(self, browser_manager: BrowserManager, settings: dict):
        self.browser = browser_manager
        self.settings = settings
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()  # Not paused initially
        self._result_queue = None  # Set by worker for status messages

    @abstractmethod
    def search(self, keyword: str, max_results: int) -> Generator[BusinessRecord, None, None]:
        """Yield BusinessRecord objects one at a time as they are found."""
        pass

    def stop(self):
        self._stop_event.set()
        self._pause_event.set()  # Unpause so thread can exit

    def pause(self):
        self._pause_event.clear()

    def resume(self):
        self._pause_event.set()

    def is_stopped(self) -> bool:
        return self._stop_event.is_set()

    def _wait_if_paused(self):
        """Block until unpaused or stopped."""
        self._pause_event.wait()

    def _check_stop(self) -> bool:
        """Check if we should stop. Call this in scraping loops."""
        self._wait_if_paused()
        return self._stop_event.is_set()

    def _send_status(self, text: str):
        """Send a status message to the UI."""
        if self._result_queue:
            self._result_queue.put(("status", text))

    def _wait_for_captcha(self, page) -> bool:
        """Wait until a normal Google search results page is loaded.

        If the page is not a Google search results page (e.g. captcha, consent,
        verification), wait for user to handle it. Only proceeds when real
        search results are visible.

        Returns True if had to wait, False if results were already there.
        """
        # Only apply to Google search pages
        if "google." not in page.url.lower():
            return False

        # Check if results are already showing
        if self._has_google_results(page):
            return False

        # Show browser so user can complete verification
        self.browser.show_browser(page)

        print("[WAITING] No search results yet — verification or consent page detected. Waiting for user...", flush=True)
        if self._result_queue:
            self._result_queue.put(("status", "Verification page detected! Please complete it in the browser..."))

        # Poll every 3 seconds until real results appear or stop is requested
        while not self._stop_event.is_set():
            time.sleep(3)
            try:
                # Re-check current page
                if self._has_google_results(page):
                    print("[WAITING] Search results loaded! Resuming extraction...", flush=True)
                    if self._result_queue:
                        self._result_queue.put(("status", "Search results loaded! Resuming extraction..."))
                    # Hide browser again after verification
                    self.browser.hide_browser(page)
                    time.sleep(2)
                    return True
            except Exception:
                continue

        return True

    def _is_google_sign_in(self, page) -> bool:
        """Google asks logged-out users to sign in to see deeper result pages."""
        try:
            return "accounts.google." in page.url or page.title().startswith("Sign in to continue")
        except Exception:
            return False

    def _has_google_results(self, page) -> bool:
        """Check if the page has normal Google search results."""
        try:
            # Check if any h3 links exist inside search results
            h3 = page.locator('#search h3, #rso h3').first
            if h3.is_visible(timeout=1500):
                return True
            # Fallback: check for result containers
            for selector in _GOOGLE_RESULTS_SELECTORS:
                el = page.locator(selector).first
                if el.is_visible(timeout=500):
                    return True
        except Exception:
            pass
        return False

    def _random_delay(self):
        """Sleep for a random duration between configured min and max."""
        if self._stop_event.is_set():
            return
        delay = random.uniform(
            self.settings.get("delay_min", 1.0),
            self.settings.get("delay_max", 3.0),
        )
        # Sleep in small intervals so we can respond to stop quickly
        elapsed = 0
        while elapsed < delay and not self._stop_event.is_set():
            time.sleep(min(0.5, delay - elapsed))
            elapsed += 0.5

    def _short_delay(self):
        """Short delay for between page actions."""
        if not self._stop_event.is_set():
            time.sleep(random.uniform(0.5, 1.5))

    def _get_google_result_links(self, page, site_filter: str) -> list[dict]:
        """Extract links from Google search results matching a site filter.

        Returns list of dicts with 'href', 'title', 'snippet' keys.
        Google wraps result links as opaque "/goto?url=..." redirects. Those
        are returned unresolved: Google throttles them, so the caller resolves
        them one by one (_resolve_google_href) between detail page visits.
        """
        results = []
        seen_hrefs = set()

        try:
            headings = page.locator('#search a:has(h3) h3, #rso a:has(h3) h3').all()
            for h3 in headings:
                try:
                    link_el = h3.locator('xpath=ancestor::a[1]').first
                    href = link_el.get_attribute("href") or ""
                    if not href or href in seen_hrefs:
                        continue
                    if not self._is_google_redirect(href) and site_filter not in href.lower():
                        continue
                    seen_hrefs.add(href)

                    title = h3.inner_text().strip()

                    # Try to get snippet from nearby container
                    snippet = ""
                    try:
                        container = h3.locator('xpath=ancestor::div[@data-hveid][1]')
                        snippet_el = container.locator('div[data-sncf], div[style*="-webkit-line-clamp"], span.aCOpRe, div.VwiC3b, div.IsZvec, span[class*="st"]').first
                        if snippet_el.is_visible(timeout=500):
                            snippet = snippet_el.inner_text().strip()
                    except Exception:
                        pass

                    results.append({"href": href, "title": title, "snippet": snippet})
                except Exception:
                    continue
        except Exception:
            pass

        return results

    # Max seconds to wait for Google to let one "/goto" link through
    GOTO_WAIT_SECONDS = 30

    @staticmethod
    def _is_google_redirect(href: str) -> bool:
        parsed = urlparse(urljoin("https://www.google.com", href))
        return "google." in parsed.netloc and parsed.path in ("/goto", "/url")

    def _resolve_google_href(self, page, href: str) -> str:
        """Turn a Google result href into the real destination URL."""
        if not href:
            return ""
        href = urljoin("https://www.google.com", href)

        parsed = urlparse(href)
        if "google." not in parsed.netloc:
            return href

        # Old style: /url?q=<real url>
        params = parse_qs(parsed.query)
        for key in ("q", "url"):
            value = params.get(key, [""])[0]
            if value.startswith("http"):
                return value

        # New style: /goto?url=<opaque token>
        if self._is_google_redirect(href):
            return self._follow_google_redirect(page, href)
        return ""

    def _follow_google_redirect(self, page, href: str) -> str:
        """Open a "/goto" link in a browser tab and return where it leads.

        After a couple of links Google answers with a "Verifying your request"
        page that continues by itself after a few seconds. That needs a real
        tab; a plain HTTP request never gets past it.
        """
        targets = []

        def is_target(url: str) -> bool:
            parsed = urlparse(url)
            return parsed.scheme in ("http", "https") and "google." not in parsed.netloc

        def on_request(request):
            # First hop outside Google, before the site redirects (e.g. to login)
            if request.is_navigation_request() and is_target(request.url):
                targets.append(request.url)

        tab = None
        try:
            tab = page.context.new_page()
            tab.on("request", on_request)
            deadline = time.time() + self.GOTO_WAIT_SECONDS
            try:
                tab.goto(href, referer=page.url, wait_until="commit", timeout=10000)
            except Exception:
                pass  # May be interrupted by the redirect itself; checked below
            while not targets and time.time() < deadline and not self._stop_event.is_set():
                try:
                    tab.wait_for_url(is_target, wait_until="commit", timeout=1000)
                except PlaywrightTimeoutError:
                    continue
            if not targets and not self._stop_event.is_set():
                print(f"[DEBUG] Google did not let link through in {self.GOTO_WAIT_SECONDS}s: {href[:80]}", flush=True)
        except Exception as e:
            print(f"[DEBUG] Failed to resolve Google link {href[:80]}: {e}", flush=True)
        finally:
            if tab:
                try:
                    tab.close()
                except Exception:
                    pass
        return targets[0] if targets else ""

    def _click_google_next(self, page) -> bool:
        """Click the next page button on Google search results."""
        try:
            next_btn = page.locator('a#pnnext, a[aria-label="Next page"], a[aria-label="Next"]').first
            if next_btn.is_visible(timeout=3000):
                next_btn.click()
                time.sleep(3)
                self._wait_for_captcha(page)
                return True
        except Exception:
            pass
        return False

    def _dismiss_google_consent(self, page):
        """Dismiss Google consent/cookie dialog if present."""
        try:
            for sel in ['button:has-text("Accept all")', 'button:has-text("Accept")']:
                btn = page.locator(sel).first
                if btn.is_visible(timeout=2000):
                    btn.click()
                    time.sleep(1)
                    return
        except Exception:
            pass


class GoogleSeoScraper(BaseScraper):
    """Shared Google SEO dorking scraper with detail page visit for phone/email.

    Subclasses must define:
        PLATFORM: str          — e.g. "Facebook", "LinkedIn"
        SITE_FILTER: str       — e.g. "facebook.com"
        GOOGLE_QUERY: str      — e.g. "site:facebook.com {keyword}"

    Subclasses must implement:
        _parse_name(title) -> str
        _get_detail_url(href) -> str
    """

    PLATFORM: str = ""
    SITE_FILTER: str = ""
    GOOGLE_QUERY: str = ""
    MAX_NO_PHONE_PAGES = 5  # Give up after this many pages in a row without a phone
    _login_streak = 0
    _saw_login = False
    LOGIN_WALL_LIMIT = 3  # Login pages in a row that mean the site blocks us
    PARALLEL_TABS = 3  # Number of detail pages to visit in parallel

    def search(self, keyword: str, max_results: int,
               start_page: int = 0) -> Generator[BusinessRecord, None, None]:
        """Google dork search → visit detail pages in parallel → extract phone/email."""
        # Hit the login wall on an earlier keyword of this job: don't keep knocking
        if self._site_blocked():
            self._send_status(f"{self.PLATFORM}: access limited, skipping '{keyword}'")
            return

        self._login_streak = 0
        page = None
        try:
            page = self.browser.new_page(native_user_agent=True)
            page.set_default_timeout(20000)

            query = self.GOOGLE_QUERY.format(keyword=keyword)
            max_pages = max((max_results * 3) // 10, 10)

            empty_pages = 0     # Consecutive pages without Google results
            no_phone_pages = 0  # Consecutive pages with results but no phone

            for page_num in range(start_page, max_pages):
                if self._check_stop():
                    break

                self._current_page = page_num

                start = 10 * page_num
                url = f"https://www.google.com/search?q={query.replace(' ', '+')}&num=10"
                if start > 0:
                    url += f"&start={start}"
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                self._short_delay()
                if self._is_google_sign_in(page):
                    print(f"[DEBUG] {self.PLATFORM}: Google wants a sign-in from page {page_num + 1}, ending keyword", flush=True)
                    self._send_status(f"{self.PLATFORM}: Google shows no more results without sign-in, moving on...")
                    break
                self._wait_for_captcha(page)
                if page_num == start_page:
                    self._dismiss_google_consent(page)

                self._send_status(f"{self.PLATFORM}: Scanning Google page {page_num + 1}...")
                print(f"[DEBUG] {self.PLATFORM}: scanning page {page_num + 1}", flush=True)
                results = self._get_google_results(page)
                print(f"[DEBUG] {self.PLATFORM}: found {len(results)} results", flush=True)

                if not results:
                    empty_pages += 1
                    if empty_pages >= 2:
                        print(f"[DEBUG] {self.PLATFORM}: no more results, stopping pagination", flush=True)
                        break
                    self._random_delay()
                    continue

                empty_pages = 0

                # Prepare items with parsed names
                items = []
                for item in results:
                    name = self._parse_name(item["title"])
                    if name:
                        items.append({**item, "name": name})

                # Process detail pages in parallel batches
                page_yielded = 0
                for batch_start in range(0, len(items), self.PARALLEL_TABS):
                    if self._check_stop():
                        break

                    batch = self._resolve_batch(page, items[batch_start:batch_start + self.PARALLEL_TABS])
                    if not batch:
                        continue
                    self._send_status(f"{self.PLATFORM}: Visiting {len(batch)} detail pages in parallel...")
                    batch_results = self._extract_batch(batch)

                    for item, (phone, email, website) in zip(batch, batch_results):
                        if self._check_stop():
                            break

                        if not phone:
                            print(f"[DEBUG] {self.PLATFORM}: skipping '{item['name']}' — no phone number", flush=True)
                            continue

                        # Fallback: extract email from snippet
                        if not email:
                            email_match = re.findall(
                                r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}', item["snippet"]
                            )
                            if email_match:
                                email = email_match[0]

                        record = BusinessRecord(
                            business_name=item["name"],
                            contact_phone=phone,
                            email=email,
                            website=website,
                            bio=item["snippet"],
                            source_url=item["href"],
                            platform=self.PLATFORM,
                            extraction_mode="Google SEO Extraction",
                            keyword=keyword,
                            extracted_at=datetime.now().isoformat(),
                            social_handle=item["href"],
                        )

                        print(f"[DEBUG] {self.PLATFORM}: extracted '{item['name']}' phone='{phone}' email='{email}' website='{website}'", flush=True)
                        yield record
                        page_yielded += 1

                    if self._login_streak >= self.LOGIN_WALL_LIMIT:
                        break
                    self._short_delay()

                if self._login_streak >= self.LOGIN_WALL_LIMIT:
                    print(f"[DEBUG] {self.PLATFORM}: login wall, stopping", flush=True)
                    self.browser.blocked_platforms = {self.PLATFORM}
                    message = self._login_wall_message()
                    self._send_status(message)
                    self._show_notice(message)
                    break

                if page_yielded > 0:
                    no_phone_pages = 0
                else:
                    # Broad keywords often start with pages of groups and posts
                    no_phone_pages += 1
                    if no_phone_pages >= self.MAX_NO_PHONE_PAGES:
                        print(f"[DEBUG] {self.PLATFORM}: {no_phone_pages} consecutive pages without phones, stopping", flush=True)
                        break

                self._random_delay()

        finally:
            if hasattr(self, '_detail_context') and self._detail_context:
                try:
                    self._detail_context.close()
                except Exception:
                    pass
                self._detail_context = None
            if page:
                try:
                    page.context.close()
                except Exception:
                    pass

    def _resolve_batch(self, page, items: list[dict]) -> list[dict]:
        """Resolve Google redirects, keeping only links on the target site."""
        resolved = []
        for item in items:
            if self._check_stop():
                break
            self._send_status(f"{self.PLATFORM}: Opening Google result '{item['name'][:40]}'...")
            href = self._resolve_google_href(page, item["href"])
            if href and self.SITE_FILTER in href.lower():
                resolved.append({**item, "href": href})
            else:
                print(f"[DEBUG] {self.PLATFORM}: skipping '{item['name']}' — link not resolved ({href or 'none'})", flush=True)
        return resolved

    def _extract_batch(self, items: list[dict]) -> list[tuple]:
        """Visit detail pages sequentially.

        Playwright sync API is single-threaded (greenlet-based), so we must
        visit pages one at a time from the same thread.

        Returns list of (phone, email, website) tuples in the same order as items.
        """
        results = []
        for item in items:
            if self._check_stop() or self._login_streak >= self.LOGIN_WALL_LIMIT:
                results.append(("", "", ""))
                continue
            phone = self._phone_from_google(item)
            if phone:
                # Saves a visit; the site limits how many pages we may open
                results.append((phone, "", ""))
                continue
            try:
                phone = email = website = ""
                self._saw_login = False
                for detail_url in self._get_detail_urls(item["href"]):
                    if self._check_stop():
                        break
                    found = self._extract_contact(detail_url)
                    phone = phone or found[0]
                    email = email or found[1]
                    website = website or found[2]
                    if phone:
                        break
                if phone or email or website:
                    self._login_streak = 0
                elif self._saw_login:
                    self._login_streak += 1
                results.append((phone, email, website))
            except Exception:
                results.append(("", "", ""))
        return results

    def _site_blocked(self) -> bool:
        # Kept on the browser manager, which lives exactly as long as one job
        blocked = getattr(self.browser, "blocked_platforms", None)
        return isinstance(blocked, set) and self.PLATFORM in blocked

    def _is_login_page(self, url: str) -> bool:
        """Whether the site sent us to its login page. Override per site."""
        return False

    def _login_wall_message(self) -> str:
        return f"{self.PLATFORM} is limiting access. Results so far are kept. Please try again later."

    def _show_notice(self, text: str):
        """Pop up a message without blocking the job.

        The status bar is overwritten when the job completes, so it can't
        carry something the user has to know afterwards.
        """
        def show():
            try:
                import ctypes
                # MB_ICONWARNING | MB_TOPMOST | MB_SETFOREGROUND
                ctypes.windll.user32.MessageBoxW(None, text, self.PLATFORM, 0x30 | 0x40000 | 0x10000)
            except Exception:
                pass
        threading.Thread(target=show, daemon=True).start()

    def _phone_from_google(self, item: dict) -> str:
        """Phone number shown in the Google result itself, if any."""
        for text in (item.get("snippet", ""), item.get("title", "")):
            # Drop numbers Google cut off ("012-345 67 ...")
            text = re.sub(r"[+(]?\d[\d\s()\-]*(?:\.\.\.|…)(?!\s*\d)", self._keep_whole_number, text)
            whatsapp = re.search(r"(?:wa\.me|wh?at?sap+\.\w+|wasap+\.\w+)/\+?(\d{10,15})\b", text, re.I)
            if whatsapp:
                return "+" + whatsapp.group(1)
            phone = self._extract_phone(text)
            if phone:
                return phone
            # Local numbers written without separators: 0132491911, 016 7797785
            local = re.search(r"(?<![\d/+])0\d{1,2}[\s\-]?\d{7,8}(?!\d)", text)
            if local:
                return local.group(0)
        return ""

    @staticmethod
    def _keep_whole_number(match) -> str:
        # "0132491911 ... " (space before the dots) is complete when long enough
        digits = re.sub(r"\D", "", match.group(0))
        whole = re.search(r"\d\s+(?:\.\.\.|…)$", match.group(0)) and len(digits) >= 10
        return match.group(0) if whole else " "

    def _get_google_results(self, page) -> list[dict]:
        """Get Google result links. Override for multi-site searches (e.g. Twitter)."""
        return self._get_google_result_links(page, self.SITE_FILTER)

    @abstractmethod
    def _parse_name(self, title: str) -> str:
        """Parse business/profile name from Google result title."""
        pass

    @abstractmethod
    def _get_detail_url(self, href: str) -> str:
        """Build the detail/about page URL from the Google result href."""
        pass

    def _get_detail_urls(self, href: str) -> list[str]:
        """Pages to try in order until one shows a phone. Empty = skip result."""
        return [self._get_detail_url(href)]

    def _extract_contact(self, detail_url: str) -> tuple:
        """Visit a page and extract phone, email, and website from visible text."""
        phone = ""
        email = ""
        website = ""
        detail_page = None

        try:
            if not hasattr(self, '_detail_context') or self._detail_context is None:
                self._detail_context = self.browser._browser.new_context(
                    user_agent=self.browser.anti_detect.get_random_user_agent(),
                    viewport=self.browser.anti_detect.get_viewport(),
                    locale="en-US",
                    timezone_id="America/New_York",
                )

            detail_page = self._detail_context.new_page()
            self.browser.anti_detect.apply_stealth(detail_page)
            detail_page.set_default_timeout(15000)

            detail_page.goto(detail_url, wait_until="domcontentloaded", timeout=15000)
            # Use time.sleep instead of page.wait_for_timeout to avoid
            # libuv assertion crash on Windows (new_time >= loop->time)
            time.sleep(4)

            if self._is_login_page(detail_page.url):
                self._saw_login = True
                return "", "", ""

            try:
                visible_text = detail_page.locator("body").inner_text(timeout=5000)
            except Exception:
                visible_text = ""

            if visible_text:
                phone = self._extract_phone(visible_text)

                email_matches = re.findall(
                    r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}', visible_text
                )
                valid_emails = [
                    e for e in email_matches
                    if not e.endswith(('.png', '.jpg', '.gif', '.svg', '.css', '.js'))
                    and 'facebook' not in e.lower()
                    and 'fbcdn' not in e.lower()
                    and 'instagram' not in e.lower()
                    and 'twitter' not in e.lower()
                    and 'tiktok' not in e.lower()
                ]
                if valid_emails:
                    email = valid_emails[0]

                # Extract website URLs from visible text
                website_matches = re.findall(
                    r'https?://[a-zA-Z0-9._\-]+\.[a-zA-Z]{2,}[^\s]*', visible_text
                )
                for w in website_matches:
                    w_lower = w.lower()
                    if not any(d in w_lower for d in [
                        'facebook.com', 'fbcdn', 'instagram.com',
                        'twitter.com', 'tiktok.com', 'google.com',
                        'youtube.com', 'x.com',
                    ]):
                        website = w.strip().rstrip('.,;:)')
                        break

            # Fallback: try to find website from <a> links on the page
            if not website:
                try:
                    links = detail_page.locator('a[href^="http"]').all()
                    for link in links[:30]:
                        href = link.get_attribute("href") or ""
                        href_lower = href.lower()
                        if href and not any(d in href_lower for d in [
                            'facebook.com', 'fbcdn', 'instagram.com',
                            'twitter.com', 'tiktok.com', 'google.com',
                            'youtube.com', 'x.com', 'l.facebook.com',
                        ]):
                            # Check if the link text hints at a website
                            try:
                                text = link.inner_text(timeout=1000).strip().lower()
                            except Exception:
                                text = ""
                            if text and ('http' in text or '.' in text or 'website' in text or 'web' in text):
                                website = href.strip()
                                break
                except Exception:
                    pass

        except Exception as e:
            print(f"[DEBUG] {self.PLATFORM} page visit failed: {e}", flush=True)
            try:
                if self._detail_context:
                    self._detail_context.close()
            except Exception:
                pass
            self._detail_context = None
        finally:
            if detail_page:
                try:
                    detail_page.close()
                except Exception:
                    pass

        return phone, email, website

    def _extract_phone(self, text: str) -> str:
        """Extract a real phone number from visible text.

        Only matches numbers on a single line (no newlines in between digits)
        and requires at least 8 digits total to avoid false positives like
        likes count, prices, etc.
        """
        # Process line by line to avoid matching digits across unrelated lines
        for line in text.split('\n'):
            line = line.strip()
            if not line:
                continue

            patterns = [
                r'\+\d{1,4}[\s\-]?\d{1,4}[\s\-]\d{3,4}[\s\-]?\d{0,4}',
                r'\d{2,4}[\s\-]\d{3,4}[\s\-]\d{3,4}',
                r'\(\d{2,4}\)\s?\d{3,4}[\s\-]?\d{3,4}',
                r'\+\d{10,15}',
            ]
            for pattern in patterns:
                matches = re.findall(pattern, line)
                for m in matches:
                    digits = re.sub(r'[^\d]', '', m)
                    if len(digits) < 8 or len(digits) > 15:
                        continue
                    return m.strip()
        return ""
