"""Agent graph tests — ported from the retired v1 pipeline to graph_v2/nodes_v2.

Mapping of former v1 coverage to its v2 home:
- should_refetch / should_retry_or_store conditional edges -> route_after_grade /
  route_after_validate (graph_v2) + the grade() quality gate (nodes_v2)
- _rewrite_query / refetch_broaden_node -> refine() node with deterministic fallback
- critique_narrative_node (_validate_narrative length window + grounding)
  -> validate(): >350-word cap, title grounding, prohibited claims
- _generate_template_reasons -> generate()'s inline per-product reasons
v1-only behaviors with no v2 counterpart are listed in REMOVED in the task report
(recurring-pattern summary helper; drop_filters refetch flag).
"""
# Sessionmaker bound to the SAME database the conftest fixtures use
# (dialect-aware: sqlite locally, Postgres when TEST_DATABASE_URL is set).
# Handing it to nodes_v2.retrieve() via monkeypatch lets integration-style
# tests read data seeded through the db_session fixture.
from conftest import TestingSessionLocal as TestSessionLocal  # noqa: E402

from app.agent.graph_v2 import route_after_grade, route_after_validate
from app.agent import nodes_v2
from app.models.product import Product


def _ranked(*scores):
    return [
        {
            "product_id": 10 + i,
            "title": f"Course {10 + i}",
            "category": "AI & Agents",
            "level": "Intermediate",
            "final_score": score,
        }
        for i, score in enumerate(scores)
    ]


# ============================================================
# Quality gate: grade() (replaces v1 evaluate/refetch scoring gate)
# ============================================================

def test_grade_weak_when_few_candidates():
    """Fewer than MIN_CANDIDATES ranked results is 'weak' regardless of score."""
    state = {"ranked_candidates": _ranked(0.9, 0.8), "refine_count": 0}
    assert nodes_v2.grade(state)["retrieval_quality"] == "weak"


def test_grade_strong_when_top_score_meets_threshold():
    """A full shortlist whose top score clears STRONG_SCORE_THRESHOLD is 'strong'."""
    state = {"ranked_candidates": _ranked(nodes_v2.STRONG_SCORE_THRESHOLD + 0.1, 0.2, 0.1),
             "refine_count": 0}
    assert nodes_v2.grade(state)["retrieval_quality"] == "strong"


def test_grade_weak_when_top_score_below_threshold():
    """A full shortlist with a low top score is still 'weak'."""
    state = {"ranked_candidates": _ranked(0.05, 0.04, 0.03), "refine_count": 0}
    assert nodes_v2.grade(state)["retrieval_quality"] == "weak"


def test_grade_exhausted_after_max_refines():
    """Weak retrieval after the single allowed refine becomes 'exhausted', not 'weak'."""
    state = {"ranked_candidates": _ranked(0.05, 0.04), "refine_count": 1}
    assert nodes_v2.grade(state)["retrieval_quality"] == "exhausted"


# ============================================================
# Conditional edge after grade (ports v1 should_refetch tests)
# ============================================================

def test_route_after_grade_refines_once_then_generates():
    assert route_after_grade({"retrieval_quality": "weak", "refine_count": 0}) == "refine"
    # Max refines reached -> proceed to generation even though retrieval is weak
    assert route_after_grade({"retrieval_quality": "weak", "refine_count": 1}) == "generate"
    # Strong retrieval never refines
    assert route_after_grade({"retrieval_quality": "strong", "refine_count": 0}) == "generate"
    assert route_after_grade({"retrieval_quality": "exhausted", "refine_count": 1}) == "generate"


# ============================================================
# refine node (ports v1 _rewrite_query / refetch_broaden tests)
# ============================================================

