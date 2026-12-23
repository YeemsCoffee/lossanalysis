"""Weekly meeting page: automatic figures, saved notes, and who may edit."""
import re
from datetime import date

import pytest

from conftest import login, make_tickets, token_from

WEEK = "2026-09-06"            # a Sunday
URL  = f"/meeting?location=Gardena&week={WEEK}"


def save(client, location="Gardena", week=WEEK, **fields):
    data = {"csrf_token": token_from(client, URL), "location": location,
            "week": week, **fields}
    return client.post("/meeting", data=data, follow_redirects=True)


def test_resolve_week():
    from app.meeting import resolve_week
    wed = date(2026, 9, 16)
    assert resolve_week(None, wed) == date(2026, 9, 6)           # last week
    assert resolve_week("nonsense", wed) == date(2026, 9, 6)
    assert resolve_week("2026-09-06", wed) == date(2026, 9, 6)   # Sunday
    assert resolve_week("2026-09-12", wed) == date(2026, 9, 6)   # Saturday
    assert resolve_week("2027-01-01", wed) == date(2026, 9, 13)  # capped
    # On a Sunday, the week that ended yesterday is the one to review.
    assert resolve_week(None, date(2026, 9, 13)) == date(2026, 9, 6)


def test_monday_weeks_are_refiled_under_sunday(db):
    db.save_meeting_entries("Gardena", "2026-09-07", {"safety": ("", "old")}, "Ann")
    db.save_meeting_entries("Gardena", "2026-09-13", {"safety": ("", "new")}, "Ann")
    db.init_db()
    db.init_db()
    assert db.get_meeting_entries("Gardena", "2026-09-06")["safety"]["note"] == "old"
    assert db.get_meeting_entries("Gardena", "2026-09-07") == {}
    assert db.get_meeting_entries("Gardena", "2026-09-13")["safety"]["note"] == "new"


def test_metrics_cover_exactly_one_store_week(db):
    from importlib import reload
    import app.meeting as meeting
    reload(meeting)
    db.save_day_tickets("2026-09-05", make_tickets("2026-09-05", [5000]), "Gardena")
    db.save_day_tickets("2026-09-06", make_tickets("2026-09-06", [100, 294, 295]), "Gardena")
    db.save_day_tickets("2026-09-12", make_tickets("2026-09-12", [600, 601, 400, 100, 100]), "Gardena")
    db.save_day_tickets("2026-09-13", make_tickets("2026-09-13", [5000]), "Gardena")
    db.save_day_tickets("2026-09-08", make_tickets("2026-09-08", [5000]), "Koreatown")

    m = meeting.week_metrics(date(2026, 9, 6), "Gardena", 294, 85)
    assert (m["total"], m["on_time"], m["pct"], m["met"]) == (8, 4, 50.0, False)
    assert [(c["date"], c["ticket_count"]) for c in m["losses"]] == [("2026-09-12", 3)]
    assert (m["longest_fmt"], m["longest_met"], m["past_longest"]) == ("10:01", False, 1)
    assert meeting.week_metrics(date(2026, 8, 2), "Gardena", 294, 85) is None


def test_losses_are_the_three_biggest_clusters_of_the_week(db):
    from importlib import reload
    import app.meeting as meeting
    reload(meeting)
    # Cluster sizes by day; the slowest single ticket is in no cluster.
    days = {"07": [400] * 3, "08": [350] * 6, "09": [500] * 3,
            "10": [300] * 4, "11": [3000, 100, 100]}
    for d, durations in days.items():
        day = f"2026-09-{d}"
        db.save_day_tickets(day, make_tickets(day, durations), "Gardena")
    db.save_day_tickets("2026-09-08", make_tickets("2026-09-08", [900] * 9), "Koreatown")

    losses = meeting.week_metrics(date(2026, 9, 6), "Gardena", 294, 85)["losses"]
    # Ties on size go to the slower cluster.
    assert [(c["date"][-2:], c["ticket_count"]) for c in losses] == [
        ("08", 6), ("10", 4), ("09", 3)]
    assert losses[0]["day"] == "Tuesday, September 8"


