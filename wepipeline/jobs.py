"""Scheduled jobs: sync sources, run follow-up rules, send the morning note and EOD report."""
from __future__ import annotations

import logging
import os
import time as _time
from datetime import date

from .assign import assign_new_leads, rebalance
from .clientdb import fill_missing_campaigns
from .context import Ctx, iso
from .db import one
from .followups import check_overdue, create_system_followups, expire_out_of_window, reroll_outside_hours
from .heat import refresh_heat
from .ingest import merge_event_aliases, purge_ignored, sync_leads, sync_webengage
from .notify import notify
from .reports import current_block, eod_report, morning_note, routine_nudge

log = logging.getLogger(__name__)


def sync(ctx: Ctx) -> dict:
    """One full pass: sheet + WebEngage -> heat scores -> assignment -> system follow-ups -> overdue checks."""
    result = {}
    from .drives import migrate_legacy

    migrate_legacy(ctx)  # one-off: referral / Sarthi pools kept on the client row move to drive memberships
    try:
        result["leads"] = sync_leads(ctx)
    except Exception as e:  # a sheet outage must not stop follow-up checks
        log.exception("Client sync failed")
        result["leads"] = {"error": str(e)}
    try:
        result["webengage"] = sync_webengage(ctx)
    except Exception as e:
        log.exception("WebEngage sync failed")
        result["webengage"] = {"error": str(e)}
    result["purged_placeholders"] = purge_ignored(ctx)
    result["event_aliases_merged"] = merge_event_aliases(ctx)
    result["lists_filled"] = fill_missing_campaigns(ctx)
    result["out_of_window"] = expire_out_of_window(ctx)  # before assignment, so no GM capacity goes to them
    result["heat"] = refresh_heat(ctx)
    result["rebalanced"] = rebalance(ctx)
    result["assignment"] = assign_new_leads(ctx)
    result["system_followups"] = create_system_followups(ctx)
    result["rerolled"] = reroll_outside_hours(ctx)
    result["overdue"] = check_overdue(ctx)
    return result


def _ran(ctx: Ctx, job: str, day: date | str) -> bool:
    key = day if isinstance(day, str) else day.isoformat()
    return one(ctx.conn, "SELECT 1 FROM job_runs WHERE job=? AND day=?", (job, key)) is not None


def _mark(ctx: Ctx, job: str, day: date | str) -> None:
    key = day if isinstance(day, str) else day.isoformat()
    ctx.conn.execute("INSERT INTO job_runs (job, day, ran_at) VALUES (?,?,?) ON CONFLICT (job, day) DO UPDATE SET ran_at=excluded.ran_at",
                     (job, key, iso(ctx.now())))
    ctx.conn.commit()


def send_morning_notes(ctx: Ctx, day: date | None = None) -> int:
    day = day or ctx.today()
    for member in ctx.team():
        subject, body = morning_note(ctx, member, day)
        notify(ctx, member["id"], "morning_note", subject, body)
    _mark(ctx, "morning_note", day)
    return len(ctx.team())


def send_eod_reports(ctx: Ctx, day: date | None = None) -> int:
    day = day or ctx.today()
    check_overdue(ctx)
    for member in ctx.team():
        subject, body = eod_report(ctx, day, member)
        notify(ctx, member["id"], "eod_report", subject, body)
    reports_dir = ctx.path(ctx.cfg.get("reports_dir", "data/reports"))
    reports_dir.mkdir(parents=True, exist_ok=True)
    for m in ctx.managers():
        subject, body = eod_report(ctx, day, m)
        (reports_dir / f"eod_{day.isoformat()}_{m['id']}.md").write_text(f"# {subject}\n\n{body}\n", encoding="utf-8")
    _mark(ctx, "eod_report", day)
    return len(ctx.team())


def send_routine_nudges(ctx: Ctx) -> int:
    """At the start of each routine block, nudge every GM once with their live counts.
    Only the block running now is sent, so a scheduler that starts late doesn't replay the morning."""
    now = ctx.now()
    found = current_block(ctx, now)
    if not found:
        return 0
    block, start, end = found
    first_block = min(b["time"] for b in ctx.day_structure())
    key = f"routine_{block['time']}"
    if block.get("nudge", True) is False or block["time"] == first_block or _ran(ctx, key, now.date()):
        _mark(ctx, key, now.date())  # the first block is covered by the morning note
        return 0
    for gm in ctx.callers():
        notify(ctx, gm["id"], "routine", *routine_nudge(ctx, gm, block, start, end))
    _mark(ctx, key, now.date())
    return len(ctx.callers())


