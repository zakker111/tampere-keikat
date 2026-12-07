"""
meteli.net source scraper.

Highest-confidence source of the five — its parser was checked against real
listings before shipping. Two things have to be understood before touching it.

**Transport.** meteli.net is behind a Cloudflare *managed challenge*, bound to
the caller's IP rather than to the request: from a datacenter address every
path answers 403 (a 103-byte plain page for `requests`, "Just a moment..." for
anything with a browser UA) — robots.txt and /wp-json included — and a headless
browser on the same address is not guaranteed to get through either. That is
why the plain attempts all fail on CI some days and succeed on others.
`https://r.jina.ai/` renders the page in a real browser on its own network and
returns the rendered HTML (`X-Return-Format: html`), which is the same markup
this parser reads, so a blocked host gets real content instead of nothing. It
is free without a key at 20 requests/minute and a run needs one.

The reader caches its answers per URL, including the challenge page it may have
stored for a page before — which is why `/page/2` used to come back as
`Just a moment...` however often it was retried. `Cache-Control: no-cache`
makes it render the page again instead of replaying that entry.

The reader is only as good as the caller's address, though. From a GitHub
runner it now answers every meteli URL — page one included — with a 1.4 KB
`Just a moment...` 200 whose body *is* the challenge page. `api.microlink.io`
renders the same URLs from its own addresses and does return the document,
checked from a runner on all seven pages of the listing: 292-295 KB, 30 cards
each, `rel="next"` intact. So microlink is the transport that actually feeds a
run, and because a refusal is site-wide, one challenged page sends the rest of
the run straight there instead of spending retries and backoff per page.

Two consequences are handled explicitly. A page no transport can produce does
not end the listing — page two failing used to drop pages 3-7 with it, so it
takes two misses in a row to stop pagination. And a rendered page is ~292 KB
whose inlined stylesheet contains the word "captcha", so the block-page check
only looks at the start of a document.

cloudscraper used to run ahead of both. Every one of its four attempts came
back 403 "Just a moment...", so it only ever spent ~7 s of backoff per page.

**Parsing.** Each card is a structured anchor: weekday and date in their own
column, the act in `<h2>`, and "Venue, Tampere" plus " - alk. 34,90 €" on the
line below. Flattening the card into one string loses the separator, and the
old text parser then glued the venue onto the title for every venue that isn't
in KNOWN_VENUES ("Antti Autio Pakkahuone, Tampere" came out with an empty
title), which is why so few events survived even when the page was readable.
The card is read field by field here, with the old text parser kept as a
fallback for cards that don't match the layout.

**Start times.** The listing card carries the weekday and the date but never a
clock — the start time lives only on the event's own page ("to 10.12.2026
19:00"). Those pages are challenged from a datacenter address exactly like the
listing, so they are read through the reader in text mode, one request per
event, paced to stay under its 20/min limit. A failed lookup leaves the time
empty rather than guessing, and the number of lookups per run is capped at the
size of the listing so a longer month cannot stall the scrape.
"""
import re
import sys
import datetime
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .common import (
    EXCLUDE_KEYWORDS, HEADERS, PLAYWRIGHT_AVAILABLE,
    guess_genre, split_title_venue, fetch_with_retries,
    fetch_with_playwright_retries, _looks_like_block_page,
    log_http_error, _print_event_lines, note_status, parse_time,
)

