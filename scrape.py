#!/usr/bin/env python3
"""
Tampere Keikat — data pipeline orchestrator.

This file no longer contains any site-specific parsing logic itself — each
source lives in its own module under sources/ (kohokohdat.py, meteli.py,
keikat_org.py, puistokonsertit.py, keikat_live.py), all built on the shared
helpers in sources/common.py. This file's only job is to run those five
scrapers (concurrently, since they're independent of each other), merge
and de-duplicate the results, filter out anything stale/invalid, and write
data.json.

Splitting it this way means a bug in one source's parser can't leak into
another's, and adding a 6th source later is just: write sources/newsite.py,
add one line to the `jobs` dict below.
"""
import json
import re
import sys
import time
import datetime
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed

from sources.common import merge_events, normalize_venue, venue_looks_valid, _print_final_events, log_possible_duplicates, sanitize_events, take_status_reason
from sources.kohokohdat import fetch_month
from sources.meteli import fetch_meteli
from sources.puistokonsertit import fetch_puistokonsertit
from sources.keikat_live import fetch_keikat_live
from sources.pakkahuone import fetch_pakkahuone
from sources.tamperefilharmonia import fetch_tampere_filharmonia
from sources.tampere_kirjastot import fetch_tampere_kirjastot
from sources.tampere_talo import fetch_tampere_talo
from sources.vastavirta import fetch_vastavirta
from utils.dedup import deduplicate_events

# Set up logging to file
logging.basicConfig(
    filename='scrape.log',
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)


def _run_source(name, func):
    """Run one independent source and always return a structured result."""
    started = time.monotonic()
    try:
        events = func()
        elapsed = time.monotonic() - started
        # A source can say why it came back empty (off-season, blocked) instead
        # of every empty result being reported as a parse failure.
        status = "OK" if events else (take_status_reason(name) or "NO_EVENTS_OR_PARSE_FAILURE")
        msg = f"[{name}] COMPLETE — {len(events)} events in {elapsed:.1f}s — {status}"
        print(msg, file=sys.stderr)
        logger.info(msg)
        return name, events, status, None
    except Exception as exc:
        elapsed = time.monotonic() - started
        msg = f"[{name}] FAILED after {elapsed:.1f}s: {exc}"
        print(msg, file=sys.stderr)
        logger.error(msg)
        return name, [], "FAILED", f"{name}: {exc}"


def _fetch_kohokohdat_months(months):
    """Fetch the current and next Kohokohdat month concurrently."""
    events = []
    if len(months) == 1:
        year, month = months[0]
        return fetch_month(year, month)

    with ThreadPoolExecutor(max_workers=len(months), thread_name_prefix="kohokohdat") as pool:
        futures = {
            pool.submit(fetch_month, year, month): (year, month)
            for year, month in months
        }
        for future in as_completed(futures):
            year, month = futures[future]
            try:
                month_events = future.result()
                print(f"[kohokohdat {year}-{month:02d}] parsed {len(month_events)} events", file=sys.stderr)
                events.extend(month_events)
            except Exception as exc:
                print(f"[kohokohdat {year}-{month:02d}] FAILED: {exc}", file=sys.stderr)
                raise
    return events


def _keep_stale_meteli(source_events, source_status, today, path="data.json"):
    """Reuse the previous run's meteli events when this run was blocked.

    meteli is refused outright by Cloudflare on some runner IPs — 4 of the last
    10 scrapes got nothing from it — while its events are future-dated and barely
    change day to day (21 of 23 were still valid between two consecutive working
    runs). Publishing a wall that is suddenly 20 gigs short is worse than reusing
    the last good copy, as long as the status says that is what happened.

    Returns the `generated` stamp of the data.json they were copied from (an
    empty string when it had none), or None when nothing was carried over, so
    the wall can tell readers which snapshot they are looking at.
    """
    if source_events.get("meteli") or source_status.get("meteli") != "BLOCKED":
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            previous_data = json.load(fh)
    except (OSError, ValueError):
        return None
    previous = previous_data.get("events", [])

    carried = []
    for row in previous:
        if not isinstance(row, list) or len(row) != 7:
            continue
        date, time_s, title, venue, genre, free, url = row
        if "meteli" not in (url or "") or not date or date < today.isoformat():
            continue
        carried.append({
            "date": date,
            "time": time_s or "",
            "title": title,
            "venue": venue,
            "genre": genre or "other",
            "free": free or 0,
            "url": url,
        })

    if not carried:
        return None
    source_events["meteli"] = carried
    source_status["meteli"] = "STALE_BLOCKED"
    msg = f"[meteli] BLOCKED — kept the {len(carried)} events from the previous data.json"
    print(msg, file=sys.stderr)
    logger.info(msg)
    return previous_data.get("generated") or ""


