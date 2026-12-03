"""
keikat.org source scraper.

The site sits behind a Cloudflare challenge: plain requests, cloudscraper and
TLS-impersonating clients all get a 403 "Just a moment..." page, and so does a
rendered browser — verified from GitHub runners with both the headless shell
and full Chromium on a 45 s wait. It also serves ~15 KB of JavaScript shell to
clients that don't run scripts. So the listing is fetched once with requests
(cloudscraper when installed) and nothing is trusted but the parse: a challenge
page, a shell and an empty page all simply contain no cards.

Cards are Tailwind cards, repeated once for the image grid and once for the
list. Only the list card has an <h3>, and the date and venue are the two divs
after it:

    <a href="/artist-venue-123">
      <h3 class="font-semibold …">Artist — gig</h3>
      <div class="text-sm …">la 18.7.2026 19:00</div>
      <div class="text-sm …">Tavara-asema, Tampere</div>
      <div><span class="text-sm font-medium …">39,50 €</span></div>
    </a>

There is no fallback parser: the pre-redesign layout this site abandoned in
2025 is not coming back, so an unexpected layout shows up as zero events
instead of a second, stale definition of the same page.
"""
import re
import sys
from datetime import date
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .common import (
    EXCLUDE_KEYWORDS, HEADERS, cloudscraper, guess_genre, venue_looks_valid,
    fetch_with_retries, log_http_error,
)

KEIKAT_ORG_URL = "https://keikat.org/tampere"

# "la 18.7.2026" with an optional " 19:00" time, as printed on each card.
CARD_DATE_RE = re.compile(
    r"\b[a-zäöå]{2}\s+(\d{1,2})\.(\d{1,2})\.(\d{4})(?:\s+(\d{1,2})[:.](\d{2}))?",
    re.IGNORECASE,
)


def _text(el):
    return " ".join(el.get_text(" ").split()) if el is not None else ""


def parse_keikat_org_page(html):
    """Parse every event card on a keikat.org Tampere listing page."""
    events = []
    seen_urls = set()

    for anchor in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        href = anchor["href"]
        if not href.startswith("/"):
            continue
        title_el = anchor.find("h3")
        date_el = title_el.find_next_sibling("div") if title_el else None
        m = CARD_DATE_RE.search(_text(date_el))
        if not m:
            continue
        try:
            iso_date = date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
        except ValueError:
            continue
        time_str = ""
        if m.group(4) and int(m.group(4)) <= 23 and int(m.group(5)) <= 59:
            time_str = f"{int(m.group(4)):02d}:{m.group(5)}"

        title = _text(title_el)
        venue = re.sub(r"\s*,\s*tampere$", "", _text(date_el.find_next_sibling("div")), flags=re.IGNORECASE)
        url = urljoin(KEIKAT_ORG_URL, href)
        if (
            url in seen_urls
            or len(title) > 180
            or not venue_looks_valid(venue)
            or any(kw in f"{title} {venue}".casefold() for kw in EXCLUDE_KEYWORDS)
        ):
            continue
        seen_urls.add(url)
        events.append({
            "date": iso_date,
            "time": time_str,
            "title": title,
            "venue": venue,
            "free": int("ilmainen" in _text(anchor.find("span")).casefold()),
            "genre": guess_genre(title, venue),
            "url": url,
        })

    return events


def fetch_keikat_org(url=KEIKAT_ORG_URL):
    """Fetch the listing once and parse it; a challenge page yields no events."""
    try:
        html = fetch_with_retries(
            "GET", url, headers=HEADERS, timeout=20, retries=3, backoff=1,
            use_scraper=cloudscraper is not None,
        ).text
    except Exception as exc:
        log_http_error("keikat.org", exc)
        return []
    events = parse_keikat_org_page(html)
    print(f"[keikat.org] parsed {len(events)} events", file=sys.stderr)
    return events
