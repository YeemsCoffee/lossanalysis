"""Sessions, login throttling, redirects, password rules and headers."""
import re

import pytest

from conftest import login, token_from

EMAIL = "admin@yeemscoffee.com"


def attempt(client, email=EMAIL, password="wrong", next_=None):
    return client.post("/login" + (f"?next={next_}" if next_ else ""), data={
        "csrf_token": token_from(client, "/login"),
        "email": email, "password": password})


def test_disabling_an_account_ends_its_session(client, sqlite_db):
    login(client)
    assert client.get("/history").status_code == 200
    sqlite_db.set_user_active(1, False)
    assert client.get("/history").status_code == 302


def test_password_change_ends_sessions_and_cancels_links(client, sqlite_db):
    login(client)
    links = [sqlite_db.create_reset_token(1) for _ in range(2)]
    sqlite_db.update_user_password(1, "brand-new-pass")
    assert client.get("/history").status_code == 302
    assert not any(sqlite_db.get_valid_reset_token(t) for t in links)
    login(client, password="brand-new-pass")
    assert client.get("/history").status_code == 200


def test_old_style_or_forged_session_ids_are_refused(client):
    for uid in ("1", "1:", "1:" + "0" * 32, "x"):
        with client.session_transaction() as s:
            s["_user_id"] = uid
        assert client.get("/history").status_code == 302


@pytest.mark.parametrize("email", [EMAIL, "nobody@example.com"])
def test_repeated_failures_lock_that_email_only(client, sqlite_db, email):
    sqlite_db.create_user("other@yeemscoffee.com", "O", "pw12345678")
    assert [attempt(client, email).status_code for _ in range(11)] == [200] * 10 + [429]
    assert attempt(client, email, "pw12345678").status_code == 429
    assert attempt(client, "other@yeemscoffee.com", "pw12345678").status_code == 302


def test_lock_expires_and_password_reset_clears_it(db, monkeypatch):
    db.create_user("a@x.co", "A", "pw12345678")
    for _ in range(3):
        db.record_failed_login("a@x.co", 15)
    assert db.count_failed_logins("a@x.co", 15) == 3
    db.update_user_password(db.get_user_by_email("a@x.co").id, "another-pass")
    assert db.count_failed_logins("a@x.co", 15) == 0

    db.record_failed_login("a@x.co", 15)
    later = db.time.time() + 15 * 60 + 1
    monkeypatch.setattr(db.time, "time", lambda: later)
    assert db.count_failed_logins("a@x.co", 15) == 0


def test_success_resets_the_count(client, sqlite_db):
    for _ in range(9):
        attempt(client)
    assert attempt(client, password="pw12345678").status_code == 302
    assert sqlite_db.count_failed_logins(EMAIL, 15) == 0


@pytest.mark.parametrize("target,expected", [
    ("/history?from=2026-09-01", "/history?from=2026-09-01"),
    ("https://evil.example", "/"), ("//evil.example", "/"),
    ("/%5Cevil.example", "/"), ("/%09/evil.example", "/"),
    ("javascript:alert(1)", "/"), ("evil.example", "/"),
])
def test_login_only_redirects_within_the_site(client, target, expected):
    r = attempt(client, password="pw12345678", next_=target)
    assert r.headers["Location"] == expected


def test_unknown_email_still_checks_a_hash(monkeypatch):
    import app.security as security
    seen = []
    monkeypatch.setattr(security, "check_password_hash",
                        lambda h, p: seen.append(h) or True)
    assert security.verify_login(None, "x") is False
    assert len(seen) == 1


def test_short_passwords_are_refused_for_new_accounts(client, sqlite_db):
    login(client)
    client.post("/admin/users/create", data={
        "csrf_token": token_from(client, "/admin/users"),
        "email": "s@x.co", "name": "S", "password": "1234567"})
    assert sqlite_db.get_user_by_email("s@x.co") is None


def test_headers_and_nonce(client):
    r = client.get("/login")
    csp = r.headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in re.search(r"script-src[^;]*", csp).group(0)
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert "Strict-Transport-Security" not in r.headers       # plain HTTP
    assert "Strict-Transport-Security" in client.get(
        "/login", base_url="https://localhost").headers
    assert client.get("/login").headers["Content-Security-Policy"] != csp


def test_templates_have_nothing_the_policy_would_block():
    from pathlib import Path
    for path in (Path(__file__).parent.parent / "app/templates").glob("*.html"):
        html = path.read_text(encoding="utf-8")
        assert not re.search(r'\son[a-z]+="', html), path.name
        assert "<script>" not in html, path.name
        assert 'src="http' not in html, path.name
