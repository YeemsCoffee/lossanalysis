"""
Database layer.
- Local dev  : SQLite (history.db in project root)
- Production : PostgreSQL via DATABASE_URL environment variable

All SQL is written with ? placeholders; _adapt() converts to %s for Postgres.
"""

import hashlib
import json
import os
import sqlite3
import time
import pandas as pd
from pathlib import Path
from datetime import datetime, timedelta
from contextlib import contextmanager

try:
    import psycopg2
    import psycopg2.extras
    import psycopg2.pool
    HAS_PSYCOPG2 = True
except ImportError:
    HAS_PSYCOPG2 = False

DATABASE_URL = os.environ.get("DATABASE_URL", "")
DB_PATH      = Path(__file__).resolve().parent.parent / "history.db"
TARGET_SECONDS = 294
IS_POSTGRES  = bool(DATABASE_URL)
POOL_MAX     = int(os.environ.get("DB_POOL_MAX", "4"))


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _adapt(sql: str) -> str:
    """Translate ? placeholders to %s for PostgreSQL."""
    return sql.replace("?", "%s") if IS_POSTGRES else sql


_pool     = None
_pool_pid = None


def _get_pool():
    """
    Return this process's connection pool, creating it on first use.

    Gunicorn forks workers, and a pool built before the fork would hand out
    sockets shared between processes — so the pool is keyed to the pid and
    rebuilt if we find ourselves in a child that inherited one.
    """
    global _pool, _pool_pid
    pid = os.getpid()
    if _pool is None or _pool_pid != pid:
        _pool     = psycopg2.pool.ThreadedConnectionPool(1, POOL_MAX, DATABASE_URL)
        _pool_pid = pid
    return _pool


@contextmanager
def _get_cursor():
    """
    Yield a DB cursor; commit on clean exit, rollback + reraise on error.
    Both backends yield dict-like rows (sqlite3.Row / psycopg2 RealDictCursor).
    """
    if IS_POSTGRES:
        pool = _get_pool()
        conn = pool.getconn()
        try:
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            try:
                yield cur
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass  # already broken; the original error is the useful one
                raise
            finally:
                cur.close()
        finally:
            # Don't hand a connection that died mid-query back to the pool.
            pool.putconn(conn, close=bool(conn.closed))
    else:
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        cur  = conn.cursor()
        try:
            yield cur
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_schema_ready = False


def _ensure_schema():
    """
    Make sure the schema exists before running a query.

    init_db() also runs at boot, but that can fail (an unreachable RDS, a
    security group not open yet) and it only logs a warning — so the first
    query in each worker retries it. Once it succeeds this is a no-op; it
    used to re-run the full DDL against RDS on every single query.
    """
    if not _schema_ready:
        init_db()


def init_db():
    """Create tables and indexes if they don't exist; seed admin if needed."""
    global _schema_ready
    if IS_POSTGRES:
        pk = "SERIAL PRIMARY KEY"
    else:
        pk = "INTEGER PRIMARY KEY AUTOINCREMENT"

    with _get_cursor() as cur:
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS tickets (
                id              {pk},
                report_date     TEXT    NOT NULL,
                location        TEXT,
                ticket_name     TEXT,
                order_source    TEXT,
                num_items       INTEGER,
                items           TEXT,
                duration        INTEGER,
                time_created    TEXT,
                time_completed  TEXT,
                device_name     TEXT,
                uploaded_at     TEXT
            )
        """)
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_report_date ON tickets(report_date)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_location ON tickets(location)"
        )

        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS users (
                id            {pk},
                email         TEXT    NOT NULL UNIQUE,
                name          TEXT    NOT NULL,
                password_hash TEXT    NOT NULL,
                is_admin      INTEGER NOT NULL DEFAULT 0,
                is_active     INTEGER NOT NULL DEFAULT 1,
                created_at    TEXT    NOT NULL,
                last_login_at TEXT,
                location      TEXT
            )
        """)

        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS password_reset_tokens (
                id         {pk},
                user_id    INTEGER NOT NULL,
                token      TEXT    NOT NULL UNIQUE,
                expires_at TEXT    NOT NULL,
                used       INTEGER NOT NULL DEFAULT 0
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS failed_logins (
                email TEXT   NOT NULL,
                at    BIGINT NOT NULL
            )
        """)
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_failed_logins ON failed_logins(email, at)"
        )

        # Weekly meeting notes: one row per store, week and agenda topic.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS meeting_entries (
                location   TEXT NOT NULL,
                week_start TEXT NOT NULL,
                topic      TEXT NOT NULL,
                mark       TEXT NOT NULL DEFAULT '',
                note       TEXT NOT NULL DEFAULT '',
                updated_by TEXT,
                updated_at TEXT,
                PRIMARY KEY (location, week_start, topic)
            )
        """)

        # Seed default settings
        if IS_POSTGRES:
            cur.execute("INSERT INTO settings (key, value) VALUES ('target_seconds', '294') ON CONFLICT DO NOTHING")
            cur.execute("INSERT INTO settings (key, value) VALUES ('target_pct', '85') ON CONFLICT DO NOTHING")
        else:
            cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('target_seconds', '294')")
            cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('target_pct', '85')")

    # Add location column to existing tables if it doesn't already exist
    _migrate_add_location_columns()
    _migrate_meeting_weeks_to_sunday()

    _schema_ready = True


