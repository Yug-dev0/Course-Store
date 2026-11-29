"""
Phase 2 digest opt-in tests:
- users.digest_emails_enabled defaults to False with INTEGER storage affinity
- PATCH /auth/me/preferences persists the flag and is isolated per user
- PATCH requires authentication
- batch digest skips opted-out users (send_digest_for_user default)
- opted-in users flow through the v2 pipeline to a real send + fingerprint record
- POST /api/recommendations/digest/send-now bypasses opt-in (explicit consent),
  is rate-limited (429), and honors the global LLM kill-switch (503)
- DIGEST_EMAILS_ENABLED_GLOBAL=False short-circuits the batch job entirely
- POST /admin/run-digest-now requires admin privileges

Follows the established digest-mocking pattern from audit suite:
stub dispatcher.submit_run_sync to mark the enqueued run done synchronously.
"""
import asyncio
from unittest.mock import MagicMock
import uuid
from datetime import datetime, timezone

from sqlalchemy import text

from app.config import settings
from app.core.cache import cache
from app.core.database import SessionLocal, engine
from app.core.security import create_access_token
from app.models.agent_run import AgentRun
from app.models.anonymous_session import AnonymousSession
from app.models.event import Event
from app.models.recommendation import Recommendation
from app.models.user import User
from app.models.user_profile import UserProfile
from app.models.wishlist import WishlistItem
from app.scheduler import daily_digest
from app.services.digest import compute_digest_fingerprint, is_duplicate_digest, record_digest_sent


def _unique_email(prefix: str) -> str:
    # @gmail.com on purpose: PLACEHOLDER_EMAIL_DOMAINS excludes example.com etc.,
    # so gmail addresses are treated as sendable.
    return f"{prefix}_{uuid.uuid4().hex[:10]}@gmail.com"


def _auth_headers(user: User) -> dict:
    token = create_access_token(subject=user.id, token_version=user.token_version)
    return {"Authorization": f"Bearer {token}"}


def _make_user(db_session, prefix: str, *, digest_emails_enabled=None) -> User:
    kwargs = dict(email=_unique_email(prefix), hashed_password="pw")
    if digest_emails_enabled is not None:
        kwargs["digest_emails_enabled"] = digest_emails_enabled
    user = User(**kwargs)
    db_session.add(user)
    db_session.flush()
    return user


def _seed_recent_event(db_session, user_id: int) -> None:
    db_session.add(
        Event(
            user_id=user_id,
            session_id=f"sess_{uuid.uuid4().hex[:8]}",
            event_type="course_view",
            payload_json={},
            created_at=datetime.now(timezone.utc),
        )
    )


def _stub_submit_run_sync(run_id):
    """Established pattern (audit suite): simulate the dispatcher
    completing the v2 run instantly — mark done and write the active
    recommendation the digest will read."""
    with SessionLocal() as s:
        run = s.get(AgentRun, run_id)
        s.add(
            Recommendation(
                user_id=run.user_id,
                narrative="Digest opt-in test narrative",
                product_ids_json=[1],
                quality_score=90,
                trigger_reason="digest",
                is_active=True,
            )
        )
        run.status = "done"
        s.commit()
    return True


def _clear_digest_cache_keys(user_id: int) -> None:
    cache.delete(f"digest_fp:{user_id}")
    cache.delete(f"digest:manual_send:{user_id}")
    cache.delete(f"active_rec:{user_id}")


def _purge_interference_rows(db):
    """Wipe rows that leak across tests via the persistent test DB."""
    for model in (WishlistItem, AnonymousSession, AgentRun, Recommendation,
                  UserProfile, Event, User):
        db.query(model).delete()
    db.commit()


# ============================================================
# 1. New-user default: digest OFF, integer storage
# ============================================================

