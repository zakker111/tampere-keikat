"""
Tullikamari source scraper — the venue's own programme feed.

https://tullikamari.fi/ohjelma/ lists one <article class="event-feed-item"
data-venue="Klubi|Pakkahuone"> per gig:

    <div class="event-feed-item__date"><time><span>La</span>5/12/2026</time></div>
    <div class="event-feed-item__artists">
      <h2 class="event-title">Haahuillen -konserttisalikiertue</h2>  <- optional
      <h2 class="event-artist">Antti Autio<span>19:00</span></h2>
      <h2 class="event-artist">Jumiset Muijat ry<span>20:45</span></h2>
    </div>
    <ul class="event-feed-item__info">
      <li class="event-venue">Klubi</li>
      <li>K18</li>
      <li>Ovet 20:00</li>
      <li>alk. 23,50€</li>
    </ul>
    <a class="event-link" href="...">Lue lisää</a>

The old parser flattened the card with get_text() and took line 2 as the
title, line 4 as the time and line 5 as the venue. That blob has no separator
between an act and its clock, so titles came out as "BÄMÄ22:00Jumiset Muijat
ry" and the venue landed in the time column. Each field is read from its own
element here.

A card with several acts is still one gig: the acts are joined into the title
and the earliest act time is the start, because the headliner plays later.
"""
import datetime
import re
import sys
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .common import HEADERS, fetch_with_retries, guess_genre, log_http_error, parse_time

BASE_URL = "https://tullikamari.fi"
PAKKAHUONE_URL = f"{BASE_URL}/ohjelma/"

# "<span>La</span>5/12/2026" — the weekday is decoration, the digits are the date.
_DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})")

# How the feed spells "you don't need a ticket".
_FREE_HINTS = ("vapaa", "maksuton", "ilmainen")


def parse_feed_date(text):
    """'La5/12/2026' or 'La 5/12/2026' -> '2026-12-05', or None."""
    match = _DATE_RE.search(text or "")
    if not match:
        return None
    day, month, year = (int(part) for part in match.groups())
    try:
        return datetime.date(year, month, day).isoformat()
    except ValueError:
        return None


def _acts(block):
    """[(act name, "HH:MM" or ""), ...] from a card's artist headings.

    The clock lives in a <span> inside the same <h2> as the act's name, which
    is why reading the h2 as text glued the two together. It is pulled out
    (and removed) before the name is read.
    """
    acts = []
    for heading in block.select("h2.event-artist"):
        clock_el = heading.find("span")
        clock = parse_time(clock_el.get_text(" ", strip=True)) if clock_el else ""
        if clock_el:
            clock_el.extract()
        name = re.sub(r"\s+", " ", heading.get_text(" ", strip=True)).strip(" -–,")
        if name:
            acts.append((name, clock))
    return acts


def parse_pakkahuone_page(html):
    """Parse the programme feed into event dicts."""
    soup = BeautifulSoup(html, "html.parser")
    events = []

    for item in soup.find_all("article", class_="event-feed-item"):
        date_el = item.select_one(".event-feed-item__date")
        date = parse_feed_date(date_el.get_text(" ", strip=True) if date_el else "")
        if not date:
            continue

        artists_el = item.select_one(".event-feed-item__artists")
        acts = _acts(artists_el) if artists_el else []
        performers = " & ".join(name for name, _ in acts)

        title_el = item.select_one("h2.event-title")
        show = re.sub(r"\s+", " ", title_el.get_text(" ", strip=True)) if title_el else ""
        if show and performers:
            title = f"{performers}: {show}"
        else:
            title = show or performers
        if not title:
            continue

        # The gig starts with the first act; a headliner's later clock would
        # push the card hours past when people can actually arrive.
        starts = [clock for _, clock in acts if clock]
        time_str = min(starts) if starts else ""

        venue_el = item.select_one(".event-venue")
        venue = (
            item.get("data-venue")
            or (venue_el.get_text(" ", strip=True) if venue_el else "")
            or "Tullikamari"
        ).strip()

        info = [li.get_text(" ", strip=True) for li in item.select(".event-feed-item__info li")]
        info_text = " ".join(info).lower()
        price = next(
            (line for line in info if "€" in line or any(hint in line.lower() for hint in _FREE_HINTS)),
            None,
        )
        free = 1 if any(hint in info_text for hint in _FREE_HINTS) else 0

        link = item.select_one("a.event-link") or item.find("a", href=True)
        url = urljoin(BASE_URL + "/", link["href"]) if link and link.get("href") else ""

        events.append({
            "date": date,
            "time": time_str,
            "title": title,
            "venue": venue,
            "genre": guess_genre(f"{title} {performers}", venue),
            "free": free,
            "url": url,
            "price": price,
            "source": "tullikamari",
            "description": f"{performers} — {show}" if show and performers else title,
        })

    return events


def fetch_pakkahuone(url=PAKKAHUONE_URL):
    """Fetch Tullikamari's programme feed directly; it needs no browser."""
    try:
        resp = fetch_with_retries("GET", url, headers=HEADERS, timeout=20, retries=2, backoff=1)
        events = parse_pakkahuone_page(resp.text)
        if events:
            print(f"[pakkahuone] SOURCE OK — {len(events)} events parsed", file=sys.stderr)
        else:
            print("[pakkahuone] SOURCE OK — page fetched, but 0 events parsed", file=sys.stderr)
        return events
    except Exception as exc:
        log_http_error("pakkahuone", exc)
        return []


if __name__ == "__main__":
    found = fetch_pakkahuone()
    print(f"Found {len(found)} events from Tullikamari")
    for event in found[:5]:
        print(f"  {event['date']} {event['time']} - {event['title']} @ {event['venue']}")
