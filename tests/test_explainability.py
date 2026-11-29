"""Explainability tests: profile explain panel, interest bars, rec diff, fit badge."""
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
    user = User(
        email=_uuid_email(prefix),
        hashed_password=get_password_hash(password) if password != "x" else "x",
        full_name="Phase4 Tester",
        token_version=0,
        **kwargs,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user

def _make_product(db):
    product = Product(
        title=f"Course {uuid.uuid4().hex[:8]}",
        category="AI",
        level="Beginner",
        price=49.99,
        rating=4.6,
        description="Test course description",
        tags=["test"],
    )
    db.add(product)
    db.commit()
    db.refresh(product)
    return product

def _seed_rec_with_run(db, user, product_ids, final_score=None, is_active=True, candidate_title="Test Course"):
    rec = Recommendation(
        user_id=user.id,
        narrative="n",
        product_ids_json=list(product_ids),
        quality_score=85,
        trigger_reason="manual",
        is_active=is_active,
    )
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

def _bearer_user(user):
    token = create_access_token(subject=user.id, token_version=user.token_version)
    return {"Authorization": f"Bearer {token}"}

def test_profile_renders_explain_panel(client, db_session):
    """Seeded active rec + done AgentRun -> /profile renders explain details."""
    user = _make_user(db_session)
    product = _make_product(db_session)
    _seed_rec_with_run(db_session, user, [product.id], final_score=0.83)

    r = client.get("/profile", headers=_bearer(
        create_access_token(subject=user.id, token_version=user.token_version)
    ))
    assert r.status_code == 200, r.text
    html = r.text
    assert "Why am I seeing this?" in html
    assert "Test Course" in html
    assert "83" in html  # final_score 0.83 -> "final score 83%"
    assert "Current strategy" in html
    assert "Analyze" in html   # AGENT_NODE_SEQUENCE first node badge
    assert "Persist" in html   # AGENT_NODE_SEQUENCE last node badge


# ============================================================
# 2. /profile empty state
# ============================================================

def test_profile_empty_state_without_rec(client, db_session):
    """User with no recommendations gets friendly copy, no breakdown block."""
    user = _make_user(db_session)

    r = client.get("/profile", headers=_bearer(
        create_access_token(subject=user.id, token_version=user.token_version)
    ))
    assert r.status_code == 200, r.text
    html = r.text
    assert "hasn't generated a recommendation" in html
    assert "Score breakdown" not in html


# ============================================================
# 3. _compute_interest_bars pure function
# ============================================================

def test_interest_bars_computation():
    """Bars normalized to % of max, sorted desc; empty inputs give []."""
    bars = _compute_interest_bars(
        {"category_scores": {"AI": 4.0, "Web": 1.0, "Data": 2.0}}
    )
    assert bars == [
        {"category": "AI", "pct": 100},
        {"category": "Data", "pct": 50},
        {"category": "Web", "pct": 25},
    ]
    assert _compute_interest_bars({}) == []
    assert _compute_interest_bars(None) == []


# ============================================================
# 4. _compute_rec_diff pure function
# ============================================================

def test_rec_diff_computation():
    """added/removed counts; None when either side missing or identical."""
    prev = SimpleNamespace(product_ids_json=[1, 2])
    curr = SimpleNamespace(product_ids_json=[2, 3])
    assert _compute_rec_diff(prev, curr) == {"added": 1, "removed": 1}

    same_a = SimpleNamespace(product_ids_json=[1, 2])
    same_b = SimpleNamespace(product_ids_json=[2, 1])
    assert _compute_rec_diff(same_a, same_b) is None

    assert _compute_rec_diff(None, curr) is None
    assert _compute_rec_diff(prev, None) is None


# ============================================================
# 5. Dashboard fit badge
# ============================================================

def test_fit_badge_renders_on_dashboard(client, db_session):
    """candidate final_score 0.66 for the recommended product -> '66% fit'."""
    user = _make_user(db_session)
    product = _make_product(db_session)
    _seed_rec_with_run(db_session, user, [product.id], final_score=0.66)

    r = client.get("/dashboard", headers=_bearer(
        create_access_token(subject=user.id, token_version=user.token_version)
    ))
    assert r.status_code == 200, r.text
    assert "66% fit" in r.text


# ============================================================
# 6. Dashboard rec diff chip + first-time hidden
# ============================================================

def test_rec_diff_renders_and_first_time_hidden(client, db_session):
    """Active [1,2] vs previous inactive [2,3] -> '+1 new' / '-1 dropped';
    fresh user sees no diff line at all."""
    user = _make_user(db_session)

    # Previous (inactive) recommendation created FIRST so ordering by
    # created_at desc puts the active one last regardless of resolution.
    prev_rec = Recommendation(
        user_id=user.id,
        narrative="older",
        product_ids_json=[2, 3],
        quality_score=80,
        trigger_reason="manual",
        is_active=False,
    )
    db_session.add(prev_rec)
    db_session.commit()
    db_session.refresh(prev_rec)

    active_rec = Recommendation(
        user_id=user.id,
        narrative="newer",
        product_ids_json=[1, 2],
        quality_score=85,
        trigger_reason="manual",
        is_active=True,
    )
    db_session.add(active_rec)
    db_session.commit()
    db_session.refresh(active_rec)

    token = create_access_token(subject=user.id, token_version=user.token_version)
    r = client.get("/dashboard", headers=_bearer(token))
    assert r.status_code == 200, r.text
    html = r.text
    assert "+1 new" in html
    # Template uses U+2212 MINUS SIGN before "{{ n }} dropped"
    assert "\u22121 dropped" in html
    assert "since your last recommendation" in html

    # Fresh user: no previous rec -> diff line entirely absent
    fresh = _make_user(db_session)
    r2 = client.get("/dashboard", headers=_bearer(
        create_access_token(subject=fresh.id, token_version=fresh.token_version)
    ))
    assert r2.status_code == 200, r2.text
    assert "since your last recommendation" not in r2.text


# ============================================================
# 7. Data export: self-only + well-formed
# ============================================================

def test_no_admin_data_in_user_pages(client, db_session):
    """/profile and /dashboard must not expose agent-run cost/model/error ids."""
    user = _make_user(db_session)
    _seed_rec_with_run(db_session, user, [1], final_score=0.5)
    token = create_access_token(subject=user.id, token_version=user.token_version)

    forbidden = ["cost_usd", "model_used", "last_error", '"run_id"']
    for path in ("/profile", "/dashboard"):
        r = client.get(path, headers=_bearer(token))
        assert r.status_code == 200, r.text
        html = r.text
        for needle in forbidden:
            assert needle not in html, f"leak {needle!r} on {path}"