def test_refine_uses_llm_rewrite(monkeypatch):
    """When enabled, refine rewrites the query via the LLM and bumps refine_count."""
    monkeypatch.setattr(nodes_v2, "_llm_enabled", lambda: True)
    monkeypatch.setattr(
        nodes_v2.mesh,
        "chat",
        lambda messages, **kwargs: "advanced machine learning neural networks deep learning python tutorial",
    )

    state = {
        "profile": {"category_scores": {"AI & Agents": 5}, "skill_scores": {"Python Basics": 3}},
        "retrieval_query": "ai courses",
        "refine_count": 0,
    }
    result = nodes_v2.refine(state)

    assert result["refine_count"] == 1
    assert result["retrieval_query"] == (
        "advanced machine learning neural networks deep learning python tutorial"
    )


def test_refine_falls_back_to_categories_on_llm_failure(monkeypatch):
    """LLM failure must degrade gracefully to a broader deterministic query."""
    monkeypatch.setattr(nodes_v2, "_llm_enabled", lambda: True)

    def _boom(messages, **kwargs):
        raise Exception("API connection error")

    monkeypatch.setattr(nodes_v2.mesh, "chat", _boom)

    state = {
        "profile": {"category_scores": {"AI & Agents": 5, "Python & Data": 4}},
        "retrieval_query": "very specific langgraph state machines course",
        "refine_count": 0,
    }
    result = nodes_v2.refine(state)

    assert result["refine_count"] == 1
    assert result["retrieval_query"] == "AI & Agents Python & Data"


def test_refine_fallback_when_profile_has_no_signal(monkeypatch):
    """With no profile signal at all the fallback still yields a usable query."""
    monkeypatch.setattr(nodes_v2, "_llm_enabled", lambda: True)
    monkeypatch.setattr(
        nodes_v2.mesh, "chat", lambda messages, **kwargs: (_ for _ in ()).throw(Exception("503"))
    )

    result = nodes_v2.refine({"profile": {}, "retrieval_query": "", "refine_count": 0})

    assert result["refine_count"] == 1
    assert result["retrieval_query"] == "popular courses"


def test_refine_skips_llm_when_disabled(monkeypatch):
    """LLM_ENABLED=False goes straight to the deterministic broadening."""
    monkeypatch.setattr(nodes_v2, "_llm_enabled", lambda: False)

    def _must_not_call(messages, **kwargs):
        raise AssertionError("mesh.chat must not be called when LLM is disabled")

    monkeypatch.setattr(nodes_v2.mesh, "chat", _must_not_call)

    result = nodes_v2.refine({
        "profile": {"category_scores": {"MLOps & Cloud": 2}},
        "retrieval_query": "x",
        "refine_count": 0,
    })

    assert result["retrieval_query"] == "MLOps & Cloud"
    assert result["refine_count"] == 1


# ============================================================
# validate node (ports v1 critique_narrative_node protective checks)
# ============================================================

def _shortlist():
    return [
        {"product_id": 1, "title": "Python AI Mastery", "category": "AI & Agents",
         "level": "Intermediate", "final_score": 0.8},
        {"product_id": 2, "title": "Data Foundations", "category": "Python & Data",
         "level": "Beginner", "final_score": 0.6},
    ]


def test_validate_passes_grounded_narrative():
    narrative = (
        "Python AI Mastery builds directly on your recent activity and fits your level. "
        "Data Foundations rounds out the path with solid fundamentals for beginners."
    )
    state = {"narrative": narrative, "ranked_candidates": _shortlist(), "retry_count": 0}
    verdict = nodes_v2.validate(state)

    assert verdict["validation_passed"] is True
    assert verdict["critique_feedback"] is None
    assert verdict["retry_count"] == 0


def test_validate_fails_ungrounded_narrative():
    narrative = " ".join(["generic praise"] * 60)  # long enough, but names no course
    state = {"narrative": narrative, "ranked_candidates": _shortlist(), "retry_count": 0}
    verdict = nodes_v2.validate(state)

    assert verdict["validation_passed"] is False
    assert "does not mention any recommended course title" in verdict["critique_feedback"]
    assert verdict["retry_count"] == 1