METELI_BASE = "https://www.meteli.net"
METELI_TAMPERE_URL = "https://www.meteli.net/kaupunki/tampere"
# The reader renders the target URL through a real browser elsewhere.
METELI_READER = "https://r.jina.ai/"
# Second, independent renderer. The reader's answer is all-or-nothing per URL and
# it does sometimes refuse the whole site for hours; microlink keeps its own IPs
# and was still serving page 2 while the reader challenged page 1. Its free tier
# is 5 URLs per day per address, so it is a rescue, not the main transport.
METELI_MICROLINK = "https://api.microlink.io/"
# The Tampere listing is seven pages ("Sivu 2 7:stä"), so a run that cannot read
# any of them directly needs one render per page plus a spare.
METELI_MICROLINK_BUDGET = 8
METELI_LINK_RE = re.compile(
    r"^[A-ZÅÄÖ]{2}\s+(\d{1,2})\.(\d{1,2})\.\s*(?:meteli dummy\s*)?(.+)$",
    re.IGNORECASE,
)
_DATE_ONLY_RE = re.compile(r"^\s*(\d{1,2})\.(\d{1,2})\.\s*$")
_PRICE_RE = re.compile(r"-\s*alk\.\s*([\d,\.\/\-]+)\s*€")
_TICKETS_SUFFIX_RE = re.compile(r"\s*Löydä liput\s*$")
# The event page's own date line, e.g. "to 10.12.2026 19:00".
_EVENT_DATE_LINE_RE = re.compile(
    r"\b(?:ma|ti|ke|to|pe|la|su)\s+(\d{1,2})\.(\d{1,2})\.(20\d{2})",
    re.IGNORECASE,
)
# One request per event page, and the reader allows 20 requests per 60 s
# without a key, so the lookups share a single rate limit: a few in flight at
# once, but never more than one start every METELI_DETAIL_GAP seconds
# (~19/min). That keeps a ~190-event listing at about 10 minutes instead of
# the ~28 a strictly sequential pass took at ~8 s of render latency each.
METELI_DETAIL_GAP = 3.1
METELI_DETAIL_WORKERS = 5
# The whole Tampere listing is ~190 events over 7 pages; this covers it.
METELI_DETAIL_LOOKUPS = 200
# Hard stop for pagination: the listing ends on page 7 today, so a run that
# keeps getting an unreadable page cannot walk off the end of it forever.
METELI_MAX_PAGES = 8

_pace_lock = threading.Lock()
_next_slot = 0.0
_microlink_used = 0
_microlink_lock = threading.Lock()
# The reader refuses the whole site at once — it is the caller's address that is
# challenged, not the path — so one refusal ends reader use for the run.
_reader_refused = False


def _pace():
    """Block until this lookup may start without exceeding the reader's limit."""
    global _next_slot
    with _pace_lock:
        now = time.monotonic()
        if _next_slot > now:
            time.sleep(_next_slot - now)
            now = time.monotonic()
        _next_slot = now + METELI_DETAIL_GAP


def _resolve_date(day, month, year_hint, today):
    """Pick the year for a yearless dd.mm. stamp, or None when it's not a date."""
    try:
        candidate = datetime.date(year_hint, month, day)
    except ValueError:
        return None
    if candidate < today - datetime.timedelta(days=3):
        try:
            candidate = datetime.date(year_hint + 1, month, day)
        except ValueError:
            return None
    return candidate.isoformat()


def parse_meteli_anchor_text(text, year_hint, today):
    """Parse one card from its flattened text (fallback for odd cards)."""
    m = METELI_LINK_RE.match(text.strip())
    if not m:
        return None
    day, month, rest = int(m.group(1)), int(m.group(2)), m.group(3)
    date = _resolve_date(day, month, year_hint, today)
    if not date:
        return None

    rest = _TICKETS_SUFFIX_RE.sub("", rest).strip()
    free = 0
    price_match = _PRICE_RE.search(rest)
    if price_match:
        rest = rest[:price_match.start()].strip()
        if price_match.group(1).strip().rstrip(",0.") == "" or price_match.group(1).strip() == "0":
            free = 1

    title, venue = split_title_venue(rest)
    if not venue or not title:
        return None

    return {"date": date, "time": "", "title": title, "venue": venue, "free": free}


def _card_date_text(anchor):
    """The 'dd.mm.' cell of a card, or ''."""
    for node in anchor.find_all(["div", "span", "time"]):
        text = node.get_text(" ", strip=True)
        if _DATE_ONLY_RE.match(text):
            return text
    return ""


