"""
Tampere-talo source scraper — the venue's own WordPress event feed.

https://www.tampere-talo.fi/wp-json/wp/v2/events is a WP REST collection, not
a listing page, so a few of its conventions have to be handled explicitly:

* ``date`` is the post's *publish* date, not the event date. The old parser
  read it, which is why every card it produced was dated a couple of days in
  the past (the posts had just been written). The real start time is the
  ``event_datetime`` meta, a Unix timestamp that stores Helsinki wall-clock
  time (an 18:30 concert is ``1808418600`` = 2027-04-22 18:30 UTC), so it is
  read as UTC and used as-is rather than converted to local time.

* Every event exists twice, once in Finnish and once in English ("The 69 Eyes
  – Tour Acustica 2027" / "The 69 Eyes &#8211; Tour Acustica 2027"), which is
  where the dash-variant duplicates came from. ``?lang=fi`` plus a dedupe on
  (date, time, title) keeps one card per performance.

* Posts are ordered by publish date, not by event date, so upcoming events are
  spread over several pages: the first page is not the whole programme. Pages
  are walked until two consecutive pages hold nothing upcoming.

* The collection mixes gigs with the venue's exhibitions, Christmas lunches,
  trade fairs and seminars. Those are filtered out by taxonomy slug (or, for
  the lunches, by title) rather than by guessing from the title, because the
  genre terms are the venue's own classification.

A ticket price is not exposed in the API, so ``price`` stays empty and the card
links to the event page instead.
"""
import datetime
import html
import json
import re
import sys

from .common import (
    EXCLUDE_KEYWORDS, HEADERS, fetch_with_retries, genre_from_tag, guess_genre,
    log_http_error, normalize_title,
)

EVENTS_URL = "https://www.tampere-talo.fi/wp-json/wp/v2/events"
GENRES_URL = "https://www.tampere-talo.fi/wp-json/wp/v2/em_genre"

VENUE = "Tampere-talo"
PER_PAGE = 100
# Upcoming events live on ~5 pages today; the cap only stops a paging bug from
# turning into an endless loop.
MAX_PAGES = 25

_FIELDS = "id,event_datetime,title,link,em_genre"

# Genre taxonomy slugs (they differ per language; both spellings are listed)
# whose events are not gigs: exhibitions, trade fairs, restaurant events,
# seminars and discussion panels.
_NON_GIG_GENRE_SLUGS = {
    "3b", "exhibition",
    "11a", "trade-fairs",
    "7i", "restaurant-event",
    "421", "seminaari", "672", "seminar",
    "661", "keskustelutilaisuus", "687", "discussion-session",
}

# "Joululounas 2026" is a lunch, and the feed files it under the "Joulu" genre
# like the Christmas concerts, so the title is what separates them.
_NON_GIG_TITLE_RE = re.compile(r"lounas|brunssi", re.IGNORECASE)

# A concert tagged both "Klassinen musiikki" and "Rock & Pop" is a rock gig with
# an orchestra, not a symphony, so the more specific genre wins.
_GENRE_PRIORITY = [
    "metal", "hiphop", "jazz", "blues", "folk", "classical",
    "electronic", "rock", "pop", "iskelma", "festival",
]


def parse_event_start(value):
    """``event_datetime`` -> (``YYYY-MM-DD``, ``HH:MM``), or None.

    The stamp holds Helsinki wall-clock time encoded as UTC, so it is read in
    UTC; converting it to Europe/Helsinki would shift every gig by 2-3 hours.
    """
    try:
        stamp = int(value)
    except (TypeError, ValueError):
        return None
    if stamp <= 0:
        return None
    try:
        moment = datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return moment.date().isoformat(), moment.strftime("%H:%M")


def parse_genre(term_ids, names_by_id, title="", venue=VENUE):
    """The event's genre from the venue's own tags, else a keyword guess."""
    names = [names_by_id.get(term_id, "") for term_id in (term_ids or [])]
    found = {genre_from_tag(name) for name in names if name}
    found.discard("")
    for genre in _GENRE_PRIORITY:
        if genre in found:
            return genre
    return guess_genre(title, venue)


def is_non_gig(term_ids, title, slug_by_id):
    """True for exhibitions, fairs, seminars and restaurant events."""
    slugs = {slug_by_id.get(term_id) for term_id in (term_ids or [])}
    if slugs & _NON_GIG_GENRE_SLUGS:
        return True
    return bool(_NON_GIG_TITLE_RE.search(title or ""))