def test_new_user_defaults_digest_off(db_session):
    """A user created without the flag has digest_emails_enabled=False,
    and the storage type is verified per dialect (guards the TEXT-affinity trap)."""
    user = _make_user(db_session, "optin_default")
    db_session.commit()
    db_session.refresh(user)

    assert user.digest_emails_enabled is False

    if engine.dialect.name == "sqlite":
        stored_type = db_session.execute(
            text("SELECT typeof(digest_emails_enabled) FROM users WHERE id = :i"),
            {"i": user.id},
        ).scalar()
        assert stored_type == "integer", (
            f"digest_emails_enabled must be stored as INTEGER, got {stored_type!r} "
            f"(TEXT-affinity regression would make 'false' truthy)"
        )
    else:
        stored_type = db_session.execute(
            text("SELECT pg_typeof(digest_emails_enabled)::text FROM users WHERE id = :i"),
            {"i": user.id},
        ).scalar()
        assert stored_type == "boolean", (
            f"digest_emails_enabled must be stored as BOOLEAN, got {stored_type!r} "
            f"(non-boolean storage would make 'false' truthy)"
        )


# ============================================================
# 2. PATCH /auth/me/preferences persists + per-user isolation
# ============================================================

def test_patch_preferences_persists_and_is_isolated(client, db_session):
    """PATCHing A's preference flips only A's flag; toggling back off persists."""
    user_a = _make_user(db_session, "optin_patch_a")
    user_b = _make_user(db_session, "optin_patch_b")
    db_session.commit()
    a_id, b_id = user_a.id, user_b.id

    resp = client.patch(
        "/auth/me/preferences",
        json={"digest_emails_enabled": True},
        headers=_auth_headers(user_a),
    )
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    assert resp.json()["digest_emails_enabled"] is True

    # Read through a fresh session: conftest's override_get_db closes the
    # shared db_session when each request ends, detaching its ORM instances.
    with SessionLocal() as s:
        assert s.get(User, a_id).digest_emails_enabled is True, "opt-in must persist for user A"
        assert s.get(User, b_id).digest_emails_enabled is False, "user B must remain untouched"

    resp_off = client.patch(
        "/auth/me/preferences",
        json={"digest_emails_enabled": False},
        headers=_auth_headers(user_a),
    )
    assert resp_off.status_code == 200
    assert resp_off.json()["digest_emails_enabled"] is False

    with SessionLocal() as s:
        assert (
            s.get(User, a_id).digest_emails_enabled is False
        ), "opt-out must persist after toggling back off"


# ============================================================
# 3. PATCH /auth/me/preferences requires auth
# ============================================================

def test_patch_preferences_requires_auth(client):
    """No Authorization header → 401."""
    resp = client.patch("/auth/me/preferences", json={"digest_emails_enabled": True})
    assert resp.status_code == 401, f"Expected 401, got {resp.status_code}: {resp.text}"


# ============================================================
# 4. Batch skips opted-out user
# ============================================================

def test_batch_skips_opted_out_user(db_session, monkeypatch):
    """send_digest_for_user with default bypass_opt_in=False must short-circuit
    to skipped_opted_out and never attempt an email send."""
    user = _make_user(db_session, "optout_batch")  # flag defaults to False
    db_session.commit()
    db_session.refresh(user)

    email_calls = []

    def _email_recorder(**kwargs):
        email_calls.append(kwargs)
        return True

    monkeypatch.setattr(daily_digest, "send_daily_digest_email", _email_recorder)

    result = daily_digest.send_digest_for_user(db_session, user)

    assert result == {"status": "skipped_opted_out"}, f"got {result}"
    assert email_calls == [], "no email may be attempted for an opted-out user"


# ============================================================
# 5. Opted-in user flows through the pipeline to a sent digest
# ============================================================

def test_opted_in_user_flows_to_send(db_session, monkeypatch):
    """Opted-in user: enqueue → stubbed dispatcher completes run → email send
    succeeds → fingerprint recorded under digest_fp:<uid>."""
    user = _make_user(db_session, "optin_send", digest_emails_enabled=True)
    _seed_recent_event(db_session, user.id)
    db_session.commit()

    monkeypatch.setattr(settings, "LLM_ENABLED", True)
    # Keep the budget gate executing but immune to cross-test cost leftovers
    monkeypatch.setattr(settings, "LLM_DAILY_BUDGET_USD", 1_000_000.0)
    monkeypatch.setattr(daily_digest.dispatcher, "submit_run_sync", _stub_submit_run_sync)
    monkeypatch.setattr(daily_digest, "send_daily_digest_email", lambda **kwargs: True)

    fp_key = f"digest_fp:{user.id}"
    cache.delete(fp_key)
    try:
        result = daily_digest.send_digest_for_user(db_session, user)
        assert result == {"status": "sent"}, f"expected sent, got {result}"
        assert cache.get(fp_key) is not None, (
            "fingerprint must be recorded under digest_fp:<uid> after a successful send"
        )
    finally:
        cache.delete(fp_key)
        cache.delete(f"active_rec:{user.id}")


