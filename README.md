# Yeems Coffee — Kitchen Ticket Loss Analysis

Internal web tool for analyzing daily Square kitchen reports. Managers
upload the CSV; the app surfaces over-target tickets, rush clusters, and
the longest ticket of the day.

**Target:** 4 minutes 54 seconds per ticket (294 seconds).

---

## Running locally

```bash
pip install -r requirements.txt
python wsgi.py
```

Open http://localhost:5000 — you'll be prompted to sign in.  
On first boot, create a `.env` file from `.env.example` and set
`INITIAL_ADMIN_EMAIL` + `INITIAL_ADMIN_PASSWORD` to seed the first account.

Or skip auth entirely for local testing by temporarily commenting out
`@login_required` in `routes.py` — don't do this in production.

## Deploying to AWS

See **[DEPLOY.md](DEPLOY.md)** for the full step-by-step guide.  
Short version: RDS PostgreSQL + AWS Elastic Beanstalk, configured via env vars.

## What it shows

- **Summary cards** — total tickets, on-target %, over-target count, average time, cluster count
- **Longest ticket banner** — the slowest ticket of the day with item details
- **Over-target clusters** — streaks of 3+ consecutive tickets that missed target, merged if ≤ 3 min apart
- **Top 15 longest tickets** — horizontal bar chart
- **Full-day timeline** — every ticket plotted by time and duration, with the target line
- **Hourly breakdown** — stacked bar chart, on-time vs over-target per hour
- **Order source performance** — on-target rate per channel (POS, Square Online, Uber Eats, etc.)
- **Searchable over-target table** — every ticket that missed, sorted by duration
- **Historical dashboard** — trends, heatmaps, and day-by-day table across any date range
- **Loss Drivers** — kitchen load threshold, cascade effect, problem items, order-size threshold
- **Patterns** — day-of-week performance, weekday x hour hot spots, and store comparison
- **Weekly Meeting** — the store meeting agenda, one page per store per week (Sunday to Saturday). On-target %, the three biggest over-target clusters and the longest ticket time fill in automatically; the rest is typed in and saved. Topics live in `app/meeting.py`. Managers assigned to a store can edit only that store.

## Environment variables

| Variable | Required in prod | Description |
|----------|-----------------|-------------|
| `SECRET_KEY` | ✅ | Flask session signing key — use a random 64-char hex string |
| `DATABASE_URL` | ✅ | PostgreSQL connection string (`postgresql://user:pass@host:5432/db`) |
| `INITIAL_ADMIN_EMAIL` | First deploy only | Email for the auto-seeded admin account |
| `INITIAL_ADMIN_PASSWORD` | First deploy only | Password for the auto-seeded admin account |
| `MAX_UPLOAD_MB` | | Upload size cap, default 64 — keep in step with nginx |
| `DB_POOL_MAX` | | Postgres connections per worker, default 4 |

Leave `DATABASE_URL` unset (or empty) to use local SQLite (`history.db`).

Without `SECRET_KEY`, the app refuses to start when `DATABASE_URL` is set —
session cookies signed with a known key would be forgeable.

## Serving over HTTPS

The app speaks plain HTTP; TLS is terminated by CloudFront (or an ALB) in
front of it. Set `BEHIND_HTTPS_PROXY=1` once that is in place. Without it
three things fail quietly:

- password-reset links, built with `_external=True`, come out as `http://`
- and carry the origin's hostname rather than the one the manager typed
- the session cookie is never marked `Secure`, so a browser will send it
  over a plain HTTP request

The flag turns on `ProxyFix` so Flask reads `X-Forwarded-Proto` and
`X-Forwarded-Host`. It is deliberately opt-in: trusting those headers with no
proxy in front would let a client claim its own scheme and hostname.

### CloudFront setup

The certificate **must be issued in us-east-1** — CloudFront only reads
certificates from that region, regardless of where the app runs.

1. **ACM (us-east-1)** → request a public certificate for
   `lossanalysis.yeemscoffee.com`, validate by DNS, add the CNAME it gives you
   to Square DNS.
