"""Account management tests: export and deactivate."""
import json
import uuid
from types import SimpleNamespace
from app.core.security import create_access_token, get_password_hash
from app.main import _compute_interest_bars, _compute_rec_diff
from app.models.agent_run import AgentRun
from app.models.event import Event
from app.models.product import Product
from app.models.recommendation import Recommendation
from app.models.user import User

def _uuid_email(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:12]}@test.com"

def _bearer(token):
    return {"Authorization": f"Bearer {token}"}

def _make_user(db, password="x", prefix="user", **kwargs):
    user = User(email=_uuid_email(prefix), hashed_password=get_password_hash(password) if password != "x" else "x", full_name="Phase4 Tester", token_version=0, **kwargs)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user

def _make_product(db):
    product = Product(title=f"Course {uuid.uuid4().hex[:8]}", category="AI", level="Beginner", price=49.99, rating=4.6, description="Test course description", tags=["test"])
    db.add(product)
    db.commit()
    db.refresh(product)
    return product

def _seed_rec_with_run(db, user, product_ids, final_score=None, is_active=True, candidate_title="Test Course"):
    rec = Recommendation(user_id=user.id, narrative="n", product_ids_json=list(product_ids), quality_score=85, trigger_reason="manual", is_active=is_active)
    db.add(rec)
    db.commit()
    db.refresh(rec)
    candidates = [{"product_id": pid, "title": candidate_title, "category": "C", "level": "Beginner"} for pid in product_ids]
    if final_score is not None:
        candidates[0]["final_score"] = final_score
        candidates[0]["breakdown"] = {"retrieval": 0.9}
    run = AgentRun(user_id=user.id, profile_hash="a"*64, status="done", recommendation_id=rec.id, candidate_scores_json=json.dumps(candidates))
    db.add(run)
    db.commit()
    db.refresh(run)
    return rec, run

def test_export_self_only_and_well_formed(client, db_session):
    """Export contains only the caller's data and required top-level keys."""
    user_a = _make_user(db_session, password="Secret-A-pass-1", prefix="exporta")
    product = _make_product(db_session)

    for i in range(2):
        ev = Event(
            user_id=user_a.id,
            session_id=f"sess_{i}",
            event_type="course_view",
            payload_json={"course_id": product.id, "title": product.title},
        )
        db_session.add(ev)
    rec = Recommendation(
        user_id=user_a.id,
        narrative="Export test narrative",
        product_ids_json=[product.id],
        quality_score=80,
        trigger_reason="manual",
    )
    db_session.add(rec)
    db_session.commit()

    user_b = _make_user(db_session, prefix="exportb")

    r = client.get("/auth/me/export", headers=_bearer(
        create_access_token(subject=user_a.id, token_version=user_a.token_version)
    ))
    assert r.status_code == 200, r.text
    body = r.text
    data = json.loads(body)

    for key in ("account", "profile", "events", "recommendations"):
        assert key in data
    assert data["account"]["email"] == user_a.email
    assert len(data["events"]) == 2
    assert len(data["recommendations"]) >= 1

    assert "attachment" in r.headers.get("content-disposition", "")
    assert user_b.email not in body  # never another user's data


# ============================================================
# 8. Deactivate: state + token revocation
# ============================================================

def test_deactivate_sets_state_and_invalidates_tokens(client, db_session):
    """/auth/me/deactivate flips is_active, bumps token_version, kills JWTs."""
    user = _make_user(db_session)
    old_version = user.token_version
    old_token = create_access_token(subject=user.id, token_version=old_version)

    # Pre-check: token works before deactivation
    pre = client.get("/auth/me", headers=_bearer(old_token))
    assert pre.status_code == 200, pre.text

    r = client.post("/auth/me/deactivate", headers=_bearer(old_token))
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "deactivated"}

    db_session.expire_all()
    refreshed = db_session.query(User).filter(User.id == user.id).first()
    assert refreshed.is_active is False
    assert refreshed.token_version == old_version + 1

    # Old token must now be rejected (ver mismatch AND is_active False)
    post = client.get("/auth/me", headers=_bearer(old_token))
    assert post.status_code == 401


# ============================================================
# 9. Deactivated user cannot log back in
# ============================================================

def test_deactivated_user_cannot_login(client, db_session):
    """Correct credentials + deactivated account -> 403 Forbidden.

    auth.login catches ValueError from authenticate_user (raised ONLY when the
    password was actually correct but is_active is False) and maps it to 403.
    """
    # Hygiene: shared per-IP sliding-window rate limiter across the suite;
    # clear so this single legitimate login isn't throttled by other files.
    from app.routers.auth import _auth_rate_limit_map
    _auth_rate_limit_map.clear()

    password = "Sup3rSecret-Pass!"
    user = _make_user(db_session, password=password, prefix="deadlogin")
    user.is_active = False
    db_session.commit()

    r = client.post(
        "/auth/login",
        data={"username": user.email, "password": password},
    )
    assert r.status_code == 403, f"Expected 403, got {r.status_code}: {r.text}"




