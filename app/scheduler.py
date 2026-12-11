"""
Background scheduler — runs periodic jobs inside the FastAPI process.
Jobs:
  - followup_job: daily 9am Phoenix time — texts customers whose estimates are 3+ days old and unscheduled
  - bank_pull_job: 6:30am, 12:30pm and 5:30pm Phoenix time — pulls linked banks into the Money page
    (only once Plaid keys are set; BANK_FEED_AUTO_PULL=false turns it off). Reads banks, sends nothing.
  - finance_rollover_job: daily 12:15am Phoenix time — adds the next weekly/monthly bill on the Money page once
    a due day passes (owner's own figures only; sends nothing, never marks a bill paid)
The app starts only the email check (start_mail_sync) and, with SHOP_BOARD_ALERTS on, the TV board's alert
catch-up (start_board_catch_up); start_scheduler is not called at startup.
"""

import json
import os
from datetime import datetime, timedelta
from apscheduler.schedulers.asyncio import AsyncIOScheduler

scheduler = AsyncIOScheduler(timezone="America/Phoenix")


async def followup_job():
    """Find stale draft_ready sessions (3+ days, no follow-up sent) and text them."""
    if os.getenv("LEGACY_SMS_INTAKE_ENABLED") != "true":
        return
    from app.database import SessionLocal
    from app.models import EstimateSession
    from app.routes.webhooks import send_sms

    db = SessionLocal()
    try:
        cutoff = datetime.utcnow() - timedelta(days=3)
        stale = (
            db.query(EstimateSession)
            .filter(
                EstimateSession.status == "draft_ready",
                EstimateSession.updated_at < cutoff,
                EstimateSession.follow_up_sent == False,  # noqa: E712
            )
            .all()
        )
        print(f"[FollowUp] Checking — {len(stale)} stale estimate(s) to follow up on")

        for session in stale:
            try:
                collected = json.loads(session.collected_data or "{}")
                name = collected.get("name", "there")
                year = collected.get("year", "")
                make = collected.get("make", "")
                model = collected.get("model", "")

                msg = (
                    f"Hey {name}! Just following up — we still have your estimate ready for "
                    f"the {year} {make} {model}. Ready to get it scheduled? "
                    f"Reply YES to book a drop-off or call us at (480) 914-4144. No pressure!"
                )
                await send_sms(session.phone_number, msg)
                session.follow_up_sent = True
                db.commit()
                print(f"[FollowUp] Sent to {session.phone_number} (session {session.id})")
            except Exception as e:
                print(f"[FollowUp] Error on session {session.id}: {e}")
    finally:
        db.close()


async def bank_pull_job():
    """Pulls every linked bank into the Money page. Reads only; never moves money or texts anyone."""
    from app import bank_feed
    if not bank_feed.enabled() or os.getenv("BANK_FEED_AUTO_PULL", "true").strip().lower() == "false":
        return
    import asyncio
    from app.database import SessionLocal

    def pull():
        db = SessionLocal()
        try:
            return bank_feed.pull_all(db)
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    try:
        result = await asyncio.to_thread(pull)  # Plaid calls wait on the network; keep the app responsive
        print(f"[BankFeed] Pulled {result.banks} bank(s), {result.new_transactions} new transaction(s), "
              f"{len(result.bills_paid)} bill(s) marked paid, {len(result.problems)} problem(s)")
    except Exception as e:  # a bad pull must never stop the scheduler
        print(f"[BankFeed] Pull failed: {type(e).__name__}")


async def finance_rollover_job():
    """Rolls repeating Money-page bills forward. Earlier unpaid periods stay open and show as late."""
    from sqlalchemy.exc import SQLAlchemyError
    from app.database import SessionLocal
    from app.routes.finance import phoenix_today, roll_repeating_bills

    db = SessionLocal()
    try:
        added = roll_repeating_bills(db, phoenix_today())
        db.commit()
        print(f"[Finance] Repeating bills rolled forward — {added} added")
    except SQLAlchemyError as e:
        db.rollback()
        print(f"[Finance] Roll-forward skipped: {e.__class__.__name__}")
    finally:
        db.close()


