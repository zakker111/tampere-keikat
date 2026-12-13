"""
Shared utilities used by every source scraper: HTTP/Playwright fetching,
genre guessing, venue whitelist, date/time parsing, dedup logic, and the
known-venue list. Nothing in this file talks to a specific website — that
lives in sources/<name>.py.
"""
import re
import sys
import time
import datetime
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

# Optional cloudscraper
try:
    import cloudscraper
except Exception:
    cloudscraper = None

# Optional Playwright (sync API)
try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_AVAILABLE = True
except Exception:
    PLAYWRIGHT_AVAILABLE = False

# Optional playwright-stealth for better Cloudflare bypass
try:
    from playwright_stealth import stealth_sync
    PLAYWRIGHT_STEALTH_AVAILABLE = True
except Exception:
    PLAYWRIGHT_STEALTH_AVAILABLE = False


# A source that returns 0 events cannot say why through its return value, and
# scrape.py used to report every empty result as "NO_EVENTS_OR_PARSE_FAILURE".
# That made puistokonsertit's six off-season months look like a broken parser.
# A source can leave a one-line reason here and _run_source prefers it.
_STATUS_REASONS = {}


def note_status(name, reason):
    """Record why a source produced no events (overrides the default status)."""
    _STATUS_REASONS[name] = reason


def take_status_reason(name):
    """Pop the recorded reason for a source, if one was set this run."""
    return _STATUS_REASONS.pop(name, None)


# Most specific first. A genre is only assigned when a keyword really
# appears in the title/venue; anything else stays DEFAULT_GENRE. Guessing
# used to fall back to "rock", which is why half the wall claimed to be rock
# even though most sources publish no genre at all.
GENRE_KEYWORDS = {
    "metal":      ["metal", "heavy", "doom", "sludge", "death metal", "black metal"],
    "punk":       ["punk", "hardcore", "crust", "ramopunk"],
    "jazz":       ["jazz", "blues", "swing", "soul"],
    "electronic": ["dj", "disco", "techno", "house", "electro", "vinyyli", "silent disco", "rave", "trance"],
    "hiphop":     ["hip hop", "hiphop", "rap", "trap"],
    "pop":        ["pop", "iskelmä", "karaoke"],
    "folk":       ["folk", "kansanmusiikki", "reggae", "salsa", "latin", "afro", "world", "country"],
    "classical":  ["klassinen", "classical", "sinfonia", "filharmonia", "ooppera", "orkesteri", "kamari", "chamber"],
    "rock":       ["rock", "indie", "garage", "grunge", "alternative", "suomirock", "bändi"],
    "festival":   ["festivaali", "festival"],
}
DEFAULT_GENRE = "other"

# Whole-word patterns: substring matching turned "encore" into metal ("core")
# and "pop up" into hip hop ("pop" was listed under hiphop).
_GENRE_PATTERNS = {
    genre: [re.compile(rf"(?<![a-zåäö]){re.escape(kw)}(?![a-zåäö])") for kw in kws]
    for genre, kws in GENRE_KEYWORDS.items()
}

# Tags as the sources spell them, kept only where the tag says something
# guess_genre() would get wrong: Finnish spellings ("metalli"), tags whose
# word points at another genre ("iskelmä" contains "pop"; "blues" is listed
# under jazz), and tags with no keyword at all ("elektro", "electronic",
# "festari"). "rock", "hip hop", "elektro / dj", "klassinen" and the rest fall
# through to genre_from_tag()'s keyword guess and land on the same genre, so
# they are not listed twice.
TAG_GENRES = {
    "metalli": "metal",
    "blues": "blues",
    "iskelmä": "iskelma", "iskelma": "iskelma", "schlager": "iskelma",
    "elektro": "electronic", "electronic": "electronic",
    "festari": "festival",
}

EXCLUDE_KEYWORDS = [
    "teatterikesä", "telttalab", "näytelmä", "teatteriesitys",
    "komedian superilta", "komiikan festivaali", "komiikka", "stand up", "stand-up", "improvisaatioteatteri",
    "elokuvanäytös", "leffailta", "kirjailijavierailu", "kirjamessu",
    "taidenäyttely", "luento", "urheiluottelu", "jalkapallo-ottelu",
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "fi-FI,fi;q=0.9,en;q=0.8",
}