2. **CloudFront** → create a distribution:
   - Origin domain: the `*.elasticbeanstalk.com` hostname
   - Protocol: **HTTP only** (the origin has no certificate of its own)
   - Response timeout: **60s** — the default 30s is below the app's own limits
   - Viewer protocol policy: **Redirect HTTP to HTTPS**
   - Allowed methods: **GET, HEAD, OPTIONS, PUT, POST, PATCH, DELETE** —
     the default is read-only and would break login and uploads
   - Cache policy: **CachingDisabled**
   - Origin request policy: **AllViewer**
   - Alternate domain name: `lossanalysis.yeemscoffee.com`, with the ACM cert
3. **Square DNS** → CNAME `lossanalysis` to the `*.cloudfront.net` hostname.
4. **Elastic Beanstalk** → add `BEHIND_HTTPS_PROXY=1` to the environment
   properties.

`CachingDisabled` matters more than it looks: this app renders per-user pages
behind a login, and a caching distribution would serve one manager's session
to another.

What this does not cover: the hop from CloudFront to the instance stays
unencrypted. It protects the leg that is actually exposed — a manager on café
wifi — but an ALB with an HTTPS listener would encrypt the whole path.

## Automatic sync from Square

Kitchen ticket times can be pulled from Square's Reporting API instead of
exporting a CSV. The `KDS` cube carries per-ticket prep times — the same
figures behind the Kitchen Performance report the CSVs come from.

**Set this up in order. Do not enable the scheduled job until step 3 passes.**

1. **Get a token.** developer.squareup.com → your application → Credentials →
   production access token. It needs the `REPORTING_READ` scope. Then:

   ```bash
   export SQUARE_ACCESS_TOKEN=...        # Windows: set SQUARE_ACCESS_TOKEN=...
   python -m app.square_sync check
   ```

   This confirms the token works and that your account has the `KDS` cube.

2. **Map the locations.** Square's location names may not match this app's.
   A dry run shows what came back and what didn't map:

   ```bash
   python -m app.square_sync sync --from 2026-09-01 --to 2026-09-01 --dry-run
   ```

   If it reports unmapped locations, set:

   ```bash
   export SQUARE_LOCATION_MAP="Yeems Coffee Gardena:Gardena,Yeems KTown:Koreatown"
   ```

3. **Prove the numbers match.** Pick a date already uploaded by CSV and
   compare the two sources on the metric that matters — percent of tickets
   closed at or under target:

   ```bash
   python -m app.square_sync validate 2026-08-15
   ```

   A `MATCH` means the API is measuring the same thing and history stays
   continuous. Anything else is explained in the output; the two usual causes
   are both prep and expo stations being counted (fix with
   `SQUARE_STATION_TYPE=expo`) or the API timing from a different start point.
   Re-run until it matches.

4. **Backfill and arm it.** Once validated, set `SQUARE_SYNC_ENABLED=1` and:

   ```bash
   python -m app.square_sync sync --from 2026-06-01 --to 2026-09-07
   ```

   Then set `SQUARE_ACCESS_TOKEN`, `SQUARE_SYNC_ENABLED=1` and any mapping
   variables as Elastic Beanstalk environment properties.

Syncing writes through the same path as a CSV upload — re-running a date
replaces it rather than duplicating, so backfills and repeated syncs are safe.

### The scheduled job

`.ebextensions/square-sync.config` installs a systemd timer that runs the sync
**every 15 minutes while the stores are open** — 6:30am to 5:45pm Pacific,
plus one overnight reconcile at 2:15am. That is 47 runs a day. Fifteen
minutes is as fresh as the Reporting API gets, so today's numbers appear on
the dashboard during service rather than the next morning.

It is a systemd timer rather than a cron job for two reasons. Amazon Linux
2023 does not install cron, so a cron file there silently never runs. And the
timer's service reads `/opt/elasticbeanstalk/deployment/env` through systemd,
exactly as the web app does; sourcing that file from a shell script mangles
values containing `&`, `$` or spaces, which can empty `DATABASE_URL` and send
the sync to a local SQLite file instead of RDS.

