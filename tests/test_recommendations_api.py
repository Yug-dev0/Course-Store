"""Recommendations API tests: /current, /refresh, /dismiss."""
import time
import uuid
import pytest
from fastapi.testclient import TestClient
from app.main import app
from app.core.database import SessionLocal
from app.core.cache import cache
from app.core.security import create_access_token, decode_access_token, verify_token_version
from app.models.user import User
from app.models.recommendation import Recommendation
from app.models.agent_run import AgentRun

@pytest.fixture
def client():
    return TestClient(app)

@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()

def test_g41_poll_endpoint_returns_cached_on_second_call(client, db):
    """G4.1: Second poll hit returns cached=True."""
    # Create a user + recommendation
    email = f"poll_cache_{int(time.time())}@test.com"
    user = User(email=email, hashed_password="x", full_name="Poll Tester")
    db.add(user)
    db.commit()
    db.refresh(user)

    rec = Recommendation(
        user_id=user.id,
        narrative="Test narrative for cache freshness",
        product_ids_json=[1, 2, 3],
        quality_score=85,
        trigger_reason="manual",
        is_active=True,
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)

    # Create a valid token for this user
    token = create_access_token(subject=user.id, token_version=user.token_version)

    cache.delete(f"active_rec:{user.id}")

    # First call — cache miss, populates cache
    r1 = client.get(
        "/api/recommendations/current",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r1.status_code == 200, f"First poll failed: {r1.text}"
    assert r1.json().get("cached") is False

    # Second call — cache hit
    r2 = client.get(
        "/api/recommendations/current",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r2.status_code == 200
    assert r2.json().get("cached") is True


def test_get_recommendations_endpoint(client, db_session):
    """Recommendation read path: /current returns the active rec (or 204 when
    none), and the cold-start fallback still yields the narrative contract."""
    from app.core.cache import cache
    from app.core.security import create_access_token
    from app.models.recommendation import Recommendation
    from app.models.user import User
    from app.services.recommendation_read import get_active

    user = User(email="read_path_test@gmail.com", hashed_password="pw", full_name="Read Path")
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    headers = {"Authorization": f"Bearer {create_access_token(subject=user.id, token_version=user.token_version)}"}
    cache.delete(f"active_rec:{user.id}")

    # No active recommendation yet -> 204 No Content
    empty = client.get("/api/recommendations/current", headers=headers)
    assert empty.status_code == 204

    # Cold-start fallback (service-level read path) keeps the response contract
    fallback = get_active(db_session, user.id)
    assert "narrative" in fallback
    assert "product_ids" in fallback

    # Once a recommendation exists, /current serves it with the same contract
    db_session.add(
        Recommendation(
            user_id=user.id,
            narrative="Your personalized course path",
            product_ids_json=[1],
            quality_score=80,
            trigger_reason="manual",
            is_active=True,
        )
    )
    db_session.commit()
    resp = client.get("/api/recommendations/current", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["narrative"] == "Your personalized course path"
    assert data["product_ids"] == [1]


# --- Part 3: New coverage for refresh + dismiss (router that fixed critical concurrency bug) ---

def test_refresh_enforces_single_flight(client, db_session):
    """Two rapid POST /refresh calls for the same user must not both start an
    agent run — the partial unique index + atomic claim should let exactly one
    through, per the C6 single-flight fix this endpoint exists to preserve."""
    from app.core.security import create_access_token
    from app.models.agent_run import AgentRun
    from app.config import settings

    # Ensure LLM and budget gates pass
    orig_llm = settings.LLM_ENABLED
    orig_budget = settings.LLM_DAILY_BUDGET_USD
    settings.LLM_ENABLED = True
    settings.LLM_DAILY_BUDGET_USD = 1_000_000.0
    try:
        user = User(email=f"refresh_sf_{uuid.uuid4().hex[:8]}@test.com", hashed_password="x", full_name="Refresh Tester", token_version=0)
        db_session.add(user)
        db_session.commit()
        db_session.refresh(user)

        token = create_access_token(subject=user.id, token_version=user.token_version)
        headers = {"Authorization": f"Bearer {token}"}

        r1 = client.post("/api/recommendations/refresh", headers=headers)
        r2 = client.post("/api/recommendations/refresh", headers=headers)

        assert r1.status_code == 202, f"expected 202, got {r1.status_code}: {r1.text}"
        assert r2.status_code == 202, f"expected 202, got {r2.status_code}: {r2.text}"

        # One should be enqueued, the other refresh_requested / already_in_flight — never two independent runs
        statuses = {r1.json().get("status"), r2.json().get("status")}
        assert "enqueued" in statuses, f"expected one enqueued, got {statuses}: {r1.json()} {r2.json()}"

        active_runs = (
            db_session.query(AgentRun)
            .filter(AgentRun.user_id == user.id, AgentRun.status.in_(["queued", "running"]))
            .count()
        )
        assert active_runs <= 1, f"expected at most 1 active run, found {active_runs}"
    finally:
        settings.LLM_ENABLED = orig_llm
        settings.LLM_DAILY_BUDGET_USD = orig_budget


def test_dismiss_marks_recommendation_and_is_self_only(client, db_session):
    """A user can dismiss their own active recommendation; dismissing a
    recommendation that is not theirs (or does not exist) must not succeed."""
    from app.core.security import create_access_token

    user_a = User(email=f"dismiss_a_{uuid.uuid4().hex[:8]}@test.com", hashed_password="x", full_name="Dismiss A", token_version=0)
    user_b = User(email=f"dismiss_b_{uuid.uuid4().hex[:8]}@test.com", hashed_password="x", full_name="Dismiss B", token_version=0)
    db_session.add_all([user_a, user_b])
    db_session.commit()
    db_session.refresh(user_a)
    db_session.refresh(user_b)

    rec = Recommendation(
        user_id=user_a.id,
        narrative="Dismiss test narrative",
        product_ids_json=[1],
        quality_score=80,
        trigger_reason="manual",
        is_active=True,
    )
    db_session.add(rec)
    db_session.commit()
    db_session.refresh(rec)
    # Populate cache as the real store does
    cache.set(f"active_rec:{user_a.id}", {"id": rec.id, "narrative": rec.narrative, "product_ids": [1], "product_reasons": [], "quality_score": 80}, 900)

    token_a = create_access_token(subject=user_a.id, token_version=user_a.token_version)
    token_b = create_access_token(subject=user_b.id, token_version=user_b.token_version)

    # A can dismiss own rec
    r1 = client.post(f"/api/recommendations/dismiss/{rec.id}", headers={"Authorization": f"Bearer {token_a}"})
    assert r1.status_code == 200, f"expected 200, got {r1.status_code}: {r1.text}"
    assert r1.json().get("status") == "dismissed"
    db_session.expire_all()
    assert db_session.get(Recommendation, rec.id).is_active is False
    assert cache.get(f"active_rec:{user_a.id}") is None

    # B cannot dismiss A''s rec (now inactive, but also not theirs) -> 404
    r2 = client.post(f"/api/recommendations/dismiss/{rec.id}", headers={"Authorization": f"Bearer {token_b}"})
    assert r2.status_code == 404, f"expected 404 for cross-user dismiss, got {r2.status_code}: {r2.text}"

    # Non-existent id -> 404
    r3 = client.post(f"/api/recommendations/dismiss/999999", headers={"Authorization": f"Bearer {token_a}"})
    assert r3.status_code == 404