KNOWN_VENUES = [
    # Park-concert venues print "Tammelantori, Tampere" with no postal code, so
    # the street-address fallback cannot recover them; they have to be listed.
    "Tammelantori",
    "Näsinpuiston laululava", "Niihaman siirtolapuutarha", "Laikunlava",
    "Nekalan siirtolapuutarha", "Haiharan taidekeskus",
    "G Livelab Tampere", "Vastavirta-Klubi", "Vastavirta-klubi", "Paapan Kapakka",
    "Telakka", "Tavara-asema", "Bar Kotelo", "Pethaus", "Ruby & Fellas",
    "John Scott's Ratina", "Tampere-talo", "Tampereen stadion", "Tähti Areena",
    "Liikelaituri", "Kalevan kirkko", "Pub Simon", "O'Connell's Irish Bar",
    "O'Connell's", "Ilona", "Bar Ihku", "Axu Katubaari", "Paja Bar", "Armo",
    "Maanalainen", "Varjobaari", "Moro Sky Bar", "Gastropub Soho",
    "Winebistro 1910", "Ravintola Muusa", "Atmos Taproom",
    "Kulttuuriravintola Railo", "Tallipiha", "Tammelan Stadion",
    "Järvensivunpuisto", "Uittotunneli", "Laikunlava", "Tahmelan Huvila",
    "Pub Kujakolli", "Panimoravintola Plevna", "Saivo Kitchen & Bar",
    "Sisko ja sen Veli", "Mustalahden satama", "Ratinan stadion",
    "Ratinanniemen festivaalipuisto", "Sorsapuisto", "Finlaysonin Palatsi",
    "Väinö Linnan aukio", "Tyrvään Pappila", "Kuudes Linja", "Semifinal",
    "Kulttuuritehdas Korjaamo", "Tavastia-klubi", "Ylöjärven kaupungintalo",
    "Tampereen Messu- ja Urheilukeskus", "Ratinanniemi", "Hakametsän jäähalli",
    "Spiral Tampere", "Sorin Sirkus", "Vooninki", "Hiedanrannan Tehdasaukio",
    "Teatteri Telakka", "TTT-Klubi", "Kulttuuritalo Laikku", "Pyynikki",
]
KNOWN_VENUES_SORTED = sorted(KNOWN_VENUES, key=len, reverse=True)


# ---------------------------------------------------------------------------
# Logging helpers
# ---------------------------------------------------------------------------
def log_http_error(source, exc):
    resp = getattr(exc, "response", None)
    if resp is not None:
        print(f"[{source}] FAILED: {exc} | body: {resp.text[:500]!r}", file=sys.stderr)
    else:
        print(f"[{source}] FAILED: {exc}", file=sys.stderr)


def _looks_like_block_page(html, status_code=None):
    """Return True when a response is clearly a bot/challenge/error shell.

    A blocked page must never be parsed as real events. This is especially
    important for Cloudflare pages such as Meteli/Tampere Events.
    """
    if status_code in (401, 403, 429, 503):
        return True
    if not html:
        return True
    # A challenge shell is a few KB; a real page can carry a marker deep in
    # inlined CSS. The meteli listing is 292 KB and contains "captcha" in a
    # stylesheet 86 KB in, which used to veto every page it rendered.
    sample = html[:20000].lower()
    markers = (
        "just a moment...", "checking your browser", "cf-chl-",
        "challenge-platform", "enable javascript and cookies to continue",
        "attention required! | cloudflare", "access denied",
        "captcha", "invalid host",
    )
    return any(marker in sample for marker in markers)


def _print_event_lines(source, events, limit=None):
    """Print every parsed event so a run is auditable from the console."""
    print(f"[{source}] parsed {len(events)} events", file=sys.stderr)
    shown = events if limit is None else events[:limit]
    for e in shown:
        print(
            f"  ✓ {e.get('date','')} {e.get('time','') or '--:--'} — "
            f"{e.get('title','')} — {e.get('venue','')} — {e.get('url','')}",
            file=sys.stderr,
        )
    if limit is not None and len(events) > limit:
        print(f"  ... {len(events) - limit} more event(s)", file=sys.stderr)


def _print_final_events(events):
    print("\n========================================", file=sys.stderr)
    print("FINAL EVENTS WRITTEN TO data.json", file=sys.stderr)
    print("========================================", file=sys.stderr)
    for e in events:
        print(
            f"{e[0]} {e[1] or '--:--'} — {e[2]} — {e[3]} — {e[6]}",
            file=sys.stderr,
        )