def _venue_feed_supersedes(events):
    """Drop third-party listings of a session the venue's own feed also has.

    Tampere-talo's feed lists every concert in the house under the venue's own
    Finnish title. tamperefilharmonia and kohokohdat list the same concerts
    under English ones ("Bachista hypermelodiaan" vs "Tampere Philharmonic
    Orchestra: From Bach to Hypermelody"), which no title-based dedupe can
    spot. The building runs up to three halls an evening, so only a
    third-party row starting within two hours of a same-day feed row counts as
    the same session: two of the venue's own gigs a few minutes apart
    (Iskelmä Gaala and Chris Kläfford on the same night) both stay.
    """
    def minutes(value):
        match = re.match(r"^(\d{1,2}):(\d{2})$", value or "")
        return int(match.group(1)) * 60 + int(match.group(2)) if match else None

    feed = {}
    feed_words = {}
    for event in events:
        if event.get("source") != "tampere_talo":
            continue
        key = (event.get("date"), normalize_venue(event.get("venue")))
        feed_words.setdefault(key, set()).update(
            word for word in re.findall(r"[a-z\u00e4\u00f6\u00e5]{6,}", (event.get("title") or "").casefold())
        )
        start = minutes(event.get("time"))
        if start is None:
            continue
        feed.setdefault(key, []).append(start)

    kept = []
    for event in events:
        if event.get("source") != "tampere_talo":
            key = (event.get("date"), normalize_venue(event.get("venue")))
            start = minutes(event.get("time"))
            starts = feed.get(key)
            same_session = start is not None and starts and any(abs(start - s) <= 120 for s in starts)
            if not same_session:
                # kohokohdat's clock for these concerts is the date read as a
                # time ("11.12." -> 11:12), which the two-hour rule can't see.
                words = {
                    word for word in re.findall(r"[a-z\u00e4\u00f6\u00e5]{6,}", (event.get("title") or "").casefold())
                }
                same_session = bool(words & feed_words.get(key, set()))
            if same_session:
                print(
                    f"[venue feed] dropping {event.get('date')} {event.get('time')} "
                    f"{event.get('title')!r} — the venue lists this session itself "
                    f"(url={event.get('url','')})",
                    file=sys.stderr,
                )
                continue
        kept.append(event)
    return kept


def _drop_meteli_duplicates(events):
    """Drop a meteli card when another source already lists the same gig.

    meteli is an aggregator of the venues themselves, so its card for a Klubi
    night ("D1Dani, Koira, Rosluv, Nonexx, Internet Soulja", no start time)
    repeats what Tullikamari's own feed already publishes with the tour name and
    the clock. Only the meteli row is dropped, and only when a word of its
    headline act (the text before the first comma) also appears in another
    card for the same date and venue, so venues meteli alone covers — Paapan
    Kapakka, Bar Kotelo, Ihku, Maanalainen — keep their cards.
    """
    generic = {
        "joulukonsertti", "konsertti", "joulu", "keikka", "klubi", "live",
        "tour", "special", "show", "festival", "festivaali", "ilta",
    }

    others = {}
    for event in events:
        if event.get("source") == "meteli":
            continue
        key = (event.get("date"), normalize_venue(event.get("venue")))
        others.setdefault(key, []).append(event.get("title", "").casefold())

    kept = []
    for event in events:
        if event.get("source") == "meteli":
            act = (event.get("title") or "").split(",")[0].casefold()
            words = {w for w in re.findall(r"[a-z\u00e4\u00f6\u00e5\d]{5,}", act) if w not in generic}
            same_session = others.get((event.get("date"), normalize_venue(event.get("venue"))), [])
            match = next((t for t in same_session if any(w in t for w in words)), None)
            if words and match is not None:
                print(
                    f"[meteli] dropping {event.get('date')} {event.get('title')!r} — "
                    f"another source already lists this gig: {match!r}",
                    file=sys.stderr,
                )
                continue
        kept.append(event)
    return kept


