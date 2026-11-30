"""Automatic data refresh built into the web server - works wherever the dashboard runs (runserver on a laptop,
the Windows server, gunicorn on Render, ...). No Task Scheduler, cron, Celery or Redis needed.

A background thread starts with the web server (technodirect/wsgi.py, serve.py) and once a minute checks:
  * refresh   - the latest SYNC_TIMES slot (default 10:30 and 15:30 IST) has passed with no refresh started since
                -> `scheduled_refresh` (Supabase TD data, BlueOrigin from Dropbox, the other sources, derived tables)
  * forecast  - on the LAST day of the month, 11:00 IST: next month's suggested targets -> TD Target Forecaster
                (a server that was off then catches up on the 1st-3rd, forecasting as of that last day)
Because it compares with what already ran (in the database), a server that was off or asleep at 10:30 catches up as
soon as it starts, and several server processes (gunicorn workers) never run the same job twice: the import lock
(ingestion/locks.py) lets one through and the others then see the run in the database.

AUTO_REFRESH=false in .env turns it off (e.g. a second server pointed at the same database).
"""
import datetime as dt
import io
import logging
import threading
import time

from django.conf import settings
from django.db import connections
from django.utils import timezone

log = logging.getLogger(__name__)

CHECK_EVERY = 60  # seconds
FIRST_CHECK_AFTER = 30  # let the server finish starting
RETRY_AFTER = dt.timedelta(minutes=30)  # a job that just failed or was skipped is not retried every minute
FORECAST_HOUR = 11  # on the last day of the month
FORECAST_CATCH_UP_DAYS = 3

_started = False
_start_lock = threading.Lock()
_last_attempt = {}


def refresh_due(now=None):
    """The scheduled slot that still needs its refresh, or None."""
    from ingestion.models import SyncRun
    from ingestion.schedule import REFRESH_SOURCE, last_scheduled

    slot = last_scheduled(now)
    if slot is None:
        return None
    # a Supabase-only import (supabase_live) is not the full refresh. Filtered in Python: a JSON-key exclude would also
    # drop runs that have no "via" at all (SQL NULL)
    runs = SyncRun.objects.filter(source=REFRESH_SOURCE, started_at__gte=slot).values_list("details", flat=True)
    ran = any((d or {}).get("via") != "supabase_live" for d in runs)
    return None if ran else slot