# ---------------------------------------------------------------------------
# Genre / venue helpers
# ---------------------------------------------------------------------------
def guess_genre(title, venue):
    """Keyword-guess a genre, or DEFAULT_GENRE ("other") when unsure.

    Only a real keyword match assigns a genre — no more "everything is rock".
    """
    text = f"{title or ''} {venue or ''}".lower()
    for genre, patterns in _GENRE_PATTERNS.items():
        if any(p.search(text) for p in patterns):
            return genre
    # "KiskoFest", "Punkfest" — a festival suffix that isn't a separate word
    if re.search(r"fest(?!\w)", text):
        return "festival"
    return DEFAULT_GENRE


def genre_from_tag(text):
    """Map a source's own genre tag to our genre key, or "" if unknown.

    Real publisher tags beat guessing: keikat.live tags say "Iskelmä",
    "Hip hop" or "Elektro / DJ" while its card text also carries the venue.
    """
    if not text:
        return ""
    key = re.sub(r"\s+", " ", str(text)).strip().lower()
    if key in TAG_GENRES:
        return TAG_GENRES[key]
    guessed = guess_genre(key, "")
    return "" if guessed == DEFAULT_GENRE else guessed


# A price word is not a place at all. "ilmainen" is the only one the committed
# data has ever contained (67 events across 91 snapshots); the other two are
# how the same sources say it, and puistokonsertit already looks for
# "maksuton" in its page text.
NOT_A_VENUE = {"ilmainen", "maksuton", "vapaa pääsy"}

# A bare district or a lone place noun ("Nekala", "aukio") names an area or a
# kind of place, not a venue. The generic nouns are a closed, tiny class, but
# the district list used to enumerate 22 Tampere neighbourhoods and only
# "nekala" ever appeared in 20k events — so only that and puistokonsertit's
# own "tampere" fallback are listed. "pyynikki" is deliberately absent: it is
# in KNOWN_VENUES, so the parsers can legitimately extract it.
NOT_A_PLACE = {
    "nekala", "tampere",
    "aukio", "katu", "tori", "puisto", "ranta", "asema", "kirkko", "kirjasto", "sali",
}

# Street suffixes are matched without a leading boundary on purpose:
# "Uramonkatu" and "Pirkankatu 2" carry theirs inside the word. katu/kuja/tie
# are the only ones that occur in the 1,961 address parts the data contains.
_STREET_WORD = r"(?:katu|kuja|tie)"
_STREET_SUFFIX = re.compile(rf"{_STREET_WORD}\b", re.I)
_STREET_ONLY = re.compile(rf"^[^,]{{0,40}}{_STREET_WORD}\b\s*\d{{0,4}}\s*[a-z]?$", re.I)
_POSTCODE = re.compile(r"\b\d{5}\b")


def display_venue(venue):
    """Return what a card should show as the venue, or "" if it isn't one.

    Sources hand us prices ("Ilmainen"), districts ("Nekala"), full postal
    addresses ("Pääkirjasto Metso, Pirkankatu 2, 33210 Tampere") and street
    addresses ("Uramonkatu"). A price word or an area is not a venue, and an
    address is where the gig is: it is kept and shown as the card's location
    line ("@ Pellavatehtaankatu 4") rather than dropped.
    """
    if not venue or not isinstance(venue, str):
        return ""
    v = re.sub(r"\s+", " ", venue).strip(" -–:,;")
    if not v:
        return ""

    # "Winebistro1910 viiniravintola ... - international wine bistro ...":
    # the source appends a description after a dash.
    v = re.split(r"\s+[–-]\s+", v)[0].strip(" -–:,")

    # "Pääkirjasto Metso, Pirkankatu 2, 33210 Tampere" -> "Pääkirjasto Metso"
    parts = [p.strip() for p in v.split(",") if p.strip()]
    if len(parts) > 1:
        keep = [parts[0]]
        for part in parts[1:]:
            if _POSTCODE.search(part) or _STREET_SUFFIX.search(part) or part.lower() == "tampere":
                continue
            keep.append(part)
        v = ", ".join(keep).strip(" -–:,")

    low = v.lower().strip(" .")
    if low in NOT_A_VENUE or low in NOT_A_PLACE:
        return ""
    if _STREET_ONLY.match(v):
        # A location line, not a venue name: the card renders it as
        # "@ Pellavatehtaankatu 4". Postcodes and a trailing ", Tampere" are
        # already stripped above.
        return v
    if len(v) > 40:
        v = v[:40].rsplit(" ", 1)[0].strip(" -–:,")
    if len(v) < 2 or v[0].isdigit():
        return ""
    return v