def parse_tampere_talo_events(payload, genre_terms, today=None):
    """Parse one or more pages of the feed into event dicts.

    ``genre_terms`` maps term ids to ``(name, slug)`` so both the genre and the
    non-gig filter can be resolved without a second lookup per event.
    """
    today = today or datetime.date.today().isoformat()
    slug_by_id = {term_id: slug for term_id, (_, slug) in genre_terms.items()}
    name_by_id = {term_id: name for term_id, (name, _) in genre_terms.items()}

    events = []
    seen = set()
    skipped_non_gig = 0
    skipped_excluded = 0
    for raw in payload:
        title = html.unescape(raw.get("title", {}).get("rendered", "")).strip()
        if not title:
            continue
        start = parse_event_start(raw.get("event_datetime"))
        if not start:
            continue
        date, time_str = start
        if date < today:
            continue
        term_ids = raw.get("em_genre") or []
        if is_non_gig(term_ids, title, slug_by_id):
            skipped_non_gig += 1
            continue
        if any(word in title.casefold() for word in EXCLUDE_KEYWORDS):
            skipped_excluded += 1
            continue
        key = (date, time_str, normalize_title(title))
        if key in seen:
            continue
        seen.add(key)

        events.append({
            "date": date,
            "time": time_str,
            "title": title,
            "venue": VENUE,
            "genre": parse_genre(term_ids, name_by_id, title),
            "free": 0,
            "url": raw.get("link", ""),
            "price": None,
            "source": "tampere_talo",
            "description": title,
        })

    if skipped_non_gig:
        print(f"[tampere_talo] dropped {skipped_non_gig} non-gig listings "
              f"(exhibitions, fairs, lunches, seminars)", file=sys.stderr)
    if skipped_excluded:
        print(f"[tampere_talo] dropped {skipped_excluded} excluded listings "
              f"(theatre, comedy, lectures)", file=sys.stderr)
    return events


def _fetch_json(url, params):
    resp = fetch_with_retries("GET", url, headers=HEADERS, params=params, timeout=20, retries=2, backoff=1)
    resp.raise_for_status()
    return json.loads(resp.text)


def fetch_tampere_talo(today=None):
    """Walk the feed's pages and return its upcoming gigs."""
    today = today or datetime.date.today()
    try:
        terms = _fetch_json(GENRES_URL, {"per_page": 100, "_fields": "id,name,slug"})
        genre_terms = {term["id"]: (term.get("name", ""), term.get("slug", "")) for term in terms}
    except Exception as exc:
        log_http_error("tampere_talo", exc)
        return []

    payload = []
    empty_pages = 0
    for page in range(1, MAX_PAGES + 1):
        try:
            batch = _fetch_json(EVENTS_URL, {
                "per_page": PER_PAGE,
                "lang": "fi",
                "_fields": _FIELDS,
                "page": page,
            })
        except Exception as exc:
            # WP answers 400 once past the last page; that is the end of the feed.
            print(f"[tampere_talo] stopped paging at page {page}: {exc}", file=sys.stderr)
            break
        if not isinstance(batch, list):
            break
        payload.extend(batch)

        upcoming = 0
        for raw in batch:
            start = parse_event_start(raw.get("event_datetime"))
            if start and start[0] >= today.isoformat():
                upcoming += 1
        empty_pages = empty_pages + 1 if not upcoming else 0
        if empty_pages >= 2 or len(batch) < PER_PAGE:
            break

    events = parse_tampere_talo_events(payload, genre_terms, today.isoformat() if isinstance(today, datetime.date) else today)
    if events:
        print(f"[tampere_talo] SOURCE OK — {len(events)} upcoming gigs from {len(payload)} feed posts", file=sys.stderr)
    else:
        print(f"[tampere_talo] SOURCE OK — feed fetched, but 0 upcoming gigs parsed", file=sys.stderr)
    return events


if __name__ == "__main__":
    found = fetch_tampere_talo()
    print(f"Found {len(found)} events from Tampere-talo")
    for event in found[:5]:
        print(f"  {event['date']} {event['time']} - {event['title']} @ {event['venue']} [{event['genre']}]")
