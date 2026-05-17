"""APScheduler cron for periodic Plaid sync and recurring detection."""

import logging

from apscheduler.schedulers.background import BackgroundScheduler

from .config import get_settings

logger = logging.getLogger(__name__)


def _run_sync_cycle():
    """Sync all healthy items, apply rules, refresh recurring."""
    from .database import get_db_session
    db = get_db_session()
    try:
        from .sync import sync_all_healthy
        from .rules import apply_rules
        from .recurring import refresh_recurring_all

        results = sync_all_healthy(db)
        logger.info("Sync cycle complete: %s", results)

        apply_rules(db)
        refresh_recurring_all(db)
    except Exception:
        logger.exception("Scheduled sync cycle failed")
    finally:
        db.close()


def schedule_delayed_sync(item_id: int, delay_seconds: int = 100):
    """Schedule a one-shot sync for a newly linked item."""
    from apscheduler.triggers.date import DateTrigger
    from datetime import datetime, timedelta, timezone

    scheduler = _get_global_scheduler()
    if not scheduler:
        logger.warning("Scheduler not running, skipping delayed sync for item %d", item_id)
        return

    run_time = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
    scheduler.add_job(
        _run_single_item_sync,
        trigger=DateTrigger(run_date=run_time),
        args=[item_id],
        id=f"delayed_sync_{item_id}",
        replace_existing=True,
        misfire_grace_time=300,
    )
    logger.info("Scheduled delayed sync for item %d in %ds", item_id, delay_seconds)


def _run_single_item_sync(item_id: int):
    """Sync a single item (used for post-Link delayed sync)."""
    from .database import get_db_session
    db = get_db_session()
    try:
        from .sync import sync_item
        from .rules import apply_rules
        from .recurring import refresh_recurring_for_item

        result = sync_item(item_id, db)
        logger.info("Delayed sync for item %d complete: %s", item_id, result)

        apply_rules(db)
        refresh_recurring_for_item(item_id, db)
    except Exception:
        logger.exception("Delayed sync failed for item %d", item_id)
    finally:
        db.close()


_scheduler_instance = None


def _get_global_scheduler():
    return _scheduler_instance


def init_scheduler() -> BackgroundScheduler:
    global _scheduler_instance
    settings = get_settings()
    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        _run_sync_cycle,
        "interval",
        hours=settings.sync_interval_hours,
        id="plaid_sync_cycle",
        replace_existing=True,
        misfire_grace_time=600,
    )
    _scheduler_instance = scheduler
    logger.info("Scheduler initialized: sync every %dh", settings.sync_interval_hours)
    return scheduler


def log_next_fire():
    """Log next scheduled fire time. Call after scheduler.start()."""
    scheduler = _get_global_scheduler()
    if not scheduler:
        return
    job = scheduler.get_job("plaid_sync_cycle")
    if job and job.next_run_time:
        logger.info("Next sync fire at %s UTC", job.next_run_time.strftime("%Y-%m-%d %H:%M:%S"))
    else:
        logger.warning("Sync job not found or not scheduled")