On the instance:

```
systemctl list-timers square-sync     # when it last ran and next runs
sudo systemctl start square-sync      # run one now, same environment
tail -n 50 /var/log/square-sync.log   # what it did
```

The log is also in the console under **Logs > Request logs**.

It keeps running to 5:45pm rather than stopping at a 5pm close on purpose:
Square's reporting lags about 15 minutes, so the last tickets of the day only
show up afterwards.

The config also sets the instance clock to `America/Los_Angeles`. EB instances
run UTC, where the service window is not fixed — 6:30am Pacific is 13:30 UTC
in summer and 14:30 UTC in winter, and 5pm Pacific falls after midnight UTC.
A hardcoded UTC schedule would drift an hour twice a year. Setting the zone
lets the timer read in store time and lets DST handle itself.

One side effect: server-clock columns (`users.created_at`,
`tickets.uploaded_at`, password-reset expiry) become Pacific rather than UTC.
None of them feed the analysis — ticket times come from Square — so the only
visible change is a one-off discontinuity in those audit fields.

Two switches guard it, both off by default:

- without `SQUARE_ACCESS_TOKEN` the command is a no-op
- without `SQUARE_SYNC_ENABLED=1` it refuses to write

That second gate exists because syncing *replaces* the days it covers. An
unvalidated station type or location mapping would overwrite good CSV data,
and on a 15-minute schedule that starts minutes after deploy. `--dry-run`
and the read-only commands work regardless.

The job syncs yesterday **and** today, which covers the overnight run, a
missed window, and any ticket Square reports late.

Note that today will be a partial day until close, so it shows fewer tickets
than a finished one — worth remembering when comparing it on History or
Patterns.

### Square environment variables

| Variable | Description |
|----------|-------------|
| `SQUARE_ACCESS_TOKEN` | Production token with `REPORTING_READ`. Unset = syncing disabled |
| `SQUARE_SYNC_ENABLED` | Set to `1` to allow writes. Unset = read-only, dry runs still work |
| `SQUARE_LOCATION_MAP` | `Square name:App name` pairs, comma separated |
| `SQUARE_STATION_TYPE` | Restrict to one KDS station (e.g. `expo`) to avoid double counting |
| `SQUARE_API_BASE` | Defaults to `https://connect.squareup.com/reporting` |

### A note on the on-time metric

The KDS cube ships its own `percent_late` and `tickets_completed_on_time`
measures, but those score against Square's per-ticket "time due" setting — not
this app's target. The headline number stays "percent of tickets closed at or
under `target_seconds`", computed here from the durations, so it remains
correct when an admin changes the target in Settings.

## Running the tests

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest
```

That runs everything against SQLite. To also exercise the production Postgres
path — connection pooling, batched inserts, the SQL aggregation — point it at a
scratch database:

```bash
TEST_DATABASE_URL=postgresql://user@localhost/lossanalysis_test pytest
```

## Updating dependencies

`requirements.in` lists what the app needs; `requirements.txt` pins the exact
versions that get deployed. To move to newer versions, regenerate and re-test:

```bash
uv pip compile requirements.in --universal --python-version 3.9 --upgrade -o requirements.txt
```

## Security notes

- Ten failed sign-ins lock that email out for 15 minutes; resetting the
  password unlocks it. Disabling an account or changing its password signs it
  out everywhere.
- The content security policy (`app/security.py`) blocks inline event handlers.
  Use `data-href` / `data-confirm` (see `static/js/app.js`), and give any inline
  `<script>` the attribute `nonce="{{ csp_nonce() }}"`.

## Replacing the logo

The header logo is an SVG approximation. To use the real Yeems Coffee logo:

1. Drop your logo file into `app/static/` (e.g. `logo.png`)
2. Update the `<img>` path in `app/templates/base.html`
