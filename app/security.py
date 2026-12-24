"""Login throttling, safe redirects and browser security headers."""

import secrets

from flask import g, request
from werkzeug.security import check_password_hash, generate_password_hash

MIN_PASSWORD_LENGTH = 8

# Per account rather than per address: behind CloudFront and nginx the address
# the app sees is a proxy's, so limiting by it would lock everyone out at once.
MAX_FAILED_LOGINS    = 10
LOGIN_WINDOW_MINUTES = 15

# Checked when there is no such account, so that a wrong email takes as long
# to reject as a wrong password and the timing gives nothing away.
_DUMMY_HASH = generate_password_hash(secrets.token_hex(16))


def verify_login(user, password):
    """True if this is an active user's password. Same cost either way."""
    matches = check_password_hash(user.password_hash if user else _DUMMY_HASH,
                                  password)
    return bool(user and user.is_active and matches)


def safe_next(target, fallback):
    """
    target if it is a path on this site, otherwise fallback.

    Browsers read "//host" and "/\\host" as another site, and drop tabs and
    newlines before deciding, so all of those are refused.
    """
    if (target and target.startswith("/") and not target.startswith("//")
            and "\\" not in target
            and not any(ord(ch) < 32 or ord(ch) == 127 for ch in target)):
        return target
    return fallback


def csp_nonce():
    """This response's one-off token marking our own inline scripts."""
    if "csp_nonce" not in g:
        g.csp_nonce = secrets.token_urlsafe(16)
    return g.csp_nonce


def add_security_headers(response):
    # Inline styles stay allowed: the templates and Plotly both rely on them.
    # Scripts need the nonce or to come from our own static files, so inline
    # event handlers (onclick=...) do not run — see static/js/app.js.
    response.headers.setdefault("Content-Security-Policy", "; ".join([
        "default-src 'self'",
        f"script-src 'self' 'nonce-{csp_nonce()}'",
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
        "font-src 'self' https://fonts.gstatic.com",
        "img-src 'self' data: blob:",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]))
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    # Not "no-referrer": the CSRF check needs a Referer on our own HTTPS posts.
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if request.is_secure:
        response.headers.setdefault("Strict-Transport-Security",
                                    "max-age=31536000")
    return response
