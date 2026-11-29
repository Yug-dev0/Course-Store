import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import List
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.core.database import SessionLocal
from app.models.agent_run import AgentRun
from app.models.user import User
from app.models.event import Event
from app.services import dispatcher, trigger_engine
from app.services.signals import build_user_profile
from app.services.recommendation_read import get_active as _get_active_rec
from app.services.email_service import send_daily_digest_email
from app.services.digest import (
    compute_digest_fingerprint,
    should_send_digest,
    record_digest_sent,
)

logger = logging.getLogger(__name__)

scheduler = AsyncIOScheduler()

# Domains that should NEVER receive digest emails (seeded / placeholder / fake)
PLACEHOLDER_EMAIL_DOMAINS = {
    "example.com",
    "coursestore.local",
    "aura.com",
    "test.com",
    "localhost",
    "fake.com",
    "mailinator.com",
}

# Basic RFC-5322-ish check — catches obvious garbage like "guest" or "@@.com"
EMAIL_RE = re.compile(r"^[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}$", re.IGNORECASE)

# Hard cap on how many users a single digest run may process
MAX_DIGEST_USERS_PER_RUN = 200


def _is_sendable_email(email: str) -> bool:
    """Return True only for real, owned email addresses we can actually deliver to."""
    if not email or not isinstance(email, str):
        return False
    email = email.strip()
    if not EMAIL_RE.match(email):
        return False
    domain = email.split("@", 1)[1].lower()
    return domain not in PLACEHOLDER_EMAIL_DOMAINS


def send_digest_for_user(db: Session, user: User, *, bypass_opt_in: bool = False) -> dict:
    """
    Generate (via the v2 single-flight pipeline) and email the daily digest for
    a single user. Returns {"status": ...} with EXACTLY one of:
      "sent" | "skipped_not_sendable" | "skipped_opted_out" |
      "skipped_duplicate" | "skipped_budget" | "skipped_in_flight" | "failed"

    bypass_opt_in=True is ONLY for the explicit user-initiated send-now action
    (the user's button press is itself consent); the recurring batch job must
    always pass False so opt-in gating is enforced.
    """
    # Gate 1: never mail placeholder / fake / non-sendable addresses
    if not _is_sendable_email(user.email):
        logger.info(
            f"[Digest] Skipping non-sendable email for user #{user.id}: {user.email!r}"
        )
        return {"status": "skipped_not_sendable"}

    # Gate 2: per-user digest opt-in (bypass only for explicit send-now action)
    if not bypass_opt_in and not user.digest_emails_enabled:
        return {"status": "skipped_opted_out"}

    uid = user.id
    today_start = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    budget_usd = float(getattr(settings, "LLM_DAILY_BUDGET_USD", 1.00))

    try:
        # Gate 4: daily spend < cap (global, since the LLM budget is shared)
        daily_spend = (
            db.query(func.coalesce(func.sum(AgentRun.cost_usd), 0.0))
            .filter(AgentRun.created_at >= today_start)
            .scalar()
        )
        if float(daily_spend or 0.0) >= budget_usd:
            return {"status": "skipped_budget"}

        # C1: gated enqueue into the v2 single-flight pipeline,
        # bounded wait, then a read-only cached fetch. The old
        # synchronous v1 generation call is retired from here.
        profile_hash = build_user_profile(db, uid)["profile_hash"]
        res = trigger_engine.enqueue_run(
            db, uid, profile_hash, trigger_reason="digest"
        )
        if res["status"] != "enqueued":
            return {"status": "skipped_in_flight"}

        dispatcher.submit_run_sync(res["run_id"])

        run_status = None
        for _ in range(30):  # ≤30s bounded wait for the run
            time.sleep(1)
            row = (
                db.query(AgentRun)
                .filter(AgentRun.id == res["run_id"])
                .first()
            )
            if row and row.status in ("done", "failed"):
                run_status = row.status
                break
        if run_status != "done":
            return {"status": "failed"}  # timeout or failed run

        # Read-only, cache-backed fetch of the fresh rec
        rec_dict = _get_active_rec(db, uid)
        narrative = rec_dict.get("narrative", "")
        courses_data = [
            {
                "id": p["id"],
                "title": p["title"],
                "category": p["category"],
                "price": p["price"],
                "level": p.get("level", ""),
            }
            for p in rec_dict.get("products", [])
        ]

        # G4.5: Content-fingerprint dedupe.
        # Skip identical digests so a user never gets the same email twice in a row.
        fingerprint = compute_digest_fingerprint(
            uid,
            rec_dict.get("product_ids", []),
            narrative,
        )
        if not should_send_digest(uid, fingerprint):
            logger.info(
                f"[Digest] Skipping duplicate digest for user #{uid} "
                f"(fp={fingerprint[:12]}...)"
            )
            return {"status": "skipped_duplicate"}

        sent = send_daily_digest_email(
            user_email=user.email,
            user_name=user.full_name or user.email.split("@")[0] or "Learner",
            narrative=narrative,
            courses=courses_data,
        )

        if sent:
            # Record fingerprint so next run can dedupe against this send
            record_digest_sent(uid, fingerprint)
            logger.info(f"[Digest] Sent email to {user.email} (user #{uid})")
            return {"status": "sent"}

        logger.warning(f"[Digest] Email send failed for {user.email} (user #{uid})")
        return {"status": "failed"}
    except Exception as user_err:
        logger.error(f"Error processing digest for user {uid}: {str(user_err)}")
        return {"status": "failed"}