# ============================================================
# 6a. send-now bypasses opt-in (explicit consent)
# ============================================================

def test_send_now_bypasses_opt_in(client, db_session, monkeypatch):
    """POST /api/recommendations/digest/send-now works even with the flag off
    (the button press itself is consent), and actually sends."""
    user = _make_user(db_session, "sendnow_optout")  # flag False
    _seed_recent_event(db_session, user.id)
    db_session.commit()
    uid = user.id

    monkeypatch.setattr(settings, "LLM_ENABLED", True)
    monkeypatch.setattr(settings, "LLM_DAILY_BUDGET_USD", 1_000_000.0)
    monkeypatch.setattr(daily_digest.dispatcher, "submit_run_sync", _stub_submit_run_sync)

    email_calls = []

    def _email_recorder(**kwargs):
        email_calls.append(kwargs)
        return True

    monkeypatch.setattr(daily_digest, "send_daily_digest_email", _email_recorder)
    cache.delete(f"digest:manual_send:{uid}")
    try:
        resp = client.post(
            "/api/recommendations/digest/send-now",
            headers=_auth_headers(user),
        )
        assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
        body = resp.json()
        assert body["status"] == "sent", f"expected status 'sent', got {body}"
        assert len(email_calls) == 1, f"email recorder must fire exactly once, got {email_calls}"
    finally:
        _clear_digest_cache_keys(uid)


# ============================================================
# 6b. send-now rate limit: immediate repeat → 429
# ============================================================

def test_send_now_rate_limited(client, db_session, monkeypatch):
    """Second immediate send-now for the same user hits the cooldown → 429."""
    user = _make_user(db_session, "sendnow_rl", digest_emails_enabled=True)
    _seed_recent_event(db_session, user.id)
    db_session.commit()
    uid = user.id

    monkeypatch.setattr(settings, "LLM_ENABLED", True)
    monkeypatch.setattr(settings, "LLM_DAILY_BUDGET_USD", 1_000_000.0)
    monkeypatch.setattr(daily_digest.dispatcher, "submit_run_sync", _stub_submit_run_sync)
    monkeypatch.setattr(daily_digest, "send_daily_digest_email", lambda **kwargs: True)

    headers = _auth_headers(user)
    cache.delete(f"digest:manual_send:{uid}")
    try:
        first = client.post("/api/recommendations/digest/send-now", headers=headers)
        assert first.status_code == 200, f"first call must succeed, got {first.text}"

        second = client.post("/api/recommendations/digest/send-now", headers=headers)
        assert second.status_code == 429, (
            f"immediate repeat must be rate-limited, got {second.status_code}: {second.text}"
        )
    finally:
        _clear_digest_cache_keys(uid)


# ============================================================
# 6c. send-now honors the LLM kill switch → 503
# ============================================================

def test_send_now_llm_disabled_503(client, db_session, monkeypatch):
    """LLM_ENABLED=False → send-now answers 503 before any work."""
    user = _make_user(db_session, "sendnow_llmoff")
    db_session.commit()
    uid = user.id

    monkeypatch.setattr(settings, "LLM_ENABLED", False)

    email_calls = []

    def _email_recorder(**kwargs):
        email_calls.append(kwargs)
        return True

    monkeypatch.setattr(daily_digest, "send_daily_digest_email", _email_recorder)
    try:
        resp = client.post(
            "/api/recommendations/digest/send-now",
            headers=_auth_headers(user),
        )
        assert resp.status_code == 503, f"Expected 503, got {resp.status_code}: {resp.text}"
        assert email_calls == [], "no email may be attempted while LLM is disabled"
    finally:
        _clear_digest_cache_keys(uid)


# ============================================================
# 7. Global gate blocks the whole batch job
# ============================================================