def venue_looks_valid(venue):
    """Rejects garbled or non-venue values (e.g. '00 Tampereen Messu...' from
    a mis-parsed time like '20:00', a price word, a bare district) that
    individual parsers might still let through. A street address passes: it is
    kept as the card's location when no venue name is available. Applied as a
    last line of defense in main()'s post-filter too."""
    return bool(display_venue(venue))


def is_suspicious_heading(text):
    """Return True if text looks like a section/article heading rather than a venue."""
    if not text:
        return True
    text_l = text.lower()
    if re.search(r"\b(kesä|kesällä|home|info|article|artikkeli|kesän|dam|kesäkausi|artikkeleita|videos)\b", text_l, re.IGNORECASE):
        return True
    if len(text.strip()) > 60:
        return True
    return False


def split_title_venue(rest):
    for v in KNOWN_VENUES_SORTED:
        suffix = f"{v}, Tampere"
        if rest.lower().endswith(suffix.lower()):
            return rest[: -len(suffix)].strip(" -–:"), v
    for v in KNOWN_VENUES_SORTED:
        if rest.lower().endswith(v.lower()) and len(rest) > len(v):
            return rest[: -len(v)].strip(" -–:"), v
    m = re.search(r"(?P<venue>[A-ZÅÄÖ0-9][\w .'&\-]*?)\s*,\s*Tampere\s*$", rest)
    if m:
        return rest[:m.start()].strip(" -–:"), m.group("venue").strip()
    return None, None


# ---------------------------------------------------------------------------
# Date / time parsing
# ---------------------------------------------------------------------------
# A Finnish short date like "05.12." or "5.12.2026" — dots as the date
# separator, day and month in plausible ranges so a real clock written with a
# dot ("18.30") is not swallowed. Stripped before time parsing because
# "05.12." also matches a dotted clock pattern and came out as 05:12.
# "5.12.", "5.12.2026" — the trailing dot is what made this unambiguous, so
# it was the only shape stripped at first, and kohokohdat's "to 11.12 klo 19.00"
# (no trailing dot) then parsed as the clock 11:12.
_DATE_TOKEN_RE = re.compile(
    r"\b(?:0?[1-9]|[12]\d|3[01])\.(?:0?[1-9]|1[0-2])\.(?:\d{4})?(?!\d)"
)
# A day.number that ends without a dot: "11.12", "pe 15.12". Same shape as a
# dotted clock ("klo 18.30"), so a month above 12 — every clock's second half
# in that case — already keeps those, and a "klo"/"kello" in front of the
# token marks the remaining ambiguous ones ("klo 9.10") as a clock.
_BARE_DATE_RE = re.compile(
    r"\b(?:0?[1-9]|[12]\d|3[01])\.(?:0?[1-9]|1[0-2])(?![\d.])"
)
_CLOCK_LEAD_RE = re.compile(r"(?:klo|kello)\s*$", re.IGNORECASE)


def _strip_date_tokens(text):
    """Blank every date in `text` so a dotted clock separator can't eat it."""
    text = _DATE_TOKEN_RE.sub(" ", text)

    def _bare(match):
        if _CLOCK_LEAD_RE.search(text[:match.start()]):
            return match.group(0)
        return " "

    return _BARE_DATE_RE.sub(_bare, text)


def parse_time(text):
    if not text:
        return ""
    # Dates first: kohokohdat's cards carry the day as "05.12." or "pe 15.12",
    # and the dotted clock separator below then read the date as the start time
    # (2026-12-05 published as "05:12", 2026-12-11 as "11:12"). A date is never
    # a clock.
    cleaned = _strip_date_tokens(text)
    m = re.search(r"\b([01]?\d|2[0-3])[:.]([0-5]\d)\b", cleaned)
    if m:
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    return ""


def parse_date(text, year_hint):
    if not text:
        return None
    m = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b", text)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
    m = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(?!\d)", text)
    if m:
        d, mo = int(m.group(1)), int(m.group(2))
        return f"{year_hint:04d}-{mo:02d}-{d:02d}"
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