def _migrate_meeting_weeks_to_sunday():
    """
    Meeting weeks first ran Monday-Sunday, and notes are filed under the
    week's first day. Refile any Monday week under the Sunday before it, or
    those notes would no longer show up. Does nothing once they are moved.
    """
    with _get_cursor() as cur:
        cur.execute("SELECT DISTINCT week_start FROM meeting_entries")
        for week in [dict(r)["week_start"] for r in cur.fetchall()]:
            day = datetime.strptime(week, "%Y-%m-%d")
            if day.weekday() == 0:
                cur.execute(
                    _adapt("UPDATE meeting_entries SET week_start = ? WHERE week_start = ?"),
                    ((day - timedelta(days=1)).strftime("%Y-%m-%d"), week))


def _migrate_add_location_columns():
    """Add location column to tickets and users tables if not present (migration)."""
    if IS_POSTGRES:
        with _get_cursor() as cur:
            cur.execute(
                "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS location TEXT"
            )
            cur.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS location TEXT"
            )
    else:
        # SQLite: no IF NOT EXISTS for ALTER TABLE — catch OperationalError if already exists
        for table in ("tickets", "users"):
            try:
                with _get_cursor() as cur:
                    cur.execute(f"ALTER TABLE {table} ADD COLUMN location TEXT")
            except Exception as e:
                if "duplicate column" in str(e).lower() or "already exists" in str(e).lower():
                    pass  # Column already exists — that's fine
                else:
                    raise


# ---------------------------------------------------------------------------
# Settings helpers
# ---------------------------------------------------------------------------

def get_setting(key: str, default: str = None) -> str:
    """Get a single setting value."""
    # Settings are often the first thing touched on a fresh database — the CLI
    # reads the target before it reads a ticket — so this cannot assume the
    # schema is already there the way a ticket query can.
    _ensure_schema()
    with _get_cursor() as cur:
        cur.execute(_adapt("SELECT value FROM settings WHERE key = ?"), (key,))
        row = cur.fetchone()
    return dict(row)["value"] if row else default


def set_setting(key: str, value: str):
    """Upsert a setting value."""
    _ensure_schema()
    if IS_POSTGRES:
        sql = "INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        with _get_cursor() as cur:
            cur.execute(sql, (key, value))
    else:
        with _get_cursor() as cur:
            cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))


SYNC_STATUS_KEY = "square_last_sync"