async def _run_daily_digest_body() -> int:
    """
    Core digest logic: find active users and hand each to send_digest_for_user.
    Skips placeholder/invalid emails so we never mail seed accounts or bounce.
    Skips duplicate digests via content fingerprint (G4.5).
    Honors the global LLM flag and daily spend budget (Gate 4 parity), and uses
    a fresh DB session per user so none is held across users or long awaits.
    Opt-in gating happens per user inside send_digest_for_user (not SQL).
    """
    if not getattr(settings, "DIGEST_EMAILS_ENABLED_GLOBAL", False):
        logger.warning("[Digest] DIGEST_EMAILS_ENABLED_GLOBAL=False — skipping daily digest run entirely.")
        return 0

    logger.info("Starting Daily Digest Job...")
    processed_count = 0
    skipped_count = 0
    duplicate_count = 0
    failed_count = 0
    budget_skipped_count = 0
    skipped_existing = 0
    opted_out_count = 0

    if not getattr(settings, "LLM_ENABLED", True):
        logger.warning("[Digest] LLM_ENABLED=False — skipping daily digest run.")
        return 0

    try:
        twenty_four_hours_ago = datetime.now(timezone.utc) - timedelta(hours=24)

        with SessionLocal() as db:
            active_user_ids = db.query(Event.user_id).filter(
                Event.created_at >= twenty_four_hours_ago
            ).distinct().all()

        user_ids = [uid[0] for uid in active_user_ids]
        if len(user_ids) > MAX_DIGEST_USERS_PER_RUN:
            logger.info(
                f"[Digest] Truncating user list {len(user_ids)} -> "
                f"{MAX_DIGEST_USERS_PER_RUN} (MAX_DIGEST_USERS_PER_RUN)"
            )
            user_ids = user_ids[:MAX_DIGEST_USERS_PER_RUN]

        logger.info(f"Found {len(user_ids)} active users for daily digest")

        budget_exhausted = False

        batch_size = 10
        for i in range(0, len(user_ids), batch_size):
            if budget_exhausted:
                break
            batch = user_ids[i:i + batch_size]
            for uid in batch:
                with SessionLocal() as db:
                    user = db.query(User).filter(User.id == uid).first()
                    if not user:
                        continue

                    # send_digest_for_user returns {"status": ...} (the same
                    # dict the /digest/send-now endpoint serializes); unpack
                    # it for the per-status tallies below.
                    result = send_digest_for_user(db, user)
                    status = result.get("status") if isinstance(result, dict) else result

                    if status == "sent":
                        processed_count += 1
                    elif status == "skipped_not_sendable":
                        skipped_count += 1
                    elif status == "skipped_duplicate":
                        duplicate_count += 1
                    elif status == "skipped_in_flight":
                        skipped_existing += 1
                    elif status == "skipped_opted_out":
                        opted_out_count += 1
                    elif status == "failed":
                        failed_count += 1
                    elif status == "skipped_budget":
                        budget_skipped_count += 1
                        # Once-per-run warn; stop-on-exhaustion breaks both loops.
                        if not budget_exhausted:
                            logger.warning(
                                "[Digest] Daily LLM budget exhausted — "
                                "stopping digest run for remaining users."
                            )
                            budget_exhausted = True
                        break

            if not budget_exhausted and i + batch_size < len(user_ids):
                await asyncio.sleep(1.0)

        logger.info(
            f"Completed Daily Digest Job. "
            f"Processed={processed_count}, "
            f"Failed={failed_count}, "
            f"Skipped (non-sendable)={skipped_count}, "
            f"Duplicates (G4.5)={duplicate_count}, "
            f"Skipped (budget)={budget_skipped_count}, "
            f"Skipped (run in flight)={skipped_existing}, "
            f"Opted-out={opted_out_count}, "
            f"Total={len(user_ids)}."
        )
        return processed_count
    except Exception as e:
        logger.error(f"Error in run_daily_digest_job: {str(e)}")
        return processed_count


def _run_daily_digest_in_thread() -> int:
    """Synchronous entrypoint for threadpool workers."""
    return asyncio.run(_run_daily_digest_body())


async def run_daily_digest_job() -> int:
    """Async public API — offloads full job to threadpool so main loop stays responsive."""
    logger.info("Dispatching Daily Digest Job to threadpool...")
    return await run_in_threadpool(_run_daily_digest_in_thread)


def start_scheduler():
    """Start APScheduler background job (runs daily at 9:00 AM)."""
    scheduler.add_job(
        run_daily_digest_job,
        trigger="cron",
        hour=9,
        minute=0,
        id="daily_digest_job",
        replace_existing=True,
    )
    scheduler.start()
    logger.info("APScheduler initialized: Daily Digest job scheduled for 09:00 AM daily.")