def parse_date_with_year(text):
    """Only matches a date that includes an explicit 4-digit year (e.g.
    'torstai 6.8.2026'). Used for the STICKY section-heading tracker —
    real day headings on kohokohdat include the year; per-event date/time
    stamps like 'pe 7.8.' or 'to 6.8. - la 8.8. 16:00' don't. Treating both
    as equally sticky was the actual bug behind entire months piling onto
    one date: a yearless per-event stamp would overwrite the broader
    section tracker, and for a multi-day range like 'to 6.8. - la 8.8.' only
    the first date got captured and then stuck around for whatever came
    next."""
    if not text:
        return None
    m = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b", text)
    if not m:
        return None
    d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return f"{y:04d}-{mo:02d}-{d:02d}"


# ---------------------------------------------------------------------------
# HTTP / Playwright fetching
# ---------------------------------------------------------------------------
def fetch_with_retries(method, url, *, headers=None, params=None, timeout=20, retries=3, backoff=1, allow_redirects=True, use_scraper=False):
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            if use_scraper and cloudscraper is not None:
                scraper = cloudscraper.create_scraper()
                resp = scraper.get(url, headers=headers or HEADERS, params=params, timeout=timeout, allow_redirects=allow_redirects)
            else:
                resp = requests.request(method, url, headers=headers or HEADERS, params=params, timeout=timeout, allow_redirects=allow_redirects)
            resp.raise_for_status()
            return resp
        except Exception as exc:
            last_exc = exc
            print(f"[fetch] attempt {attempt} for {url} failed: {exc}", file=sys.stderr)
            if attempt < retries:
                time.sleep(backoff * attempt)
            continue
    raise last_exc


# Cloudflare's interstitial runs its own JavaScript for an unpredictable time
# (a few seconds usually, occasionally much longer) and then reloads into the
# real page, so the fetch has to watch it go away instead of sleeping a fixed
# amount and hoping. 45 s is well under the workflow's per-job timeout.
CF_CHALLENGE_TIMEOUT_MS = 45000
CF_CHALLENGE_JS = """() => {
  const title = (document.title || '').toLowerCase();
  return title.includes('just a moment')
      || title.includes('attention required')
      || !!document.querySelector(
           '#challenge-form, #challenge-stage, #cf-challenge-running, .cf-browser-verification');
}"""


def _launch_chromium(p):
    """Launch the full Chromium build rather than the headless shell.

    Playwright's headless=True runs the stripped chromium-headless-shell
    binary, which Cloudflare fingerprints and blocks; channel="chromium"
    runs the same binary as a headed browser on Chrome's new headless mode.
    """
    args = ["--no-sandbox", "--disable-blink-features=AutomationControlled"]
    try:
        return p.chromium.launch(
            channel="chromium", headless=True, args=args,
            ignore_default_args=["--enable-automation"],
        )
    except Exception as exc:
        # channel="chromium" needs Playwright >= 1.49; older versions only
        # ship the headless shell for headless launches.
        print(f"[playwright] full Chromium unavailable ({exc}) — using the headless shell", file=sys.stderr)
        return p.chromium.launch(headless=True, args=args)


def _on_cloudflare_challenge(page):
    try:
        return bool(page.evaluate(CF_CHALLENGE_JS))
    except Exception:
        return False


def _wait_for_interstitial(page, wait_selector, timeout_ms=CF_CHALLENGE_TIMEOUT_MS):
    """Block until the challenge is gone and the expected content has loaded."""
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        try:
            ready = wait_selector is None or page.query_selector(wait_selector) is not None
            if ready and not _on_cloudflare_challenge(page):
                return
        except Exception:
            pass  # the challenge reloads the page, which detaches it mid-poll
        if time.monotonic() >= deadline:
            return
        page.wait_for_timeout(500)


def _render_page(url, timeout, wait_selector=None, settle_ms=0):
    """Load a page in the shared Chromium and wait out any Cloudflare
    interstitial, then return (html, status, title).

    One launch path for every Playwright fetch: the full Chromium build (see
    _launch_chromium), no spoofed user agent, and _wait_for_interstitial to
    watch a challenge go away instead of sleeping a fixed time. The response
    status and document title come back with the HTML so a rejection can say
    what the page actually was instead of guessing from its size.
    """
    if not PLAYWRIGHT_AVAILABLE:
        raise RuntimeError("playwright not available")
    with sync_playwright() as p:
        browser = _launch_chromium(p)
        context = browser.new_context(
            locale="fi-FI",
            timezone_id="Europe/Helsinki",
            viewport={"width": 1366, "height": 768},
            extra_http_headers={"Accept-Language": HEADERS.get("Accept-Language", "fi-FI,fi;q=0.9")},
        )
        try:
            try:
                context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
            except Exception:
                pass
            page = context.new_page()
            if PLAYWRIGHT_STEALTH_AVAILABLE:
                stealth_sync(page)
            response = page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            _wait_for_interstitial(page, wait_selector)
            if settle_ms:
                page.wait_for_timeout(settle_ms)
            status = getattr(response, "status", None)
            try:
                title = page.title()
            except Exception:
                title = None  # the challenge reloads the page, detaching it
            return page.content(), status, title
        finally:
            context.close()
            browser.close()