def mail_sync_wanted() -> bool:
    on = lambda name: os.getenv(name, "").strip().lower() == "true"
    return on("MAIL_SYNC_ENABLED") and on("MAIL_INBOX_ENABLED")


def _add_mail_job() -> None:
    from app.mail_sync import scheduled_sync
    scheduler.add_job(scheduled_sync, "interval", seconds=60, id="mail_sync_job", replace_existing=True,
                      max_instances=1, coalesce=True)


def start_mail_sync() -> bool:
    """Only the once-a-minute email check, nothing else. The app starts without the full scheduler
    (no follow-up texts, no bill roll-forward), so this is how the inbox stays current on its own.
    Reads Gmail and saves mail; sends nothing. Returns True when the job was scheduled."""
    if not mail_sync_wanted():
        return False
    _add_mail_job()
    if not scheduler.running:
        scheduler.start()
    return True


async def board_alert_catch_up_job():
    """Every few minutes: shop TV to-dos for customer items that need the owner, in case a change was missed."""
    import asyncio
    from app import shop_board
    await asyncio.to_thread(shop_board.reconcile_in_background)


def board_catch_up_wanted() -> bool:
    from app import shop_board
    return shop_board.alerts_enabled()


def start_board_catch_up() -> bool:
    """Only the shop TV's alert catch-up (SHOP_BOARD_ALERTS on). It used to run inside the TV's refresh,
    so a page view wrote to the database. Touches only board to-dos; sends nothing. True when scheduled."""
    if not board_catch_up_wanted():
        return False
    from app import shop_board
    scheduler.add_job(board_alert_catch_up_job, "interval", seconds=shop_board.RECONCILE_EVERY,
                      id="board_alert_catch_up_job", replace_existing=True, max_instances=1, coalesce=True)
    if not scheduler.running:
        scheduler.start()
    return True


async def idle_alerts_job():
    """Every few minutes: phone reminders for anything waiting on the owner too long (app/idle_alerts.py)."""
    import asyncio
    from app import idle_alerts
    await asyncio.to_thread(idle_alerts.run_check)


def start_idle_alerts() -> bool:
    """Only the idle reminders. Reads, and sends only to the owner's own devices. True when scheduled."""
    from app import idle_alerts
    scheduler.add_job(idle_alerts_job, "interval", seconds=int(idle_alerts.CHECK_EVERY.total_seconds()),
                      id="idle_alerts_job", replace_existing=True, max_instances=1, coalesce=True)
    if not scheduler.running:
        scheduler.start()
    return True


async def vehicle_details_job():
    """Every six hours: year, model, trim and engine filled from the VIN where blank (app/vehicle_details.py)."""
    import asyncio
    from app import vehicle_details
    await asyncio.to_thread(vehicle_details.run_sweep)


def start_vehicle_details() -> bool:
    """The VIN details fill. Reads NHTSA's decoder and fills blanks only; sends nothing. True when scheduled."""
    from app import vehicle_details
    scheduler.add_job(vehicle_details_job, "interval", seconds=vehicle_details.SWEEP_EVERY_SECONDS,
                      id="vehicle_details_job", replace_existing=True, max_instances=1, coalesce=True,
                      next_run_time=datetime.now(scheduler.timezone) + timedelta(seconds=90))
    if not scheduler.running:
        scheduler.start()
    return True


def start_scheduler():
    scheduler.add_job(followup_job, "cron", hour=9, minute=0, id="followup_job", replace_existing=True)
    scheduler.add_job(bank_pull_job, "cron", hour="6,12,17", minute=30, id="bank_pull_job", replace_existing=True)
    scheduler.add_job(finance_rollover_job, "cron", hour=0, minute=15, id="finance_rollover_job", replace_existing=True)
    if mail_sync_wanted():
        _add_mail_job()
    scheduler.start()
    print("[Scheduler] Started — follow-up job daily at 9:00 AM, bill roll-forward daily at 12:15 AM Phoenix time")