def test_validate_rejects_prohibited_claims():
    narrative = (
        "Python AI Mastery is guaranteed to transform your career and it is only $99 today. "
        "Limited time offer, act now before it expires!"
    )
    state = {"narrative": narrative, "ranked_candidates": _shortlist(), "retry_count": 0}
    verdict = nodes_v2.validate(state)

    assert verdict["validation_passed"] is False
    assert "prohibited claim" in verdict["critique_feedback"]
    assert verdict["retry_count"] == 1


def test_validate_caps_narrative_length_at_350_words():
    long_narrative = " ".join(["word"] * 400 + ["Python AI Mastery"])
    state = {"narrative": long_narrative, "ranked_candidates": _shortlist(), "retry_count": 0}
    verdict = nodes_v2.validate(state)

    assert verdict["validation_passed"] is False
    assert "too long" in verdict["critique_feedback"]
    assert verdict["retry_count"] == 1


def test_validate_rejects_empty_narrative():
    verdict = nodes_v2.validate({"narrative": "   ", "ranked_candidates": _shortlist(),
                                 "retry_count": 0})

    assert verdict["validation_passed"] is False
    assert "empty narrative" in verdict["critique_feedback"]


# ============================================================
# Conditional edge after validate (ports v1 should_retry_or_store)
# ============================================================

def test_route_after_validate_retries_once_then_persists():
    assert route_after_validate({"validation_passed": True, "retry_count": 1}) == "persist"
    assert route_after_validate({"validation_passed": False, "retry_count": 0}) == "generate"
    assert route_after_validate({"validation_passed": False, "retry_count": 1}) == "generate"
    # Retry budget exhausted -> store anyway rather than dropping the recommendation
    assert route_after_validate({"validation_passed": False, "retry_count": 2}) == "persist"


# ============================================================
# generate node fallback (ports v1 template-reasons determinism)
# ============================================================

def test_generate_template_fallback_pairs_reasons_with_products(monkeypatch):
    """Without an LLM the template narrative ships one reason per shortlisted product."""
    monkeypatch.setattr(nodes_v2, "_llm_enabled", lambda: False)

    ranked = [
        {"product_id": 7, "title": "Vector Databases", "category": "Database & AI",
         "level": "Intermediate", "final_score": 0.7},
        {"product_id": 11, "title": "LangGraph Masterclass", "category": "AI & Agents",
         "level": "Advanced", "final_score": 0.65},
        {"product_id": 12, "title": "Embeddings 101", "category": "AI & NLP",
         "level": "Beginner", "final_score": 0.5},
    ]
    out = nodes_v2.generate({"profile": {}, "ranked_candidates": ranked,
                             "retrieval_degraded": False})

    assert out["product_ids"] == [7, 11, 12]
    assert out["retrieval_degraded"] is True  # template fallback marks degradation
    assert "Vector Databases" in out["narrative"]
    assert len(out["product_reasons"]) == 3
    assert all(reason.strip() for reason in out["product_reasons"])
    assert "Database & AI" in out["product_reasons"][0]


# ============================================================
# Strategy classification (F1): _classify_strategy unit tests
# ============================================================

def test_classify_strategy_cold_start_below_three_events():
    """<3 total events is cold_start regardless of how concentrated the profile is."""
    concentrated = {"category_scores": {"AI & Agents": 100.0}}
    assert nodes_v2._classify_strategy(concentrated, 0) == "cold_start"
    assert nodes_v2._classify_strategy(concentrated, 2) == "cold_start"
    assert nodes_v2._classify_strategy({}, 2) == "cold_start"


def test_classify_strategy_progression_when_dominant_above_60pct():
    profile = {"category_scores": {"AI & Agents": 0.70, "Python & Data": 0.30}}
    assert nodes_v2._classify_strategy(profile, 12) == "progression"