def _page_description(status, title):
    """HTTP status and document title, for a rejection message."""
    parts = []
    if status is not None:
        parts.append(f"HTTP {status}")
    title = (title or "").strip()
    if title:
        parts.append(f"title {title[:80]!r}")
    return ", ".join(parts)


def _reject_block_page(content, status=None, title=None, min_bytes=1000):
    """Raise when a rendered page is a bot wall or too small to be content.

    Status and title go into the message on purpose: meteli answers with a
    102-byte "Error 403 Forbidden" page, which is a flat deny, and calling that
    an "empty/very small page" hides the actual reason.
    """
    described = _page_description(status, title)
    suffix = f" ({described})" if described else ""
    lowered = content.lower()
    if "just a moment" in lowered or "attention required" in lowered or "cf-chl-" in lowered:
        raise RuntimeError(f"playwright fetch hit a Cloudflare challenge{suffix}")
    if len(content) < min_bytes:
        raise RuntimeError(
            f"playwright fetch returned a {len(content)}-byte page, not usable content{suffix}"
        )


def fetch_with_playwright_content(url, timeout=25000):
    """Render a page for the sources whose plain fetch was blocked (meteli,
    vastavirta) and raise if what came back is still a block page.

    The caller's parser decides what is usable, so this only rejects the
    challenge; the 1.5 s settle keeps their JS-rendered lists on the page.
    """
    content, status, title = _render_page(url, timeout, settle_ms=1500)
    _reject_block_page(content, status, title)
    return content


def fetch_with_playwright_generic(url, timeout=25000, wait_selector=None):
    """Render a page, waiting for wait_selector or for the challenge to clear."""
    content, status, title = _render_page(url, timeout, wait_selector=wait_selector)
    _reject_block_page(content, status, title)
    return content


def fetch_with_playwright_retries(url, attempts=2):
    last_exc = None
    for attempt in range(1, attempts + 1):
        try:
            return fetch_with_playwright_content(url)
        except Exception as exc:
            last_exc = exc
            print(f"[playwright] attempt {attempt}/{attempts} for {url} failed: {exc}", file=sys.stderr)
    raise last_exc


# ---------------------------------------------------------------------------
# Dedup / merge
# ---------------------------------------------------------------------------
VENUE_ALIASES = {
    # Known equivalent venue-name variants seen across different sources,
    # confirmed by testing normalize_venue() against realistic pairs.
    # Deliberately explicit/targeted rather than generic fuzzy matching —
    # a wrong auto-merge here would silently hide a real, distinct gig,
    # which is worse than showing an occasional true duplicate.
    "kulttuuritalotelakka": "telakka",
}


def normalize_text(value):
    """Normalize text only for internal comparisons; never changes JSON output."""
    if not value:
        return ""
    value = value.casefold()
    # Treat Tampere/address suffixes as venue decoration, not identity.
    value = re.sub(r"\s*,\s*\d{5}\s+tampere\s*$", "", value)
    value = re.sub(r"\s*,\s*tampere\s*$", "", value)
    value = re.sub(r"[–—−]", "-", value)
    value = re.sub(r"[^\w]+", "", value, flags=re.UNICODE)
    return value


def normalize_title(title):
    return normalize_text(title)


def normalize_venue(venue):
    v = normalize_text(venue)
    if not v:
        return v
    # Strip a bare trailing "tampere" or "oy" (Finnish company suffix) that
    # survives normalize_text's comma-anchored stripping above — this shows
    # up when a source writes the venue without a comma before the city,
    # e.g. "G Livelab Tampere" vs "G Livelab", or "Tampere-talo Oy" vs
    # "Tampere-talo". Safe within our known-venue universe: nothing in
    # KNOWN_VENUES actually ends in the literal substring "tampere" as
    # part of its real identity (only ever as a trailing city suffix).
    stripped = re.sub(r"(tampere|oy)$", "", v)
    if stripped:
        v = stripped
    return VENUE_ALIASES.get(v, v)