def record_sync_status(**fields):
    """
    Remember how the last Square sync went.

    Stored in settings rather than its own table: it is one row, and this keeps
    the sync from needing a migration. The point is that a sync which quietly
    stops working should be visible in the app, not only in a log file on the
    instance — stale data that still looks current is the failure that costs
    someone a decision.
    """
    fields.setdefault("at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    set_setting(SYNC_STATUS_KEY, json.dumps(fields))


def get_sync_status() -> dict:
    """The last recorded sync outcome, or {} if one has never run."""
    raw = get_setting(SYNC_STATUS_KEY)
    if not raw:
        return {}
    try:
        status = json.loads(raw)
    except (ValueError, TypeError):
        return {}

    at = status.get("at")
    if at:
        try:
            delta = datetime.now() - datetime.strptime(at, "%Y-%m-%d %H:%M:%S")
            status["minutes_ago"] = max(int(delta.total_seconds() // 60), 0)
        except ValueError:
            pass
    return status


def get_targets() -> dict:
    """Return current target_seconds and target_pct from settings."""
    return {
        "target_seconds": int(get_setting("target_seconds", "294")),
        "target_pct":     int(get_setting("target_pct",     "85")),
    }


# ---------------------------------------------------------------------------
# User model (Flask-Login compatible)
# ---------------------------------------------------------------------------

class User:
    def __init__(self, id, email, name, password_hash,
                 is_admin, is_active, created_at, last_login_at, location=None):
        self.id            = id
        self.email         = email
        self.name          = name
        self.password_hash = password_hash
        self.is_admin      = bool(is_admin)
        self._is_active    = bool(is_active)
        self.created_at    = created_at
        self.last_login_at = last_login_at
        self.location      = location or None

    # --- Flask-Login interface ---
    @property
    def is_authenticated(self):
        return True

    @property
    def is_active(self):
        return self._is_active

    @property
    def is_anonymous(self):
        return False

    def session_stamp(self):
        """Changes whenever the password does, which is what ends sessions."""
        return hashlib.sha256(self.password_hash.encode()).hexdigest()[:32]

    def get_id(self):
        return f"{self.id}:{self.session_stamp()}"

    # --- Factory ---
    @classmethod
    def from_row(cls, row):
        if row is None:
            return None
        d = dict(row)
        return cls(
            id            = d["id"],
            email         = d["email"],
            name          = d["name"],
            password_hash = d["password_hash"],
            is_admin      = d["is_admin"],
            is_active     = d["is_active"],
            created_at    = d["created_at"],
            last_login_at = d.get("last_login_at"),
            location      = d.get("location"),
        )


# ---------------------------------------------------------------------------
# User CRUD
# ---------------------------------------------------------------------------

def get_user_by_id(user_id: int):
    with _get_cursor() as cur:
        cur.execute(_adapt("SELECT * FROM users WHERE id = ?"), (user_id,))
        return User.from_row(cur.fetchone())


def get_user_by_email(email: str):
    with _get_cursor() as cur:
        cur.execute(_adapt("SELECT * FROM users WHERE email = ?"), (email.lower().strip(),))
        return User.from_row(cur.fetchone())


def create_user(email: str, name: str, password: str, is_admin: bool = False,
                location: str = None):
    from werkzeug.security import generate_password_hash
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _get_cursor() as cur:
        cur.execute(_adapt("""
            INSERT INTO users (email, name, password_hash, is_admin, is_active, created_at, location)
            VALUES (?, ?, ?, ?, 1, ?, ?)
        """), (email.lower().strip(), name.strip(),
               generate_password_hash(password),
               1 if is_admin else 0, now, location or None))


def update_last_login(user_id: int):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _get_cursor() as cur:
        cur.execute(_adapt("UPDATE users SET last_login_at = ? WHERE id = ?"),
                    (now, user_id))


def set_user_active(user_id: int, active: bool):
    with _get_cursor() as cur:
        cur.execute(_adapt("UPDATE users SET is_active = ? WHERE id = ?"),
                    (1 if active else 0, user_id))


def update_user_location(user_id: int, location):
    with _get_cursor() as cur:
        cur.execute(_adapt("UPDATE users SET location = ? WHERE id = ?"),
                    (location or None, user_id))


def list_users():
    with _get_cursor() as cur:
        cur.execute("SELECT * FROM users ORDER BY created_at ASC")
        return [User.from_row(r) for r in cur.fetchall()]


def update_user_password(user_id: int, new_password: str):
    """Set a password, cancelling every reset link and login lock it had."""
    from werkzeug.security import generate_password_hash
    with _get_cursor() as cur:
        cur.execute(_adapt("UPDATE users SET password_hash = ? WHERE id = ?"),
                    (generate_password_hash(new_password), user_id))
        cur.execute(_adapt("UPDATE password_reset_tokens SET used = 1 WHERE user_id = ?"),
                    (user_id,))
        cur.execute(_adapt("DELETE FROM failed_logins WHERE email ="
                           " (SELECT email FROM users WHERE id = ?)"), (user_id,))


# ---------------------------------------------------------------------------
# Failed logins (kept in the database so every worker sees the same count)
# ---------------------------------------------------------------------------

def record_failed_login(email: str, window_minutes: int):
    now = int(time.time())
    with _get_cursor() as cur:
        cur.execute(_adapt("DELETE FROM failed_logins WHERE at <= ?"),
                    (now - window_minutes * 60,))
        cur.execute(_adapt("INSERT INTO failed_logins (email, at) VALUES (?, ?)"),
                    (email[:254], now))


def count_failed_logins(email: str, window_minutes: int) -> int:
    with _get_cursor() as cur:
        cur.execute(_adapt("SELECT COUNT(*) AS n FROM failed_logins"
                           " WHERE email = ? AND at > ?"),
                    (email[:254], int(time.time()) - window_minutes * 60))
        return int(dict(cur.fetchone())["n"])


def clear_failed_logins(email: str):
    with _get_cursor() as cur:
        cur.execute(_adapt("DELETE FROM failed_logins WHERE email = ?"),
                    (email[:254],))


# ---------------------------------------------------------------------------
# Password reset tokens
# ---------------------------------------------------------------------------

def create_reset_token(user_id: int) -> str:
    import secrets
    from datetime import timedelta
    token      = secrets.token_urlsafe(32)
    expires_at = (datetime.now() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    with _get_cursor() as cur:
        cur.execute(_adapt("""
            INSERT INTO password_reset_tokens (user_id, token, expires_at, used)
            VALUES (?, ?, ?, 0)
        """), (user_id, token, expires_at))
    return token


def bulk_assign_location(location: str, overwrite: bool = False):
    """Assign a location to all tickets that have no location set.
    If overwrite=True, reassigns ALL tickets regardless of current location."""
    with _get_cursor() as cur:
        if overwrite:
            cur.execute(_adapt("UPDATE tickets SET location = ?"), (location,))
        else:
            cur.execute(
                _adapt("UPDATE tickets SET location = ? WHERE location IS NULL OR location = ''"),
                (location,)
            )
        return cur.rowcount


def get_valid_reset_token(token: str):
    """Return the token row if it exists, is unused, and hasn't expired."""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _get_cursor() as cur:
        cur.execute(_adapt("""
            SELECT * FROM password_reset_tokens
            WHERE token = ? AND used = 0 AND expires_at > ?
        """), (token, now))
        row = cur.fetchone()
    return dict(row) if row else None


def mark_token_used(token: str):
    with _get_cursor() as cur:
        cur.execute(_adapt("UPDATE password_reset_tokens SET used = 1 WHERE token = ?"),
                    (token,))


def seed_admin_if_needed():
    """
    On first boot, if no users exist and INITIAL_ADMIN_EMAIL + _PASSWORD are
    set in the environment, create the first admin account automatically.
    """
    email    = os.environ.get("INITIAL_ADMIN_EMAIL", "")
    password = os.environ.get("INITIAL_ADMIN_PASSWORD", "")
    if not email or not password:
        return
    try:
        with _get_cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM users")
            row = dict(cur.fetchone())
            count = row.get("cnt", 0)
        if count == 0:
            create_user(email, "Admin", password, is_admin=True)
    except Exception:
        pass  # Don't crash startup if seeding fails


# ---------------------------------------------------------------------------
# Ticket persistence
# ---------------------------------------------------------------------------

def save_day_tickets(report_date: str, df: pd.DataFrame, location: str = None):
    """Delete existing tickets for date (and location if provided), then insert the full new set."""
    _ensure_schema()
    uploaded_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Build the tuples off the columns directly — iterrows() boxes every row
    # into a Series, which dominates the cost on a month-sized upload.
    n       = len(df)
    devices = (df["Device Name"].astype(str) if "Device Name" in df.columns
               else pd.Series([""] * n, index=df.index))
    rows = list(zip(
        [report_date] * n,
        [location or None] * n,
        df["Ticket Name"].astype(str),
        df["Order Source"].astype(str),
        df["Number of Items"].astype(int),
        df["Items in Ticket"].astype(str),
        df["duration"].astype(int),
        df["Time Created"].astype(str),
        df["Time Completed"].astype(str),
        devices,
        [uploaded_at] * n,
    ))

    insert_sql = """
        INSERT INTO tickets
           (report_date, location, ticket_name, order_source, num_items, items,
            duration, time_created, time_completed, device_name, uploaded_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """
    with _get_cursor() as cur:
        if location:
            cur.execute(
                _adapt("DELETE FROM tickets WHERE report_date = ? AND location = ?"),
                (report_date, location)
            )
        else:
            cur.execute(_adapt("DELETE FROM tickets WHERE report_date = ?"), (report_date,))
        if not rows:
            return
        if IS_POSTGRES:
            # execute_values sends one multi-row INSERT; executemany would send
            # a separate round trip per ticket.
            psycopg2.extras.execute_values(
                cur,
                "INSERT INTO tickets"
                " (report_date, location, ticket_name, order_source, num_items,"
                "  items, duration, time_created, time_completed, device_name,"
                "  uploaded_at) VALUES %s",
                rows,
                page_size=1000,
            )
        else:
            cur.executemany(insert_sql, rows)


EXCLUDED_ITEMS_KEY   = "excluded_item_keywords"
EXCLUDED_SOURCES_KEY = "excluded_order_sources"

# Two ways a ticket can fail to be a customer order this kitchen should be
# judged on, each matched against a different column:
#
#   items         prep work that runs through the kitchen display, such as
#                 making creams at Gardena before open
#   order_source  third-party delivery, where the clock keeps running while
#                 a courier who has not arrived yet is waited on, so the
#                 ticket time measures the platform rather than the kitchen


def _get_keywords(key: str) -> list:
    raw = get_setting(key, "") or ""
    return [k.strip().lower() for k in raw.split(",") if k.strip()]


def get_excluded_item_keywords() -> list:
    """Item-name fragments that mark a ticket as prep work, not an order."""
    return _get_keywords(EXCLUDED_ITEMS_KEY)


def get_excluded_order_sources() -> list:
    """Order-source fragments that mark a ticket as third-party delivery."""
    return _get_keywords(EXCLUDED_SOURCES_KEY)


def _exclusion_clause(item_keywords=None, source_keywords=None) -> tuple:
    """
    SQL rejecting tickets matching any keyword. Returns (sql, params).

    Applied at query time rather than stamped on the row at import, so
    changing the rule re-scores every day at once — no re-sync, no
    re-upload, and no chance of the flag disagreeing with the current rule.

    LOWER() on both sides because LIKE is case-insensitive on SQLite and
    case-sensitive on Postgres, and a rule that worked locally but not in
    production would be a nasty thing to discover from a dashboard.
    """
    terms, params = [], []
    for keywords, column in ((item_keywords, "items"),
                             (source_keywords, "order_source")):
        for keyword in keywords or []:
            # COALESCE: a ticket with the column blank is missing data, not a
            # match. Dropping those would quietly lose real orders.
            terms.append(f"LOWER(COALESCE({column}, '')) LIKE ?")
            params.append(f"%{keyword}%")
    if not terms:
        return "", []
    return f"NOT ({' OR '.join(terms)})", params


def _ticket_filters(from_date: str = None, to_date: str = None,
                    location: str = None, include_excluded: bool = False) -> tuple:
    """Build the shared WHERE clause for ticket queries. Returns (sql, params)."""
    conditions, params = [], []
    if from_date:
        conditions.append("report_date >= ?")
        params.append(from_date)
    if to_date:
        conditions.append("report_date <= ?")
        params.append(to_date)
    if location:
        conditions.append("location = ?")
        params.append(location)
    if not include_excluded:
        clause, kw_params = _exclusion_clause(get_excluded_item_keywords(),
                                              get_excluded_order_sources())
        if clause:
            conditions.append(clause)
            params.extend(kw_params)
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    return where, params


# Hour-of-day out of the stored "YYYY-MM-DD HH:MM:SS" string. substr() with
# this signature behaves identically on SQLite and Postgres.
_HOUR_EXPR = "CAST(substr(time_created, 12, 2) AS INTEGER)"

# duration > target, as a 0/1 column both backends can SUM().
_OVER_EXPR = "SUM(CASE WHEN duration > ? THEN 1 ELSE 0 END)"


def get_daily_summary(from_date: str = None, to_date: str = None,
                      location: str = None, target_seconds: int = 294) -> list:
    """
    Per-day totals, aggregated by the database.

    The History page only ever needed these numbers, not the underlying
    tickets — this returns one row per day instead of thousands per day.
    """
    _ensure_schema()
    where, params = _ticket_filters(from_date, to_date, location)
    sql = f"""
        SELECT report_date,
               COUNT(*)            AS total,
               {_OVER_EXPR}        AS over_count,
               AVG(duration * 1.0) AS avg_seconds,
               MAX(duration)       AS longest_seconds
        FROM tickets{where}
        GROUP BY report_date
        ORDER BY report_date ASC
    """
    with _get_cursor() as cur:
        cur.execute(_adapt(sql), [target_seconds] + params)
        rows = [dict(r) for r in cur.fetchall()]

    for r in rows:
        r["total"]           = int(r["total"])
        r["over_count"]      = int(r["over_count"] or 0)
        r["avg_seconds"]     = float(r["avg_seconds"] or 0)
        r["longest_seconds"] = int(r["longest_seconds"] or 0)
    return rows


# "YYYY-MM" out of the stored "YYYY-MM-DD" report_date. substr() with this
# signature behaves identically on SQLite and Postgres.
_MONTH_EXPR = "substr(report_date, 1, 7)"


def get_monthly_summary(location: str = None, target_seconds: int = 294) -> list:
    """
    Per-month totals, oldest first.

    On-time rate is pooled — over-target tickets divided by all tickets in
    the month — not the mean of the daily rates. For a monthly trend that is
    the honest number: a quiet Sunday should not weigh as much as a slammed
    Saturday when judging the month.

    `days` is how many days in the month have data, so a partial month (the
    one in progress, or the first month on record) can be labelled as such
    instead of being mistaken for a slump or a spike.
    """
    _ensure_schema()
    where, params = _ticket_filters(location=location)
    sql = f"""
        SELECT {_MONTH_EXPR}              AS month,
               COUNT(*)                   AS total,
               {_OVER_EXPR}               AS over_count,
               AVG(duration * 1.0)        AS avg_seconds,
               COUNT(DISTINCT report_date) AS days
          FROM tickets{where}
      GROUP BY {_MONTH_EXPR}
      ORDER BY {_MONTH_EXPR} ASC
    """
    with _get_cursor() as cur:
        cur.execute(_adapt(sql), [target_seconds] + params)
        rows = [dict(r) for r in cur.fetchall()]

    for r in rows:
        r["total"]       = int(r["total"])
        r["over_count"]  = int(r["over_count"] or 0)
        r["avg_seconds"] = float(r["avg_seconds"] or 0)
        r["days"]        = int(r["days"])
    return rows


# Which columns a percentile may be grouped by. A whitelist rather than an
# f-string of whatever the caller passed: this goes straight into SQL.
_PERCENTILE_GROUPS = {
    "report_date": "report_date",
    "location":    "location",
    "month":       _MONTH_EXPR,
}


def get_duration_percentile(from_date: str = None, to_date: str = None,
                            location: str = None, group_by: str = None,
                            q: int = 90):
    """
    Nearest-rank q-th percentile of ticket duration, in seconds.

    Returns a {group: seconds} dict when group_by is given, otherwise a single
    int for the whole filtered set.

    There is no portable percentile function — Postgres has PERCENTILE_CONT,
    SQLite has nothing — but both have window functions, so rank the durations
    and take the first one at or past the cut. Nearest rank also means the
    answer is always a duration that a real ticket actually took, which is
    what someone reading "90% of tickets finished within this" expects.

    ceil(n*q/100) is written as floor((n*q + 99)/100) because integer division
    is the only kind both backends agree on.
    """
    if group_by is not None and group_by not in _PERCENTILE_GROUPS:
        raise ValueError(f"cannot group a percentile by {group_by!r}")
    if not 0 < q <= 100:
        raise ValueError(f"percentile must be in (0, 100], got {q}")

    _ensure_schema()
    where, params = _ticket_filters(from_date, to_date, location)

    if group_by:
        col = _PERCENTILE_GROUPS[group_by]
        sql = f"""
            WITH ranked AS (
                SELECT {col} AS grp,
                       duration,
                       ROW_NUMBER() OVER (PARTITION BY {col} ORDER BY duration) AS rn,
                       COUNT(*)     OVER (PARTITION BY {col})                   AS n
                  FROM tickets{where}
            )
            SELECT grp, MIN(duration) AS pct
              FROM ranked
             WHERE rn >= (n * ? + 99) / 100
          GROUP BY grp
        """
        with _get_cursor() as cur:
            cur.execute(_adapt(sql), params + [q])
            return {dict(r)["grp"]: int(dict(r)["pct"] or 0)
                    for r in cur.fetchall()}

    sql = f"""
        WITH ranked AS (
            SELECT duration,
                   ROW_NUMBER() OVER (ORDER BY duration) AS rn,
                   COUNT(*)     OVER ()                  AS n
              FROM tickets{where}
        )
        SELECT MIN(duration) AS pct FROM ranked WHERE rn >= (n * ? + 99) / 100
    """
    with _get_cursor() as cur:
        cur.execute(_adapt(sql), params + [q])
        row = cur.fetchone()
    return int(dict(row)["pct"] or 0) if row else 0


def get_source_daily_summary(from_date: str = None, to_date: str = None,
                             location: str = None, target_seconds: int = 294) -> list:
    """Per (order source, day) totals — for the source trend chart."""
    _ensure_schema()
    where, params = _ticket_filters(from_date, to_date, location)
    sql = f"""
        SELECT TRIM(order_source) AS source,
               report_date,
               COUNT(*)           AS total,
               {_OVER_EXPR}       AS over_count
        FROM tickets{where}
        GROUP BY TRIM(order_source), report_date
        ORDER BY report_date ASC
    """
    with _get_cursor() as cur:
        cur.execute(_adapt(sql), [target_seconds] + params)
        rows = [dict(r) for r in cur.fetchall()]

    for r in rows:
        r["total"]      = int(r["total"])
        r["over_count"] = int(r["over_count"] or 0)
    return rows


def get_hourly_daily_summary(from_date: str = None, to_date: str = None,
                             location: str = None, target_seconds: int = 294) -> list:
    """
    Per (hour of day, day) totals — for the hourly chart.

    Grouped this far and no further: the chart averages each day's hourly
    on-time rate, which is an average of ratios rather than a ratio of sums,
    so the last step happens in Python over a few hundred rows.
    """
    _ensure_schema()
    where, params = _ticket_filters(from_date, to_date, location)
    sql = f"""
        SELECT {_HOUR_EXPR} AS hour,
               report_date,
               COUNT(*)     AS total,
               {_OVER_EXPR} AS over_count
        FROM tickets{where}
        GROUP BY {_HOUR_EXPR}, report_date
        ORDER BY hour ASC
    """
    with _get_cursor() as cur:
        cur.execute(_adapt(sql), [target_seconds] + params)
        rows = [dict(r) for r in cur.fetchall()]

    for r in rows:
        r["hour"]       = int(r["hour"])
        r["total"]      = int(r["total"])
        r["over_count"] = int(r["over_count"] or 0)
    return rows


def count_tickets(from_date: str = None, to_date: str = None,
                  location: str = None) -> int:
    """
    How many tickets a range holds, without loading any of them.

    The ticket-level pages (Loss Drivers) genuinely need every row, so this
    lets a route find out what it is about to pull and say so, rather than
    starting work that will outlive the request timeout.
    """
    _ensure_schema()
    where, params = _ticket_filters(from_date, to_date, location)
    with _get_cursor() as cur:
        cur.execute(_adapt(f"SELECT COUNT(*) AS n FROM tickets{where}"), params)
        return int(dict(cur.fetchone())["n"])


def get_tickets_df(from_date: str = None, to_date: str = None,
                   location: str = None, target_seconds: int = 294) -> pd.DataFrame:
    """
    Load tickets from the DB as a DataFrame matching the column structure
    that parse_report() produces, plus a 'report_date' column.
    """
    _ensure_schema()
    where, params = _ticket_filters(from_date, to_date, location)
    sql = "SELECT * FROM tickets" + where + " ORDER BY time_created ASC"

    with _get_cursor() as cur:
        cur.execute(_adapt(sql), params)
        rows = cur.fetchall()

    if not rows:
        return pd.DataFrame()

    # Build columnwise. pd.DataFrame(list_of_dicts) re-derives the schema from
    # every row and is ~3x slower on the row counts the drivers page reaches.
    columns = list(rows[0].keys())
    df = pd.DataFrame({k: [r[k] for r in rows] for k in columns})
    df = df.rename(columns={
        "ticket_name":  "Ticket Name",
        "order_source": "Order Source",
        "num_items":    "Number of Items",
        "items":        "Items in Ticket",
        "device_name":  "Device Name",
    })
    # We always write these ourselves as str(Timestamp) (see save_day_tickets),
    # so they're consistently ISO-like — pin the format to avoid pandas falling
    # back to a slow per-row dateutil parse on large history/drivers queries.
    df["Time Created"]   = pd.to_datetime(df["time_created"], format="ISO8601")
    df["Time Completed"] = pd.to_datetime(df["time_completed"], format="ISO8601")
    df["duration"]       = df["duration"].astype(float)
    df["over_target"]    = df["duration"] > target_seconds
    df["seconds_over"]   = (df["duration"] - target_seconds).clip(lower=0)
    df["hour"]           = df["Time Created"].dt.hour
    df["source"]         = df["Order Source"].str.strip()

    return df


# ---------------------------------------------------------------------------
# Weekly meeting notes
# ---------------------------------------------------------------------------

def get_meeting_entries(location: str, week_start: str) -> dict:
    """Saved notes for one store's week, as {topic: row}."""
    _ensure_schema()
    with _get_cursor() as cur:
        cur.execute(_adapt("""
            SELECT topic, mark, note, updated_by, updated_at
              FROM meeting_entries
             WHERE location = ? AND week_start = ?
        """), (location, week_start))
        return {dict(r)["topic"]: dict(r) for r in cur.fetchall()}


def save_meeting_entries(location: str, week_start: str, entries: dict,
                         updated_by: str):
    """Upsert {topic: (mark, note)} for one store's week."""
    _ensure_schema()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _get_cursor() as cur:
        for topic, (mark, note) in entries.items():
            cur.execute(_adapt("""
                INSERT INTO meeting_entries
                    (location, week_start, topic, mark, note, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (location, week_start, topic) DO UPDATE SET
                    mark       = EXCLUDED.mark,
                    note       = EXCLUDED.note,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = EXCLUDED.updated_at
            """), (location, week_start, topic, mark, note, updated_by, now))


def get_known_order_sources() -> list:
    """
    Every order source present in the data, with how many tickets each has.

    Third-party delivery arrives under whatever name Square gives it, and
    guessing between "Uber Eats", "UberEats" and "Uber Eats Marketplace" from
    memory is how an exclusion rule silently matches nothing. Shown on the
    settings page so the rule can be written against what is really there.

    Deliberately ignores the exclusion rules: the sources you want to exclude
    must stay visible in the list you pick them from.
    """
    _ensure_schema()
    with _get_cursor() as cur:
        cur.execute("""
            SELECT TRIM(order_source) AS source, COUNT(*) AS n
              FROM tickets
             WHERE order_source IS NOT NULL AND TRIM(order_source) <> ''
          GROUP BY TRIM(order_source)
          ORDER BY COUNT(*) DESC
        """)
        return [{"source": dict(r)["source"], "tickets": int(dict(r)["n"])}
                for r in cur.fetchall()]


def get_excluded_ticket_summary(keywords=None, sources=None,
                                limit: int = 25) -> dict:
    """
    What the exclusion rules are currently throwing away.

    A rule you cannot see the effect of is a rule you cannot trust, so the
    settings page shows the count and a sample before anyone relies on the
    numbers it changes. Takes the keywords so an admin can preview a rule
    they have typed but not yet saved.
    """
    if keywords is None:
        keywords = get_excluded_item_keywords()
    if sources is None:
        sources = get_excluded_order_sources()
    if not keywords and not sources:
        return {"count": 0, "sample": [], "keywords": [], "sources": []}

    _ensure_schema()
    clause, params = _exclusion_clause(keywords, sources)
    # _exclusion_clause says what to keep; here we want what it removes.
    where = f" WHERE NOT ({clause})"

    with _get_cursor() as cur:
        cur.execute(_adapt(f"SELECT COUNT(*) AS n FROM tickets{where}"), params)
        count = int(dict(cur.fetchone())["n"] or 0)

        cur.execute(_adapt(f"""
            SELECT report_date, location, ticket_name, items, order_source,
                   duration, time_created
              FROM tickets{where}
          ORDER BY report_date DESC, time_created DESC
             LIMIT {int(limit)}
        """), params)
        sample = [dict(r) for r in cur.fetchall()]

    return {"count": count, "sample": sample,
            "keywords": list(keywords), "sources": list(sources)}


def get_date_bounds() -> tuple:
    _ensure_schema()
    with _get_cursor() as cur:
        cur.execute("SELECT MIN(report_date) AS mn, MAX(report_date) AS mx FROM tickets")
        row = dict(cur.fetchone())
    return (row["mn"], row["mx"])


def get_last_date_by_location() -> dict:
    """
    The most recent day each location has tickets for.

    Per location rather than overall, because the two stores fail
    independently: a rename that stops Koreatown matching, or a KDS that
    stayed off, leaves that one location behind while the other looks
    perfectly current. An overall MAX(report_date) hides exactly that.
    """
    _ensure_schema()
    with _get_cursor() as cur:
        cur.execute("""
            SELECT location, MAX(report_date) AS mx
              FROM tickets
             WHERE location IS NOT NULL
          GROUP BY location
        """)
        return {dict(r)["location"]: dict(r)["mx"] for r in cur.fetchall()}


def get_distinct_dates() -> list:
    _ensure_schema()
    with _get_cursor() as cur:
        cur.execute(
            "SELECT DISTINCT report_date FROM tickets ORDER BY report_date DESC"
        )
        return [dict(r)["report_date"] for r in cur.fetchall()]