def test_longest_ticket_says_when_it_happened(client, sqlite_db):
    sqlite_db.save_day_tickets("2026-09-08", make_tickets("2026-09-08", [100, 700]), "Gardena")
    sqlite_db.save_day_tickets("2026-09-10", make_tickets(
        "2026-09-10", [100, 100, 905], hour=13), "Gardena")
    login(client)
    html = client.get(URL).get_data(as_text=True)
    assert "15:05" in html and "Thursday, September 10, 1:02 PM" in html


def test_entries_upsert_per_store_and_week(db):
    db.save_meeting_entries("Gardena", WEEK, {"quality": ("✅", "a")}, "Ann")
    db.save_meeting_entries("Gardena", WEEK, {"quality": ("❌", "b")}, "Bo")
    row = db.get_meeting_entries("Gardena", WEEK)["quality"]
    assert (row["mark"], row["note"], row["updated_by"]) == ("❌", "b", "Bo")
    assert db.get_meeting_entries("Koreatown", WEEK) == {}
    assert db.get_meeting_entries("Gardena", "2026-09-13") == {}


def test_page_requires_login(client):
    assert client.get(URL).status_code == 302


def test_page_shows_every_topic_and_figures(client, sqlite_db):
    from app.meeting import TOPICS
    sqlite_db.save_day_tickets(WEEK, make_tickets(WEEK, [100] * 9 + [700] * 3), "Gardena")
    login(client)
    html = client.get(URL).get_data(as_text=True)
    for t in TOPICS:
        assert f'name="note_{t["key"]}"' in html
    assert "75.0%" in html and "3 tickets in a row" in html
    assert "No ticket data" in client.get(
        f"/meeting?location=Koreatown&week={WEEK}").get_data(as_text=True)


def test_notes_save_and_are_escaped(client):
    login(client)
    html = save(client, note_recognition="<b>Sam</b>\r\ngreat week",
                mark_quality="✅", note_quality="").get_data(as_text=True)
    assert "Meeting notes saved" in html
    assert "&lt;b&gt;Sam&lt;/b&gt;\ngreat week" in html
    assert re.search(r'value="✅" selected', html)


def test_unknown_mark_is_dropped(client, sqlite_db):
    login(client)
    save(client, mark_quality="💥", note_quality="x")
    assert sqlite_db.get_meeting_entries("Gardena", WEEK)["quality"]["mark"] == ""


def test_stale_page_does_not_wipe_other_topics(client, sqlite_db):
    login(client)
    save(client, note_safety="from Ann")
    # Bo loaded the page before Ann saved, and edits something else.
    save(client, note_safety="", was_note_safety="", note_overtime="2 hrs")
    saved = sqlite_db.get_meeting_entries("Gardena", WEEK)
    assert saved["safety"]["note"] == "from Ann"
    assert saved["overtime"]["note"] == "2 hrs"


def test_note_can_be_cleared(client, sqlite_db):
    login(client)
    save(client, note_safety="oops")
    save(client, note_safety="", was_note_safety="oops")
    assert sqlite_db.get_meeting_entries("Gardena", WEEK)["safety"]["note"] == ""


@pytest.mark.parametrize("location,status", [("Koreatown", 200), ("Gardena", 403)])
def test_store_manager_edits_only_their_store(client, sqlite_db, location, status):
    sqlite_db.create_user("k@yeemscoffee.com", "K", "pw12345678", location="Koreatown")
    login(client, "k@yeemscoffee.com")
    # Read-only page still renders, with no fields to fill in.
    assert 'name="note_safety"' not in client.get(URL).get_data(as_text=True)
    assert save(client, location=location, note_safety="x").status_code == status
    assert bool(sqlite_db.get_meeting_entries(location, WEEK)) == (status == 200)


def test_save_rejects_unknown_store(client):
    login(client)
    assert save(client, location="Nowhere", note_safety="x").status_code == 400
