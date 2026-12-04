"""
keikat.live source scraper — independent Tampere calendar source.

Each gig is one <a class="gig"> card that carries its fields in markup:

    <h3 class="gtitle">JadaJada Improv Show</h3>
    <span class="genre-tag">Rock</span>
    <div class="gmeta">
      <span class="m">Irish Bar O'Connell's</span>   <- venue
      <span class="m">Tänään klo 20.00</span>        <- when
    </div>

Earlier versions flattened the card into a text blob and took the last word
as the venue, which is where "Ilmainen" (a price) and "aukio" (the tail of
"Väinö Linnan aukio") came from on the site's cards. Reading the markup gives
the title, venue and the publisher's own genre tag exactly.
"""
import re
import sys
import datetime
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .common import (
    EXCLUDE_KEYWORDS, HEADERS,
    guess_genre, genre_from_tag, display_venue,
    fetch_with_retries, _looks_like_block_page, log_http_error,
)

KEIKAT_LIVE_URL = "https://keikat.live/kaupunki/tampere"

# "Tänään klo 20.00", "Huomenna klo 15.00" or "5.9. klo 21.00"
_WHEN_RE = re.compile(r"(?:Tänään|Huomenna)\s+klo\s+(\d{1,2})[.:](\d{2})", re.I)
_DATED_RE = re.compile(r"(\d{1,2})\.(\d{1,2})\.\s*klo\s+(\d{1,2})[.:](\d{2})")


def _date_and_time(text, year, today):
    """Parse a card's "when" span into (date, "HH:MM"), or (None, None).

    Only the formats the site actually publishes are accepted: a wrong date
    is worse than a missing card.
    """
    if not text:
        return None, None
    today_match = _WHEN_RE.search(text)
    if today_match:
        hour, minute = int(today_match.group(1)), today_match.group(2)
        day = today + datetime.timedelta(days=1) if "huomenna" in text.lower() else today
        return day, f"{hour:02d}:{minute}"
    dated = _DATED_RE.search(text)
    if dated:
        day, month = int(dated.group(1)), int(dated.group(2))
        try:
            candidate = datetime.date(year, month, day)
        except ValueError:
            return None, None
        if candidate < today - datetime.timedelta(days=3):
            try:
                candidate = datetime.date(year + 1, month, day)
            except ValueError:
                return None, None
        return candidate, f"{int(dated.group(3)):02d}:{dated.group(4)}"
    return None, None


def parse_keikat_live_page(html, year=None):
    year = year or datetime.date.today().year
    today = datetime.date.today()
    soup = BeautifulSoup(html, "html.parser")
    events = []
    seen_urls = set()

    for a in soup.find_all("a", class_="gig"):
        href = a.get("href")
        if not href:
            continue
        full_url = urljoin(KEIKAT_LIVE_URL, href)
        if full_url in seen_urls:
            continue

        title_el = a.find("h3", class_="gtitle")
        title = title_el.get_text(" ", strip=True) if title_el else a.get_text(" ", strip=True)
        if not title:
            continue

        # gmeta holds venue first, then the date/time.
        metas = [m.get_text(" ", strip=True) for m in a.find_all("span", class_="m")]
        venue = metas[0] if metas else ""
        when = metas[1] if len(metas) > 1 else a.get_text(" ", strip=True)

        date_obj, time_str = _date_and_time(when, year, today)
        if not date_obj or not time_str:
            continue

        # The publisher's own genre tag is real data; only guess when absent.
        tag_el = a.find(class_="genre-tag")
        genre = genre_from_tag(tag_el.get_text(" ", strip=True) if tag_el else "")
        if not genre:
            genre = guess_genre(title, venue)

        venue = display_venue(venue)
        if not venue:
            print(
                f"[keikat_live] skipping card with no usable venue: title={title!r} href={full_url}",
                file=sys.stderr,
            )
            continue

        if any(kw in f"{title} {venue}".casefold() for kw in EXCLUDE_KEYWORDS):
            continue
        if len(title) > 180:
            continue

        seen_urls.add(full_url)
        events.append({
            "date": date_obj.isoformat(),
            "time": time_str,
            "title": title.strip(),
            "venue": venue,
            "genre": genre,
            "free": 0,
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