def _card_venue_line(anchor):
    """The 'Venue, Tampere - alk. X €' line of a card, or ''."""
    for node in anchor.find_all("div"):
        text = node.get_text(" ", strip=True)
        lowered = text.lower()
        if "tampere" in lowered and len(text) < 120:
            # The title heading is never the venue line.
            if node.find("h2"):
                continue
            return text
    return ""


def _card_title(anchor):
    heading = anchor.find(["h2", "h3"])
    return heading.get_text(" ", strip=True) if heading else ""


def parse_meteli_card(anchor, year_hint, today):
    """Parse a listing card from its own elements.

    Falls back to the flattened-text parser when the card doesn't carry the
    weekday/date/venue columns, so a layout change degrades instead of zeroing
    the source out.
    """
    date_text = _card_date_text(anchor)
    title = _card_title(anchor)
    venue_line = _card_venue_line(anchor)
    date_match = _DATE_ONLY_RE.match(date_text) if date_text else None

    if date_match and title and venue_line:
        date = _resolve_date(int(date_match.group(1)), int(date_match.group(2)), year_hint, today)
        if date:
            free = 0
            price_match = _PRICE_RE.search(venue_line)
            if price_match and price_match.group(1).strip().rstrip(",0.") == "":
                free = 1
            venue = venue_line[: price_match.start()].strip() if price_match else venue_line
            venue = _TICKETS_SUFFIX_RE.sub("", venue).strip(" -–,")
            # The city page also carries ad cards for other cities' events.
            if venue.lower().endswith(", tampere"):
                venue = venue[: -len(", tampere")].strip(" -–,")
            elif "tampere" not in venue.lower():
                return None
            if not venue:
                return None
            return {"date": date, "time": "", "title": title, "venue": venue, "free": free}

    return parse_meteli_anchor_text(anchor.get_text(" ", strip=True), year_hint, today)


def parse_meteli_page(html, year_hint, today):
    """All cards on one city page, deduped by event URL."""
    soup = BeautifulSoup(html, "html.parser")
    events = []
    seen_urls = set()
    links = []
    for anchor in soup.find_all("a", href=True):
        if "/tapahtuma/" not in anchor["href"]:
            continue
        url = urljoin(METELI_BASE, anchor["href"])
        links.append(url)
        if url in seen_urls:
            continue
        parsed = parse_meteli_card(anchor, year_hint, today)
        if not parsed:
            # Ad cards for other cities have no date column at all; only a card
            # that does carry one is a real parse failure worth reporting.
            if _DATE_ONLY_RE.match(_card_date_text(anchor)):
                print(f"[meteli] unparseable card: {anchor.get_text(' ', strip=True)[:90]!r}", file=sys.stderr)
            continue
        if any(kw in f"{parsed['title']} {parsed['venue']}".lower() for kw in EXCLUDE_KEYWORDS):
            continue
        parsed["genre"] = guess_genre(parsed["title"], parsed["venue"])
        parsed["url"] = url
        parsed["source"] = "meteli"
        seen_urls.add(url)
        events.append(parsed)
    return events, tuple(sorted(set(links)))


def _fetch_via_reader(url):
    """Render a blocked page through the reader and return its HTML.

    `X-Return-Format: html` makes the reader hand back the rendered document
    instead of markdown, so the same parser reads it.
    """
    # A challenge is a normal, transient answer from the reader (it happens even
    # on pages that render fine a moment later), and it comes back as a 200, so
    # fetching alone doesn't retry it — this does.
    global _reader_refused
    if _reader_refused:
        raise RuntimeError("the reader refused an earlier page this run")
    for attempt in range(3):
        resp = fetch_with_retries(
            "GET", f"{METELI_READER}{url}",
            headers={
                "X-Return-Format": "html", "Accept": "text/html",
                # The reader caches a poisoned (challenge) answer per URL; this
                # asks it to render the page again instead of replaying that.
                "Cache-Control": "no-cache",
                "User-Agent": HEADERS["User-Agent"],
            },
            timeout=60, retries=1, backoff=2,
        )
        html = resp.text
        if not _looks_like_block_page(html, getattr(resp, "status_code", None)):
            return html
        if attempt < 2:
            time.sleep(5 * (attempt + 1))
    _reader_refused = True
    raise RuntimeError("reader returned a challenge page")


