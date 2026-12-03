"""
keikat.live source scraper — independent Tampere calendar source.

The listing is structured, so this reads the markup directly instead of
guessing from one flattened text blob (which produced titles like
"Aatulove ... Aatulove Tullikamarin" and venues like "Klubi", and only found
the gigs whose date happened to be written inline).

    <section class="daygroup">
      <div class="dayhead"><span class="dnum">3.12.</span>
                            <span class="ddow">Tänään</span></div>
      <div class="daylist">
        <a class="gig" href="/keikka/123-slug">
          <h3 class="gtitle">Artist — gig</h3>
          <div class="gmeta">
            <span class="m">Venue Name</span>        <!-- venue -->
            <span class="m">Tänään klo 16.00</span>  <!-- time -->
            <span class="gprice">Ilmainen</span>
          </div>
          <span class="genre-tag">Rock</span>
        </a>
"""
import re
import sys
import datetime
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .common import (
    EXCLUDE_KEYWORDS, HEADERS,
    guess_genre, venue_looks_valid, fetch_with_retries,
    _looks_like_block_page, log_http_error,
)

KEIKAT_LIVE_URL = "https://keikat.live/kaupunki/tampere"

# The site's genre tags, mapped onto the keys the frontend filter uses.
# A tag that isn't listed here falls back to guess_genre() on title + venue.
KEIKAT_LIVE_GENRE_MAP = {
    "rock": "rock",
    "metal": "metal",
    "punk": "punk",
    "pop": "pop",
    "hip hop": "hiphop",
    "jazz": "jazz",
    "blues": "blues",
    "iskelmä": "pop",
    "folk": "folk",
    "elektro / dj": "electronic",
    "klassinen": "classical",
}

DAY_MONTH_RE = re.compile(r"(\d{1,2})\.(\d{1,2})\.")
TIME_RE = re.compile(r"klo\s+(\d{1,2})[.:](\d{2})")

# Day groups carry a Finnish weekday label, which is what tells us whether a
# bare DD.MM. means this year or next (the page lists both near-term days and
# far-future dates).
WEEKDAY_ABBR = {"ma": 0, "ti": 1, "ke": 2, "to": 3, "pe": 4, "la": 5, "su": 6}


def _group_date(group, today, year):
    """Resolve a day group's date.

    "Tänään"/"Huomenna" win. Otherwise DD.MM. is matched against the group's
    weekday label, which picks the year: a stale past entry stays in the past
    (the pipeline's date filter drops it) while a January listing read in
    December correctly lands in the next year. A group whose label matches
    neither year is skipped rather than given a guessed date.
    """
    ddow_el = group.select_one(".ddow")
    ddow = ddow_el.get_text(" ", strip=True).casefold() if ddow_el else ""
    if "tänään" in ddow:
        return today
    if "huomenna" in ddow:
        return today + datetime.timedelta(days=1)

    dnum_el = group.select_one(".dnum")
    m = DAY_MONTH_RE.search(dnum_el.get_text(" ", strip=True)) if dnum_el else None
    if not m:
        return None
    day, month = int(m.group(1)), int(m.group(2))

    expected_weekday = WEEKDAY_ABBR.get(ddow)
    for candidate_year in (year, year + 1):
        try:
            candidate = datetime.date(candidate_year, month, day)
        except ValueError:
            continue
        if expected_weekday is None or candidate.weekday() == expected_weekday:
            return candidate
    return None


def _parse_time(text):
    m = TIME_RE.search(text or "")
    if not m:
        return ""
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        return ""
    return f"{hour:02d}:{minute:02d}"


def parse_keikat_live_page(html, year=None):
    """Parse the keikat.live Tampere listing into event dicts."""
    today = datetime.date.today()
    soup = BeautifulSoup(html, "html.parser")
    events = []
    seen_urls = set()

    for anchor in soup.find_all("a", class_="gig"):
        href = anchor.get("href")
        group = anchor.find_parent("section", class_="daygroup")
        if not href or not group:
            continue
        full_url = urljoin(KEIKAT_LIVE_URL, href)
        if full_url in seen_urls:
            continue

        date_obj = _group_date(group, today, year or today.year)
        title_el = anchor.select_one(".gtitle")
        meta = anchor.select(".gmeta span.m")
        if not date_obj or not title_el or len(meta) < 2:
            continue

        # Some titles contain literal line breaks inside a text node, which
        # get_text() keeps, so collapse all whitespace rather than just edges.
        title = " ".join(title_el.get_text(" ", strip=True).split())
        venue = re.sub(r",?\s*Tampere$", "", " ".join(meta[0].get_text(" ", strip=True).split()), flags=re.IGNORECASE).strip()
        if not title or not venue_looks_valid(venue):
            continue
        if len(title) > 180 or len(venue) > 80:
            continue
        if any(kw in f"{title} {venue}".casefold() for kw in EXCLUDE_KEYWORDS):
            continue

        tag_el = anchor.select_one(".genre-tag")
        genre = KEIKAT_LIVE_GENRE_MAP.get(tag_el.get_text(strip=True).casefold()) if tag_el else None
        price_el = anchor.select_one(".gprice")

        seen_urls.add(full_url)
        events.append({
            "date": date_obj.isoformat(),
            "time": _parse_time(meta[1].get_text(" ", strip=True)),
            "title": title,
            "venue": venue,
            "genre": genre or guess_genre(title, venue),
            # The listing shows "Ilmainen" for free entry, or a price string.
            "free": 1 if price_el and "ilmainen" in price_el.get_text(" ", strip=True).casefold() else 0,
            "url": full_url,
        })

    return events


def fetch_keikat_live(url=KEIKAT_LIVE_URL):
    """Fetch Keikat.live directly; no Playwright fallback is used."""
    try:
        resp = fetch_with_retries("GET", url, headers=HEADERS, timeout=20, retries=2, backoff=1)
        if _looks_like_block_page(resp.text, getattr(resp, "status_code", None)):
            print("[keikat_live] BLOCKED/challenge page detected — not parsing it", file=sys.stderr)
            return []
        events = parse_keikat_live_page(resp.text, datetime.date.today().year)
        if events:
            print(f"[keikat_live] SOURCE OK — {len(events)} events parsed", file=sys.stderr)
        else:
            print("[keikat_live] SOURCE OK — page fetched, but 0 events parsed", file=sys.stderr)
        return events
    except Exception as exc:
        log_http_error("keikat_live", exc)
        return []