def test_classify_strategy_exact_060_share_is_not_progression():
    """Boundary: share == 0.60 does not clear the strict >0.60 gate -> balanced."""
    profile = {"category_scores": {"A": 60.0, "B": 40.0}}
    assert nodes_v2._classify_strategy(profile, 10) == "balanced"


def test_classify_strategy_explorer_broad_shallow_interests():
    """>=4 positive categories with a <35% top share signals breadth."""
    profile = {"category_scores": {"A": 0.20, "B": 0.20, "C": 0.20, "D": 0.20, "E": 0.20}}
    assert nodes_v2._classify_strategy(profile, 25) == "explorer"


def test_classify_strategy_balanced_moderate_focus():
    profile = {"category_scores": {"AI & Agents": 0.50, "Python & Data": 0.30, "MLOps & Cloud": 0.20}}
    assert nodes_v2._classify_strategy(profile, 8) == "balanced"


def test_classify_strategy_zero_category_weight_is_balanced():
    """W == 0 -> share 0 -> neither progression nor explorer, but >=3 events."""
    assert nodes_v2._classify_strategy({"category_scores": {}}, 5) == "balanced"
    assert nodes_v2._classify_strategy({"category_scores": {"A": 0.0}}, 5) == "balanced"


def test_analyze_returns_strategy_from_event_count(monkeypatch, db_session):
    """analyze() counts events through its own session and classifies accordingly."""
    from app.models.user import User

    user = User(email="strategy_analyze@example.com", hashed_password="pw")
    db_session.add(user)
    db_session.commit()
    # Zero events -> cold_start even before any Event rows exist.
    monkeypatch.setattr(nodes_v2, "SessionLocal", TestSessionLocal)

    result = nodes_v2.analyze({"user_id": user.id})

    assert result["strategy"] == "cold_start"
    assert set(result) >= {"profile", "retrieval_query", "strategy"}


# ============================================================
# Strategy-aware retrieval (F1): retrieve() branch tests
# ============================================================

def _seed_products(db_session):
    """Seed a deterministic product spread; returns {title: id}."""
    specs = [
        # (title, category, level, is_popular, is_trending)
        ("AI Foundations", "AI & Agents", "Beginner", True, False),
        ("Agent Architectures", "AI & Agents", "Intermediate", False, True),
        ("Data Pipelines", "Python & Data", "Beginner", True, False),
        ("LLM Ops", "MLOps & Cloud", "Intermediate", False, True),
        ("Vector Search Deep Dive", "Database & AI", "Advanced", False, False),
        ("Prompt Engineering Lab", "AI & Agents", "Beginner", False, False),
        ("Streaming Analytics", "Python & Data", "Advanced", False, False),
        ("Kubernetes for ML", "MLOps & Cloud", "Beginner", False, False),
    ]
    ids = {}
    products = []
    for title, category, level, popular, trending in specs:
        p = Product(
            title=title, category=category, level=level,
            description=f"{title} course",
            is_popular=popular, is_trending=trending,
        )
        products.append(p)
        ids[title] = None  # filled from the same instance after commit
    db_session.add_all(products)
    db_session.commit()
    return {p.title: p.id for p in products}


def _cand(pid, category, score):
    return {
        "product_id": pid,
        "fused_score": score,
        "similarity": 0.0,
        "bm25_score": 0.0,
        "title": f"Product {pid}",
        "category": category,
        "level": "Beginner",
    }


