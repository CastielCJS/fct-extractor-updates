"""Google Maps scraper - extracts business data from Google Maps."""

import re
import time
import random
from datetime import datetime
from typing import Generator, Optional

from config import EMAIL_PATTERN
from core.models import BusinessRecord
from core.browser_manager import BrowserManager
from scrapers.base_scraper import BaseScraper


class GoogleMapsScraper(BaseScraper):
    """Scrapes business data directly from Google Maps."""

    MAPS_URL = "https://www.google.com/maps"

    # How many URLs to collect before starting extraction
    BATCH_SIZE = 10

    def search(self, keyword: str, max_results: int) -> Generator[BusinessRecord, None, None]:
        """Search Google Maps and yield business records.

        Strategy: scroll-and-extract in batches.
        Collects a small batch of listing URLs, extracts them immediately,
        then scrolls for more. This gives the user results right away
        instead of waiting for all URLs to be collected first.
        """
        page = None
        detail_page = None
        try:
            page = self.browser.new_page()
            page.set_default_timeout(30000)

            # Use a separate page for visiting detail URLs so feed scroll position is preserved
            detail_page = self.browser.new_page()
            detail_page.set_default_timeout(30000)

            # Navigate to Google Maps
            page.goto(self.MAPS_URL, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3000)

            # Accept cookies if dialog appears
            self._dismiss_consent(page)

            # Enter search keyword
            search_box = page.locator(
                'input#searchboxinput, input#ucc-1, input[name="q"]'
            ).first
            search_box.wait_for(state="visible", timeout=10000)
            search_box.click()
            search_box.fill(keyword)
            page.keyboard.press("Enter")

            # Wait for results to load
            page.wait_for_timeout(5000)
            self._wait_for_results(page)

            # Scroll and extract in batches
            extracted = 0
            seen_hrefs = set()
            no_new_count = 0
            max_no_new = 8
            feed_ended = False

            self._send_status(f"Scrolling feed to collect links...")

            while extracted < max_results and not feed_ended:
                if self._check_stop():
                    break

                # Collect a batch of new URLs from the feed
                batch = []
                listings = page.locator('a.hfpxzc').all()
                for listing in listings:
                    try:
                        href = listing.get_attribute("href") or ""
                        if href and href not in seen_hrefs and "/maps/place/" in href:
                            seen_hrefs.add(href)
                            batch.append(href)
                            if len(batch) >= self.BATCH_SIZE:
                                break
                    except Exception:
                        continue

                if batch:
                    self._send_status(f"Collected {len(seen_hrefs)} links — extracting batch of {len(batch)}...")

                # Extract details from this batch immediately
                for i, url in enumerate(batch):
                    if self._check_stop() or extracted >= max_results:
                        break
                    try:
                        self._send_status(f"Extracting {extracted + 1}/{max_results} (link {len(seen_hrefs) - len(batch) + i + 1} of {len(seen_hrefs)} collected)")
                        record = self._extract_from_url(detail_page, url, keyword)
                        if record and record.business_name:
                            if self.settings.get("extract_emails") and record.website:
                                email = self._extract_email_from_site(record.website)
                                if email:
                                    record.email = email
                            extracted += 1
                            yield record
                        self._random_delay()
                    except Exception:
                        continue

                if extracted >= max_results:
                    break

                # Scroll for more listings
                if self._is_end_of_results(page):
                    feed_ended = True
                    break

                self._send_status(f"Scrolling for more links... ({len(seen_hrefs)} collected so far)")
                self._scroll_feed(page)

                # Check if new listings appeared
                new_listings = page.locator('a.hfpxzc').all()
                new_found = 0
                for listing in new_listings:
                    try:
                        href = listing.get_attribute("href") or ""
                        if href and href not in seen_hrefs and "/maps/place/" in href:
                            new_found += 1
                    except Exception:
                        continue

                if new_found == 0:
                    no_new_count += 1
                    if no_new_count >= max_no_new:
                        feed_ended = True
                else:
                    no_new_count = 0

            print(f"[DEBUG] Total extracted: {extracted}", flush=True)

        except Exception as e:
            raise RuntimeError(f"Google Maps scraping failed: {e}")
        finally:
            for p in [detail_page, page]:
                if p:
                    try:
                        p.context.close()
                    except Exception:
                        pass

    def _collect_listing_urls(self, page, max_needed: int) -> list[str]:
        """Scroll through the feed and collect all listing URLs."""
        urls = []
        seen_hrefs = set()
        no_new_count = 0
        max_no_new = 8  # Stop after 8 scrolls with no new listings

        while len(urls) < max_needed and no_new_count < max_no_new:
            if self._check_stop():
                break

            # Collect current listings
            listings = page.locator('a.hfpxzc').all()
            new_found = 0

            for listing in listings:
                try:
                    href = listing.get_attribute("href") or ""
                    if href and href not in seen_hrefs and "/maps/place/" in href:
                        seen_hrefs.add(href)
                        urls.append(href)
                        new_found += 1
                        if len(urls) >= max_needed:
                            break
                except Exception:
                    continue

            if new_found == 0:
                no_new_count += 1
            else:
                no_new_count = 0

            if len(urls) >= max_needed:
                break

            # Check end of results
            if self._is_end_of_results(page):
                break

            # Scroll feed incrementally (triggers lazy loading)
            self._scroll_feed(page)

        return urls

    def _scroll_feed(self, page):
        """Scroll the results feed incrementally to trigger lazy loading."""
        try:
            page.evaluate("""() => {
                const feed = document.querySelector("div[role='feed']");
                if (feed) feed.scrollBy(0, 800);
            }""")
            page.wait_for_timeout(2000)
        except Exception:
            pass

    def _extract_from_url(self, page, url: str, keyword: str) -> Optional[BusinessRecord]:
        """Navigate directly to a listing URL and extract details."""
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3000)

        return self._extract_detail(page, keyword, url)

    def _dismiss_consent(self, page):
        """Dismiss Google consent/cookie dialog if present."""
        try:
            selectors = [
                'button:has-text("Accept all")',
                'button:has-text("Accept")',
                'button:has-text("Reject all")',
                '[aria-label="Accept all"]',
                'form[action*="consent"] button',
            ]
            for selector in selectors:
                btn = page.locator(selector).first
                if btn.is_visible(timeout=2000):
                    btn.click()
                    page.wait_for_timeout(1000)
                    return
        except Exception:
            pass

    def _wait_for_results(self, page):
        """Wait for the results feed to appear."""
        selectors = [
            'div[role="feed"]',
            'div[role="main"] div[role="article"]',
            'div.Nv2PK',
        ]
        for selector in selectors:
            try:
                page.wait_for_selector(selector, timeout=10000)
                return
            except Exception:
                continue

    def _is_end_of_results(self, page) -> bool:
        """Check if we've reached the end of results."""
        try:
            end = page.locator('p.fontBodyMedium span.HlvSq').first
            if end.is_visible(timeout=1000):
                return True
        except Exception:
            pass

        try:
            end = page.locator('p.fontBodyMedium:has-text("end of results")')
            if end.is_visible(timeout=500):
                return True
        except Exception:
            pass

        try:
            end = page.locator('span:has-text("You\'ve reached the end")')
            if end.is_visible(timeout=500):
                return True
        except Exception:
            pass

        return False

    def _extract_detail(self, page, keyword: str,
                        source_url: str = "") -> Optional[BusinessRecord]:
        """Extract business details from the currently loaded detail page."""
        import sys

        record = BusinessRecord(
            platform="Google Maps",
            extraction_mode="Google Maps Extraction",
            keyword=keyword,
            extracted_at=datetime.now().isoformat(),
            source_url=source_url or page.url,
        )

        # Business name - try multiple approaches
        name_selectors = [
            'h1.DUwDvf',
            'h1.fontHeadlineLarge',
            'h1[data-attrid]',
            'div[role="main"] h1',
            'h1',
        ]
        for sel in name_selectors:
            try:
                el = page.locator(sel).first
                if el.is_visible(timeout=3000):
                    record.business_name = el.inner_text().strip()
                    if record.business_name:
                        break
            except Exception:
                continue

        # Fallback: try getting name from page title
        if not record.business_name:
            try:
                title = page.title()
                if title and " - Google Maps" in title:
                    record.business_name = title.replace(" - Google Maps", "").strip()
            except Exception:
                pass

        if not record.business_name:
            print(f"[DEBUG] Could not extract name from: {source_url}", flush=True)
            return None

        print(f"[DEBUG] Extracted: {record.business_name}", flush=True)

        # Address
        record.address = self._extract_field(page, [
            'button[data-item-id="address"] .fontBodyMedium',
            'button[data-item-id="address"]',
            '[data-tooltip="Copy address"]',
            'div.rogA2c div.Io6YTe',
            'div[data-attrid="kc:/location/location:address"]',
        ])

        # Phone
        record.contact_phone = self._extract_field(page, [
            'button[data-item-id^="phone:"] .fontBodyMedium',
            'button[data-item-id^="phone:"]',
            '[data-tooltip="Copy phone number"]',
            'a[data-item-id^="phone:"]',
        ])

        # Website
        website_text = self._extract_field(page, [
            'a[data-item-id="authority"] .fontBodyMedium',
            'a[data-item-id="authority"]',
            '[data-tooltip="Open website"]',
        ])
        if website_text:
            try:
                link = page.locator('a[data-item-id="authority"]').first
                record.website = link.get_attribute("href") or website_text
            except Exception:
                record.website = website_text

        # Rating
        try:
            for sel in ['div.F7nice span[aria-hidden="true"]', 'span.ceNzKf', 'span[role="img"]']:
                rating_el = page.locator(sel).first
                if rating_el.is_visible(timeout=2000):
                    text = rating_el.inner_text().strip()
                    if text:
                        record.review_stars = float(text.replace(",", "."))
                        break
        except Exception:
            pass

        # Review count
        try:
            for sel in ['div.F7nice span[aria-label*="review"]', 'span[aria-label*="review"]', 'button[aria-label*="review"]']:
                review_el = page.locator(sel).first
                if review_el.is_visible(timeout=2000):
                    text = review_el.get_attribute("aria-label") or review_el.inner_text()
                    nums = re.findall(r'[\d,]+', text or "")
                    if nums:
                        record.review_count = int(nums[0].replace(",", ""))
                        break
        except Exception:
            pass

        return record

    def _extract_field(self, page, selectors: list[str]) -> str:
        """Try multiple selectors to extract a text field."""
        for sel in selectors:
            try:
                el = page.locator(sel).first
                if el.is_visible(timeout=1500):
                    text = el.inner_text().strip()
                    if text:
                        return text
            except Exception:
                continue
        return ""

    def _extract_hours(self, page) -> str:
        """Extract business hours from the detail panel."""
        try:
            hours_btn = page.locator('[data-item-id="oh"] .fontBodyMedium').first
            if hours_btn.is_visible(timeout=2000):
                return hours_btn.inner_text().strip()
        except Exception:
            pass

        try:
            hours_el = page.locator('[aria-label*="hour"]').first
            if hours_el.is_visible(timeout=1500):
                return hours_el.get_attribute("aria-label") or ""
        except Exception:
            pass

        return ""

    def _extract_email_from_site(self, website_url: str) -> str:
        """Visit business website in a separate page and try to find an email."""
        email_page = None
        try:
            email_page = self.browser.new_page()
            email_page.set_default_timeout(15000)

            # Visit homepage
            email_page.goto(website_url, wait_until="domcontentloaded", timeout=15000)
            email_page.wait_for_timeout(2000)

            # Search page content for email
            content = email_page.content()
            emails = re.findall(EMAIL_PATTERN, content)
            if emails:
                valid = [e for e in emails
                         if not e.endswith(('.png', '.jpg', '.gif', '.svg'))]
                if valid:
                    return valid[0]

            # Try /contact and /about pages
            for path in ["/contact", "/about", "/contact-us", "/about-us"]:
                if self._check_stop():
                    break
                try:
                    email_page.goto(
                        website_url.rstrip("/") + path,
                        wait_until="domcontentloaded", timeout=10000,
                    )
                    email_page.wait_for_timeout(1500)
                    content = email_page.content()
                    emails = re.findall(EMAIL_PATTERN, content)
                    valid = [e for e in emails
                             if not e.endswith(('.png', '.jpg', '.gif', '.svg'))]
                    if valid:
                        return valid[0]
                except Exception:
                    continue

        except Exception:
            pass
        finally:
            if email_page:
                try:
                    email_page.context.close()
                except Exception:
                    pass

        return ""
