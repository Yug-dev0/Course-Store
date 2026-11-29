"""
Rev5 recommendations router with cache-first polling.
"""
import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status, Response
from fastapi.responses import JSONResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.core.database import get_db, SessionLocal
from app.core.cache import cache
from app.dependencies import get_current_user
from app.models.user import User
from app.models.agent_run import AgentRun
from app.models.recommendation import Recommendation
from app.models.product import Product
from app.services.trigger_engine import enqueue_run
from app.services import dispatcher
from app.services.signals import build_user_profile
from app.scheduler.daily_digest import send_digest_for_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/recommendations", tags=["Recommendations"])

CACHE_TTL_SECONDS = getattr(settings, "CACHE_TTL_SECONDS", 900)


@router.get("/current")
def get_current_recommendation(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Poll endpoint: returns the user's current active recommendation.
    
    Cache-first: hits in-memory TTL cache (900s). On miss, falls back to DB.
    Returns 204 No Content if no active recommendation exists.
    """
    cache_key = f"active_rec:{user.id}"
    
    # Try cache first
    cached = cache.get(cache_key)
    if cached is not None:
        # Load product details for the cached IDs
        product_ids = cached.get("product_ids", [])
        products = (
            db.query(Product)
            .filter(Product.id.in_(product_ids))
            .all()
            if product_ids else []
        )
        products_by_id = {p.id: p for p in products}
        
        return {
            "id": cached["id"],
            "narrative": cached["narrative"],
            "product_ids": product_ids,
            "product_reasons": cached.get("product_reasons", []),
            "quality_score": cached.get("quality_score"),
            "trigger_reason": cached.get("trigger_reason"),
            "products": [
                {
                    "id": p.id,
                    "title": p.title,
                    "category": p.category,
                    "level": p.level,
                    "description": p.description,
                    "skills_taught": p.skills_taught or [],
                }
                for pid in product_ids
                if (p := products_by_id.get(pid)) is not None
            ],
            "cached": True,
        }
    
    # Cache miss: fall back to DB
    rec = (
        db.query(Recommendation)
        .filter(Recommendation.user_id == user.id, Recommendation.is_active == True)  # noqa: E712
        .order_by(Recommendation.created_at.desc())
        .first()
    )
    
    if rec is None:
        # 204 must carry no body; HTTPException would illegally attach detail JSON.
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    
    # Load product details
    product_ids = rec.product_ids_json or []
    products = (
        db.query(Product).filter(Product.id.in_(product_ids)).all()
        if product_ids else []
    )
    products_by_id = {p.id: p for p in products}
    
    # Populate cache for next poll
    rec_data = {
        "id": rec.id,
        "narrative": rec.narrative or "",
        "product_ids": product_ids,
        "product_reasons": getattr(rec, "product_reasons", []) or [],
        "quality_score": rec.quality_score,
    }
    cache.set(cache_key, rec_data, CACHE_TTL_SECONDS)
    
    return {
        "id": rec.id,
        "narrative": rec.narrative or "",
        "product_ids": product_ids,
        "product_reasons": getattr(rec, "product_reasons", []) or [],
        "quality_score": rec.quality_score,
        "trigger_reason": rec.trigger_reason,
        "products": [
            {
                "id": p.id,
                "title": p.title,
                "category": p.category,
                "level": p.level,
                "description": p.description,
                "skills_taught": p.skills_taught or [],
            }
            for pid in product_ids
            if (p := products_by_id.get(pid)) is not None
        ],
        "cached": False,
    }


@router.post("/refresh")
def force_refresh_recommendation(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Fire-and-forget manual refresh via the v2 single-flight pipeline.

    Enqueues an agent run and hands it to the dispatcher; the run executes
    asynchronously on graph_v2. Single-flight enqueue makes a cache cooldown
    key unnecessary. Returns 202 with status:
    enqueued | refresh_requested | already_in_flight.
    """
    if not getattr(settings, "LLM_ENABLED", True):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Recommendation generation is temporarily disabled.",
        )

    # Gate 4: daily spend < cap (global, since the LLM budget is shared)
    budget_usd = float(getattr(settings, "LLM_DAILY_BUDGET_USD", 1.00))
    today_start = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    with SessionLocal() as spend_db:
        daily_spend = (
            spend_db.query(func.coalesce(func.sum(AgentRun.cost_usd), 0.0))
            .filter(AgentRun.created_at >= today_start)
            .scalar()
        )
    if float(daily_spend or 0.0) >= budget_usd:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Daily recommendation budget exhausted. Try again tomorrow.",
        )

    profile_hash = build_user_profile(db, user.id)["profile_hash"]
    res = enqueue_run(db, user.id, profile_hash, trigger_reason="manual")

    run_id = res.get("run_id")
    if run_id is not None:
        dispatcher.submit_run_sync(run_id)

    return JSONResponse(
        status_code=202,
        content={"status": res["status"], "run_id": res.get("run_id")},
    )


DIGEST_SEND_NOW_COOLDOWN_SECONDS = 300


@router.post("/digest/send-now")
def send_my_digest_now(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """User-initiated one-time digest send. Explicit consent via the button press itself;
    independent of DIGEST_EMAILS_ENABLED_GLOBAL by design (documented decision)."""
    if not getattr(settings, "LLM_ENABLED", True):
        raise HTTPException(status_code=503, detail="Recommendations are temporarily unavailable.")
    cache_key = f"digest:manual_send:{user.id}"
    if cache.get(cache_key):
        raise HTTPException(status_code=429, detail="You already requested a digest recently. Please wait a few minutes before trying again.")
    cache.set(cache_key, True, ttl_seconds=DIGEST_SEND_NOW_COOLDOWN_SECONDS)
    return send_digest_for_user(db, user, bypass_opt_in=True)


@router.post("/dismiss/{recommendation_id}", status_code=status.HTTP_200_OK)
def dismiss_recommendation(
    recommendation_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Mark a recommendation as dismissed (deactivates it)."""
    rec = (
        db.query(Recommendation)
        .filter(
            Recommendation.id == recommendation_id,
            Recommendation.user_id == user.id,
        )
        .first()
    )
    if rec is None:
        raise HTTPException(status_code=404, detail="Recommendation not found")
    
    rec.is_active = False
    db.commit()
    
    # Invalidate cache so next poll sees no active rec
    cache_key = f"active_rec:{user.id}"
    cache.delete(cache_key)
    
    return {"status": "dismissed", "recommendation_id": recommendation_id}