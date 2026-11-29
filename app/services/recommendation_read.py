"""
Read-side access to a user's active recommendation.

Extracted from RecommendationService so the read path survives retirement of
the v1 generation pipeline (Rev5 C1). Fetches the active recommendation from
cache or DB; falls back to popular courses on cold start. Always returns
plain-dict products — ORM objects must never be cached.
"""
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.models.product import Product
from app.models.recommendation import Recommendation
from app.core.cache import cache


def _load_products_in_order(db: Session, product_ids: List[int]) -> List[Product]:
    """Fetch recommendation products in one query while retaining stored order."""
    if not product_ids:
        return []
    products = db.query(Product).filter(Product.id.in_(product_ids)).all()
    product_map = {product.id: product for product in products}
    return [product_map[product_id] for product_id in product_ids if product_id in product_map]


def _product_to_dict(product: Product, reason: str = "") -> Dict[str, Any]:
    """Convert a Product ORM object to a plain dict (ORM objects must never be cached)."""
    return {
        "id": product.id,
        "title": product.title,
        "category": product.category,
        "level": product.level,
        "price": product.price,
        "rating": product.rating,
        "description": product.description,
        "skills_taught": product.skills_taught or [],
        "tags": product.tags or [],
        "metadata_json": product.metadata_json or {},
        "reason": reason,
    }


def get_active(db: Session, user_id: int) -> Optional[Dict[str, Any]]:
    """
    Fetch active recommendation from cache or DB.
    If user has <3 events (cold start), return popular courses fallback.
    """
    # Try cache
    cached_rec = cache.get(f"active_rec:{user_id}")
    if cached_rec:
        # Attach product dicts with paired reasons
        pids = cached_rec.get("product_ids", [])
        reasons = cached_rec.setdefault("product_reasons", [])
        fetched = _load_products_in_order(db, pids)
        reason_by_product_id = {
            product_id: reasons[index]
            for index, product_id in enumerate(pids)
            if index < len(reasons)
        }
        cached_rec["products"] = [
            _product_to_dict(p, reason_by_product_id.get(p.id, ""))
            for p in fetched
        ]
        return cached_rec

    # Fetch from DB
    rec = db.query(Recommendation).filter(
        Recommendation.user_id == user_id,
        Recommendation.is_active == True  # noqa: E712
    ).order_by(Recommendation.created_at.desc()).first()

    if rec:
        pids = rec.product_ids_json or []
        reasons = rec.product_reasons or []
        fetched = _load_products_in_order(db, pids)
        reason_by_product_id = {
            product_id: reasons[index]
            for index, product_id in enumerate(pids)
            if index < len(reasons)
        }
        products = [
            _product_to_dict(p, reason_by_product_id.get(p.id, ""))
            for p in fetched
        ]
        result = {
            "id": rec.id,
            "narrative": rec.narrative,
            "product_ids": pids,
            "product_reasons": reasons,
            "products": products,
            "quality_score": rec.quality_score,
            "trigger_reason": rec.trigger_reason,
            "created_at": rec.created_at
        }
        cache.set(f"active_rec:{user_id}", result, ttl_seconds=3600)
        return result

    # Cold-Start Fallback if no recommendation exists yet
    # Deterministic ordering so "popular/trending" is stable across calls
    popular_products = db.query(Product).filter(
        (Product.is_popular == True) | (Product.is_trending == True)  # noqa: E712
    ).order_by(Product.id.asc()).limit(5).all()

    return {
        "id": 0,
        "narrative": "### Welcome to CourseStore 2026! 🚀\nExplore our most popular and trending courses tailored for tech professionals. As you browse, our AI agent will personalize recommendations specifically for your goals.",
        "product_ids": [p.id for p in popular_products],
        "product_reasons": [],
        "products": [_product_to_dict(p) for p in popular_products],
        "quality_score": 100,
        "trigger_reason": "cold_start_fallback",
        "created_at": None
    }