def _fetch_via_microlink(url):
    """Render a blocked page through microlink and return its HTML.

    `data.html.selector=html` puts the whole document in `data.html`, so the same
    parser reads it. The free tier answers 429 with code ERATE once its daily
    allowance is gone, which is reported like any other blocked transport.
    """
    global _microlink_used
    with _microlink_lock:
        if _microlink_used >= METELI_MICROLINK_BUDGET:
            raise RuntimeError("microlink allowance for this run is used up")
        _microlink_used += 1

    resp = fetch_with_retries(
        "GET", METELI_MICROLINK,
        params={"url": url, "meta": "false", "data.html.selector": "html"},
        headers={"Accept": "application/json", "User-Agent": HEADERS["User-Agent"]},
        timeout=90, retries=1, backoff=2,
    )
    try:
        payload = resp.json()
    except ValueError:
        raise RuntimeError("microlink did not return JSON")
    if payload.get("status") != "success":
        raise RuntimeError(
            f"microlink {payload.get('code', '?')}: {str(payload.get('message', ''))[:100]}"
        )
    html = (payload.get("data") or {}).get("html") or ""
    if isinstance(html, list):
        html = "".join(html)
    if not html or _looks_like_block_page(html, None):
        raise RuntimeError("microlink returned a challenge page")
    return html


def _fetch_event_time(url, date_str):
    """Start time from an event's own page, or '' when it can't be read.

    Only a clock that follows this event's own date is taken, so a description
    mentioning another date's time can't be picked up.
    """
    if not date_str:
        return ""
    _pace()
    try:
        resp = fetch_with_retries(
            "GET", f"{METELI_READER}{url}",
            headers={"X-Return-Format": "text", "Accept": "text/plain", "User-Agent": HEADERS["User-Agent"]},
            timeout=45, retries=1, backoff=2,
        )
    except Exception as exc:
        log_http_error(f"meteli detail {url}", exc)
        return ""
    text = resp.text or ""
    if not text.strip() or _looks_like_block_page(text, getattr(resp, "status_code", None)):
        return ""

    for match in _EVENT_DATE_LINE_RE.finditer(text):
        page_date = f"{int(match.group(3)):04d}-{int(match.group(2)):02d}-{int(match.group(1)):02d}"
        if page_date != date_str:
            continue
        # parse_time skips date tokens, so "10.12.2026 19:00" yields 19:00.
        time_str = parse_time(text[match.end(): match.end() + 40])
        if time_str:
            return time_str
    return ""


def _fetch_meteli_page(url):
    """Page HTML through the first transport that isn't blocked."""
    try:
        resp = fetch_with_retries("GET", url, headers=HEADERS, timeout=20, retries=2, backoff=1)
        html = resp.text
        if not _looks_like_block_page(html, getattr(resp, "status_code", None)):
            return html
        print(f"[meteli] direct fetch of {url} returned a challenge page — trying the reader", file=sys.stderr)
    except Exception as exc:
        log_http_error(f"meteli direct {url}", exc)

    try:
        html = _fetch_via_reader(url)
        print(f"[meteli] reader returned {len(html)} bytes of rendered HTML for {url}", file=sys.stderr)
        return html
    except Exception as exc:
        log_http_error(f"meteli reader {url}", exc)

    try:
        html = _fetch_via_microlink(url)
        print(f"[meteli] microlink returned {len(html)} bytes of rendered HTML for {url}", file=sys.stderr)
        return html
    except Exception as exc:
        log_http_error(f"meteli microlink {url}", exc)

    if PLAYWRIGHT_AVAILABLE:
        html = fetch_with_playwright_retries(url)
        if not _looks_like_block_page(html):
            return html
    raise RuntimeError("every transport was blocked")