def tick(ctx: Ctx) -> dict:
    """What the scheduler does every few minutes."""
    now, today = ctx.now(), ctx.today()
    result = {}
    # Inside the office network only (CLIENT_DB_PULL=1): refresh no-deposit clients once an hour.
    if os.environ.get("CLIENT_DB_PULL") == "1" and not _ran(ctx, "client_db", now.strftime("%Y-%m-%dT%H")):
        from .clientdb import refresh_from_client_db

        try:
            result["client_db"] = refresh_from_client_db(ctx)
            _mark(ctx, "client_db", now.strftime("%Y-%m-%dT%H"))
        except Exception as e:  # server unreachable must not stop follow-up checks
            log.exception("Client DB pull failed")
            result["client_db"] = {"error": str(e)}
    # ...and the referral pool (most active traders + past referrers) whenever it's older than referral.refresh_hours
    if os.environ.get("CLIENT_DB_PULL") == "1" and ctx.is_working_day(today):
        from .referral import refresh as refresh_referrals

        try:
            result["referrals"] = refresh_referrals(ctx)["status"]
        except Exception as e:
            log.exception("Referral refresh failed")
            result["referrals"] = {"error": str(e)}
        from .activation import refresh as refresh_sarthi_pool

        try:
            result["sarthi_pool"] = refresh_sarthi_pool(ctx)["status"]
        except Exception as e:
            log.exception("Sarthi activation refresh failed")
            result["sarthi_pool"] = {"error": str(e)}
    # Jarvis calls (CRM call log), every 15 minutes, before the re-score so call history counts in the priority
    quarter = now.strftime("%Y-%m-%dT%H:") + f"{now.minute // 15 * 15:02d}"
    if os.environ.get("CLIENT_DB_PULL") == "1" and not _ran(ctx, "jarvis_calls", quarter):
        from .jarvis import sync_calls

        try:
            result["jarvis_calls"] = sync_calls(ctx)
            _mark(ctx, "jarvis_calls", quarter)
        except Exception as e:
            log.exception("Jarvis call sync failed")
            result["jarvis_calls"] = {"error": str(e)}
        from .orders import sync_orders

        try:  # executed orders, for the talking point (the client's last trade with its stock and time)
            result["orders"] = sync_orders(ctx)
        except Exception as e:
            log.exception("Order sync failed")
            result["orders"] = {"error": str(e)}
    result["sync"] = sync(ctx)
    from .market import due_for_refresh, refresh as refresh_market

    if (ctx.cfg.get("market") or {}).get("enabled", True) and due_for_refresh(ctx):
        try:
            result["market"] = refresh_market(ctx)
        except Exception as e:  # a feed outage must not stop follow-up checks
            log.exception("Market notes refresh failed")
            result["market"] = {"error": str(e)}
    # Refresh the customer priority sheet / CSV (hourly by default).
    every = int(ctx.cfg.get("outputs", {}).get("export_every_minutes", 60))
    slot = now.replace(minute=(now.minute // every) * every if every < 60 else 0).strftime("%Y-%m-%dT%H:%M")
    if ctx.cfg.get("outputs") and not _ran(ctx, "export", slot):
        from .sheet_export import export

        try:
            result["export"] = export(ctx)
            _mark(ctx, "export", slot)
        except Exception as e:
            log.exception("Customer list export failed")
            result["export"] = {"error": str(e)}
    if ctx.is_working_day(today):
        if now >= ctx.day_start(today) and not _ran(ctx, "morning_note", today):
            result["morning_notes"] = send_morning_notes(ctx, today)
        result["routine"] = send_routine_nudges(ctx)
        if now >= ctx.day_end(today) and not _ran(ctx, "eod_report", today):
            result["eod_reports"] = send_eod_reports(ctx, today)
    from .app_activity import send_daily as send_app_activity

    try:  # the app activity lists email, once a working day (app_activity.mail in config.yaml)
        result["app_activity_mail"] = send_app_activity(ctx)
    except Exception as e:
        log.exception("App activity email failed")
        result["app_activity_mail"] = {"error": str(e)}
    return result


def _watchdog(started: list, limit_s: int) -> None:
    """A tick stuck on a network call (e.g. after the PC slept mid-query) is restarted: a fresh scheduler process
    takes over and this one exits."""
    import subprocess
    import sys
    import threading

    def watch():
        while True:
            _time.sleep(30)
            if started[0] and _time.monotonic() - started[0] > limit_s:
                log.error("tick stuck for over %s s: restarting the scheduler", limit_s)
                subprocess.Popen([sys.executable, *sys.argv], close_fds=True)
                os._exit(3)

    threading.Thread(target=watch, daemon=True).start()


def loop(ctx: Ctx) -> None:
    interval = 60 * ctx.rules.get("sync_interval_minutes", 5)
    log.info("Scheduler started; running every %s s", interval)
    started = [0.0]
    _watchdog(started, int(os.environ.get("TICK_LIMIT_S", 1200)))
    while True:
        started[0] = _time.monotonic()
        try:
            log.info("tick: %s", tick(ctx))
        except Exception:
            log.exception("tick failed")
        started[0] = 0.0
        _time.sleep(interval)
