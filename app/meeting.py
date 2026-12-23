"""
Weekly loss-analysis meeting: the agenda, and the figures it pulls itself.

The agenda mirrors the spreadsheet the meeting used to run from. To add,
rename or reorder a topic, edit AGENDA — but leave an existing `key` alone,
because that is what saved notes are stored under.
"""

from datetime import date, timedelta

from .analysis import fmt_date, fmt_time

# The longest single ticket has its own, looser goal than the everyday target.
LONGEST_TARGET_SECONDS = 600
TOP_LOSSES = 3

CHECKS = ("✅", "❌", "➖")
LIGHTS = ("🟢", "🟡", "🔴")

# marks: the statuses a topic can be given, chosen by hand.
# auto:  which computed block sits above the notes.
AGENDA = [
    {"title": "Week in review", "topics": [
        {"key": "recognition",    "label": "Recognition"},
        {"key": "safety",         "label": "Safety"},
        {"key": "quality",        "label": "Quality", "marks": CHECKS},
        {"key": "net_sales",      "label": "Net Sales"},
        {"key": "ticket_time",    "label": "Ticket Time", "auto": "ticket_time"},
    ]},
    {"title": "Store details", "topics": [
        {"key": "longest_ticket", "label": "Longest Ticket Time",
         "hint": "Target 10 min", "auto": "longest"},
        {"key": "reviews",        "label": "Reviews 3 star and less",
         "hint": "Google and Yelp"},
        {"key": "hours_shifted",  "label": "Average hours shifted"},
        {"key": "overtime",       "label": "Overtime"},
        {"key": "absenteeism",    "label": "Absenteeism"},
        {"key": "promotions",     "label": "Promotions"},
        {"key": "open_defects",   "label": "Open Defects"},
    ]},
    {"title": "Plan", "topics": [
        {"key": "major_plan",     "label": "Major Plan for the Week"},
        {"key": "plan_quality",   "label": "Quality", "marks": LIGHTS},
        {"key": "plan_safety",    "label": "Safety",  "marks": LIGHTS},
    ]},
]

TOPICS = [t for group in AGENDA for t in group["topics"]]


def resolve_week(raw, today=None):
    """
    The Monday of the week to show. Any day in a week selects that week.

    Defaults to last week — the meeting reviews a finished week — and never
    goes past the current one, which has nothing to report on.
    """
    today       = today or date.today()
    this_monday = today - timedelta(days=today.weekday())
    try:
        chosen = date.fromisoformat(raw or "")
    except ValueError:
        return this_monday - timedelta(days=7)
    return min(chosen - timedelta(days=chosen.weekday()), this_monday)


def week_metrics(monday, location, target_seconds, target_pct):
    """Ticket figures for one store's Monday-Sunday week, or None if no data."""
    from .db import get_daily_summary, get_longest_tickets

    span  = (monday.isoformat(), (monday + timedelta(days=6)).isoformat())
    daily = get_daily_summary(*span, location=location,
                              target_seconds=target_seconds)
    if not daily:
        return None

    # Pooled over the week's tickets rather than averaging the daily rates,
    # so a quiet day does not weigh as much as a slammed one.
    total   = sum(d["total"] for d in daily)
    over    = sum(d["over_count"] for d in daily)
    pct     = round((total - over) / total * 100, 1)
    longest = max(d["longest_seconds"] for d in daily)
    past_longest = sum(d["over_count"] for d in get_daily_summary(
        *span, location=location, target_seconds=LONGEST_TARGET_SECONDS))

    losses = [{
        "name":         t["ticket_name"],
        "source":       t["order_source"],
        "items":        t["items"],
        "date":         t["report_date"],
        "day":          fmt_date(date.fromisoformat(t["report_date"])).split(",")[0],
        "duration_fmt": fmt_time(t["duration"]),
        "over_by":      fmt_time(t["duration"] - target_seconds),
    } for t in get_longest_tickets(*span, location=location,
                                   over_seconds=target_seconds,
                                   limit=TOP_LOSSES)]

    return {
        "days":          len(daily),
        "total":         total,
        "on_time":       total - over,
        "over":          over,
        "pct":           pct,
        "met":           pct >= target_pct,
        "losses":        losses,
        "longest_fmt":   fmt_time(longest),
        "longest_met":   longest <= LONGEST_TARGET_SECONDS,
        "past_longest":  past_longest,
    }


def changed_entries(form):
    """
    The topics this submission actually edited, as {key: (mark, note)}.

    The form carries what each field held when the page loaded. Saving only
    the differences means two people filling in different topics at once do
    not wipe out each other's notes.
    """
    def clean(name):
        return form.get(name, "").replace("\r\n", "\n").strip()

    changed = {}
    for topic in TOPICS:
        key  = topic["key"]
        if f"note_{key}" not in form:
            continue
        mark, note = clean(f"mark_{key}"), clean(f"note_{key}")
        if mark not in topic.get("marks", ()):
            mark = ""
        if (mark, note) != (clean(f"was_mark_{key}"), clean(f"was_note_{key}")):
            changed[key] = (mark, note)
    return changed
