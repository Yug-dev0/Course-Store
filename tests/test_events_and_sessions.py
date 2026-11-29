"""Events and anonymous sessions tests."""
import uuid
import time
from datetime import datetime, timedelta, timezone
import pytest
from app.dependencies import _gc_stale_anonymous_sessions
from app.models.user import User
from app.models.event import Event
from app.models.product import Product
from app.models.anonymous_session import AnonymousSession
from app.models.recommendation import Recommendation
from app.models.wishlist import WishlistItem
from app.services.trigger_engine import TriggerEngine, evaluate_5gate_trigger


def _unique_email(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}@gmail.com"
def test_ingest_event_batch_endpoint(client):
    """Test event batch ingestion endpoint."""
    from app.core import event_buffer  # Rev5: manual flush
    
    payload = {
        "events": [
            {
                "session_id": "test_session_123",
                "event_type": "page_view",
                "payload_json": {"path": "/"},
                "idempotency_key": "key_test_1"
            }
        ]
    }
    response = client.post("/api/events/batch", json=payload)
    assert response.status_code == 202
    data = response.json()
    # Rev5: async buffer returns "queued" + "accepted"
    assert data["status"] == "queued"
    assert data["accepted"] == 1
    
    # Manually flush buffer (TestClient doesn't run async background tasks)
    rows = event_buffer.drain()
    if rows:
        event_buffer.bulk_insert_events(rows)

def test_events_batch_returns_trigger_key(client):
    """Batch ingest answers 202 and carries a trigger summary (dict or null)."""
    resp = client.post(
        "/api/events/batch",
        json={
            "events": [
                {
                    "session_id": "sess_audit_trigger",
                    "event_type": "page_view",
                    "payload_json": {},
                }
            ]
        },
    )
    assert resp.status_code == 202, f"Expected 202, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert "trigger" in body, f"'trigger' key missing from response: {body}"
    assert body["trigger"] is None or isinstance(body["trigger"], dict)


# ============================================================
# 2. Digest fingerprint recorded only on successful send
# ============================================================

def test_five_gate_skips_legacy_cooldown(db_session):
    """
    A 5-minute-old active recommendation must NOT block the 5-gate policy
    (legacy 10-min cooldown applies only to the old evaluate_trigger path).
    """
    user = User(
        email=_unique_email("fivegate"),
        hashed_password="pw",
        is_active=True,
        is_admin=False,
    )
    db_session.add(user)
    db_session.flush()
    now = datetime.now(timezone.utc)
    for i in range(5):
        db_session.add(
            Event(
                user_id=user.id,
                session_id="sess",
                event_type="course_view",
                payload_json={},
                created_at=now - timedelta(seconds=i),
            )
        )
    db_session.add(
        Recommendation(
            user_id=user.id,
            narrative="prior rec",
            product_ids_json=[1],
            trigger_reason="manual",
            quality_score=80,
            is_active=True,
            created_at=now - timedelta(minutes=5),
        )
    )
    db_session.commit()

    legacy = TriggerEngine.evaluate_trigger(db_session, user.id, "sess")
    assert legacy["should_run_agent"] is False
    assert legacy["trigger_reason"] == "cooldown_active"

    result = evaluate_5gate_trigger(db_session, user.id, "sess")
    assert result["should_enqueue"] is True, f"expected enqueue, got: {result}"


# ============================================================
# 5. Anonymous-session GC
# ============================================================

def test_gc_removes_stale_anonymous_session_and_user(db_session, monkeypatch):
    """Stale (>30d) anon mapping AND its data-less user row are both deleted."""
    monkeypatch.setattr("app.dependencies._last_anon_gc_time", 0.0)
    user = User(
        email=f"anon_gc_{uuid.uuid4().hex[:8]}@guest.coursestore.local",
        hashed_password="pw",
    )
    db_session.add(user)
    db_session.flush()
    stale_ts = datetime.now(timezone.utc) - timedelta(days=40)
    session_id = "f" * 64
    db_session.add(
        AnonymousSession(id=session_id, user_id=user.id, created_at=stale_ts, last_seen_at=stale_ts)
    )
    db_session.commit()
    user_id = user.id

    _gc_stale_anonymous_sessions(db_session)
    db_session.expire_all()

    assert (
        db_session.query(AnonymousSession).filter(AnonymousSession.id == session_id).first() is None
    ), "stale anonymous session mapping should be deleted"
    assert db_session.query(User).filter(User.id == user_id).first() is None, (
        "user row with no events/recs/wishlist/agent-runs should be deleted"
    )

def test_gc_preserves_user_with_wishlist_item(db_session, monkeypatch):
    """A stale-mapping user who still owns wishlist items survives the GC."""
    monkeypatch.setattr("app.dependencies._last_anon_gc_time", 0.0)
    user = User(
        email=f"anon_gc_keep_{uuid.uuid4().hex[:8]}@guest.coursestore.local",
        hashed_password="pw",
    )
    product = Product(
        title="GC Keeper Course",
        category="General",
        level="Beginner",
        price=0.0,
        rating=4.5,
        description="kept alive by wishlist",
    )
    db_session.add_all([user, product])
    db_session.flush()
    db_session.add(WishlistItem(user_id=user.id, product_id=product.id))
    stale_ts = datetime.now(timezone.utc) - timedelta(days=40)
    session_id = "e" * 64
    db_session.add(
        AnonymousSession(id=session_id, user_id=user.id, created_at=stale_ts, last_seen_at=stale_ts)
    )
    db_session.commit()
    user_id = user.id

    _gc_stale_anonymous_sessions(db_session)
    db_session.expire_all()

    assert (
        db_session.query(AnonymousSession).filter(AnonymousSession.id == session_id).first() is None
    ), "stale mapping itself should still be removed"
    assert db_session.query(User).filter(User.id == user_id).first() is not None, (
        "user with wishlist history must be preserved"
    )




