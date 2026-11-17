# Connect Daily Limit

Current setting on this instance: **30 connection requests per day** (raised from 20).

## Where the limit lives

- `linkedin.models.LinkedInProfile.connect_daily_limit` is a per-account field. It is
  enforced by `can_execute()` and `remaining_quota()` against `ActionLog` rows of type
  `connect` created since local midnight, so the counter survives daemon restarts.
- The code default for new accounts is 25 (`linkedin/conf.py:DEFAULT_CONNECT_DAILY_LIMIT`
  and the model field default). Onboarding writes that value once; changing the default
  never rewrites existing accounts. That is why this account sat at 15 until it was
  updated directly.
- The weekly cap is `connect_weekly_limit = 210`, raised in step with the daily limit. The
  weekly counter is the calendar week (Monday 00:00 onward), and at 30/day a full Monday
  to Sunday run is exactly 210, so the daily limit stays the binding constraint and the
  weekly wall is only touched at the end of a complete seven-day streak. Raising the daily
  limit alone would have stalled the batch on day six.

## How the day is paced

- The connect batch is anchored to daemon start (`scheduler.open_connect_window`) and the
  anchor is persisted on `LinkedInProfile.connect_window_anchor`.
- The remaining quota is spread evenly over `CONNECT_WINDOW_HOURS = 2`. The first connect
  fires immediately; 30 requests over 120 minutes averages a ~240 second gap, jittered
  downward by up to 15%, with a `CONNECT_WINDOW_MIN_INTERVAL_SECONDS = 60` floor.
- Restarting the daemon on the same UTC day reuses the stored anchor, so a restart does
  not open a second batch that day. A new UTC day opens a fresh window at daemon start.
- When the quota or the window is spent, the next batch opens at the anchor time tomorrow.

## How to change it

Django Admin: <http://localhost:8000/admin/> → LinkedIn profiles → the active profile →
`connect_daily_limit`.

Or from the project root:

```bash
.venv/bin/python -c "import os, django; os.environ.setdefault('DJANGO_SETTINGS_MODULE','linkedin.django_settings'); django.setup(); from linkedin.models import LinkedInProfile; lp = LinkedInProfile.objects.get(active=True); lp.connect_daily_limit = 30; lp.connect_weekly_limit = 210; lp.save(update_fields=['connect_daily_limit', 'connect_weekly_limit']); print(lp.connect_daily_limit, lp.connect_weekly_limit)"
```

The change is live on the next `connect` task: `handle_connect` calls
`remaining_quota(ActionLog.ActionType.CONNECT)`, which re-reads the field from the DB.

## Running the batch for the day

The daemon seeds one connect task per discovery campaign and paces it through the
connect window:

```bash
make up          # Docker (start script runs rundaemon under Xvfb)
# or, local:
.venv/bin/python manage.py rundaemon
```

`run_daemon` exits after `DAEMON_MAX_RUNTIME_HOURS = 4.2` (about 4 hours 12 minutes),
which covers the 2-hour connect window plus Catch Up and the message hour. Start it
again the next day for the next batch.