def test_global_gate_blocks_batch(db_session, monkeypatch):
    """DIGEST_EMAILS_ENABLED_GLOBAL=False → _run_daily_digest_body returns 0
    without touching any user or email sender, even for an opted-in active user."""
    monkeypatch.setattr(settings, "DIGEST_EMAILS_ENABLED_GLOBAL", False)

    user = _make_user(db_session, "gate_user", digest_emails_enabled=True)
    _seed_recent_event(db_session, user.id)  # last-24h activity required by the user query
    db_session.commit()

    sdfu_calls = []
    email_calls = []

    def _sdfu_recorder(db, u, **kwargs):
        sdfu_calls.append(u.id)
        return {"status": "sent"}

    def _email_recorder(**kwargs):
        email_calls.append(kwargs)
        return True

    monkeypatch.setattr(daily_digest, "send_digest_for_user", _sdfu_recorder)
    monkeypatch.setattr(daily_digest, "send_daily_digest_email", _email_recorder)

    processed = asyncio.run(daily_digest._run_daily_digest_body())

    assert processed == 0, f"global gate must yield 0 processed, got {processed}"
    assert sdfu_calls == [], "per-user sender must never be reached under the global gate"
    assert email_calls == [], "no email may be attempted under the global gate"


# ============================================================
# 8. Admin digest trigger requires admin
# ============================================================

def test_admin_digest_requires_admin(client, db_session):
    """Non-admin Bearer token on POST /admin/run-digest-now → 403."""
    user = _make_user(db_session, "notadmin_digest", digest_emails_enabled=True)
    user.is_admin = False
    db_session.commit()
    db_session.refresh(user)

    resp = client.post("/admin/run-digest-now", headers=_auth_headers(user))
    assert resp.status_code == 403, f"Expected 403, got {resp.status_code}: {resp.text}"


def test_batch_sends_only_to_opted_in_users(db_session, monkeypatch):
    """Acceptance: with the global switch ON, a mixed batch attempts sends ONLY
    for opted-in users; non-opted-in users come back skipped_opted_out."""
    from app.scheduler import daily_digest
    from app.core.cache import cache

    monkeypatch.setattr(settings, "DIGEST_EMAILS_ENABLED_GLOBAL", True)
    monkeypatch.setattr(settings, "LLM_ENABLED", True)
    monkeypatch.setattr(settings, "LLM_DAILY_BUDGET_USD", 1_000_000.0)

    opted = User(email=f"digest_optin_{uuid.uuid4().hex[:10]}@gmail.com", hashed_password="pw")
    out = User(email=f"digest_out_{uuid.uuid4().hex[:10]}@gmail.com", hashed_password="pw")
    db_session.add_all([opted, out])
    db_session.flush()
    opted.digest_emails_enabled = True
    now = datetime.now(timezone.utc)
    db_session.add_all([
        Event(user_id=opted.id, session_id="s", event_type="course_view",
              payload_json={}, created_at=now),
        Event(user_id=out.id, session_id="s", event_type="course_view",
              payload_json={}, created_at=now),
    ])
    db_session.commit()

    sent_to = []

    def _fake_submit(run_id):
        with SessionLocal() as s:
            run = s.get(AgentRun, run_id)
            sent_to.append(run.user_id)
            s.add(Recommendation(
                user_id=run.user_id, narrative="n", product_ids_json=[1],
                quality_score=90, trigger_reason="digest", is_active=True,
            ))
            run.status = "done"
            s.commit()
        return True

    recorder = MagicMock(return_value=True)
    monkeypatch.setattr(daily_digest.dispatcher, "submit_run_sync", _fake_submit)
    monkeypatch.setattr(daily_digest, "send_daily_digest_email", recorder)

    try:
        processed = asyncio.run(daily_digest._run_daily_digest_body())
        assert processed == 1
        assert sent_to == [opted.id]          # only the opted-in user was attempted
        assert recorder.call_count == 1
    finally:
        cache.delete(f"digest_fp:{opted.id}")
        cache.delete(f"digest_fp:{out.id}")

# --- migrated (G4.5) ---

def test_g45_digest_fingerprint_deterministic():
    """G4.5: Fingerprint is order-insensitive AND narrative-independent
    (LLM narratives change every run and must not defeat dedupe)."""
    fp_a = compute_digest_fingerprint(1, [3, 1, 2], "hello narrative")
    fp_b = compute_digest_fingerprint(1, [1, 2, 3], "hello narrative")
    assert fp_a == fp_b, "Fingerprint should be order-insensitive"

    fp_c = compute_digest_fingerprint(1, [1, 2, 3], "different narrative")
    assert fp_a == fp_c, "Narrative changes must NOT change the fingerprint"

    fp_d = compute_digest_fingerprint(1, [1, 2, 4], "hello narrative")
    assert fp_a != fp_d, "Different products → different fingerprint"

