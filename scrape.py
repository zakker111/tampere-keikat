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

from sources.common import merge_events, venue_looks_valid, _print_final_events, log_possible_duplicates, sanitize_events
from sources.kohokohdat import fetch_month
from sources.meteli import fetch_meteli
from sources.keikat_org import fetch_keikat_org
from sources.puistokonsertit import fetch_puistokonsertit
from sources.keikat_live import fetch_keikat_live
from sources.tamperefilharmonia import fetch_tampere_filharmonia
from sources.tampere_kirjastot import fetch_tampere_kirjastot
from sources.vastavirta import fetch_vastavirta
from sources import health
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
        status = "OK" if events else "NO_EVENTS_OR_PARSE_FAILURE"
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


def main():
    started_total = time.monotonic()
    today = datetime.date.today()
    errors = []
    source_status = {}
    source_events = {
        "meteli": [],
        "kohokohdat": [],
        "keikat_org": [],
        "puistokonsertit": [],
        "keikat_live": [],
        "tampere_filharmonia": [],
        "tampere_kirjastot": [],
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
    jobs = {
        "kohokohdat": lambda: _fetch_kohokohdat_months(months_to_fetch),
        "meteli": fetch_meteli,
        "keikat_org": fetch_keikat_org,
        "puistokonsertit": fetch_puistokonsertit,
        "keikat_live": fetch_keikat_live,
        "tampere_filharmonia": fetch_tampere_filharmonia,
        "tampere_kirjastot": fetch_tampere_kirjastot,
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

    kohokohdat_events = source_events["kohokohdat"]
    meteli_events = source_events["meteli"]
    keikat_org_events = source_events["keikat_org"]
    puistokonsertit_events = source_events["puistokonsertit"]
    keikat_live_events = source_events["keikat_live"]
    tampere_filharmonia_events = source_events["tampere_filharmonia"]
    tampere_kirjastot_events = source_events["tampere_kirjastot"]
    vastavirta_events = source_events["vastavirta"]

    # First source wins when the same gig appears on multiple sites.
    # puistokonsertit and tampere_filharmonia go first: both have date/time
    # sourced directly (URL params or a verified, consistent page format)
    # rather than inferred from loosely-structured page text, so they're
    # the most trustworthy signal when a gig also shows up elsewhere.
    all_events = merge_events(
        puistokonsertit_events,
        tampere_filharmonia_events,
        tampere_kirjastot_events,
        meteli_events,
        kohokohdat_events,
        keikat_org_events,
        keikat_live_events,
        vastavirta_events,
    )

    # Assessed before the "nothing at all" exit below: a total outage must
    # still record which sources went quiet, and still tell --check-health
    # which ones they were.
    counts = {name: len(source_events[name]) for name in jobs}
    health_summary = health.summarise(health.record_and_assess(counts, today), counts)
    for problem in health_summary["problems"]:
        # GitHub turns these into annotations on the run; elsewhere they are
        # just another stderr line. Only a regression is an error — a source
        # silent for months is reported, not failed night after night.
        level = "error" if problem["state"] == "regression" else "warning"
        print(f"::{level} title={problem['source']}::{problem['detail']}", file=sys.stderr)
        logger.warning("[health] %s — %s (%s)", problem["source"], problem["detail"], problem["state"])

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
    raw = [[e["date"], e["time"], e["title"], e["venue"], e.get("genre", "rock"), e.get("free", 0), e.get("url", "")] for e in all_events]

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

    output = {
        "generated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "source_note": "Auto-scraped from 7 sources. Music gigs only — theatre/comedy filtered out.",
        "errors": errors,
        "source_status": source_status,
        "source_health": health_summary,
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
        f"  Sources reporting: {health_summary['reporting']}/{health_summary['total']}"
        + (
            ""
            if not health_summary["problems"]
            else "  (silent: " + ", ".join(p["source"] for p in health_summary["problems"]) + ")"
        ),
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


def check_health(path="data.json"):
    """Exit non-zero when a source that normally reports has gone silent.

    Runs as its own workflow step after the deploy, so a broken source still
    lets fresh data reach the site while the run itself goes red.
    """
    # Prefer the verdict the scrape just recorded; fall back to data.json for
    # a checkout that predates source_health.json.
    summary = health.last_run()
    if not summary:
        try:
            with open(path, encoding="utf-8") as f:
                summary = json.load(f).get("source_health") or {}
        except (OSError, ValueError) as exc:
            print(f"::error title=source health::cannot read {path}: {exc}", file=sys.stderr)
            return 1

    problems = summary.get("problems", [])
    broken = [p for p in problems if p["state"] == "regression"]
    quiet = [p for p in problems if p["state"] != "regression"]
    for problem in broken:
        print(f"::error title={problem['source']}::{problem['detail']}", file=sys.stderr)
    for problem in quiet:
        print(
            f"::warning title={problem['source']}::{problem['state']} — {problem['detail']}",
            file=sys.stderr,
        )

    print(
        f"source health: {summary.get('reporting')}/{summary.get('total')} reporting, "
        f"{len(broken)} regression(s), {len(quiet)} flagged",
        file=sys.stderr,
    )
    return 1 if broken else 0


if __name__ == "__main__":
    if "--check-health" in sys.argv:
        sys.exit(check_health())
    main()