def test_retrieve_cold_start_skips_hybrid_and_serves_popular_only(
    monkeypatch, db_session
):
    ids = _seed_products(db_session)

    def _must_not_call(*args, **kwargs):
        raise AssertionError("hybrid_retrieve must not run for cold_start")

    monkeypatch.setattr(nodes_v2, "SessionLocal", TestSessionLocal)
    monkeypatch.setattr(nodes_v2, "hybrid_retrieve", _must_not_call)

    state = {
        "user_id": 1,
        "profile": {},
        "retrieval_query": "anything",
        "strategy": "cold_start",
    }
    out = nodes_v2.retrieve(state)

    flagged = sorted(
        ids[t] for t in (
            "AI Foundations", "Agent Architectures",
            "Data Pipelines", "LLM Ops",
        )
    )
    # Only popular/trending products, id-ascending, capped at 10.
    assert [c["product_id"] for c in out["candidates"]] == flagged[:10]
    first = out["candidates"][0]
    assert first["metadata"]["product_id"] == first["product_id"]
    assert isinstance(first["metadata"]["title"], str)
    assert first["document"] == ""
    assert first["distance"] == 1.0
    assert out["retrieval_degraded"] is False
    ranked_ids = {r["product_id"] for r in out["ranked_candidates"]}
    assert ranked_ids and ranked_ids <= set(flagged)


def test_retrieve_progression_narrows_to_dominant_category(monkeypatch, db_session):
    ids = _seed_products(db_session)

    calls = []

    def fake_hybrid(db, query, profile, k=20, **kwargs):
        calls.append(k)
        return {
            "candidates": [
                _cand(ids["Prompt Engineering Lab"], "AI & Agents", 0.9),
                _cand(ids["Streaming Analytics"], "Python & Data", 0.8),
                _cand(ids["AI Foundations"], "AI & Agents", 0.7),
                _cand(ids["Kubernetes for ML"], "MLOps & Cloud", 0.6),
                _cand(ids["Agent Architectures"], "AI & Agents", 0.5),
                _cand(ids["Data Pipelines"], "Python & Data", 0.4),
            ],
            "degraded": False,
            "semantic_status": "SEMANTIC",
        }

    monkeypatch.setattr(nodes_v2, "SessionLocal", TestSessionLocal)
    monkeypatch.setattr(nodes_v2, "hybrid_retrieve", fake_hybrid)

    state = {
        "user_id": 1,
        "profile": {"category_scores": {"AI & Agents": 0.8, "Python & Data": 0.2}},
        "retrieval_query": "ai agents",
        "strategy": "progression",
    }
    out = nodes_v2.retrieve(state)

    assert calls == [12]  # progression fetches k=12
    returned_cats = {c["category"] for c in out["candidates"]}
    assert returned_cats == {"AI & Agents"}  # post-filter kept only the dominant cat
    assert len(out["candidates"]) >= nodes_v2.MIN_CANDIDATES


def test_retrieve_progression_falls_back_when_narrowing_too_small(monkeypatch, db_session):
    ids = _seed_products(db_session)

    def fake_hybrid(db, query, profile, k=20, **kwargs):
        return {
            "candidates": [
                _cand(ids["Prompt Engineering Lab"], "AI & Agents", 0.9),
                _cand(ids["Streaming Analytics"], "Python & Data", 0.8),
                _cand(ids["Kubernetes for ML"], "MLOps & Cloud", 0.6),
                _cand(ids["Data Pipelines"], "Python & Data", 0.4),
            ],
            "degraded": False,
            "semantic_status": "SEMANTIC",
        }

    monkeypatch.setattr(nodes_v2, "SessionLocal", TestSessionLocal)
    monkeypatch.setattr(nodes_v2, "hybrid_retrieve", fake_hybrid)

    state = {
        "user_id": 1,
        "profile": {"category_scores": {"AI & Agents": 0.9, "Python & Data": 0.1}},
        "retrieval_query": "ai agents",
        "strategy": "progression",
    }
    out = nodes_v2.retrieve(state)

    # Only 1 dominant-category candidate (< MIN_CANDIDATES) -> unfiltered fallback.
    assert len(out["candidates"]) == 4
    assert {c["category"] for c in out["candidates"]} == {
        "AI & Agents", "Python & Data", "MLOps & Cloud",
    }