def forecast_due(now=None):
    """(month to forecast, as_of) when the TD Target Forecaster is due, else None.

    Due on the last day of the month from 11:00 IST, for next month, unless a forecast made that day or later exists
    (an older one, e.g. from the 27th, is replaced). Missed (server off): caught up on the 1st-3rd for the month just
    started, as of the previous month's last day."""
    from warehouse.models import TargetForecast

    now = timezone.localtime(now or timezone.now())
    today = now.date()
    last_day = (today.replace(day=1) + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
    if today == last_day:
        if now.hour < FORECAST_HOUR:
            return None
        month, made_from = last_day + dt.timedelta(days=1), today
        as_of = today  # stamped with the last day, so it counts as done (data to that moment)
    elif today.day <= FORECAST_CATCH_UP_DAYS:
        month = today.replace(day=1)
        made_from = as_of = month - dt.timedelta(days=1)
    else:
        return None
    if TargetForecast.objects.filter(month=month, as_of__gte=made_from).exists():
        return None
    return month, as_of


def mis_due(now=None):
    """Today's MIS email is due: recipients set, not sent today, and a refresh succeeded today."""
    from analytics import daily_mis
    from ingestion.models import SyncRun
    from ingestion.schedule import REFRESH_SOURCE

    today = timezone.localtime(now or timezone.now()).date()
    if not daily_mis.due(today):
        return False
    start = timezone.make_aware(dt.datetime.combine(today, dt.time.min))
    return SyncRun.objects.filter(source=REFRESH_SOURCE, status="success", finished_at__gte=start).exists()


def _attempt(job, now, every=RETRY_AFTER):
    last = _last_attempt.get(job)
    if last and now - last < every:
        return False
    _last_attempt[job] = now
    return True


EDITS_BACKUP_EVERY = dt.timedelta(minutes=15)
# finance edits the settlement tracker all day: re-read it this often (imported only when it changed)
SETTLEMENT_SHEET_EVERY = dt.timedelta(minutes=30)


def tick(now=None):
    """One check: run whatever is due. Returns the jobs started (for tests and the log)."""
    from django.core.management import call_command

    from ingestion import edit_store

    now = now or timezone.now()
    done = []
    # dashboard edits -> Supabase (only changed rows; also catches changes made by commands, not just the API)
    if edit_store.configured() and _attempt("edits-backup", now, EDITS_BACKUP_EVERY):
        try:
            res = edit_store.push()
            if res["sent"] or res["deleted"]:
                done.append("edits-backup")
        except Exception:  # noqa: BLE001 - Supabase unreachable: the refresh below still runs; retried in 15 min
            log.exception("edits backup failed")
    slot = refresh_due(now)
    if slot and _attempt(f"refresh:{slot.isoformat()}", now):
        log.info("auto refresh: running the %s refresh", timezone.localtime(slot).strftime("%H:%M"))
        out = io.StringIO()
        call_command("scheduled_refresh", stdout=out)
        log.info("auto refresh: %s", out.getvalue().strip()[-500:])
        done.append("refresh")
    # daily MIS email: once a day, after the day's first successful refresh (only when MIS_RECIPIENTS is set)
    if slot is None and mis_due(now) and _attempt("daily-mis", now):
        from analytics import daily_mis

        try:
            sent = daily_mis.send()
            if sent:
                log.info("daily MIS sent to %s", ", ".join(sent))
                done.append("daily-mis")
        except Exception:  # noqa: BLE001 - retried in 30 min
            log.exception("daily MIS failed")
    if slot is None and _attempt("settlement-sheet", now, SETTLEMENT_SHEET_EVERY):
        from django.conf import settings

        from ingestion import gsheets
        from ingestion.locks import import_lock

        if getattr(settings, "SETTLEMENT_SHEET_URL", "") and gsheets.configured() and not settings.TESTING:
            with import_lock() as got:
                if got:  # never alongside the full refresh
                    try:
                        from masters.settlement import refresh_if_changed

                        res = refresh_if_changed(triggered_by="schedule")
                        if res["status"] == "success":
                            done.append("settlement-sheet")
                    except Exception:  # noqa: BLE001 - retried next time
                        log.exception("settlement sheet refresh failed")
    due = forecast_due(now)
    if due and _attempt(f"forecast:{due[0].isoformat()}", now):
        month, as_of = due
        from ingestion.locks import import_lock
        from ingestion.tasks import forecast_next_month_targets

        with import_lock() as got:
            if got:
                log.info("auto refresh: forecasting targets for %s", month)
                forecast_next_month_targets(month.isoformat(), as_of.isoformat() if as_of else None)
                done.append("forecast")
    return done


def restore_edits_if_new():
    """A new server (empty database) first gets the dashboard edits back from Supabase, before any import."""
    from ingestion import edit_store

    if edit_store.configured() and edit_store.local_is_empty():
        res = edit_store.restore()
        log.info("new database: restored %s edited records from Supabase", res.get("restored"))


def _loop():
    time.sleep(FIRST_CHECK_AFTER)
    try:
        restore_edits_if_new()
    except Exception:  # noqa: BLE001
        log.exception("restoring the dashboard edits from Supabase failed")
    finally:
        connections.close_all()
    while True:
        try:
            restore_edits_if_new()  # retried every minute until a new server has its edits back
        except Exception:  # noqa: BLE001
            log.exception("restoring the dashboard edits from Supabase failed - will retry")
        finally:
            connections.close_all()
        try:
            tick()
        except Exception:  # noqa: BLE001 - never let the thread die; try again next minute
            log.exception("auto refresh check failed")
        finally:
            connections.close_all()  # this thread's DB connections
        time.sleep(CHECK_EVERY)


def start():
    """Start the background checker once per process (no-op when AUTO_REFRESH is off)."""
    global _started
    if not getattr(settings, "AUTO_REFRESH", True):
        return False
    with _start_lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_loop, name="td-auto-refresh", daemon=True).start()
    log.info("auto refresh on: data refresh at %s IST",
             ", ".join(f"{h:02d}:{m:02d}" for h, m in settings.SYNC_TIMES))
    return True
