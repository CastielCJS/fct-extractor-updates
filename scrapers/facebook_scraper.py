"""Facebook scraper via Google dorking."""

import re
from datetime import datetime
from typing import Generator
from urllib.parse import parse_qs, urlparse

from core.models import BusinessRecord
from scrapers.base_scraper import GoogleSeoScraper


class FacebookScraper(GoogleSeoScraper):
    """Scrapes Facebook pages/profiles via Google dorking."""

    PLATFORM = "Facebook"
    SITE_FILTER = "facebook.com"
    GOOGLE_QUERY = "site:facebook.com {keyword}"

    def _parse_name(self, title: str) -> str:
        name = title.replace(" | Facebook", "").replace(" - Facebook", "").strip()
        return name

    _LOGIN_WALL_MESSAGES = {
        "en": "Facebook is limiting access from this network, so Facebook extraction has stopped.\n"
              "Results collected so far are kept. Please try again later with fewer keywords.",
        "zh": "Facebook 暂时限制了这个网络的访问，Facebook 采集已停止。\n"
              "已采集的结果会保留。请稍后再试，并减少每次的关键词数量。",
        "ms": "Facebook mengehadkan akses dari rangkaian ini, jadi pengekstrakan Facebook telah dihentikan.\n"
              "Hasil yang telah dikumpul disimpan. Sila cuba lagi kemudian dengan kurang kata kunci.",
    }

    def _login_wall_message(self) -> str:
        try:
            from i18n import get_language
            language = get_language()
        except Exception:
            language = "en"
        return self._LOGIN_WALL_MESSAGES.get(language, self._LOGIN_WALL_MESSAGES["en"])

    def _is_login_page(self, url: str) -> bool:
        first = urlparse(url).path.strip("/").split("/")[0]
        return first in ("login", "login.php", "checkpoint")

    def _phone_from_google(self, item: dict) -> str:
        # In groups the number may belong to anyone who commented
        if "/groups/" in item["href"] or not self._get_detail_urls(item["href"]):
            return ""
        return super()._phone_from_google(item)

    # First path segments that don't belong to a business page
    _NON_PAGE_PATHS = {
        "", "photo", "photo.php", "fb-answers", "watch", "reel", "reels", "share", "media",
        "hashtag", "events", "marketplace", "login", "help", "stories",
    }

    def _get_detail_url(self, href: str) -> str:
        urls = self._get_detail_urls(href)
        return urls[0] if urls else ""

    def _get_detail_urls(self, href: str) -> list[str]:
        """Main page first, then /about.

        Logged out, Facebook often answers /about with "This page isn't
        available at the moment", while the main page's intro has the contacts.
        """
        base = "https://www.facebook.com/"
        parsed = urlparse(href)
        parts = [p for p in parsed.path.split("/") if p]
        first = parts[0] if parts else ""
        page_id = ""

        if first in ("profile.php", "permalink.php", "story.php"):
            page_id = parse_qs(parsed.query).get("id", [""])[0]
            if not page_id:
                return []
        elif first == "people" and len(parts) >= 3:
            page_id = parts[2]
        elif first == "pages":
            # /pages/<name>/<id> or /pages/category/<type>/<name>-<id>
            match = re.search(r"(\d+)$", parts[-1])
            if not match:
                return []
            page_id = match.group(1)
        elif first.isdigit():
            page_id = first
        if page_id:
            # facebook.com/<id> alone redirects to the login page
            return [f"{base}profile.php?id={page_id}", f"{base}{page_id}/about"]

        if first == "groups" and len(parts) >= 2:
            return [f"{base}groups/{parts[1]}/about"]
        if first == "p" and len(parts) >= 2:
            # /p/<name>-<id>/about leads to Meta's corporate site
            urls = [f"{base}p/{parts[1]}"]
            match = re.search(r"-(\d+)$", parts[1])
            if match:
                urls.append(f"{base}{match.group(1)}/about")
            return urls
        if first in self._NON_PAGE_PATHS:
            return []
        return [f"{base}{first}", f"{base}{first}/about"]