def event_duplicate_key(event):
    """Internal identity: date + normalized title + normalized venue.

    The first event encountered wins, including its URL. This key is never
    written to data.json.
    """
    return (
        event.get("date", ""),
        normalize_title(event.get("title", "")),
        normalize_venue(event.get("venue", "")),
    )


def log_possible_duplicates(events, threshold=0.6):
    """Flags likely-duplicate pairs for a human to check in the logs —
    never removes anything. Exact (date, title, venue) duplicates are
    already handled by merge_events(); this catches the next tier down:
    same date + same canonical venue, but titles that are similar without
    being identical (e.g. one source adds a support-act name the other
    omits). Auto-merging on a fuzzy title match risks silently hiding two
    genuinely different gigs playing the same venue same night, which is
    worse than leaving an occasional real near-duplicate visible on the
    site — so this only ever logs, it doesn't touch the event list."""
    from difflib import SequenceMatcher
    from collections import defaultdict

    by_date_venue = defaultdict(list)
    for e in events:
        key = (e.get("date", ""), normalize_venue(e.get("venue", "")))
        by_date_venue[key].append(e)

    flagged = 0
    for (date, venue), group in by_date_venue.items():
        if len(group) < 2:
            continue
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                t1, t2 = group[i].get("title", ""), group[j].get("title", "")
                n1, n2 = normalize_title(t1), normalize_title(t2)
                if n1 == n2:
                    continue  # exact match — merge_events already handled this
                ratio = SequenceMatcher(None, n1, n2).ratio()
                if ratio >= threshold:
                    flagged += 1
                    print(
                        f"[possible duplicate] {date} @ {group[i].get('venue')} "
                        f"(similarity {ratio:.0%}):\n"
                        f"  1: {t1!r} — {group[i].get('url','')}\n"
                        f"  2: {t2!r} — {group[j].get('url','')}\n"
                        f"  NOT auto-removed — check manually if this is really one gig.",
                        file=sys.stderr,
                    )
    if flagged:
        print(f"[possible duplicates] {flagged} pair(s) flagged for manual review (see above)", file=sys.stderr)
    return flagged


def normalize_genre_string(genre_text):
    """
    Cleans and normalizes genre strings from scrapers.
    Handles cases where text might be corrupted into list-like strings or anagrams.
    Returns a clean lowercase genre string.
    """
    if not genre_text:
        return ""
    
    # Remove whitespace
    genre_text = str(genre_text).strip()
    
    # If it looks like a python list string (e.g., "['r', 'o', 'c', 'k']"), try to recover
    if genre_text.startswith("[") and genre_text.endswith("]"):
        try:
            import ast
            chars = ast.literal_eval(genre_text)
            if isinstance(chars, list):
                # Join characters and lowercase
                word = "".join(str(c) for c in chars).lower().strip()
                return word
        except (ValueError, SyntaxError):
            pass
    
    # Standard cleanup - lowercase
    return genre_text.lower()


def sanitize_events(events):
    """Defensive validation pass: guarantees every event dict downstream has
    all required fields with safe types, so a malformed dict from any one
    source (a bug, an unexpected None, a missing key) can't crash the whole
    pipeline. Found necessary via a chaos test that fed genuinely broken
    data through the real pipeline — a source returning a dict missing the
    'time' key crashed main() with an uncaught KeyError in the sort step
    before this existed, taking down every other source's good data along
    with it. Call this right after merge_events(), before anything does
    direct dict access like e["time"]."""
    sane = []
    dropped = 0
    for e in events:
        if not isinstance(e, dict):
            dropped += 1
            continue
        date = e.get("date")
        title = e.get("title")
        venue = e.get("venue")
        if not date or not isinstance(date, str):
            dropped += 1
            continue
        try:
            datetime.date.fromisoformat(date)
        except (ValueError, TypeError):
            # A string that merely *looks* like YYYY-MM-DD can still be an
            # impossible calendar date (e.g. "2026-13-45") — the date-window
            # filter in scrape.py only does lexicographic string comparison,
            # which such a string can pass despite not being a real date.
            # Found via a chaos test that fed exactly this case through the
            # real pipeline and watched it survive all the way to data.json.
            print(f"[sanitize] dropping event with invalid calendar date {date!r}: title={title!r}", file=sys.stderr)
            dropped += 1
            continue
        if not title or not isinstance(title, str):
            dropped += 1
            continue
        if not venue or not isinstance(venue, str):
            dropped += 1
            continue
        raw_venue = venue
        venue = display_venue(venue)
        if not venue:
            # A price word or a bare district is not a venue name — a card
            # labelled "Ilmainen" is worse than no card.
            print(f"[sanitize] dropping event with no usable venue ({raw_venue!r}): title={title!r}", file=sys.stderr)
            dropped += 1
            continue

        time_str = e.get("time")
        if not isinstance(time_str, str):
            time_str = ""

        # No source should ever produce a title this long — cap rather than
        # drop, so a legitimately verbose title (e.g. a big festival lineup)
        # still shows up, just trimmed instead of breaking card layout.
        if len(title) > 200:
            title = title[:197].rstrip() + "…"

        genre = e.get("genre")
        # Normalize genre string to handle corruption
        if not isinstance(genre, str):
            genre = DEFAULT_GENRE
        else:
            genre = normalize_genre_string(genre)
            if not genre:
                genre = DEFAULT_GENRE

        free = e.get("free", 0)
        if not isinstance(free, int) or free not in (0, 1):
            free = 1 if free else 0

        url = e.get("url")
        if not isinstance(url, str):
            url = ""

        sane.append({
            "date": date, "time": time_str, "title": title, "venue": venue,
            "genre": genre, "free": free, "url": url,
        })
    if dropped:
        print(f"[sanitize] dropped {dropped} malformed event dict(s) before processing", file=sys.stderr)
    return sane