def test_retrieve_explorer_fetches_k30(monkeypatch, db_session):
    ids = _seed_products(db_session)
    calls = []

    def fake_hybrid(db, query, profile, k=20, **kwargs):
        calls.append(k)
        return {
            "candidates": [_cand(ids["AI Foundations"], "AI & Agents", 0.9)],
            "degraded": True,
            "semantic_status": "DEGRADED",
        }

    monkeypatch.setattr(nodes_v2, "SessionLocal", TestSessionLocal)
    monkeypatch.setattr(nodes_v2, "hybrid_retrieve", fake_hybrid)

    state = {
        "user_id": 1,
        "profile": {"category_scores": {"A": 0.25, "B": 0.25, "C": 0.25, "D": 0.25}},
        "retrieval_query": "broad",
        "strategy": "explorer",
    }
    out = nodes_v2.retrieve(state)

    assert calls == [30]
    assert out["candidates"][0]["product_id"] == ids["AI Foundations"]
    assert out["retrieval_degraded"] is True  # degraded flag passes through


def test_retrieve_balanced_or_missing_strategy_keeps_k20(monkeypatch, db_session):
    ids = _seed_products(db_session)
    calls = []

    def fake_hybrid(db, query, profile, k=20, **kwargs):
        calls.append(k)
        return {"candidates": [], "degraded": False, "semantic_status": "SEMANTIC"}

    monkeypatch.setattr(nodes_v2, "SessionLocal", TestSessionLocal)
    monkeypatch.setattr(nodes_v2, "hybrid_retrieve", fake_hybrid)

    base = {"user_id": 1, "profile": {}, "retrieval_query": "x"}
    out_explicit = nodes_v2.retrieve({**base, "strategy": "balanced"})
    out_missing = nodes_v2.retrieve({**base})  # no strategy key -> legacy behavior

    assert calls == [20, 20]
    assert out_explicit["candidates"] == []
    assert out_missing["candidates"] == []
    assert out_explicit["ranked_candidates"] == []
    assert out_missing["ranked_candidates"] == []

# --- migrated ---

def test_nodes_v2_generate_sets_max_tokens(monkeypatch):
    """generate() passes a positive max_tokens cap to mesh.chat."""
    from app.agent import nodes_v2

    captured = {}

    def _recorder(messages, **kwargs):
        captured.update(kwargs)
        return "NARRATIVE: Python Basics is a strong match for your goals REASONS: fits interests"

    monkeypatch.setattr(nodes_v2.mesh, "chat", _recorder)
    monkeypatch.setattr(nodes_v2, "_llm_enabled", lambda: True)

    ranked = [
        {"product_id": 11, "title": "Python Basics", "category": "Programming",
         "level": "Beginner", "final_score": 0.9},
        {"product_id": 12, "title": "Data Science 101", "category": "Data",
         "level": "Intermediate", "final_score": 0.8},
        {"product_id": 13, "title": "Advanced ML", "category": "AI",
         "level": "Advanced", "final_score": 0.7},
    ]
    state = {
        "user_id": 1,
        "ranked_candidates": ranked,
        "profile": {},
        "retrieval_degraded": False,
    }

    out = nodes_v2.generate(state)

    assert "max_tokens" in captured, (
        f"generate() must pass max_tokens to mesh.chat; captured kwargs: {sorted(captured)}"
    )
    max_tokens = captured["max_tokens"]
    assert max_tokens is not None, "max_tokens must not be None"
    assert int(max_tokens) > 0, "max_tokens must be a positive integer"

    state_after = {**state, **out}
    verdict = nodes_v2.validate(state_after)
    assert verdict["validation_passed"] is True, (
        f"a normal grounded narrative must pass validation: {verdict}"
    )

    long_narrative = " ".join(["solid"] * 400 + ["Python Basics is highly recommended"])
    long_state = {
        "narrative": long_narrative,
        "ranked_candidates": ranked,
        "retry_count": 0,
    }
    long_verdict = nodes_v2.validate(long_state)
    assert long_verdict["validation_passed"] is False, (
        "a 400-word narrative must FAIL validation (word-cap check)"
    )

