"""
keikat.org source scraper — PARKED (known blocked).

Status: parked 2026-12-03. The site answers every request with a Cloudflare
interstitial ("Just a moment..."), so a scrape returns 0 events no matter how
good the parser is. It is deliberately NOT in scrape.py's source list: a source
that runs, returns nothing and logs nothing is indistinguishable from a broken
one, and it was costing a request (and previously a browser render) every run.

Already tried, without success:
  * a structural parser instead of the original search-snippet heuristics;
  * a Playwright fallback using the full Chromium build, a realistic
    Linux/Chrome fingerprint and a wait for the interstitial to clear.
Cloudflare still blocked the CI runner either way.

To unblock: call fetch_keikat_org() by hand from a network Cloudflare does not
challenge (e.g. a residential IP), or get an official feed/calendar from the
site. Then re-add it to scrape.py's jobs dict, verify the columns against real
HTML, and delete this note.

The old _recover_leaked_time workaround in common.py was deleted together with
this parking — nothing else used it. The parser below still came from search
snippets rather than inspected HTML, so treat its output as unverified.
"""
import re
import sys
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .common import (
    EXCLUDE_KEYWORDS, HEADERS,
    guess_genre, split_title_venue, parse_time,
    venue_looks_valid, fetch_with_retries, log_http_error,
)

KEIKAT_ORG_URL = "https://keikat.org/tampere"
PARKED = True  # see the module docstring; not wired into scrape.py
PARKED_REASON = "Cloudflare challenge — parses 0 events"
KEIKAT_DATE_HEAD_RE = re.compile(r"^[a-zäöå]{2}\s+(\d{1,2})\.(\d{1,2})\.(\d{4})", re.IGNORECASE)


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


def fetch_keikat_org(url=KEIKAT_ORG_URL):
    print(f"[keikat.org] PARKED ({PARKED_REASON}) — fetching anyway for a probe", file=sys.stderr)
    events = []
    try:
        resp = fetch_with_retries("GET", url, headers=HEADERS, timeout=20, retries=3, backoff=1)
    except Exception as exc:
        log_http_error("keikat.org", exc)
        return events

    soup = BeautifulSoup(resp.text, "html.parser")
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

    print(f"[keikat.org] parsed {len(deduped)} events", file=sys.stderr)
    return deduped
