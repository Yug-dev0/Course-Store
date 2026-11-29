"""
Stale-run sweep (Rev5 §5.6).
Own APScheduler job, every 60s — same shape as the outbox reconciler,
NOT folded into the dispatcher loop.

Reclaims orphaned runs:
    status='running' AND lease_until < now        =>  status='failed', last_error='lease_expired'
    status='queued'  AND created_at < now-120s    =>  status='failed', last_error='queued_orphan_timeout'

This frees the partial-unique single-flight slot so a crashed or wedged run
can never block a user forever. C5: opens its own session.
"""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import update

from app.core.database import SessionLocal
from app.models.agent_run import AgentRun

logger = logging.getLogger(__name__)

SWEEP_INTERVAL_SECONDS = 60
QUEUED_MAX_AGE_SECONDS = 120

_scheduler = None


def sweep_stale_runs() -> int:
    """Reclaim lease-expired running runs and orphaned queued runs. Returns count reclaimed."""
    now = datetime.now(timezone.utc)
    with SessionLocal() as session:
        result = session.execute(
            update(AgentRun)
            .where(
                AgentRun.status == "running",
                AgentRun.lease_until != None,  # noqa: E711
                AgentRun.lease_until < now,
            )
            .values(status="failed", last_error="lease_expired")
        )
        session.commit()
        reclaimed = result.rowcount
        if reclaimed:
            logger.info(f"[sweep] reclaimed {reclaimed} stale run(s)")

        # C3: queued rows older than QUEUED_MAX_AGE_SECONDS were never claimed
        # (crash before claim / dispatcher down / job queue full). Fail them so
        # the single-flight slot frees up and fresh runs can be enqueued.
        result = session.execute(
            update(AgentRun)
            .where(
                AgentRun.status == "queued",
                AgentRun.created_at < now - timedelta(seconds=QUEUED_MAX_AGE_SECONDS),
            )
            .values(status="failed", last_error="queued_orphan_timeout")
        )
        session.commit()
        reclaimed += result.rowcount
        if result.rowcount:
            logger.info(
                f"[sweep] reclaimed {result.rowcount} orphaned queued run(s) "
                f"(queued_orphan_timeout)"
            )

        return reclaimed


def start_sweep_scheduler():
    """Start the sweep as its own APScheduler job (every 60s)."""
    global _scheduler
    if _scheduler is not None:
        return _scheduler

    from apscheduler.schedulers.background import BackgroundScheduler

    _scheduler = BackgroundScheduler(daemon=True)
    _scheduler.add_job(
        sweep_stale_runs,
        "interval",
        seconds=SWEEP_INTERVAL_SECONDS,
        id="stale_run_sweep",
        replace_existing=True,
        max_instances=1,
    )
    _scheduler.start()
    logger.info("[sweep] stale-run sweep scheduled every 60s")
    return _scheduler


def stop_sweep_scheduler():
    """Stop the sweep scheduler (call from lifespan shutdown)."""
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None