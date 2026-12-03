"""
keikat.org source scraper.

The site has been behind a Cloudflare challenge since roughly November 2026:
plain requests get an immediate 403 "Just a moment..." page, and so do
cloudscraper and TLS-impersonating clients. Fetching therefore mirrors
meteli.py — try plain requests (cloudscraper when installed), and when that
is blocked or fails, render the page with Playwright instead. Neither path
ever parses a challenge page.

The listings were also redesigned (Tailwind cards) at some point after the
original parser was written, so each card is now read structurally:

    <a href="/artist-venue-123">
      <h3 class="font-semibold …">Artist — gig</h3>
      <div class="text-sm text-muted-foreground mt-1">la 18.7.2026 19:00</div>
      <div class="text-sm text-muted-foreground">Tavara-asema, Tampere</div>
      <span class="text-sm font-medium …">39,50 €</span>
    </a>

If the cards can't be parsed at all, the pre-redesign text walk is still run
as a fallback, so an unexpected layout rollback doesn't silently produce
zero events.
"""
import re
import sys
from datetime import date as _date
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .common import (
    EXCLUDE_KEYWORDS, HEADERS, PLAYWRIGHT_AVAILABLE, cloudscraper,
    guess_genre, split_title_venue, parse_time, _recover_leaked_time,
    venue_looks_valid, fetch_with_retries, fetch_with_playwright_generic,
    _looks_like_block_page, log_http_error,
)

KEIKAT_ORG_URL = "https://keikat.org/tampere"
KEIKAT_DATE_HEAD_RE = re.compile(r"^[a-zäöå]{2}\s+(\d{1,2})\.(\d{1,2})\.(\d{4})", re.IGNORECASE)

# "la 18.7.2026" with an optional " 19:00" time, as printed on each card.
CARD_DATE_RE = re.compile(
    r"\b[a-zäöå]{2}\s+(\d{1,2})\.(\d{1,2})\.(\d{4})(?:\s+(\d{1,2})[:.](\d{2}))?",
    re.IGNORECASE,
)
VENUE_CITY_RE = re.compile(r"^(?P<venue>.+?)\s*,\s*tampere$", re.IGNORECASE)


def _clean(text):
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip(" ,")


# ---------------------------------------------------------------------------
# Current card layout
# ---------------------------------------------------------------------------
def parse_keikat_org_card(anchor):
    """Parse one redesigned listing card, or None if it isn't one."""
    title_el = anchor.find(["h3", "h2"])
    if not title_el:
        return None
    title = _clean(title_el.get_text(" ", strip=True))
    if not title:
        return None

    date_text = ""
    venue_text = ""
    for div in anchor.find_all("div"):
        text = _clean(div.get_text(" ", strip=True))
        if not text or len(text) > 160:
            # The wrapping container holds the whole card; skip it.
            continue
        if not date_text and CARD_DATE_RE.search(text):
            date_text = text
        elif not venue_text and "tampere" in text.casefold():
            venue_text = text

    m = CARD_DATE_RE.search(date_text)
    if not m:
        return None
    day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        iso_date = f"{year:04d}-{month:02d}-{day:02d}"
        _date.fromisoformat(iso_date)
    except ValueError:
        return None

    time_str = ""
    if m.group(4):
        hour, minute = int(m.group(4)), int(m.group(5))
        if hour <= 23 and minute <= 59:
            time_str = f"{hour:02d}:{minute:02d}"

    venue = ""
    city_match = VENUE_CITY_RE.match(venue_text)
    if city_match:
        venue = _clean(city_match.group("venue"))
    elif venue_text:
        venue = _clean(re.sub(r",?\s*tampere$", "", venue_text, flags=re.IGNORECASE))

    free = 0
    for span in anchor.find_all("span"):
        label = _clean(span.get_text(" ", strip=True)).casefold()
        if not label:
            continue
        if "ilmainen" in label or "maksuton" in label or label in ("0 €", "0€", "0"):
            free = 1
        break

    return {
        "date": iso_date,
        "time": time_str,
        "title": title,
        "venue": venue,
        "free": free,
    }


def parse_keikat_org_page(html):
    """Parse every event card on a keikat.org Tampere listing page."""
    soup = BeautifulSoup(html, "html.parser")
    events = []
    seen_urls = set()

    for anchor in soup.find_all("a", href=True):
        href = anchor["href"]
        if not href or href.startswith(("#", "javascript:", "http")):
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


# ---------------------------------------------------------------------------
# Pre-redesign layout (kept as a fallback)
# ---------------------------------------------------------------------------
def parse_keikat_org_anchor_text(text):
    m = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", text)
    if not m:
        return None
    day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    rest = text[m.end():].strip(" ·-")
    time_str = parse_time(rest[:10])
    rest = re.sub(r"^\d{1,2}[:.]\d{2}\s*·?\s*", "", rest)
    rest = re.sub(r"\s*Liput\s*$", "", rest).strip()
    rest = re.sub(r"[\d,\.]+\s*€\s*$", "", rest).strip()
    half = len(rest) // 2
    if half > 3 and rest[:half].strip() == rest[half:].strip():
        rest = rest[:half].strip()
    title, venue = split_title_venue(rest)
    if not title or not venue:
        return None
    return {"date": f"{year:04d}-{month:02d}-{day:02d}", "time": time_str, "title": title, "venue": venue, "free": 0}


