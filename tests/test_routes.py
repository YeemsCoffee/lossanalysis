"""Routes: auth, authorization, CSRF, upload, and the reporting pages."""
import datetime as dt
import io
import re

import pandas as pd
import pytest

from conftest import login, make_tickets, token_from

OVER, OK = 400, 100


def url_has(html, path):
    """Match a URL in rendered HTML, ignoring entity escaping."""
    return path in html.replace("&amp;", "&")


def csv_bytes(rows):
    """A CSV shaped like Square's kitchen export."""
    return io.BytesIO(pd.DataFrame(rows).to_csv(index=False).encode())


def square_rows(day, durations, hour=9):
    return [{
        "Ticket Name": f"T{i}",
        "Order Source": "Register",
        "Number of Items": 2,
        "Items in Ticket": "Latte, Bagel",
        "Completion Time (seconds)": d,
        "Time Created":   f"{day} {hour:02d}:{i:02d}:00",
        "Time Completed": f"{day} {hour:02d}:{i:02d}:{d % 60:02d}",
        "Device Name": "KDS1",
    } for i, d in enumerate(durations)]


# --- authentication ----------------------------------------------------------

@pytest.mark.parametrize("path", ["/", "/history", "/drivers", "/patterns",
                                  "/admin/users", "/admin/settings",
                                  "/day/2026-09-01"])
def test_pages_require_login(client, path):
    r = client.get(path)
    assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_login_and_logout(client):
    r = login(client)
    assert r.status_code == 200 and b"Sign Out" in r.data

    r = client.post("/logout", data={"csrf_token": token_from(client, "/")},
                    follow_redirects=True)
    assert r.status_code == 200
    assert client.get("/").status_code == 302      # back to needing a login


def test_bad_password_rejected(client):
    r = login(client, password="wrongpassword")
    assert b"Sign Out" not in r.data
    assert b"Invalid email or password" in r.data


def test_disabled_user_cannot_log_in(client, sqlite_db):
    sqlite_db.create_user("gone@yeemscoffee.com", "Gone", "pw12345678")
    u = sqlite_db.get_user_by_email("gone@yeemscoffee.com")
    sqlite_db.set_user_active(u.id, False)

    r = login(client, email="gone@yeemscoffee.com")
    assert b"Sign Out" not in r.data


# --- authorization -----------------------------------------------------------

def test_manager_cannot_reach_admin_pages(client, sqlite_db):
    sqlite_db.create_user("mgr@yeemscoffee.com", "Mgr", "pw12345678",
                          is_admin=False, location="Gardena")
    login(client, email="mgr@yeemscoffee.com")

    for path in ["/admin/users", "/admin/settings"]:
        assert client.get(path).status_code == 403, f"{path} was not blocked"


def test_manager_can_reach_reporting_pages(client, sqlite_db):
    sqlite_db.create_user("mgr@yeemscoffee.com", "Mgr", "pw12345678", is_admin=False)
    login(client, email="mgr@yeemscoffee.com")

    for path in ["/", "/history", "/drivers"]:
        assert client.get(path).status_code == 200


# --- CSRF --------------------------------------------------------------------

@pytest.mark.parametrize("path,data", [
    ("/admin/users/create", {"email": "e@x.com", "name": "E", "password": "pw12345678"}),
    ("/admin/settings", {"minutes": "1", "seconds": "0", "target_pct": "99"}),
    ("/admin/data/assign-location", {"location": "Gardena", "overwrite": "1"}),
    ("/logout", {}),
])
def test_post_without_csrf_token_is_rejected(client, path, data):
    login(client)
    assert client.post(path, data=data).status_code == 400


def test_forged_settings_post_has_no_effect(client, sqlite_db):
    login(client)
    client.post("/admin/settings", data={"minutes": "1", "seconds": "0", "target_pct": "99"})
    assert sqlite_db.get_targets() == {"target_seconds": 294, "target_pct": 85}


def test_settings_update_with_token_works(client, sqlite_db):
    login(client)
    r = client.post("/admin/settings",
                    data={"minutes": "5", "seconds": "30", "target_pct": "90",
                          "csrf_token": token_from(client, "/admin/settings")},
                    follow_redirects=True)
    assert r.status_code == 200
    assert sqlite_db.get_targets() == {"target_seconds": 330, "target_pct": 90}


def test_every_rendered_post_form_carries_a_token(client):
    login(client)
    for path in ["/", "/admin/users", "/admin/settings", "/history"]:
        html = client.get(path, follow_redirects=True).get_data(as_text=True)
        forms = len(re.findall(r'<form[^>]*method="post"', html, re.I))
        tokens = len(re.findall(r'name="csrf_token"', html))
        assert tokens >= forms, f"{path}: {forms} forms but only {tokens} tokens"


# --- upload ------------------------------------------------------------------

