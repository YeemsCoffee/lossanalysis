from flask import (
    Blueprint, render_template, request, redirect, url_for, flash, abort
)
from flask_login import login_required, login_user, logout_user, current_user

from .analysis import (
    parse_report, analyze_df, drop_excluded_items,
    fmt_time, fmt_hour,
)
from .meeting import week_start_for
from .security import (
    LOGIN_WINDOW_MINUTES, MAX_FAILED_LOGINS, MIN_PASSWORD_LENGTH,
    safe_next, verify_login,
)
from .db import (
    save_day_tickets, get_tickets_df, get_date_bounds, get_distinct_dates,
    get_daily_summary, get_source_daily_summary, get_hourly_daily_summary,
    get_monthly_summary,
    count_tickets, get_sync_status, get_duration_percentile,
    get_user_by_email, update_last_login,
    create_user, list_users, set_user_active, update_user_location,
    create_reset_token, get_valid_reset_token, mark_token_used,
    update_user_password, bulk_assign_location,
    get_targets, get_setting, set_setting,
    get_excluded_item_keywords, get_excluded_order_sources,
    get_excluded_ticket_summary, get_known_order_sources,
    EXCLUDED_ITEMS_KEY, EXCLUDED_SOURCES_KEY,
    get_meeting_entries, save_meeting_entries,
    record_failed_login, count_failed_logins, clear_failed_logins,
)
import io
import json
import os
from datetime import date, datetime, timedelta

bp = Blueprint("main", __name__)

# Loss Drivers works on individual tickets rather than daily aggregates, so its
# cost scales with the range. These bound it: a recent default window, and a
# ceiling past which the page asks for a narrower range instead of timing out.
DRIVER_DEFAULT_DAYS = int(os.environ.get("DRIVER_DEFAULT_DAYS", "30"))
DRIVER_MAX_TICKETS  = int(os.environ.get("DRIVER_MAX_TICKETS", "50000"))

# The scheduled sync runs every 15 minutes; past this it is worth saying so.
SYNC_STALE_MINUTES = int(os.environ.get("SYNC_STALE_MINUTES", "45"))
SERVICE_HOURS      = (6, 18)     # store hours, when a gap actually means something


def _sync_banner():
    """
    Sync state for the templates, or None when syncing was never set up.

    Only flags staleness during service hours: overnight there is nothing to
    pull and the last sync is legitimately hours old, so warning then would
    train people to ignore the banner.
    """
    status = get_sync_status()
    if not status:
        return None
    minutes = status.get("minutes_ago")
    in_service = SERVICE_HOURS[0] <= datetime.now().hour < SERVICE_HOURS[1]
    status["stale"] = bool(
        status.get("ok") and in_service
        and minutes is not None and minutes > SYNC_STALE_MINUTES
    )
    return status


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("main.index"))

    if request.method == "POST":
        email    = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        remember = bool(request.form.get("remember"))

        # Same answer whether or not the account exists.
        if count_failed_logins(email, LOGIN_WINDOW_MINUTES) >= MAX_FAILED_LOGINS:
            flash(f"Too many failed sign-ins for this email. Wait "
                  f"{LOGIN_WINDOW_MINUTES} minutes, or reset your password.",
                  "error")
            return render_template("login.html"), 429

        user = get_user_by_email(email)
        if verify_login(user, password):
            clear_failed_logins(email)
            login_user(user, remember=remember)
            update_last_login(user.id)
            return redirect(safe_next(request.args.get("next"),
                                      url_for("main.index")))

        record_failed_login(email, LOGIN_WINDOW_MINUTES)
        flash("Invalid email or password.", "error")

    return render_template("login.html")


@bp.route("/logout", methods=["POST"])
@login_required
def logout():
    logout_user()
    return redirect(url_for("main.login"))


@bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if current_user.is_authenticated:
        return redirect(url_for("main.index"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        user  = get_user_by_email(email)
        if user and user.is_active:
            try:
                from .email import send_reset_email
                token     = create_reset_token(user.id)
                reset_url = url_for("main.reset_password", token=token, _external=True)
                send_reset_email(user.email, reset_url, user.name)
            except Exception as e:
                # Log but don't reveal the error to the user
                import logging
                logging.getLogger(__name__).error(f"Reset email failed: {e}")
        # Always show the same message — don't reveal whether the email exists
        flash("If that email is in our system, a reset link is on its way.", "info")
        return redirect(url_for("main.login"))

    return render_template("forgot_password.html")


@bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    if current_user.is_authenticated:
        return redirect(url_for("main.index"))

    token_row = get_valid_reset_token(token)
    if not token_row:
        flash("This reset link is invalid or has expired. Please request a new one.", "error")
        return redirect(url_for("main.forgot_password"))

    if request.method == "POST":
        password = request.form.get("password", "")
        confirm  = request.form.get("confirm", "")

        if len(password) < MIN_PASSWORD_LENGTH:
            flash(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.",
                  "error")
            return render_template("reset_password.html", token=token)
        if password != confirm:
            flash("Passwords don't match.", "error")
            return render_template("reset_password.html", token=token)

        update_user_password(token_row["user_id"], password)
        mark_token_used(token)
        flash("Password updated — please sign in with your new password.", "success")
        return redirect(url_for("main.login"))

    return render_template("reset_password.html", token=token)


# ---------------------------------------------------------------------------
# Upload
# ---------------------------------------------------------------------------

LOCATIONS = ["Gardena", "Koreatown"]


@bp.route("/", methods=["GET"])
@login_required
def index():
    earliest, latest = get_date_bounds()
    user_location = current_user.location if hasattr(current_user, "location") else None
    targets = get_targets()
    return render_template(
        "upload.html",
        has_history=bool(earliest),
        user_location=user_location,
        locations=LOCATIONS,
        target_fmt=fmt_time(targets["target_seconds"]),
        target_pct=targets["target_pct"],
        # This is the page a manager lands on. If syncing has quietly died,
        # here is where they need to learn that uploading is back on them.
        sync=_sync_banner(),
    )


@bp.route("/analyze", methods=["POST"])
@login_required
def analyze():
    if "report" not in request.files:
        flash("No file selected.", "error")
        return redirect(url_for("main.index"))

    f = request.files["report"]
    if not f.filename or not f.filename.lower().endswith(".csv"):
        flash("Please upload a .csv file.", "error")
        return redirect(url_for("main.index"))

    try:
        content = f.read()
        df      = parse_report(io.BytesIO(content))

        # Determine location
        user_location = current_user.location if hasattr(current_user, "location") else None
        if user_location:
            # User has a fixed location — use it regardless of form input
            location = user_location
        else:
            location = request.form.get("location", "")

        if location not in LOCATIONS:
            flash("Please select a valid location.", "error")
            return redirect(url_for("main.index"))

        # Group by date to handle multi-day CSVs
        date_groups = list(df.groupby(df["Time Created"].dt.date))

        targets = get_targets()
        if len(date_groups) == 1:
            # Single day — existing behavior: show results
            date_val, day_df = date_groups[0]
            iso = date_val.strftime("%Y-%m-%d")
            # Store every ticket, analyse only the real orders — the excluded
            # rows stay on file so the rule can change without a re-upload.
            save_day_tickets(iso, day_df, location)
            kept = drop_excluded_items(day_df, get_excluded_item_keywords(),
                                       get_excluded_order_sources())
            if kept.empty:
                flash("Every ticket in that file was excluded by the rules "
                      "under Settings, so there is nothing to report.", "error")
                return redirect(url_for("main.index"))
            result = analyze_df(kept, target_seconds=targets["target_seconds"], target_pct=targets["target_pct"])
            return render_template("results.html", **result, iso_date=iso,
                                   excluded_count=len(day_df) - len(kept))
        else:
            # Multiple days — save each group and redirect to history
            for date_val, day_df in date_groups:
                iso = date_val.strftime("%Y-%m-%d")
                save_day_tickets(iso, day_df, location)

            dates = sorted(dv.strftime("%Y-%m-%d") for dv, _ in date_groups)
            flash(
                f"{len(date_groups)} days of data uploaded "
                f"({dates[0]} to {dates[-1]})",
                "success",
            )
            # Straight to the uploaded range. History opens on month to date,
            # so a backfill of last month would otherwise land on a page that
            # does not show any of it.
            return redirect(url_for("main.history", location=location,
                                    **{"from": dates[0], "to": dates[-1]}))

    except Exception as e:
        flash(f"Could not parse report: {e}", "error")
        return redirect(url_for("main.index"))


# ---------------------------------------------------------------------------
# Day drill-down (replay from DB)
# ---------------------------------------------------------------------------

@bp.route("/day/<date>")
@login_required
def day(date):
    targets = get_targets()
    # Carry the location filter through from History. Without it, clicking a
    # Gardena row landed on a page combining both stores, so the figures
    # disagreed with the row that was clicked.
    location = request.args.get("location", "")
    loc      = location if location in LOCATIONS else None

    df = get_tickets_df(from_date=date, to_date=date, location=loc,
                        target_seconds=targets["target_seconds"])
    if df.empty:
        flash(f"No data found for {date}"
              f"{' at ' + loc if loc else ''}.", "error")
        return redirect(url_for("main.history", location=location or None))

    result = analyze_df(df, target_seconds=targets["target_seconds"],
                        target_pct=targets["target_pct"])
    return render_template("results.html", **result, iso_date=date,
                           from_history=True, location=loc,
                           locations=LOCATIONS)


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------

def _date_presets(from_date, to_date, earliest, latest):
    """
    One-click ranges for the History picker.

    Anchored on the real calendar rather than on the newest day with data:
    "Yesterday" has to mean yesterday even when yesterday was closed, or the
    label lies. A preset covering days with no tickets lands on the empty
    state, which keeps the picker on screen so the next one is one click away.

    "This week" runs Sunday to today, the same week the Meeting page uses,
    rather than a rolling seven days.
    """
    today     = date.today()
    yesterday = today - timedelta(days=1)
    sunday    = week_start_for(today)

    ranges = [
        ("Today",        today,                     today),
        ("Yesterday",    yesterday,                 yesterday),
        ("This week",    sunday,                    today),
        ("Last week",    sunday - timedelta(days=7), sunday - timedelta(days=1)),
        ("Month to date", today.replace(day=1),      today),
        ("Last 30 days", today - timedelta(days=29), today),
        # Not "All": the location tabs directly above already have an All.
        ("All time",     date.fromisoformat(earliest), date.fromisoformat(latest)),
    ]
    return [{"label": label, "from": start.isoformat(), "to": end.isoformat(),
             "active": from_date == start.isoformat() and to_date == end.isoformat()}
            for label, start, end in ranges]


@bp.route("/history")
@login_required
def history():
    earliest, latest = get_date_bounds()
    location = request.args.get("location", "")
    targets = get_targets()
    target_fmt = fmt_time(targets["target_seconds"])
    target_pct = targets["target_pct"]

    if not earliest:
        return render_template("history.html", rows=[], charts=None,
                               sync=_sync_banner(),
                               from_date=None, to_date=None,
                               earliest=None, latest=None,
                               presets=[],
                               location=location, locations=LOCATIONS,
                               target_fmt=target_fmt, target_pct=target_pct,
                               targets=targets)

    # Month to date unless asked otherwise. Every query on this page scales
    # with the range, and opening on all of history made the page slower each
    # month while answering a question nobody was asking on arrival.
    today     = date.today()
    from_date = request.args.get("from") or today.replace(day=1).isoformat()
    to_date   = request.args.get("to")   or today.isoformat()
    presets   = _date_presets(from_date, to_date, earliest, latest)

    # The date inputs reject a value outside their own min/max on submit, and
    # Chrome does that without saying why — so a default of "today" on a day
    # with no data yet would leave Apply doing nothing. Widen the bounds to
    # include whatever range is showing.
    picker_min = min(earliest, from_date)
    picker_max = max(latest, to_date)

    loc = location if location else None
    tgt = targets["target_seconds"]

    # Every number on this page is an aggregate, so let the database do the
    # grouping and return a row per day instead of a row per ticket.
    daily = get_daily_summary(from_date, to_date, location=loc, target_seconds=tgt)
    p90_by_date = get_duration_percentile(from_date, to_date, location=loc,
                                          group_by="report_date", q=90)
    if not daily:
        return render_template("history.html", rows=[], charts=None,
                               sync=_sync_banner(),
                               from_date=from_date, to_date=to_date,
                               earliest=earliest, latest=latest,
                               picker_min=picker_min, picker_max=picker_max,
                               presets=presets,
                               location=location, locations=LOCATIONS,
                               target_fmt=target_fmt, target_pct=target_pct,
                               targets=targets)

    # ---- Per-day summary rows ------------------------------------------------
    rows = []
    for d in daily:
        total   = d["total"]
        over    = d["over_count"]
        on_time = total - over
        avg     = round(d["avg_seconds"])
        longest = d["longest_seconds"]
        rows.append({
            "report_date":     d["report_date"],
            "total_tickets":   total,
            "over_count":      over,
            "on_time_count":   on_time,
            "pct_on_target":   round(on_time / total * 100, 1) if total else 0,
            "avg_seconds":     avg,
            "avg_fmt":         fmt_time(avg),
            "p90_seconds":     p90_by_date.get(d["report_date"], 0),
            "p90_fmt":         fmt_time(p90_by_date.get(d["report_date"], 0)),
            "longest_seconds": longest,
            "longest_fmt":     fmt_time(longest),
        })
    rows.sort(key=lambda r: r["report_date"], reverse=True)

    # ---- Period-wide stats ---------------------------------------------------
    total_tickets = sum(r["total_tickets"] for r in rows)
    total_over    = sum(r["over_count"]    for r in rows)
    avg_on_target = round(sum(r["pct_on_target"] for r in rows) / len(rows), 1)
    worst_day     = min(rows, key=lambda r: r["pct_on_target"])
    best_day      = max(rows, key=lambda r: r["pct_on_target"])

    # Across every ticket in the range, not the mean of the daily figures —
    # averaging percentiles does not give you a percentile.
    period_p90 = get_duration_percentile(from_date, to_date, location=loc, q=90)

    # ---- Chart data ----------------------------------------------------------
    dates_asc   = sorted(r["report_date"] for r in rows)
    row_by_date = {r["report_date"]: r for r in rows}

    # On-target % trend
    trend_traces = [{
        "x":    dates_asc,
        "y":    [row_by_date[d]["pct_on_target"] for d in dates_asc],
        "name": "On-Target %",
        "type": "scatter", "mode": "lines+markers",
        "line": {"color": "#2B4628", "width": 3},
        "marker": {"size": 8, "color": "#2B4628"},
        "hovertemplate": "%{x}<br><b>%{y:.1f}%</b> on target<extra></extra>",
    }]

    # Stacked volume bars
    volume_traces = [
        {"x": dates_asc,
         "y": [row_by_date[d]["on_time_count"] for d in dates_asc],
         "name": "On Target", "type": "bar", "marker": {"color": "#2B4628"},
         "hovertemplate": "%{x}<br>On Target: %{y}<extra></extra>"},
        {"x": dates_asc,
         "y": [row_by_date[d]["over_count"] for d in dates_asc],
         "name": "Over Target", "type": "bar", "marker": {"color": "#dc2626"},
         "hovertemplate": "%{x}<br>Over Target: %{y}<extra></extra>"},
    ]

    # Avg time trend with target line
    avg_traces = [
        {"x": dates_asc,
         "y": [row_by_date[d]["avg_seconds"] for d in dates_asc],
         "name": "Avg Ticket Time (sec)", "type": "scatter", "mode": "lines+markers",
         "line": {"color": "#BCD7DE", "width": 3},
         "marker": {"size": 7, "color": "#2B4628"},
         "fill": "tozeroy", "fillcolor": "rgba(188,215,222,0.2)",
         "hovertemplate": "%{x}<br>Avg: %{y}s<extra></extra>"},
        {"x": [dates_asc[0], dates_asc[-1]],
         "y": [targets["target_seconds"], targets["target_seconds"]],
         "name": f"Target ({target_fmt})", "type": "scatter", "mode": "lines",
         "line": {"color": "#d97706", "width": 2, "dash": "dash"},
         "hoverinfo": "skip"},
    ]

    # Source on-target % trend
    by_source = {}
    for r in get_source_daily_summary(from_date, to_date, location=loc,
                                      target_seconds=tgt):
        by_source.setdefault(r["source"], []).append(r)

    all_sources   = sorted(by_source)
    source_colors = ["#2B4628", "#9bc1cb", "#d97706", "#6b7280"]
    source_traces = []
    for i, src in enumerate(all_sources):
        entries = sorted(by_source[src], key=lambda r: r["report_date"])
        xs = [e["report_date"] for e in entries]
        ys = [round((e["total"] - e["over_count"]) / e["total"] * 100, 1)
              for e in entries]
        source_traces.append({
            "x": xs, "y": ys, "name": src,
            "type": "scatter", "mode": "lines+markers",
            "line": {"color": source_colors[i % len(source_colors)], "width": 2},
            "marker": {"size": 6},
            "hovertemplate": f"{src}<br>%{{x}}<br><b>%{{y:.1f}}%</b> on target<extra></extra>",
        })

    # Hour-of-day bar chart — average of each day's on-time rate for that hour
    by_hour = {}
    for r in get_hourly_daily_summary(from_date, to_date, location=loc,
                                      target_seconds=tgt):
        by_hour.setdefault(r["hour"], []).append(r)

    hour_rows = []
    for hour in sorted(by_hour):
        entries     = by_hour[hour]
        daily_rates = [(e["total"] - e["over_count"]) / e["total"] * 100
                       for e in entries]
        hour_rows.append({
            "hour":          hour,
            "hour_label":    fmt_hour(hour),
            "pct_on_target": round(sum(daily_rates) / len(daily_rates), 1),
            "total":         sum(e["total"] for e in entries),
        })

    hour_trace = [{
        "x":    [h["hour_label"] for h in hour_rows],
        "y":    [h["pct_on_target"] for h in hour_rows],
        "text": [f"{h['total']} tickets" for h in hour_rows],
        "type": "bar",
        "marker": {"color": [
            "#dc2626" if h["pct_on_target"] < 70
            else "#d97706" if h["pct_on_target"] < 85
            else "#2B4628"
            for h in hour_rows
        ]},
        "hovertemplate": "%{x}<br>On-Target: <b>%{y}%</b><br>%{text}<extra></extra>",
    }]

    charts = {
        "trend":   json.dumps(trend_traces),
        "volume":  json.dumps(volume_traces),
        "avg":     json.dumps(avg_traces),
        "sources": json.dumps(source_traces),
        "hour":    json.dumps(hour_trace),
    }

    return render_template(
        "history.html",
        rows=rows,
        charts=charts,
        sync=_sync_banner(),
        from_date=from_date,
        to_date=to_date,
        earliest=earliest,
        latest=latest,
        presets=presets,
        picker_min=picker_min,
        picker_max=picker_max,
        period_days=len(rows),
        total_tickets=total_tickets,
        total_over=total_over,
        pct_on_target_avg=avg_on_target,
        period_p90=period_p90,
        period_p90_fmt=fmt_time(period_p90),
        worst_day=worst_day,
        best_day=best_day,
        location=location,
        locations=LOCATIONS,
        target_fmt=target_fmt,
        target_pct=target_pct,
        targets=targets,
    )


# ---------------------------------------------------------------------------
# Loss Drivers (correlation / root-cause analysis)
# ---------------------------------------------------------------------------

@bp.route("/drivers")
@login_required
def drivers():
    from .analysis_drivers import analyze_loss_drivers

    earliest, latest = get_date_bounds()
    location = request.args.get("location", "")
    targets  = get_targets()
    target_fmt = fmt_time(targets["target_seconds"])
    target_pct = targets["target_pct"]

    if not earliest:
        return render_template("drivers.html", drivers=None,
                               from_date=None, to_date=None,
                               earliest=None, latest=None,
                               location=location, locations=LOCATIONS,
                               target_fmt=target_fmt, target_pct=target_pct)

    # Unlike History and Patterns, these analyses need every ticket row, so the
    # work grows with the range. Default to a recent window rather than all of
    # history: unbounded, it eventually outgrows the request timeout, and
    # "what is driving losses" is a question about the current state of the
    # kitchen anyway. The picker still reaches back as far as the data goes.
    default_from = (date.fromisoformat(latest)
                    - timedelta(days=DRIVER_DEFAULT_DAYS - 1)).isoformat()
    from_date = request.args.get("from", max(default_from, earliest))
    to_date   = request.args.get("to",   latest)
    loc       = location if location else None

    # Find out what this range holds before pulling it, so an over-wide range
    # explains itself instead of dying at the gateway.
    ticket_count = count_tickets(from_date, to_date, location=loc)
    if ticket_count > DRIVER_MAX_TICKETS:
        return render_template("drivers.html", drivers=None,
                               too_many=ticket_count, max_tickets=DRIVER_MAX_TICKETS,
                               from_date=from_date, to_date=to_date,
                               earliest=earliest, latest=latest,
                               location=location, locations=LOCATIONS,
                               target_fmt=target_fmt, target_pct=target_pct)

    df = get_tickets_df(from_date, to_date, location=loc,
                        target_seconds=targets["target_seconds"])
    if df.empty:
        return render_template("drivers.html", drivers=None,
                               from_date=from_date, to_date=to_date,
                               earliest=earliest, latest=latest,
                               location=location, locations=LOCATIONS,
                               target_fmt=target_fmt, target_pct=target_pct)

    result = analyze_loss_drivers(df, targets["target_seconds"], target_pct)
    charts = {
        "wip":     json.dumps(result["wip"]["chart"]),
        "cascade": json.dumps(result["cascade"]["chart"]),
        "size":    json.dumps(result["size"]["chart"]),
    }

    return render_template(
        "drivers.html",
        drivers=result,
        charts=charts,
        from_date=from_date,
        to_date=to_date,
        earliest=earliest,
        latest=latest,
        location=location,
        locations=LOCATIONS,
        target_fmt=target_fmt,
        target_pct=target_pct,
    )


# ---------------------------------------------------------------------------
# Patterns (day of week, weekday x hour, location comparison)
# ---------------------------------------------------------------------------

@bp.route("/patterns")
@login_required
def patterns():
    from .analysis_patterns import (
        location_comparison, weekday_hour_heatmap, weekday_summary,
    )

    earliest, latest = get_date_bounds()
    location   = request.args.get("location", "")
    targets    = get_targets()
    target_fmt = fmt_time(targets["target_seconds"])
    target_pct = targets["target_pct"]

    base = dict(from_date=None, to_date=None, earliest=None, latest=None,
                location=location, locations=LOCATIONS,
                target_fmt=target_fmt, target_pct=target_pct)

    if not earliest:
        return render_template("patterns.html", patterns=None, **base)

    from_date = request.args.get("from", earliest)
    to_date   = request.args.get("to",   latest)
    loc       = location if location else None
    tgt       = targets["target_seconds"]

    base.update(from_date=from_date, to_date=to_date,
                earliest=earliest, latest=latest)

    daily = get_daily_summary(from_date, to_date, location=loc, target_seconds=tgt)
    if not daily:
        return render_template("patterns.html", patterns=None, **base)

    hourly = get_hourly_daily_summary(from_date, to_date, location=loc,
                                      target_seconds=tgt)

    # The comparison always spans both stores, whatever the tab filter is.
    daily_by_location = {
        name: get_daily_summary(from_date, to_date, location=name, target_seconds=tgt)
        for name in LOCATIONS
    }

    result = {
        "weekday":    weekday_summary(daily, target_pct),
        "heatmap":    weekday_hour_heatmap(hourly, target_pct),
        "comparison": location_comparison(
            daily_by_location, target_pct,
            p90_by_location=get_duration_percentile(from_date, to_date,
                                                    group_by="location", q=90)),
        "total_tickets": sum(d["total"] for d in daily),
        "days": len(daily),
    }
    charts = {
        "weekday":    json.dumps(result["weekday"]["chart"]),
        "heatmap":    json.dumps(result["heatmap"]["chart"]),
        "comparison": json.dumps(result["comparison"]["chart"]),
    }
    return render_template("patterns.html", patterns=result, charts=charts, **base)


# ---------------------------------------------------------------------------
# Trends (month over month)
# ---------------------------------------------------------------------------

@bp.route("/trends")
@login_required
def trends():
    from .analysis_patterns import monthly_trend

    location   = request.args.get("location", "")
    loc        = location if location in LOCATIONS else None
    targets    = get_targets()
    tgt        = targets["target_seconds"]
    target_pct = targets["target_pct"]

    base = dict(location=loc or "", locations=LOCATIONS,
                target_fmt=fmt_time(tgt), target_pct=target_pct,
                target_seconds=tgt)

    # All of history, deliberately: the point of this page is the long view,
    # and a row per month stays small however far back the data goes.
    rows = get_monthly_summary(location=loc, target_seconds=tgt)
    if not rows:
        return render_template("trends.html", trend=None, **base)

    p90 = get_duration_percentile(location=loc, group_by="month", q=90)

    # On the All tab, draw each store as its own line under the combined one,
    # so a gain at one location cannot hide a slide at the other.
    lines = None
    if not loc:
        lines = {"All locations": rows}
        for name in LOCATIONS:
            per = get_monthly_summary(location=name, target_seconds=tgt)
            if per:
                lines[name] = per

    trend  = monthly_trend(rows, p90, target_pct, tgt, lines=lines)
    charts = {k: json.dumps(v) for k, v in trend["chart"].items()}
    return render_template("trends.html", trend=trend, charts=charts, **base)


# ---------------------------------------------------------------------------
# Weekly meeting
# ---------------------------------------------------------------------------

def _can_edit_meeting(location):
    """Store managers write up their own store; everyone can read both."""
    return (current_user.is_admin or not current_user.location
            or current_user.location == location)


@bp.route("/meeting", methods=["GET", "POST"])
@login_required
def meeting():
    from .meeting import (
        AGENDA, changed_entries, resolve_week, week_metrics, week_start_for,
    )

    start  = resolve_week(request.values.get("week"))
    week   = start.isoformat()

    if request.method == "POST":
        location = request.form.get("location", "")
        # Never guess the store on a write: a wrong guess files one store's
        # notes under the other.
        if location not in LOCATIONS:
            abort(400)
        if not _can_edit_meeting(location):
            abort(403)
        changed = changed_entries(request.form)
        if changed:
            save_meeting_entries(location, week, changed, current_user.name)
            flash("Meeting notes saved.", "success")
        else:
            flash("Nothing had changed, so there was nothing to save.", "info")
        return redirect(url_for("main.meeting", location=location, week=week))

    location = request.args.get("location", "")
    if location not in LOCATIONS:
        location = (current_user.location if current_user.location in LOCATIONS
                    else LOCATIONS[0])

    targets     = get_targets()
    entries     = get_meeting_entries(location, week)
    this_week   = week_start_for(date.today())
    return render_template(
        "meeting.html",
        agenda=AGENDA,
        entries=entries,
        last_saved=max(entries.values(), key=lambda e: e["updated_at"],
                       default=None),
        metrics=week_metrics(start, location, targets["target_seconds"],
                             targets["target_pct"]),
        can_edit=_can_edit_meeting(location),
        week=week,
        week_start=start,
        week_end=start + timedelta(days=6),
        prev_week=(start - timedelta(days=7)).isoformat(),
        next_week=((start + timedelta(days=7)).isoformat()
                   if start < this_week else None),
        in_progress=start == this_week,
        today=date.today().isoformat(),
        location=location,
        locations=LOCATIONS,
        target_fmt=fmt_time(targets["target_seconds"]),
        target_pct=targets["target_pct"],
    )


# ---------------------------------------------------------------------------
# Admin — Manage Managers
# ---------------------------------------------------------------------------

def _require_admin():
    if not current_user.is_authenticated or not current_user.is_admin:
        abort(403)


@bp.route("/admin/users")
@login_required
def admin_users():
    _require_admin()
    users = list_users()
    return render_template("admin_users.html", users=users)


@bp.route("/admin/users/create", methods=["POST"])
@login_required
def admin_create_user():
    _require_admin()
    email    = request.form.get("email", "").strip()
    name     = request.form.get("name", "").strip()
    password = request.form.get("password", "")
    is_admin = bool(request.form.get("is_admin"))
    location = request.form.get("location", "") or None

    if not email or not name or not password:
        flash("Email, name, and password are all required.", "error")
        return redirect(url_for("main.admin_users"))
    if len(password) < MIN_PASSWORD_LENGTH:
        flash(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.", "error")
        return redirect(url_for("main.admin_users"))

    try:
        create_user(email, name, password, is_admin=is_admin, location=location)
        flash(f"Account created for {name} ({email}).", "success")
    except Exception as e:
        if "UNIQUE" in str(e).upper() or "unique" in str(e).lower():
            flash(f"An account with that email already exists.", "error")
        else:
            flash(f"Could not create account: {e}", "error")

    return redirect(url_for("main.admin_users"))


@bp.route("/admin/users/<int:user_id>/toggle", methods=["POST"])
@login_required
def admin_toggle_user(user_id):
    _require_admin()
    if user_id == current_user.id:
        flash("You cannot disable your own account.", "error")
        return redirect(url_for("main.admin_users"))

    action = request.form.get("action", "disable")
    set_user_active(user_id, active=(action == "enable"))
    flash(f"Account {'enabled' if action == 'enable' else 'disabled'}.", "success")
    return redirect(url_for("main.admin_users"))


@bp.route("/admin/users/<int:user_id>/location", methods=["POST"])
@login_required
def admin_update_location(user_id):
    _require_admin()
    location = request.form.get("location", "") or None
    update_user_location(user_id, location)
    flash("Location updated.", "success")
    return redirect(url_for("main.admin_users"))


@bp.route("/admin/data/assign-location", methods=["POST"])
@login_required
def admin_assign_location():
    _require_admin()
    location  = request.form.get("location", "")
    overwrite = request.form.get("overwrite") == "1"

    if location not in LOCATIONS:
        flash("Invalid location.", "error")
        return redirect(url_for("main.admin_users"))

    count = bulk_assign_location(location, overwrite=overwrite)
    scope = "all tickets" if overwrite else "unassigned tickets"
    flash(f"{count} {scope} assigned to {location}.", "success")
    return redirect(url_for("main.admin_users"))


@bp.route("/admin/sync", methods=["POST"])
@login_required
def admin_sync():
    """
    Pull from Square now rather than waiting for the next quarter hour.

    Note this deliberately does not require SQUARE_SYNC_ENABLED, which the
    scheduled job does. That flag guards *unattended* writing — a job that
    could overwrite good data silently and repeatedly before anyone noticed.
    An admin pressing a button is attended by definition: it happens once,
    and the result comes straight back on the next page. The preview button
    is there to look before leaping.
    """
    _require_admin()
    from .square_sync import sync_recent

    back = safe_next(request.form.get("next"), url_for("main.index"))
    dry  = request.form.get("dry_run") == "1"

    if not os.environ.get("SQUARE_ACCESS_TOKEN"):
        flash("No Square access token is set, so there is nothing to sync from. "
              "Add SQUARE_ACCESS_TOKEN to the environment properties first.",
              "error")
        return redirect(back)

    try:
        summary = sync_recent(2, LOCATIONS, dry_run=dry, include_today=True,
                              catch_up=True)
    except Exception as e:
        flash(f"Square sync failed: {type(e).__name__}: {e}", "error")
        return redirect(back)

    days = ", ".join(f"{d['date']} {d['location']} ({d['tickets']})"
                     for d in summary["days"]) or "no days"
    verb = "Would sync" if dry else "Synced"
    flash(f"{verb} {summary['tickets']:,} tickets — {days}.",
          "info" if dry else "success")

    if summary.get("gap_beyond_reach"):
        flash(f"A location was last seen on {summary['gap_beyond_reach']}, "
              f"further back than a scheduled run reaches. Days before "
              f"{summary['from']} need a manual backfill.", "error")

    if summary["unmapped_locations"]:
        flash("These Square locations were not recognised and were skipped: "
              + ", ".join(summary["unmapped_locations"])
              + ". Set SQUARE_LOCATION_MAP to map them.", "error")

    return redirect(back)


@bp.route("/admin/settings", methods=["GET", "POST"])
@login_required
def admin_settings():
    _require_admin()

    # Preview shows what a rule would exclude without saving it, so nobody
    # has to change the numbers to find out whether the rule is right.
    preview = None

    if request.method == "POST":
        action = request.form.get("action", "target")

        if action in ("exclusions", "preview"):
            def _split(field):
                return [k.strip().lower()
                        for k in request.form.get(field, "").split(",") if k.strip()]

            keywords = _split("excluded_items")
            sources  = _split("excluded_sources")

            if action == "preview":
                preview = get_excluded_ticket_summary(keywords, sources)
            else:
                set_setting(EXCLUDED_ITEMS_KEY, ", ".join(keywords))
                set_setting(EXCLUDED_SOURCES_KEY, ", ".join(sources))
                hit = get_excluded_ticket_summary(keywords, sources)["count"]
                if keywords or sources:
                    flash(f"Excluding {hit:,} ticket{'s' if hit != 1 else ''} "
                          f"from the figures.", "success")
                else:
                    flash("Exclusions cleared — every ticket now counts.",
                          "success")
                return redirect(url_for("main.admin_settings"))
        else:
            minutes = int(request.form.get("minutes", 4))
            seconds = int(request.form.get("seconds", 54))
            target_pct = int(request.form.get("target_pct", 85))
            target_seconds = minutes * 60 + seconds
            set_setting("target_seconds", str(target_seconds))
            set_setting("target_pct", str(target_pct))
            flash(f"Target updated to {minutes}m {seconds}s at {target_pct}% goal.", "success")
            return redirect(url_for("main.admin_settings"))

    targets = get_targets()
    ts = targets["target_seconds"]
    saved_keywords = get_excluded_item_keywords()
    saved_sources  = get_excluded_order_sources()
    return render_template("admin_settings.html",
        target_minutes=ts // 60,
        target_seconds_rem=ts % 60,
        target_pct=targets["target_pct"],
        excluded_items=", ".join(saved_keywords),
        excluded_sources=", ".join(saved_sources),
        known_sources=get_known_order_sources(),
        excluded_summary=preview or get_excluded_ticket_summary(saved_keywords,
                                                                saved_sources),
        is_preview=preview is not None,
    )
