"""Catalog API tests: products + search + stats."""
import uuid
from datetime import datetime, timedelta, timezone
import pytest
from app.main import build_user_stats
from app.models.user import User
from app.models.event import Event
from app.models.product import Product


def _unique_email(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}@gmail.com"


def test_get_products_endpoint(client):
    """Test public products endpoint."""
    response = client.get("/api/products")
    assert response.status_code == 200
    assert isinstance(response.json(), list)

def test_search_escapes_like_wildcards(client, db_session):
    """% and _ in the query match literally instead of acting as wildcards."""
    db_session.add(
        Product(
            title="100% Off_Course",
            category="Promo",
            level="Beginner",
            price=10.0,
            rating=4.5,
            description="special discounted item",
        )
    )
    db_session.add(
        Product(
            title="Plain Course",
            category="Promo",
            level="Beginner",
            price=10.0,
            rating=4.5,
            description="ordinary item",
        )
    )
    db_session.commit()

    hit = client.get("/search", params={"q": "100%"})
    assert hit.status_code == 200
    assert "100% Off_Course" in hit.text, "literal '%' query must match the exact title"
    assert "Plain Course" not in hit.text, "'%' must not behave as a LIKE wildcard"

    wildcard = client.get("/search", params={"q": "___"})
    assert wildcard.status_code == 200
    assert "Plain Course" not in wildcard.text, "'_' must not match any single character"
    assert "100% Off_Course" not in wildcard.text, "'_' must not match any single character"


# ============================================================
# 7. build_user_stats counts DISTINCT courses viewed
# ============================================================

def test_build_user_stats_distinct(db_session):
    """Duplicate course_view events for one course count once."""
    user = User(email=_unique_email("stats"), hashed_password="pw")
    db_session.add(user)
    db_session.flush()
    now = datetime.now(timezone.utc)
    db_session.add(
        Event(user_id=user.id, session_id="s1", event_type="course_view",
              payload_json={"course_id": 7}, created_at=now - timedelta(minutes=3))
    )
    db_session.add(
        Event(user_id=user.id, session_id="s1", event_type="course_view",
              payload_json={"course_id": 7}, created_at=now - timedelta(minutes=2))
    )
    db_session.add(
        Event(user_id=user.id, session_id="s1", event_type="course_view",
              payload_json={"course_id": 9}, created_at=now - timedelta(minutes=1))
    )
    db_session.commit()

    stats = build_user_stats(db_session, user.id)
    assert stats["courses_viewed"] == 2, f"expected 2 distinct courses, got {stats}"
    assert stats["events"] == 3

