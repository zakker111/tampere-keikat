"""
keikat.live source scraper — independent Tampere calendar source.

The listing page is structured, so this parser reads the markup directly
instead of guessing from one flattened text blob (the old approach produced
titles like "Aatulove ... Aatulove Tullikamarin" and venues like "Klubi",
and only parsed the handful of gigs whose date was written inline).

Markup (per gig):
    <section class="daygroup">
      <div class="dayhead"><span class="dnum">3.12.</span>
                            <span class="ddow">Tänään</span> ...</div>
      <div class="daylist">
        <a class="gig" href="/keikka/123-slug">
          <h3 class="gtitle">Artist - gig</h3>
          <div class="gmeta">
            <span class="m">Venue Name</span>
            <span class="m">Tänään klo 16.00</span>
            <span class="gprice">Ilmainen</span>
          </div>
          <span class="genre-tag">Rock</span>
        </a>
      </div>
    </section>

The date lives on the day group (dnum = DD.MM., ddow = Tänään/Huomenna or a
weekday abbreviation), the time in the second meta span, the venue in the
first, and genres in .genre-tag elements.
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

# The site's own genre tags, mapped onto the vocabulary the rest of the
# pipeline and the frontend filter use (same values guess_genre returns).
KEIKAT_LIVE_GENRE_MAP = {
    "rock": "rock",
    "metal": "metal",
    "punk": "punk",
    "pop": "pop",
    "hip hop": "hiphop",
    "jazz": "jazz",
    "blues": "jazz",
    "iskelmä": "folk",
    "folk": "folk",
    "reggae": "folk",
    "elektro / dj": "electronic",
    "klassinen": "classical",
    "festari": "festival",
}

DAY_MONTH_RE = re.compile(r"(\d{1,2})\.(\d{1,2})\.")
TIME_RE = re.compile(r"klo\s+(\d{1,2})[.:](\d{2})")

# The site labels each day group with a Finnish weekday abbreviation, which
# tells us which year a bare DD.MM. belongs to (the page can contain both a
# stale past date and a next-year date written the same way).
WEEKDAY_ABBR = {"ma": 0, "ti": 1, "ke": 2, "to": 3, "pe": 4, "la": 5, "su": 6}


def _group_date(group, today, year):
    """Resolve a day group's date.

    "Tänään"/"Huomenna" are authoritative. Otherwise DD.MM. is resolved using
    the group's weekday label, so a stale past date stays in the past (and is
    later dropped by the pipeline's date filter) while a genuine January
    listing read in December still resolves to next year.
    """
    ddow_el = group.select_one(".ddow")
    ddow = ddow_el.get_text(" ", strip=True).casefold() if ddow_el else ""

    if "tänään" in ddow:
        return today
    if "huomenna" in ddow:
        return today + datetime.timedelta(days=1)

    dnum_el = group.select_one(".dnum")
    if not dnum_el:
        return None
    m = DAY_MONTH_RE.search(dnum_el.get_text(" ", strip=True))
    if not m:
        return None
    day, month = int(m.group(1)), int(m.group(2))

    expected_weekday = WEEKDAY_ABBR.get(ddow)
    for candidate_year in (year, year + 1, year - 1):
        try:
            candidate = datetime.date(candidate_year, month, day)
        except ValueError:
            continue
        if expected_weekday is None or candidate.weekday() == expected_weekday:
            return candidate

    # Weekday label didn't match any year (layout change); fall back to the
    # current year so the pipeline's past-date filter can still decide.
    try:
        return datetime.date(year, month, day)
    except ValueError:
        return None


def _meta_spans(anchor):
    """Return (venue_text, time_text) from the gig's meta row.

    The venue and time are the two .m spans; the time one is the one that
    mentions a klo time (or the last .m span when the time is missing).
    """
    texts = [sp.get_text(" ", strip=True) for sp in anchor.select(".gmeta span.m")]
    venue = ""
    time_text = ""
    for t in texts:
        if "klo" in t.casefold():
            time_text = t
        elif not venue:
            venue = t
    return venue, time_text


def _parse_time(time_text):
    m = TIME_RE.search(time_text or "")
    if not m:
        return ""
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        return ""
    return f"{hour:02d}:{minute:02d}"


def _parse_genres(anchor, title, venue):
    tags = [g.get_text(" ", strip=True).casefold() for g in anchor.select(".genre-tag")]
    for tag in tags:
        mapped = KEIKAT_LIVE_GENRE_MAP.get(tag)
        if mapped:
            return mapped
    return guess_genre(title, venue)


def _is_free(anchor):
    price_el = anchor.select_one(".gprice")
    if not price_el:
        return 0
    price = price_el.get_text(" ", strip=True).casefold()
    return 1 if ("ilmainen" in price or "maksuton" in price or price.strip() in ("0", "0€", "0 €")) else 0


def parse_keikat_live_page(html, year=None):
    """Parse the keikat.live Tampere listing into event dicts."""
    today = datetime.date.today()
    year = year or today.year
    soup = BeautifulSoup(html, "html.parser")
    events = []
    seen_urls = set()
    skipped_no_date = 0

    for anchor in soup.find_all("a", class_="gig"):
        href = anchor.get("href")
        if not href:
            continue
        full_url = urljoin(KEIKAT_LIVE_URL, href)
        if full_url in seen_urls:
            continue

        group = anchor.find_parent("section", class_="daygroup")
        date_obj = _group_date(group, today, year) if group else None
        if not date_obj:
            skipped_no_date += 1
            continue

        title_el = anchor.select_one(".gtitle") or anchor.select_one(".pn")
        title = title_el.get_text(" ", strip=True) if title_el else ""
        title = re.sub(r"\s+", " ", title).strip()
        if not title:
            continue

        venue, time_text = _meta_spans(anchor)
        venue = re.sub(r"\s+", " ", venue).strip().rstrip(",")
        venue = re.sub(r",?\s*Tampere$", "", venue, flags=re.IGNORECASE).strip()
        time_str = _parse_time(time_text)

        if not venue_looks_valid(venue):
            continue
        if len(title) > 180 or len(venue) > 80:
            continue
        if any(kw in f"{title} {venue}".casefold() for kw in EXCLUDE_KEYWORDS):
            continue

        seen_urls.add(full_url)
        events.append({
            "date": date_obj.isoformat(),
            "time": time_str,
            "title": title,
            "venue": venue,
            "genre": _parse_genres(anchor, title, venue),
            "free": _is_free(anchor),
            "url": full_url,
        })

    if skipped_no_date:
        print(f"[keikat_live] skipped {skipped_no_date} gigs with no resolvable date", file=sys.stderr)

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
