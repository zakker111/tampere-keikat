"""
keikat.org source scraper.

The site has been behind a Cloudflare challenge since roughly November 2026:
plain requests get an immediate 403 "Just a moment..." page, and so do
cloudscraper and TLS-impersonating clients. It also serves ~15 KB of
JavaScript shell to clients that don't run scripts. The listing is therefore
fetched with requests (cloudscraper when installed) and rendered with
Playwright when that fails — and neither result is parsed unless it contains
real cards, because a 200 response proves nothing on this host.

Cards are Tailwind cards, repeated once for the image grid and once for the
list. Only the list card has an <h3>, so it alone is parsed:

    <a href="/artist-venue-123">
      <h3 class="font-semibold …">Artist — gig</h3>
      <div class="text-sm …">la 18.7.2026 19:00</div>
      <div class="text-sm …">Tavara-asema, Tampere</div>
      <div><span class="text-sm font-medium …">39,50 €</span></div>
    </a>
"""
import re
import sys
from datetime import date
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .common import (
    EXCLUDE_KEYWORDS, HEADERS, PLAYWRIGHT_AVAILABLE, cloudscraper,
    guess_genre, venue_looks_valid, fetch_with_retries,
    fetch_with_playwright_generic, _looks_like_block_page, log_http_error,
)

KEIKAT_ORG_URL = "https://keikat.org/tampere"

# "la 18.7.2026" with an optional " 19:00" time, as printed on each card.
CARD_DATE_RE = re.compile(
    r"\b[a-zäöå]{2}\s+(\d{1,2})\.(\d{1,2})\.(\d{4})(?:\s+(\d{1,2})[:.](\d{2}))?",
    re.IGNORECASE,
)
CITY_RE = re.compile(r"\s*,\s*tampere$", re.IGNORECASE)


def _text(el):
    return " ".join(el.get_text(" ").split()) if el is not None else ""


def parse_keikat_org_card(anchor):
    """Parse one listing card, or None if it isn't one."""
    title_el = anchor.find("h3")
    date_el = title_el.find_next_sibling("div") if title_el else None
    m = CARD_DATE_RE.search(_text(date_el))
    if not m:
        return None

    day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        iso_date = date(year, month, day).isoformat()
    except ValueError:
        return None

    time_str = ""
    if m.group(4):
        hour, minute = int(m.group(4)), int(m.group(5))
        if hour <= 23 and minute <= 59:
            time_str = f"{hour:02d}:{minute:02d}"

    return {
        "date": iso_date,
        "time": time_str,
        "title": _text(title_el),
        "venue": CITY_RE.sub("", _text(date_el.find_next_sibling("div"))),
        "free": int("ilmainen" in _text(anchor.find("span")).casefold()),
    }


def parse_keikat_org_page(html):
    """Parse every event card on a keikat.org Tampere listing page."""
    soup = BeautifulSoup(html, "html.parser")
    events = []
    seen_urls = set()

    for anchor in soup.find_all("a", href=True):
        href = anchor["href"]
        if not href.startswith("/"):
            continue
        parsed = parse_keikat_org_card(anchor)
        if not parsed:
            continue
        full_url = urljoin(KEIKAT_ORG_URL, href)
        if full_url in seen_urls:
            continue
        if not venue_looks_valid(parsed["venue"]):
            continue
        if len(parsed["title"]) > 180:
            continue
        if any(kw in f"{parsed['title']} {parsed['venue']}".casefold() for kw in EXCLUDE_KEYWORDS):
            continue
        seen_urls.add(full_url)
        parsed["genre"] = guess_genre(parsed["title"], parsed["venue"])
        parsed["url"] = full_url
        events.append(parsed)

    return events


def _fetch_http(url):
    """Plain fetch, upgraded to cloudscraper when it is installed."""
    try:
        resp = fetch_with_retries(
            "GET", url, headers=HEADERS, timeout=20, retries=3, backoff=1,
            use_scraper=cloudscraper is not None,
        )
    except Exception as exc:
        log_http_error("keikat.org", exc)
        return None
    if _looks_like_block_page(resp.text, getattr(resp, "status_code", None)):
        print("[keikat.org] Cloudflare challenge on the HTTP fetch", file=sys.stderr)
        return None
    return resp.text


def _fetch_playwright(url):
    """Render the page in a real browser; returns None when that isn't possible."""
    if not PLAYWRIGHT_AVAILABLE:
        print("[keikat.org] Playwright not installed — cannot render the page", file=sys.stderr)
        return None
    try:
        html = fetch_with_playwright_generic(url, timeout=45000, wait_selector="h3")
    except Exception as exc:
        log_http_error("keikat.org playwright", exc)
        return None
    if _looks_like_block_page(html):
        print("[keikat.org] Cloudflare challenge in the Playwright render", file=sys.stderr)
        return None
    return html


def fetch_keikat_org(url=KEIKAT_ORG_URL):
    """Fetch and parse the listing, rendering with Playwright when needed."""
    events = parse_keikat_org_page(_fetch_http(url) or "")
    if events:
        print(f"[keikat.org] parsed {len(events)} events (requests/cloudscraper)", file=sys.stderr)
        return events

    print("[keikat.org] no cards from the HTTP fetch — rendering with Playwright", file=sys.stderr)
    events = parse_keikat_org_page(_fetch_playwright(url) or "")
    print(f"[keikat.org] parsed {len(events)} events (playwright)", file=sys.stderr)
    return events