def main():
    started_total = time.monotonic()
    today = datetime.date.today()
    errors = []
    source_status = {}
    source_events = {
        "meteli": [],
        "kohokohdat": [],
        "puistokonsertit": [],
        "keikat_live": [],
        "pakkahuone": [],
        "tampere_filharmonia": [],
        "tampere_kirjastot": [],
        "tampere_talo": [],
        "vastavirta": [],
    }

    months_to_fetch = [(today.year, today.month)]
    nm = today.month + 1
    ny = today.year
    if nm > 12:
        nm = 1
        ny += 1
    months_to_fetch.append((ny, nm))

    print("\n========================================", file=sys.stderr)
    print("SCRAPE START", file=sys.stderr)
    print("========================================", file=sys.stderr)
    logger.info("SCRAPE START")
    print("Running independent sources in parallel.", file=sys.stderr)
    print(f"Date range: {today.isoformat()} -> {(today + datetime.timedelta(days=200)).isoformat()}", file=sys.stderr)

    # These sources are independent. Run them concurrently so a slow/blocked
    # source cannot make the whole scraper wait behind it.
    # keikat.org is parked, not silently broken: a Cloudflare challenge still
    # returns zero events, so it is out of this list (see sources/keikat_org.py).
    jobs = {
        "kohokohdat": lambda: _fetch_kohokohdat_months(months_to_fetch),
        "meteli": fetch_meteli,
        "puistokonsertit": fetch_puistokonsertit,
        "keikat_live": fetch_keikat_live,
        "pakkahuone": fetch_pakkahuone,
        "tampere_filharmonia": fetch_tampere_filharmonia,
        "tampere_kirjastot": fetch_tampere_kirjastot,
        "tampere_talo": fetch_tampere_talo,
        "vastavirta": fetch_vastavirta,
    }

    with ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix="source") as pool:
        futures = {pool.submit(_run_source, name, func): name for name, func in jobs.items()}
        for future in as_completed(futures):
            name = futures[future]
            try:
                result_name, events, status, error = future.result()
            except Exception as exc:
                result_name, events, status, error = name, [], "FAILED", f"{name}: {exc}"
            source_events[result_name] = events
            source_status[result_name] = status
            if error:
                errors.append(error)

    carried_over = {}
    meteli_copy = _keep_stale_meteli(source_events, source_status, today)
    if meteli_copy is not None:
        carried_over["meteli"] = meteli_copy

    kohokohdat_events = source_events["kohokohdat"]
    meteli_events = source_events["meteli"]
    puistokonsertit_events = source_events["puistokonsertit"]
    keikat_live_events = source_events["keikat_live"]
    pakkahuone_events = source_events["pakkahuone"]
    tampere_filharmonia_events = source_events["tampere_filharmonia"]
    tampere_kirjastot_events = source_events["tampere_kirjastot"]
    tampere_talo_events = source_events["tampere_talo"]
    vastavirta_events = source_events["vastavirta"]

    # First source wins when the same gig appears on multiple sites.
    # pakkahuone, tampere_talo, puistokonsertit and tampere_filharmonia go
    # first: all four carry the date/time from the publisher's own structured
    # markup or URL params rather than inferring it from loosely-structured
    # page text, so they're the most trustworthy signal when a gig also shows
    # up elsewhere.
    all_events = merge_events(
        pakkahuone_events,
        tampere_talo_events,
        puistokonsertit_events,
        tampere_filharmonia_events,
        tampere_kirjastot_events,
        meteli_events,
        kohokohdat_events,
        keikat_live_events,
        vastavirta_events,
    )

    all_events = _venue_feed_supersedes(all_events)
    all_events = _drop_meteli_duplicates(all_events)

    if not all_events:
        print("No events parsed from any source — leaving existing data.json untouched.", file=sys.stderr)
        sys.exit(1)

    all_events = sanitize_events(all_events)
    if not all_events:
        print("All events were malformed after sanitization — leaving existing data.json untouched.", file=sys.stderr)
        sys.exit(1)

    # Deduplicate events across all sources before final filtering
    all_events = deduplicate_events(all_events)

    log_possible_duplicates(all_events)

    all_events.sort(key=lambda e: (e["date"], e["time"] or "99:99"))
    raw = [[e["date"], e["time"], e["title"], e["venue"], e.get("genre", "other"), e.get("free", 0), e.get("url", "")] for e in all_events]

    filtered = []
    # Only publish gigs happening today or later — past gigs aren't useful
    # to the site, so they're dropped from the final dataset every run.
    date_window_start = today.isoformat()
    date_window_end = (today + datetime.timedelta(days=200)).isoformat()
    print(f"[date filter] Keeping gigs from {date_window_start} through {date_window_end}", file=sys.stderr)
    for e in raw:
        date, time_s, title, venue, genre, free, url = e
        title_l = (title or "").lower()
        venue_l = (venue or "").lower()
        if not title or not venue:
            continue
        if not venue_looks_valid(venue):
            print(f"[filter] dropping garbled venue: {venue!r} title={title!r} url={url}", file=sys.stderr)
            continue
        if date < date_window_start:
            print(f"[filter] dropping past gig {date}: title={title!r} url={url}", file=sys.stderr)
            continue
        if date > date_window_end:
            print(f"[filter] dropping beyond date window {date}: title={title!r} url={url}", file=sys.stderr)
            continue
        if len(venue) > 60:
            print(f"[filter] dropping because venue too long: {venue!r} title={title!r} url={url}", file=sys.stderr)
            continue
        if title_l == venue_l:
            print(f"[filter] dropping because title equals venue: {title!r}", file=sys.stderr)
            continue
        if re.search(r'\b(home|info|article|artikkeli|kesä|kesällä|dam|articles|events in tampere)\b', title_l, re.IGNORECASE):
            print(f"[filter] dropping heading-like title: {title!r}", file=sys.stderr)
            continue
        filtered.append(e)

    # If every carried-over meteli gig was deduped or filtered away, a note about
    # the last good copy would point at a listing readers can't actually see.
    if carried_over and not any("meteli" in (row[6] or "") for row in filtered):
        carried_over.pop("meteli", None)

    counts = {name: len(source_events[name]) for name in jobs}
    output = {
        "generated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "source_note": "Auto-scraped from 9 sources. Music gigs only — theatre/comedy filtered out.",
        "errors": errors,
        "source_status": source_status,
        "carried_over": carried_over,
        "events": filtered,
    }

    with open("data.json", "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=1)

    total_elapsed = time.monotonic() - started_total
    print("\n========================================", file=sys.stderr)
    print("SCRAPE SUMMARY", file=sys.stderr)
    print("========================================", file=sys.stderr)
    logger.info("SCRAPE SUMMARY")
    summary_lines = []
    for name, count in counts.items():
        line = f"  {name:22} {count:4d}  {source_status.get(name, 'UNKNOWN')}"
        print(line, file=sys.stderr)
        logger.info(line)
        summary_lines.append(line)
    
    lines = [
        f"  Parsed before final filter: {len(all_events):4d}",
        f"  Final events in JSON:       {len(filtered):4d}",
        f"  Sources parsed: {sum(1 for name in jobs if counts[name] > 0)}/{len(jobs)}",
        f"  Total runtime: {total_elapsed:.1f}s",
        "  Output: data.json"
    ]
    for line in lines:
        print(line, file=sys.stderr)
        logger.info(line)
    
    _print_final_events(filtered)
    
    # Write summary to separate log file
    with open('scrape_summary.log', 'w') as f:
        f.write("SCRAPE SUMMARY\n")
        f.write("========================================\n")
        for line in summary_lines:
            f.write(line + "\n")
        for line in lines:
            f.write(line + "\n")


if __name__ == "__main__":
    main()