def fetch_meteli():
    events = []
    today = datetime.date.today()
    blocked = False
    seen_page_signatures = set()
    page_num = 1
    misses = 0

    while page_num <= METELI_MAX_PAGES:
        url = METELI_TAMPERE_URL if page_num == 1 else f"{METELI_TAMPERE_URL}/page/{page_num}"
        try:
            html = _fetch_meteli_page(url)
        except Exception as exc:
            log_http_error(f"meteli page {page_num}", exc)
            blocked = True
            misses += 1
            # One unreadable page does not end the listing: a page-two hiccup
            # used to drop every later page with it. Two in a row means the
            # remaining transports are gone as well, so stop paying for them.
            if misses >= 2:
                print(
                    f"[meteli] {misses} listing pages in a row could not be read — stopping pagination",
                    file=sys.stderr,
                )
                break
            page_num += 1
            continue

        misses = 0
        page_events, page_signature = parse_meteli_page(html, today.year, today)
        # Stop if the site starts returning the same page repeatedly.
        # This prevents an infinite loop while still allowing the scraper
        # to continue through every real Meteli page.
        if page_signature and page_signature in seen_page_signatures:
            print(
                f"[meteli page {page_num}] same event page returned again — stopping pagination",
                file=sys.stderr,
            )
            break
        if page_signature:
            seen_page_signatures.add(page_signature)

        _print_event_lines(f"meteli page {page_num}", page_events)
        events.extend(page_events)
        if not page_events:
            break
        # The listing's own <link rel="next"> says whether another page exists;
        # without it the next request would only fetch a 404 (which Cloudflare
        # answers with the challenge page, looking like a block).
        if '<link rel="next"' not in html:
            print(f"[meteli page {page_num}] last page of the listing", file=sys.stderr)
            break

        page_num += 1
        time.sleep(1)

    # Start times last, after every listing page is in hand: a burst of event-
    # page renders makes meteli's challenge answer the *next* listing request,
    # which would cut pagination short.
    pending = [ev for ev in events if not ev.get("time")]
    if _reader_refused and pending:
        print(
            "[meteli] start times skipped — the reader is refusing this run's address",
            file=sys.stderr,
        )
        pending = []
    pending = pending[:METELI_DETAIL_LOOKUPS]
    lookups = 0
    timed = 0
    # In batches, so a reader that has stopped answering costs a batch rather
    # than the whole listing: ten failures in a row means it isn't coming back
    # this run, and the remaining rows keep an empty time.
    for start in range(0, len(pending), 10):
        batch = pending[start: start + 10]
        with ThreadPoolExecutor(max_workers=METELI_DETAIL_WORKERS) as pool:
            times = list(pool.map(
                lambda ev: _fetch_event_time(ev.get("url", ""), ev.get("date", "")),
                batch,
            ))
        for ev, time_str in zip(batch, times):
            ev["time"] = time_str
        lookups += len(batch)
        timed += sum(1 for time_str in times if time_str)
        if not any(times):
            print("[meteli] start-time lookups stopped early — the reader blocked them", file=sys.stderr)
            break
    if lookups:
        print(f"[meteli] start times read for {timed} of {lookups} event page(s)", file=sys.stderr)

    if not events:
        # A blocked fetch and a readable-but-empty page are different problems:
        # the orchestrator carries the last good copy over for the first one, so
        # it has to know which of the two this was.
        if blocked:
            note_status("meteli", "BLOCKED")
        else:
            note_status("meteli", "PARSE_FAILURE")
    elif blocked:
        print(f"[meteli] stopped paging early (blocked) — kept {len(events)} events", file=sys.stderr)
    return events


def scrape():
    """Entry point for the orchestrator."""
    return fetch_meteli()