def test_single_day_upload_shows_results(client, sqlite_db):
    login(client)
    r = client.post("/analyze", data={
        "location": "Gardena",
        "csrf_token": token_from(client, "/"),
        "report": (csv_bytes(square_rows("2026-09-01", [OK] * 8 + [OVER] * 2)), "r.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)

    assert r.status_code == 200
    assert b"Daily Performance" in r.data
    assert len(sqlite_db.get_tickets_df("2026-09-01", "2026-09-01")) == 10


def test_multi_day_upload_splits_by_day(client, sqlite_db):
    """A month-long export must land on its own dates, not all on day one."""
    login(client)
    rows = (square_rows("2026-09-01", [OK] * 3)
            + square_rows("2026-09-02", [OK] * 4)
            + square_rows("2026-09-03", [OVER] * 5))
    r = client.post("/analyze", data={
        "location": "Gardena",
        "csrf_token": token_from(client, "/"),
        "report": (csv_bytes(rows), "month.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)

    assert r.status_code == 200
    assert [d["total"] for d in sqlite_db.get_daily_summary()] == [3, 4, 5]
    assert sqlite_db.get_distinct_dates() == ["2026-09-03", "2026-09-02", "2026-09-01"]


def test_upload_records_the_chosen_location(client, sqlite_db):
    login(client)
    client.post("/analyze", data={
        "location": "Koreatown",
        "csrf_token": token_from(client, "/"),
        "report": (csv_bytes(square_rows("2026-09-01", [OK] * 3)), "r.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)

    assert len(sqlite_db.get_tickets_df(location="Koreatown")) == 3
    assert sqlite_db.get_tickets_df(location="Gardena").empty


def test_manager_uploads_are_pinned_to_their_location(client, sqlite_db):
    """A manager assigned to Gardena can't file a report under Koreatown."""
    sqlite_db.create_user("g@yeemscoffee.com", "G", "pw12345678", location="Gardena")
    login(client, email="g@yeemscoffee.com")

    client.post("/analyze", data={
        "location": "Koreatown",                      # attempt to override
        "csrf_token": token_from(client, "/"),
        "report": (csv_bytes(square_rows("2026-09-01", [OK] * 3)), "r.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)

    assert len(sqlite_db.get_tickets_df(location="Gardena")) == 3
    assert sqlite_db.get_tickets_df(location="Koreatown").empty


def test_upload_rejects_a_non_csv(client):
    login(client)
    r = client.post("/analyze", data={
        "location": "Gardena",
        "csrf_token": token_from(client, "/"),
        "report": (io.BytesIO(b"not a csv"), "notes.txt"),
    }, content_type="multipart/form-data", follow_redirects=True)
    assert b"Please upload a .csv file" in r.data


def test_upload_without_a_location_is_rejected(client, sqlite_db):
    login(client)
    r = client.post("/analyze", data={
        "location": "",
        "csrf_token": token_from(client, "/"),
        "report": (csv_bytes(square_rows("2026-09-01", [OK])), "r.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)
    assert b"valid location" in r.data
    assert sqlite_db.get_tickets_df().empty


# --- reporting pages ---------------------------------------------------------

@pytest.fixture
def seeded(client, sqlite_db):
    login(client)
    for day in ("2026-09-01", "2026-09-02"):
        sqlite_db.save_day_tickets(day, make_tickets(day, [OK] * 6 + [OVER] * 4), "Gardena")
        sqlite_db.save_day_tickets(day, make_tickets(day, [OK] * 5), "Koreatown")
    return client


@pytest.mark.parametrize("path", [
    "/history", "/drivers", "/patterns", "/history?location=Gardena",
    "/drivers?location=Koreatown", "/patterns?location=Gardena",
    "/day/2026-09-01", "/history?from=2026-09-01&to=2026-09-01",
    "/patterns?from=2026-09-01&to=2026-09-01",
])
def test_reporting_pages_render(seeded, path):
    r = seeded.get(path, follow_redirects=True)
    assert r.status_code == 200
    assert b"Internal Server Error" not in r.data


def test_patterns_renders_every_section(seeded):
    html = seeded.get("/patterns").get_data(as_text=True)
    for heading in ("Day of the Week", "Weekly Hot Spots", "Gardena vs Koreatown"):
        assert heading in html, f"missing section: {heading}"


def test_patterns_compares_both_stores_even_when_filtered(seeded):
    """The comparison is the point of the section — a tab filter shouldn't empty it."""
    html = seeded.get("/patterns?location=Gardena").get_data(as_text=True)
    assert "Koreatown" in html
    assert "nothing to compare" not in html


def test_patterns_with_one_location_says_so(client, sqlite_db):
    login(client)
    sqlite_db.save_day_tickets("2026-09-01",
                               make_tickets("2026-09-01", [OK] * 5), "Gardena")
    html = client.get("/patterns").get_data(as_text=True)
    assert "nothing to compare" in html


def test_patterns_empty_invites_an_upload(client):
    login(client)
    assert "Upload a Report" in client.get("/patterns").get_data(as_text=True)


def test_history_shows_both_days_and_the_right_totals(seeded):
    html = seeded.get("/history").get_data(as_text=True)
    assert "2026-09-01" in html and "2026-09-02" in html
    assert "30" in html                      # 2 days x (10 Gardena + 5 Koreatown)


def test_history_location_filter_changes_the_numbers(seeded):
    both = seeded.get("/history").get_data(as_text=True)
    kt = seeded.get("/history?location=Koreatown").get_data(as_text=True)
    assert both != kt


def test_drivers_renders_every_section(seeded):
    html = seeded.get("/drivers").get_data(as_text=True)
    for heading in ("Kitchen Load Threshold", "Cascade Effect",
                    "Problem Items", "Order-Size Threshold"):
        assert heading in html, f"missing section: {heading}"


def test_day_view_includes_clusters(seeded, sqlite_db):
    sqlite_db.save_day_tickets("2026-09-04",
                               make_tickets("2026-09-04", [OVER] * 5), "Gardena")
    html = seeded.get("/day/2026-09-04").get_data(as_text=True)
    assert "tickets in a row" in html


def test_day_with_no_data_redirects_to_history(seeded):
    r = seeded.get("/day/2019-01-01", follow_redirects=True)
    assert b"No data found" in r.data


def test_empty_history_invites_an_upload(client):
    login(client)
    html = client.get("/history").get_data(as_text=True)
    assert "Upload a Report" in html


# --- Loss Drivers is bounded --------------------------------------------------
#
# Unlike History and Patterns, this page needs every ticket row, so its cost
# grows with the range. Left unbounded it eventually exceeds the request
# timeout and the browser gets a 504 with nothing useful in the log.

def test_drivers_defaults_to_a_recent_window_not_all_history(client, sqlite_db,
                                                             monkeypatch):
    import app.routes as routes
    monkeypatch.setattr(routes, "DRIVER_DEFAULT_DAYS", 30)
    login(client)

    # One old day and one recent one.
    sqlite_db.save_day_tickets("2026-01-01",
                               make_tickets("2026-01-01", [OK] * 3), "Gardena")
    sqlite_db.save_day_tickets("2026-09-01",
                               make_tickets("2026-09-01", [OK] * 4), "Gardena")

    ranges = []
    real = routes.count_tickets
    monkeypatch.setattr(routes, "count_tickets",
                        lambda f, t, location=None: ranges.append((f, t)) or real(f, t, location))

    client.get("/drivers")
    from_date, to_date = ranges[0]
    assert to_date == "2026-09-01"
    assert from_date == "2026-08-03"        # 30 days back from the latest day
    assert from_date > "2026-01-01", "still reaching back over all history"


def test_drivers_honours_an_explicit_range(client, sqlite_db, monkeypatch):
    """The default is a default, not a cap — the picker still reaches back."""
    import app.routes as routes
    login(client)
    sqlite_db.save_day_tickets("2026-01-01",
                               make_tickets("2026-01-01", [OK, OVER]), "Gardena")

    r = client.get("/drivers?from=2026-01-01&to=2026-01-01")
    assert r.status_code == 200
    assert b"Kitchen Load Threshold" in r.data


def test_drivers_asks_for_a_narrower_range_instead_of_timing_out(client, sqlite_db,
                                                                 monkeypatch):
    import app.routes as routes
    monkeypatch.setattr(routes, "DRIVER_MAX_TICKETS", 5)
    login(client)
    sqlite_db.save_day_tickets("2026-09-01",
                               make_tickets("2026-09-01", [OK] * 20), "Gardena")

    r = client.get("/drivers?from=2026-09-01&to=2026-09-01")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "That&#39;s a lot of tickets" in html or "a lot of tickets" in html
    assert "20" in html                       # tells them the actual count
    # And it must not have attempted the analysis.
    assert "Kitchen Load Threshold" not in html


def test_drivers_does_not_load_tickets_when_over_the_limit(client, sqlite_db,
                                                           monkeypatch):
    """The guard has to run before the expensive load, or it saves nothing."""
    import app.routes as routes
    monkeypatch.setattr(routes, "DRIVER_MAX_TICKETS", 5)
    login(client)
    sqlite_db.save_day_tickets("2026-09-01",
                               make_tickets("2026-09-01", [OK] * 20), "Gardena")

    loaded = []
    monkeypatch.setattr(routes, "get_tickets_df",
                        lambda *a, **k: loaded.append(1) or (_ for _ in ()).throw(
                            AssertionError("tickets were loaded despite the guard")))

    assert client.get("/drivers?from=2026-09-01&to=2026-09-01").status_code == 200
    assert loaded == []


def test_drivers_renders_normally_under_the_limit(client, sqlite_db, monkeypatch):
    import app.routes as routes
    monkeypatch.setattr(routes, "DRIVER_MAX_TICKETS", 500)
    login(client)
    sqlite_db.save_day_tickets("2026-09-01",
                               make_tickets("2026-09-01", [OK] * 6 + [OVER] * 4),
                               "Gardena")

    html = client.get("/drivers?from=2026-09-01&to=2026-09-01").get_data(as_text=True)
    assert "Kitchen Load Threshold" in html
    assert "a lot of tickets" not in html


# --- Clicking through from History keeps the location -------------------------

@pytest.fixture
def two_stores(client, sqlite_db):
    """Gardena clearly worse than Koreatown, so combining them is visible."""
    login(client)
    sqlite_db.save_day_tickets("2026-09-01",
                               make_tickets("2026-09-01", [OVER] * 8 + [OK] * 2),
                               "Gardena")          # 20% on target
    sqlite_db.save_day_tickets("2026-09-01",
                               make_tickets("2026-09-01", [OK] * 10),
                               "Koreatown")        # 100% on target
    return client


def test_day_view_honours_the_location_filter(two_stores):
    gardena = two_stores.get("/day/2026-09-01?location=Gardena").get_data(as_text=True)
    ktown   = two_stores.get("/day/2026-09-01?location=Koreatown").get_data(as_text=True)

    # 10 tickets each, not 20 — the other store must not be mixed in.
    assert ">10<" in gardena and ">10<" in ktown
    assert "20.0%" in gardena, "Gardena's own on-target rate"
    assert "100.0%" in ktown, "Koreatown's own on-target rate"
    assert gardena != ktown


def test_day_view_matches_the_history_row_that_was_clicked(two_stores, sqlite_db):
    """
    The bug this guards: History filtered to one store showed that store's
    numbers, but clicking the row landed on a page combining both, so the
    figures disagreed with the row that was clicked.
    """
    row = sqlite_db.get_daily_summary("2026-09-01", "2026-09-01",
                                      location="Gardena")[0]
    row_pct = round((row["total"] - row["over_count"]) / row["total"] * 100, 1)

    html = two_stores.get("/day/2026-09-01?location=Gardena").get_data(as_text=True)
    assert f"{row_pct}%" in html, f"day page disagrees with the {row_pct}% row"


def test_history_row_link_carries_the_location(two_stores):
    html = two_stores.get("/history?location=Gardena&from=2026-09-01&to=2026-09-30").get_data(as_text=True)
    assert "/day/2026-09-01?location=Gardena" in html.replace("&amp;", "&")


def test_unfiltered_history_links_to_the_combined_day(two_stores):
    html = two_stores.get("/history?from=2026-09-01&to=2026-09-30").get_data(as_text=True)
    assert "/day/2026-09-01'" in html or '/day/2026-09-01"' in html
    combined = two_stores.get("/day/2026-09-01").get_data(as_text=True)
    assert ">20<" in combined, "unfiltered day should cover both stores"


def test_day_view_names_the_location_it_is_showing(two_stores):
    """Otherwise there is nothing on the page saying which store it is."""
    assert "Gardena" in two_stores.get("/day/2026-09-01?location=Gardena").get_data(as_text=True)
    assert "all locations" in two_stores.get("/day/2026-09-01").get_data(as_text=True)


def test_back_link_returns_to_the_filtered_history(two_stores):
    html = two_stores.get("/day/2026-09-01?location=Gardena").get_data(as_text=True)
    assert "/history?location=Gardena" in html.replace("&amp;", "&")


def test_day_with_no_data_for_that_location_says_so(two_stores, sqlite_db):
    sqlite_db.save_day_tickets("2026-09-05",
                               make_tickets("2026-09-05", [OK] * 3), "Gardena")
    r = two_stores.get("/day/2026-09-05?location=Koreatown", follow_redirects=True)
    assert b"No data found" in r.data
    assert b"Koreatown" in r.data


def test_bogus_location_is_ignored_not_trusted(two_stores):
    """A hand-typed location must not filter to nothing or reach the query."""
    html = two_stores.get("/day/2026-09-01?location=Nowhere").get_data(as_text=True)
    assert ">20<" in html          # falls back to all locations
    assert "all locations" in html


# --- Is the automatic sync actually running? ----------------------------------
#
# The failure worth designing for isn't a loud crash, it's silence: a sync that
# quietly stops leaves the app showing the last good data as though current.

def test_says_so_when_syncing_was_never_set_up(client, sqlite_db):
    """
    Silence used to mean this, and was indistinguishable from a sync that had
    quietly died. The page should always say where its data comes from.
    """
    login(client)
    sqlite_db.save_day_tickets("2026-09-01",
                               make_tickets("2026-09-01", [OK] * 3), "Gardena")
    html = client.get("/history").get_data(as_text=True)
    assert "Not syncing from Square yet" in html
    assert "sync-status idle" in html
    assert "Synced from Square" not in html


def test_recent_sync_is_reported(client, sqlite_db):
    login(client)
    sqlite_db.save_day_tickets("2026-09-01",
                               make_tickets("2026-09-01", [OK] * 3), "Gardena")
    sqlite_db.record_sync_status(ok=True, tickets=120, days=2,
                                 range="2026-09-01 to 2026-09-02", unmapped=[])

    html = client.get("/history").get_data(as_text=True)
    assert "Synced from Square" in html
    assert "120" in html
    assert "sync-status ok" in html


def test_a_failing_sync_is_called_out(client, sqlite_db):
    login(client)
    sqlite_db.save_day_tickets("2026-09-01",
                               make_tickets("2026-09-01", [OK] * 3), "Gardena")
    sqlite_db.record_sync_status(ok=False,
                                 error="SquareAuthError: token rejected (401)")

    html = client.get("/history").get_data(as_text=True)
    assert "Square sync is failing" in html
    assert "may be out of date" in html
    assert "401" in html                      # the actual reason, not just "error"


def test_a_silent_gap_during_service_is_flagged(client, sqlite_db, monkeypatch):
    """A sync that stopped two hours ago mid-service is the dangerous case."""
    import app.routes as routes
    from datetime import datetime as real_datetime

    login(client)
    sqlite_db.save_day_tickets("2026-09-01",
                               make_tickets("2026-09-01", [OK] * 3), "Gardena")
    old = (real_datetime.now() - __import__("datetime").timedelta(hours=2))
    sqlite_db.record_sync_status(ok=True, tickets=10, days=1, unmapped=[],
                                 at=old.strftime("%Y-%m-%d %H:%M:%S"))

    class Midday(real_datetime):
        @classmethod
        def now(cls):
            return real_datetime.now().replace(hour=12)
    monkeypatch.setattr(routes, "datetime", Midday)

    html = client.get("/history").get_data(as_text=True)
    assert "No sync in" in html
    assert "sync-status warn" in html


def test_the_same_gap_overnight_is_not_flagged(client, sqlite_db, monkeypatch):
    """Nothing to pull from a closed kitchen — warning then trains people to ignore it."""
    import app.routes as routes
    from datetime import datetime as real_datetime

    login(client)
    sqlite_db.save_day_tickets("2026-09-01",
                               make_tickets("2026-09-01", [OK] * 3), "Gardena")
    old = (real_datetime.now() - __import__("datetime").timedelta(hours=2))
    sqlite_db.record_sync_status(ok=True, tickets=10, days=1, unmapped=[],
                                 at=old.strftime("%Y-%m-%d %H:%M:%S"))

    class Midnight(real_datetime):
        @classmethod
        def now(cls):
            return real_datetime.now().replace(hour=2)
    monkeypatch.setattr(routes, "datetime", Midnight)

    html = client.get("/history").get_data(as_text=True)
    assert "No sync in" not in html


def test_unmapped_locations_are_surfaced(client, sqlite_db):
    """Tickets silently skipped for an unknown store name need to be visible."""
    login(client)
    sqlite_db.save_day_tickets("2026-09-01",
                               make_tickets("2026-09-01", [OK] * 3), "Gardena")
    sqlite_db.record_sync_status(ok=True, tickets=50, days=1,
                                 unmapped=["Yeems Third Store"])

    html = client.get("/history").get_data(as_text=True)
    assert "Yeems Third Store" in html
    assert "SQUARE_LOCATION_MAP" in html


def test_banner_shows_even_when_there_is_no_data(client, sqlite_db):
    """An empty History plus a failing sync is exactly when you need to know."""
    login(client)
    sqlite_db.record_sync_status(ok=False, error="SquareError: HTTP 500")
    html = client.get("/history").get_data(as_text=True)
    assert "Square sync is failing" in html


def test_upload_page_shows_the_sync_state(client, sqlite_db):
    """
    The page a manager lands on. If syncing died they need to learn it here,
    where the decision to upload manually actually gets made — not on History,
    which someone relying on automatic data has no reason to visit.
    """
    login(client)
    sqlite_db.record_sync_status(ok=True, tickets=200, days=2, unmapped=[])
    html = client.get("/").get_data(as_text=True)
    assert "Synced from Square" in html
    assert "200" in html


def test_upload_page_warns_when_the_sync_is_failing(client, sqlite_db):
    login(client)
    sqlite_db.record_sync_status(ok=False, error="SquareAuthError: 401")
    html = client.get("/").get_data(as_text=True)
    assert "Square sync is failing" in html


def test_upload_page_says_syncing_is_not_set_up(client):
    login(client)
    html = client.get("/").get_data(as_text=True)
    assert "Not syncing from Square yet" in html
    assert "Drop your CSV here" in html      # the page still works normally


# --- Sync now button ----------------------------------------------------------

def test_admins_get_sync_buttons(client, sqlite_db):
    login(client)
    html = client.get("/").get_data(as_text=True)
    assert "Sync now" in html and "Preview" in html
    assert url_has(html, "/admin/sync")


def test_managers_do_not_get_sync_buttons(client, sqlite_db):
    """It writes data, so it stays an admin control."""
    sqlite_db.create_user("mgr@yeemscoffee.com", "Mgr", "pw12345678", is_admin=False)
    login(client, email="mgr@yeemscoffee.com")
    html = client.get("/").get_data(as_text=True)
    assert "Not syncing from Square yet" in html   # still sees the status
    assert "Sync now" not in html                  # but not the button


def test_manager_cannot_post_a_sync(client, sqlite_db):
    sqlite_db.create_user("mgr@yeemscoffee.com", "Mgr", "pw12345678", is_admin=False)
    login(client, email="mgr@yeemscoffee.com")
    r = client.post("/admin/sync",
                    data={"csrf_token": token_from(client, "/")})
    assert r.status_code == 403


def test_sync_now_requires_csrf(client):
    login(client)
    assert client.post("/admin/sync").status_code == 400


def test_sync_now_without_a_token_explains_itself(client, monkeypatch):
    monkeypatch.delenv("SQUARE_ACCESS_TOKEN", raising=False)
    login(client)
    r = client.post("/admin/sync",
                    data={"csrf_token": token_from(client, "/")},
                    follow_redirects=True)
    assert b"No Square access token" in r.data


def test_sync_now_reports_what_it_wrote(client, monkeypatch):
    import app.routes as routes
    monkeypatch.setenv("SQUARE_ACCESS_TOKEN", "t")
    login(client)

    import app.square_sync as ss
    monkeypatch.setattr(ss, "sync_recent", lambda *a, **k: {
        "tickets": 412, "dry_run": k.get("dry_run", False),
        "days": [{"date": "2026-09-08", "location": "Gardena", "tickets": 412}],
        "unmapped_locations": [], "from": "x", "to": "y", "written": 412})

    r = client.post("/admin/sync", data={"csrf_token": token_from(client, "/")},
                    follow_redirects=True)
    assert b"Synced 412 tickets" in r.data
    assert b"2026-09-08 Gardena" in r.data


def test_preview_does_not_write(client, monkeypatch):
    monkeypatch.setenv("SQUARE_ACCESS_TOKEN", "t")
    login(client)

    import app.square_sync as ss
    seen = {}
    monkeypatch.setattr(ss, "sync_recent", lambda *a, **k: seen.update(k) or {
        "tickets": 5, "dry_run": True, "days": [], "unmapped_locations": [],
        "from": "x", "to": "y", "written": 0})

    r = client.post("/admin/sync",
                    data={"csrf_token": token_from(client, "/"), "dry_run": "1"},
                    follow_redirects=True)
    assert seen["dry_run"] is True, "preview must not write"
    assert b"Would sync" in r.data


def test_sync_now_surfaces_a_failure_rather_than_500ing(client, monkeypatch):
    monkeypatch.setenv("SQUARE_ACCESS_TOKEN", "t")
    login(client)

    import app.square_sync as ss
    def boom(*a, **k):
        raise RuntimeError("token rejected (401)")
    monkeypatch.setattr(ss, "sync_recent", boom)

    r = client.post("/admin/sync", data={"csrf_token": token_from(client, "/")},
                    follow_redirects=True)
    assert r.status_code == 200
    assert b"Square sync failed" in r.data and b"401" in r.data


def test_sync_now_warns_about_unmapped_locations(client, monkeypatch):
    monkeypatch.setenv("SQUARE_ACCESS_TOKEN", "t")
    login(client)

    import app.square_sync as ss
    monkeypatch.setattr(ss, "sync_recent", lambda *a, **k: {
        "tickets": 10, "dry_run": False, "days": [], "written": 10,
        "unmapped_locations": ["Yeems Third Store"], "from": "x", "to": "y"})

    r = client.post("/admin/sync", data={"csrf_token": token_from(client, "/")},
                    follow_redirects=True)
    assert b"Yeems Third Store" in r.data
    assert b"SQUARE_LOCATION_MAP" in r.data


# --- excluded items ----------------------------------------------------------

def _csv_with_prep():
    """Three real orders and two off-hours cream batches, as Square exports."""
    rows = ["Ticket Name,Order Source,Number of Items,Items in Ticket,"
            "Completion Time (seconds),Time Created,Time Completed,Device Name"]
    for i, (items, secs, hh) in enumerate([
            ("Latte, Bagel", 100, "09"), ("Cortado", 200, "09"),
            ("Drip Coffee", 300, "10"),
            ("Sweet Cream Batch", 3000, "04"), ("Cream Prep", 3600, "05")]):
        rows.append(f"T{i},Register,2,\"{items}\",{secs},"
                    f"2026-09-01 {hh}:0{i}:00,2026-09-01 {hh}:3{i}:00,KDS1")
    return "\n".join(rows).encode()


def test_upload_report_and_history_agree_about_exclusions(client, sqlite_db):
    """
    The post-upload report is built from the file, History from SQL.
    If the two filters disagreed, the same day would show two answers.
    """
    login(client)
    sqlite_db.set_setting(sqlite_db.EXCLUDED_ITEMS_KEY, "cream")

    page = client.post("/analyze", data={
        "csrf_token": token_from(client, "/"),
        "location": "Gardena",
        "report": (io.BytesIO(_csv_with_prep()), "day.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)
    html = page.get_data(as_text=True)

    # 3 real orders, not 5 — the two cream batches are gone from the report...
    assert ">3<" in html
    # ...and the longest ticket is the 300s drip, not the 3600s cream batch.
    assert "60:00" not in html

    # ...and the stored day agrees.
    assert sqlite_db.get_daily_summary()[0]["total"] == 3
    # while both prep rows are still on file, so the rule can be changed back.
    assert sqlite_db.get_excluded_ticket_summary(["cream"])["count"] == 2


def test_settings_page_previews_a_rule_without_saving_it(client, sqlite_db):
    login(client)
    sqlite_db.save_day_tickets(
        "2026-09-01", make_tickets("2026-09-01", [100], items="Sweet Cream"),
        "Gardena")

    page = client.post("/admin/settings", data={
        "csrf_token": token_from(client, "/admin/settings"),
        "action": "preview", "excluded_items": "cream",
    }, follow_redirects=True)
    html = page.get_data(as_text=True)

    assert "Would exclude" in html and "Sweet Cream" in html
    # Preview must not change what anyone else sees.
    assert sqlite_db.get_excluded_item_keywords() == []
    assert len(sqlite_db.get_tickets_df()) == 1


def test_saving_exclusions_changes_the_numbers(client, sqlite_db):
    login(client)
    sqlite_db.save_day_tickets(
        "2026-09-01", make_tickets("2026-09-01", [100], items="Sweet Cream"),
        "Gardena")

    client.post("/admin/settings", data={
        "csrf_token": token_from(client, "/admin/settings"),
        "action": "exclusions", "excluded_items": "cream",
    }, follow_redirects=True)

    assert sqlite_db.get_excluded_item_keywords() == ["cream"]
    assert sqlite_db.get_tickets_df().empty


def _csv_with_delivery():
    """Counter orders plus the three delivery platforms, as Square exports."""
    rows = ["Ticket Name,Order Source,Number of Items,Items in Ticket,"
            "Completion Time (seconds),Time Created,Time Completed,Device Name"]
    for i, (src, secs) in enumerate([
            ("Register", 100), ("Register", 200), ("Register", 300),
            ("DoorDash", 900), ("Uber Eats", 800), ("Postmates", 700)]):
        rows.append(f"T{i},{src},2,\"Latte\",{secs},"
                    f"2026-09-01 09:0{i}:00,2026-09-01 09:3{i}:00,KDS1")
    return "\n".join(rows).encode()


def test_delivery_orders_are_excluded_from_upload_and_history_alike(client, sqlite_db):
    """Both filters, one rule — the report and the stored day must agree."""
    login(client)
    sqlite_db.set_setting(sqlite_db.EXCLUDED_SOURCES_KEY, "uber, doordash, postmates")

    page = client.post("/analyze", data={
        "csrf_token": token_from(client, "/"),
        "location": "Gardena",
        "report": (io.BytesIO(_csv_with_delivery()), "day.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)
    html = page.get_data(as_text=True)

    assert ">3<" in html                      # the counter orders only
    assert "15:00" not in html                # not the 900s DoorDash ticket
    assert sqlite_db.get_daily_summary()[0]["total"] == 3
    # All six rows are still on file, so the rule stays reversible.
    assert sqlite_db.get_excluded_ticket_summary([], ["uber"])["count"] == 1


def test_settings_lists_the_sources_actually_in_the_data(client, sqlite_db):
    login(client)
    sqlite_db.save_day_tickets("2026-09-01", pd.concat([
        make_tickets("2026-09-01", [100], source="Register"),
        make_tickets("2026-09-01", [900], source="Uber Eats"),
    ], ignore_index=True), "Gardena")

    html = client.get("/admin/settings").get_data(as_text=True)
    assert "Uber Eats" in html and "Register" in html


def test_saving_source_exclusions_changes_the_numbers(client, sqlite_db):
    login(client)
    sqlite_db.save_day_tickets("2026-09-01", pd.concat([
        make_tickets("2026-09-01", [100], source="Register"),
        make_tickets("2026-09-01", [900], source="Uber Eats"),
    ], ignore_index=True), "Gardena")

    client.post("/admin/settings", data={
        "csrf_token": token_from(client, "/admin/settings"),
        "action": "exclusions", "excluded_items": "", "excluded_sources": "uber",
    }, follow_redirects=True)

    assert sqlite_db.get_excluded_order_sources() == ["uber"]
    assert len(sqlite_db.get_tickets_df()) == 1


def test_saving_one_rule_does_not_wipe_the_other(client, sqlite_db):
    """Both fields post together; a blank one must not silently clear the other."""
    login(client)
    client.post("/admin/settings", data={
        "csrf_token": token_from(client, "/admin/settings"),
        "action": "exclusions",
        "excluded_items": "cream", "excluded_sources": "uber",
    }, follow_redirects=True)

    assert sqlite_db.get_excluded_item_keywords() == ["cream"]
    assert sqlite_db.get_excluded_order_sources() == ["uber"]


# --- history date presets -----------------------------------------------------

def test_history_offers_date_shortcuts(client, sqlite_db):
    login(client)
    today = dt.date.today()
    sqlite_db.save_day_tickets(today.isoformat(),
                               make_tickets(today.isoformat(), [100]), "Gardena")

    html = client.get("/history").get_data(as_text=True)
    for label in ("Today", "Yesterday", "This week", "Last week",
                  "Last 30 days", "All time"):
        assert f">{label}</a>" in html, f"missing preset {label}"


def test_presets_use_the_real_calendar_not_the_newest_data(client, sqlite_db):
    """"Yesterday" must mean yesterday even if the store was shut then."""
    login(client)
    old = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    sqlite_db.save_day_tickets(old, make_tickets(old, [100]), "Gardena")

    html = client.get("/history").get_data(as_text=True)
    yesterday = (dt.date.today() - dt.timedelta(days=1)).isoformat()
    assert f"from={yesterday}&amp;to={yesterday}" in html


def test_a_preset_click_keeps_the_location_filter(client, sqlite_db):
    """Clicking Yesterday from the Gardena tab must not silently widen to both."""
    login(client)
    today = dt.date.today().isoformat()
    sqlite_db.save_day_tickets(today, make_tickets(today, [100]), "Gardena")

    html = client.get("/history?location=Gardena").get_data(as_text=True)
    assert "location=Gardena" in html and "from=" in html


def test_an_empty_range_still_shows_the_shortcuts(client, sqlite_db):
    """
    A preset can land on days with no tickets. Without the picker still on
    screen there is no way back except editing the URL.
    """
    login(client)
    today = dt.date.today().isoformat()
    sqlite_db.save_day_tickets(today, make_tickets(today, [100]), "Gardena")

    future = (dt.date.today() + dt.timedelta(days=5)).isoformat()
    html = client.get(f"/history?from={future}&to={future}").get_data(as_text=True)

    assert "Yesterday</a>" in html            # shortcuts still there
    assert "No tickets between" in html
    assert "No data yet" not in html          # not the never-uploaded state


def test_the_never_uploaded_state_is_unchanged(client, sqlite_db):
    login(client)
    html = client.get("/history").get_data(as_text=True)
    assert "No data yet" in html
    assert "Yesterday</a>" not in html        # nothing to filter yet


def test_the_active_preset_is_marked(client, sqlite_db):
    login(client)
    today = dt.date.today().isoformat()
    sqlite_db.save_day_tickets(today, make_tickets(today, [100]), "Gardena")

    html = client.get(f"/history?from={today}&to={today}").get_data(as_text=True)
    active = re.search(r'background:var\(--green\)[^>]*>\s*Today\s*</a>', html)
    assert active, "the Today shortcut should show as selected"


# --- trends -------------------------------------------------------------------

def test_trends_page_renders_months(client, sqlite_db):
    login(client)
    for d in ("2026-07-10", "2026-08-10"):
        sqlite_db.save_day_tickets(d, make_tickets(d, [100] * 4), "Gardena")
    html = client.get("/trends").get_data(as_text=True)
    assert "Jul 2026" in html and "Aug 2026" in html


def test_trends_all_tab_draws_each_store(client, sqlite_db):
    """A gain at one store must not be able to hide a slide at the other."""
    login(client)
    sqlite_db.save_day_tickets("2026-08-10", make_tickets("2026-08-10", [100]), "Gardena")
    sqlite_db.save_day_tickets("2026-08-10", make_tickets("2026-08-10", [100]), "Koreatown")
    html = client.get("/trends").get_data(as_text=True)
    for name in ("All locations", "Gardena", "Koreatown"):
        assert f'"name": "{name}"' in html


def test_trends_location_tab_filters(client, sqlite_db):
    login(client)
    sqlite_db.save_day_tickets("2026-07-10", make_tickets("2026-07-10", [100]), "Gardena")
    sqlite_db.save_day_tickets("2026-08-10", make_tickets("2026-08-10", [100]), "Koreatown")
    html = client.get("/trends?location=Koreatown").get_data(as_text=True)
    assert "Aug 2026" in html and "Jul 2026" not in html


def test_a_month_row_opens_that_month_in_history(client, sqlite_db):
    login(client)
    sqlite_db.save_day_tickets("2026-02-10", make_tickets("2026-02-10", [100]), "Gardena")
    html = client.get("/trends?location=Gardena").get_data(as_text=True)
    assert "from=2026-02-01" in html and "to=2026-02-28" in html
    assert "location=Gardena" in html


def test_trends_empty_state(client, sqlite_db):
    login(client)
    html = client.get("/trends").get_data(as_text=True)
    assert "No data yet" in html


def test_trends_ignores_an_unknown_location(client, sqlite_db):
    """A hand-edited URL should fall back to All, not return a blank page."""
    login(client)
    sqlite_db.save_day_tickets("2026-08-10", make_tickets("2026-08-10", [100]), "Gardena")
    html = client.get("/trends?location=Nowhere").get_data(as_text=True)
    assert "Aug 2026" in html


def test_trends_requires_login(client):
    r = client.get("/trends")
    assert r.status_code in (301, 302) and "/login" in r.headers["Location"]


# --- history default range ------------------------------------------------------

def _days_ago(n):
    return (dt.date.today() - dt.timedelta(days=n)).isoformat()


def test_history_opens_on_month_to_date(client, sqlite_db):
    """All of history on arrival made the page slower every month."""
    login(client)
    today = dt.date.today().isoformat()
    old   = _days_ago(70)                       # always a previous month
    sqlite_db.save_day_tickets(today, make_tickets(today, [100] * 3), "Gardena")
    sqlite_db.save_day_tickets(old,   make_tickets(old,   [100] * 7), "Gardena")

    html = client.get("/history").get_data(as_text=True)
    assert f"<strong style=\"color:var(--green);\">{today}</strong>" in html
    # The day-by-day table shows this month only; the old day is reachable
    # through All time, but not loaded.
    assert f"<strong style=\"color:var(--green);\">{old}</strong>" not in html
    assert re.search(r'background:var\(--green\)[^>]*>\s*Month to date\s*</a>', html)


def test_an_empty_month_to_date_keeps_the_shortcuts(client, sqlite_db):
    """Early in a month there may be nothing yet; the way out must stay."""
    login(client)
    old = _days_ago(70)
    sqlite_db.save_day_tickets(old, make_tickets(old, [100]), "Gardena")

    html = client.get("/history").get_data(as_text=True)
    assert "No tickets between" in html
    assert "All time</a>" in html
    assert "No data yet" not in html


def test_date_inputs_accept_the_range_being_shown(client, sqlite_db):
    """
    A date input refuses to submit a value past its own max, silently. With
    "to" defaulting to today and the newest data from last week, Apply would
    stop working.
    """
    login(client)
    old = _days_ago(70)
    sqlite_db.save_day_tickets(old, make_tickets(old, [100]), "Gardena")

    html = client.get("/history").get_data(as_text=True)
    today = dt.date.today().isoformat()
    for name in ("from", "to"):
        tag = re.search(rf'<input type="date" name="{name}"[^>]*>', html).group(0)
        lo  = re.search(r'min="([^"]*)"', tag).group(1)
        hi  = re.search(r'max="([^"]*)"', tag).group(1)
        val = re.search(r'value="([^"]*)"', tag).group(1)
        assert lo <= val <= hi, f"{name}={val} outside [{lo}, {hi}]"
    assert f'max="{today}"' in html


def test_multi_day_upload_lands_on_the_uploaded_range(client, sqlite_db):
    """A backfill of last month must not land on a month-to-date page."""
    login(client)
    d1, d2 = _days_ago(70), _days_ago(69)
    rows = ["Ticket Name,Order Source,Number of Items,Items in Ticket,"
            "Completion Time (seconds),Time Created,Time Completed,Device Name"]
    for i, d in enumerate((d1, d2)):
        rows.append(f"T{i},Register,1,Latte,100,{d} 09:00:00,{d} 09:01:40,KDS1")

    r = client.post("/analyze", data={
        "csrf_token": token_from(client, "/"),
        "location": "Koreatown",
        "report": (io.BytesIO("\n".join(rows).encode()), "two.csv"),
    }, content_type="multipart/form-data")

    loc = r.headers["Location"]
    assert f"from={d1}" in loc and f"to={d2}" in loc and "location=Koreatown" in loc


# --- dict-method names in templates ----------------------------------------------

def _slow_lattes_fast_bagels(db, day="2026-09-01"):
    df = pd.concat([make_tickets(day, [500] * 30, items="Oat Latte"),
                    make_tickets(day, [100] * 30, items="Plain Bagel", start_minute=40)],
                   ignore_index=True)
    db.save_day_tickets(day, df, "Gardena")


def test_day_page_lists_the_items_on_over_target_tickets(client, sqlite_db):
    """`t.items` resolved to dict.items and printed '<built-in method items…>'."""
    login(client)
    _slow_lattes_fast_bagels(sqlite_db)
    html = client.get("/day/2026-09-01").get_data(as_text=True)
    assert "built-in method" not in html
    assert "Oat Latte" in html


def test_upload_report_lists_the_items_on_over_target_tickets(client, sqlite_db):
    login(client)
    rows = ["Ticket Name,Order Source,Number of Items,Items in Ticket,"
            "Completion Time (seconds),Time Created,Time Completed,Device Name"]
    for i in range(5):
        rows.append(f"T{i},Register,1,\"Oat Latte\",500,"
                    f"2026-09-01 09:0{i}:00,2026-09-01 09:1{i}:00,KDS1")
    html = client.post("/analyze", data={
        "csrf_token": token_from(client, "/"),
        "location": "Gardena",
        "report": (io.BytesIO("\n".join(rows).encode()), "day.csv"),
    }, content_type="multipart/form-data", follow_redirects=True).get_data(as_text=True)
    assert "built-in method" not in html
    assert "Oat Latte" in html


def test_loss_drivers_shows_problem_items(client, sqlite_db):
    """
    `drivers.items` was dict.items too, so has_data read as false and the
    section always said there was not enough data, however much there was.
    """
    login(client)
    _slow_lattes_fast_bagels(sqlite_db)
    html = client.get("/drivers?from=2026-09-01&to=2026-09-01").get_data(as_text=True)
    assert "Not enough repeated items" not in html
    assert "<th>Lift</th>" in html and "Oat Latte" in html
    assert re.search(r"Baseline over-target rate: <strong>\d+(\.\d+)?%</strong>", html)


def test_no_template_reads_a_dict_method_name_as_a_field():
    """
    Jinja's `x.name` tries the attribute before the key, so on a dict any
    field sharing a method's name — items, keys, values, get, update, pop,
    copy — silently becomes that method. Use x['name'] for those.
    """
    from pathlib import Path
    names = "items|keys|values|get|update|pop|copy|clear|setdefault|popitem"
    pattern = re.compile(rf"\{{[{{%][^}}]*?\b\w+\.({names})\b(?!\s*\()")
    offenders = []
    for path in Path("app/templates").glob("*.html"):
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if pattern.search(line):
                offenders.append(f"{path.name}:{n}: {line.strip()}")
    assert not offenders, "\n".join(offenders)


@pytest.mark.parametrize("today,this_week,last_week", [
    ("2026-09-16", ("2026-09-13", "2026-09-16"), ("2026-09-06", "2026-09-12")),
    ("2026-09-13", ("2026-09-13", "2026-09-13"), ("2026-09-06", "2026-09-12")),
    ("2026-09-12", ("2026-09-06", "2026-09-12"), ("2026-08-30", "2026-09-05")),
])
def test_history_weeks_run_sunday_to_saturday(monkeypatch, today, this_week, last_week):
    import datetime
    import app.routes as routes

    class FixedDate(datetime.date):
        @classmethod
        def today(cls):
            return cls.fromisoformat(today)

    monkeypatch.setattr(routes, "date", FixedDate)
    presets = {p["label"]: (p["from"], p["to"])
               for p in routes._date_presets(None, None, "2026-01-01", "2026-09-30")}
    assert presets["This week"] == this_week
    assert presets["Last week"] == last_week