def merge_events(*event_lists):
    """Merge sources in order; first matching event keeps most data,
    but genre is compared across duplicates and the most specific/useful
    genre is selected.
    
    Duplicate decisions are logged so the user can see exactly which URL won.
    When duplicates have different genres, the more specific genre wins
    (classical > folk > jazz > hiphop > electronic > metal > rock > festival).
    """
    seen = {}
    merged = []
    duplicate_count = 0
    for events in event_lists:
        for event in events:
            key = event_duplicate_key(event)
            if not key[0] or not key[1] or not key[2]:
                print(
                    f"[merge] dropping event with missing date/title/venue: "
                    f"date={event.get('date')!r} title={event.get('title')!r} "
                    f"venue={event.get('venue')!r} url={event.get('url','')!r}",
                    file=sys.stderr,
                )
                continue
            if key in seen:
                duplicate_count += 1
                first = seen[key]
                
                # Check if the later event has a different genre
                first_genre = first.get("genre", DEFAULT_GENRE)
                later_genre = event.get("genre", DEFAULT_GENRE)
                
                if first_genre != later_genre:
                    # Prefer more specific genres over generic ones
                    # Priority: classical > folk > jazz > hiphop > metal > electronic > rock > festival
                    genre_priority = {
                        "classical": 1,
                        "folk": 2,
                        "jazz": 3,
                        "hiphop": 4,
                        "metal": 5,
                        "electronic": 6,
                        "rock": 7,
                        "festival": 8,
                        "other": 9,
                    }
                    first_priority = genre_priority.get(first_genre, 9)
                    later_priority = genre_priority.get(later_genre, 9)
                    
                    # Use the genre with lower priority number (more specific)
                    if later_priority < first_priority:
                        print(
                            f"[duplicate] {event.get('date')} — {event.get('title')} — {event.get('venue')}\n"
                            f"  keeping first URL: {first.get('url','')}\n"
                            f"  ignoring later URL: {event.get('url','')}\n"
                            f"  BUT using genre from later source: '{later_genre}' instead of '{first_genre}'",
                            file=sys.stderr,
                        )
                        first["genre"] = later_genre
                    else:
                        print(
                            f"[duplicate] {event.get('date')} — {event.get('title')} — {event.get('venue')}\n"
                            f"  keeping first URL: {first.get('url','')}\n"
                            f"  ignoring later URL: {event.get('url','')}\n"
                            f"  genres differ: keeping '{first_genre}' over '{later_genre}'",
                            file=sys.stderr,
                        )
                else:
                    print(
                        f"[duplicate] {event.get('date')} — {event.get('title')} — {event.get('venue')}\n"
                        f"  keeping first URL: {first.get('url','')}\n"
                        f"  ignoring later URL: {event.get('url','')}",
                        file=sys.stderr,
                    )
                continue
            seen[key] = event
            merged.append(event)
    print(f"[duplicates] removed {duplicate_count} duplicate event(s); first-found URL wins", file=sys.stderr)
    return merged
