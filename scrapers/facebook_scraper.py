"""Facebook scraper via Google dorking."""

import re
from datetime import datetime
from typing import Generator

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

    def _get_detail_url(self, href: str) -> str:
        """Navigate to the Facebook about page for business info."""
        url = href.split("?")[0].split("#")[0].rstrip("/")
        for segment in ["/posts/", "/photos/", "/videos/", "/reels/", "/events/"]:
            if segment in url:
                url = url.split(segment)[0]
        return url.rstrip("/") + "/about"
