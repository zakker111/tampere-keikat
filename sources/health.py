"""
Per-source health for the nightly scrape.

"Zero events" means three different things: the site blocked us, the parser
broke, or the season simply has nothing scheduled. Recording which sources
normally report is the only way to tell them apart — a source that returned
events yesterday and returns none today is a regression worth failing the job
over, while one that has been silent for months is dead and only needs to be
reported, not to turn the build red every night.

`source_health.json` holds the last result per source and is committed with
data.json, so the state survives between runs.
"""
import datetime
import json

HISTORY_PATH = "source_health.json"

# Sources whose zero is correct outside their season: Tampere's park concerts
# run from May to August, so between September and April there is nothing.
SEASONAL = {"puistokonsertit": (5, 8)}

# A source that reported more recently than this is considered broken when it
# returns nothing now. Older silence is reported as dead rather than failing
# the run, so a permanently blocked source doesn't keep the pipeline red.
REGRESSION_DAYS = 45


def load(path=HISTORY_PATH):
    """Previous per-source results, or {} when there is no history yet."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("sources", {})
    except (OSError, ValueError):
        return {}


def save(history, path=HISTORY_PATH, summary=None, today=None):
    payload = {
        "updated": (today or datetime.date.today()).isoformat(),
        "sources": history,
    }
    if summary is not None:
        # The gate and the page read this run's verdict from here, because a
        # total outage leaves data.json untouched.
        payload["last_run"] = {"date": payload["updated"], **summary}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1, sort_keys=True)


def _in_season(name, today):
    months = SEASONAL.get(name)
    return months is None or months[0] <= today.month <= months[1]


def assess(name, count, history, today):
    """Return (state, detail) for one source on this run.

    States: ok, off-season, regression, dead, untracked.
    """
    entry = history.get(name) or {}
    last_date = entry.get("last_nonzero")
    last_count = entry.get("last_nonzero_count", 0)
    if count:
        return "ok", f"{count} events"
    if not _in_season(name, today):
        return "off-season", "outside its season"
    if not last_date:
        return "untracked", "no events and no recorded history"
    age = (today - datetime.date.fromisoformat(last_date)).days
    last = f"{last_count} events on {last_date}"
    if age <= REGRESSION_DAYS:
        return "regression", f"last returned {last}, {age} day(s) ago"
    return "dead", f"no events since {last}"


def record(history, counts, today):
    """Fold this run's counts into the history (in place) and return it."""
    for name, count in counts.items():
        entry = history.setdefault(name, {})
        entry["last_count"] = count
        if count:
            entry["last_nonzero"] = today.isoformat()
            entry["last_nonzero_count"] = count
    return history


def record_and_assess(counts, today=None, path=HISTORY_PATH):
    """Assess against the previous history, then record this run."""
    today = today or datetime.date.today()
    history = load(path)
    states = {name: assess(name, count, history, today) for name, count in counts.items()}
    save(record(history, counts, today), path, summarise(states, counts), today)
    return states


def last_run(path=HISTORY_PATH):
    """This run's verdict as written by record_and_assess, or {}."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("last_run") or {}
    except (OSError, ValueError):
        return {}


def summarise(states, counts):
    """The block that goes into data.json and onto the page."""
    problems = [
        {"source": name, "count": counts[name], "state": state, "detail": detail}
        for name, (state, detail) in sorted(states.items())
        if state != "ok"
    ]
    return {
        "reporting": sum(1 for state, _ in states.values() if state == "ok"),
        "total": len(states),
        "problems": problems,
    }