def test_g45_digest_dedupe_skips_identical():
    """G4.5: After recording a digest, the same product set is a duplicate
    even when the narrative text differs (narrative-independent dedupe)."""
    user_id = 99999  # fake user id for isolation
    products = [1, 2, 3]
    narrative = "Test digest narrative"

    # First time — not a duplicate
    assert is_duplicate_digest(user_id, products, narrative) is False

    # Record it
    fp = compute_digest_fingerprint(user_id, products, narrative)
    record_digest_sent(user_id, fp)

    # Same products, different narrative → still a duplicate
    assert is_duplicate_digest(user_id, products, "changed narrative") is True

    # Different content (different products) — not a duplicate
    assert is_duplicate_digest(user_id, [1, 2, 4], narrative) is False


# --- migrated ---

def test_digest_records_fingerprint_only_on_success(db_session, monkeypatch):
    """Fingerprint is cached ONLY when the email send reports success."""
    _purge_interference_rows(db_session)

    user = User(email=_unique_email("audit_digest"), hashed_password="pw", full_name="Digest Audit",
                digest_emails_enabled=True)
    db_session.add(user)
    db_session.flush()
    db_session.add(
        Event(
            user_id=user.id,
            session_id="sess_digest",
            event_type="course_view",
            payload_json={},
            created_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    def _fake_submit_run_sync(run_id):
        """Simulate the dispatcher completing the v2 run instantly: mark done
        and write the active recommendation the digest will read."""
        with SessionLocal() as s:
            run = s.get(AgentRun, run_id)
            rec = Recommendation(
                user_id=run.user_id,
                narrative="Digest narrative for fingerprint test",
                product_ids_json=[1],
                quality_score=90,
                trigger_reason="digest",
                is_active=True,
            )
            s.add(rec)
            run.status = "done"
            s.commit()
        return True

    key = f"digest_fp:{user.id}"
    monkeypatch.setattr(settings, "LLM_ENABLED", True)
    # Phase 2 added a global master switch that gates the whole job; this test
    # exercises the send path, so enable it explicitly.
    monkeypatch.setattr(settings, "DIGEST_EMAILS_ENABLED_GLOBAL", True)
    # Keep the budget gate executing but immune to cross-test cost leftovers
    monkeypatch.setattr(settings, "LLM_DAILY_BUDGET_USD", 1_000_000.0)
    monkeypatch.setattr(daily_digest.dispatcher, "submit_run_sync", _fake_submit_run_sync)
    cache.delete(key)
    try:
        monkeypatch.setattr(daily_digest, "send_daily_digest_email", lambda **kwargs: False)
        processed = asyncio.run(daily_digest._run_daily_digest_body())
        assert processed == 0, f"failed send must not count as processed, got {processed}"
        assert cache.get(key) is None, (
            f"fingerprint must NOT be recorded when the send fails "
            f"(got {cache.get(key)!r})"
        )

        cache.delete(key)
        monkeypatch.setattr(daily_digest, "send_daily_digest_email", lambda **kwargs: True)
        processed = asyncio.run(daily_digest._run_daily_digest_body())
        assert processed == 1, f"successful send must be counted, got {processed}"
        assert cache.get(key) is not None, "fingerprint must be recorded after a successful send"
    finally:
        cache.delete(key)


# ============================================================
# 3. LLM disabled short-circuits the digest job
# ============================================================

def test_llm_disabled_short_circuits_digest(db_session, monkeypatch):
    """With LLM_ENABLED=False the job exits immediately with 0 processed."""
    # Enable the Phase-2 global master switch so THIS test exercises the LLM
    # gate specifically (the global gate otherwise returns 0 first).
    monkeypatch.setattr(settings, "DIGEST_EMAILS_ENABLED_GLOBAL", True)
    monkeypatch.setattr(settings, "LLM_ENABLED", False)
    processed = asyncio.run(daily_digest._run_daily_digest_body())
    assert processed == 0