def _parse_legacy_layout(html, url=KEIKAT_ORG_URL):
    soup = BeautifulSoup(html, "html.parser")
    events = []
    current_date = None

    for el in soup.find_all(["h1", "h2", "h3", "h4", "p", "a", "li", "div", "td", "tr"]):
        text = el.get_text(" ", strip=True)
        if not text:
            continue

        m = KEIKAT_DATE_HEAD_RE.match(text)
        if m and len(text) < 40:
            current_date = f"{int(m.group(3)):04d}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
            continue

        if el.name != "a":
            continue
        href = el.get("href", "")
        if not href or href.startswith("#") or href.startswith("javascript:"):
            continue

        parsed = parse_keikat_org_anchor_text(text)
        if parsed:
            title, venue, date_str = parsed["title"], parsed["venue"], parsed["date"]
            time_str = parsed.get("time", "")
        elif current_date and 2 < len(text) < 120:
            title, venue = split_title_venue(text)
            if not venue:
                continue
            date_str = current_date
            time_str = ""
        else:
            continue

        title, venue, time_str = _recover_leaked_time(title, venue, time_str)
        if not venue_looks_valid(venue):
            print(f"[keikat.org] dropping unrecoverable venue: {venue!r} title={title!r}", file=sys.stderr)
            continue

        if any(kw in f"{title} {venue}".lower() for kw in EXCLUDE_KEYWORDS):
            continue
        events.append({
            "date": date_str, "time": time_str, "title": title, "venue": venue, "free": 0,
            "genre": guess_genre(title, venue), "url": urljoin(url, href),
        })

    seen = set()
    deduped = []
    for e in events:
        if e["url"] in seen:
            continue
        seen.add(e["url"])
        deduped.append(e)
    return deduped


# ---------------------------------------------------------------------------
# Fetching (Cloudflare-aware)
# ---------------------------------------------------------------------------
def _fetch_http(url=KEIKAT_ORG_URL):
    """Plain fetch, upgraded to cloudscraper when it is installed."""
    try:
        resp = fetch_with_retries(
            "GET", url, headers=HEADERS, timeout=20, retries=3, backoff=1,
            use_scraper=cloudscraper is not None,
        )
    except Exception as exc:
        log_http_error("keikat.org", exc)
        print("[keikat.org] HTTP fetch failed — falling back to Playwright", file=sys.stderr)
        return None

    html = resp.text
    if _looks_like_block_page(html, getattr(resp, "status_code", None)):
        print("[keikat.org] BLOCKED/challenge page from requests/cloudscraper — falling back to Playwright", file=sys.stderr)
        return None
    return html


def _fetch_playwright(url=KEIKAT_ORG_URL):
    """Render the page in a real browser; returns None when that isn't possible."""
    if not PLAYWRIGHT_AVAILABLE:
        print("[keikat.org] Playwright not available — cannot get past the Cloudflare challenge", file=sys.stderr)
        return None
    try:
        html = fetch_with_playwright_generic(url, timeout=45000, wait_selector="h3")
    except Exception as exc:
        log_http_error("keikat.org playwright", exc)
        return None
    if _looks_like_block_page(html):
        print("[keikat.org] BLOCKED/challenge page in Playwright fallback — not parsing it", file=sys.stderr)
        return None
    return html


def fetch_keikat_org(url=KEIKAT_ORG_URL):
    """Fetch and parse the listing, rendering with Playwright when needed.

    A 200 response is not proof of a usable page: keikat.org serves a JS
    shell (~15 KB, no event cards) to clients that don't execute JavaScript,
    so the card parse — not just the challenge check — decides whether the
    HTTP result is good enough. Whenever the plain fetch yields no events
    (blocked, JS shell, or layout change) the page is rendered instead.
    """
    html = _fetch_http(url)
    events = parse_keikat_org_page(html) if html else []
    if events:
        print(f"[keikat.org] parsed {len(events)} events (via requests/cloudscraper)", file=sys.stderr)
        return events

    if html:
        print("[keikat.org] page fetched but no event cards (JS shell?) — rendering with Playwright", file=sys.stderr)

    rendered = _fetch_playwright(url)
    if rendered:
        events = parse_keikat_org_page(rendered)
        if events:
            print(f"[keikat.org] parsed {len(events)} events (via playwright)", file=sys.stderr)
            return events
        html = rendered

    if html:
        print("[keikat.org] no cards matched the current layout — trying the pre-redesign parser", file=sys.stderr)
        events = _parse_legacy_layout(html, url)
        print(f"[keikat.org] parsed {len(events)} events via legacy layout", file=sys.stderr)
        return events

    return []
