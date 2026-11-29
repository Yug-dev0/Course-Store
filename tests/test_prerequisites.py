"""Prerequisite-related agent tests.

v2 coverage now includes the deterministic prerequisite filter in
services/ranking.rank_candidates: products whose declared prerequisites are not
backed by the user's strong-positive engagement (wishlist / enroll_preview /
syllabus_view on the prerequisite course) are excluded from ranked output.
"""
import time

from app.agent.prompts_v2 import GENERATE_NARRATIVE_PROMPT, REFINE_QUERY_PROMPT
from app.models.event import Event
from app.models.product import Product
from app.models.user import User
from app.services.ranking import rank_candidates


def test_generate_narrative_prompt_formats_profile_context():
    """GENERATE_NARRATIVE_PROMPT accepts profile fields and course context cleanly."""
    formatted = GENERATE_NARRATIVE_PROMPT.format(
        top_categories="AI & Agents",
        top_skills="Python Basics, Vector Search",
        difficulty=1.5,
        course_list=(
            "1. LangGraph Masterclass (AI & Agents, Advanced)\n"
            "2. RAG Systems (AI & NLP, Intermediate)"
        ),
    )

    assert "AI & Agents" in formatted
    assert "Python Basics, Vector Search" in formatted
    assert "LangGraph Masterclass" in formatted
    assert "RAG Systems" in formatted
    # The prompt must keep its output contract so generate() can parse it
    assert "NARRATIVE:" in formatted
    assert "REASONS:" in formatted


def test_refine_query_prompt_formats_original_query():
    """REFINE_QUERY_PROMPT embeds the failing query and asks for a bare rewrite."""
    formatted = REFINE_QUERY_PROMPT.format(
        original_query="very specific langgraph state machines course",
        top_categories="AI & Agents",
        top_skills="Python Basics",
    )

    assert 'Original query: "very specific langgraph state machines course"' in formatted
    assert "AI & Agents" in formatted


# ============================================================
# Prerequisite filtering in rank_candidates (deterministic)
# ============================================================

def _make_product(db, title, level="Beginner", prerequisites=None, skills=None):
    product = Product(
        title=title,
        category="Programming",
        level=level,
        description=f"{title} course",
        prerequisites=list(prerequisites) if prerequisites is not None else [],
        skills_taught=list(skills or []),
    )
    db.add(product)
    db.commit()
    return product


def _candidate(product_id):
    return {
        "product_id": product_id,
        "fused_score": 0.5,
        "similarity": 0.0,
        "bm25_score": 0.0,
        "title": "",
        "category": "Programming",
        "level": "Beginner",
    }


def test_prereq_bearing_product_excluded_without_engagement(db_session):
    """A user with zero strong-positive events must not see gated courses."""
    basics = _make_product(db_session, "Python Basics")
    advanced = _make_product(
        db_session, "Advanced Python", level="Advanced",
        prerequisites=["Python Basics"],
    )
    user = User(email=f"prereq_none_{int(time.time())}@example.com", hashed_password="pw")
    db_session.add(user)
    db_session.commit()

    ranked = rank_candidates(
        db_session,
        [_candidate(basics.id), _candidate(advanced.id)],
        {"user_id": user.id},
    )

    ranked_ids = [r["product_id"] for r in ranked]
    assert basics.id in ranked_ids      # prerequisite-less products unaffected
    assert advanced.id not in ranked_ids


def test_wishlist_event_satisfies_prerequisite(db_session):
    """Strong-positive engagement on 'Python Basics' unlocks 'Advanced Python'."""
    basics = _make_product(db_session, "Python Basics")
    advanced = _make_product(
        db_session, "Advanced Python", level="Advanced",
        prerequisites=["Python Basics"],
    )
    user = User(email=f"prereq_wish_{int(time.time())}@example.com", hashed_password="pw")
    db_session.add(user)
    db_session.commit()
    db_session.add(Event(
        user_id=user.id,
        session_id="s1",
        event_type="wishlist",
        payload_json={"course_id": basics.id},
    ))
    db_session.commit()

    ranked = rank_candidates(
        db_session,
        [_candidate(basics.id), _candidate(advanced.id)],
        {"user_id": user.id},
    )

    assert {r["product_id"] for r in ranked} == {basics.id, advanced.id}


def test_prerequisite_match_is_casefolded_and_skill_backed(db_session):
    """Case differences and taught-skill overlap both count as satisfaction."""
    basics = _make_product(
        db_session, "python basics", skills=["Functions", "Loops"],
    )
    advanced = _make_product(
        db_session, "ADVANCED PYTHON", level="Advanced",
        prerequisites=["PYTHON BASICS"],
    )
    skill_gated = _make_product(
        db_session, "Data Science Capstone", level="Advanced",
        prerequisites=["loops"],  # satisfied via basics' skills_taught
    )

    user = User(email=f"prereq_case_{int(time.time())}@example.com", hashed_password="pw")
    db_session.add(user)
    db_session.commit()
    db_session.add(Event(
        user_id=user.id,
        session_id="s1",
        event_type="enroll_preview",
        payload_json={"course_id": basics.id},
    ))
    db_session.commit()

    ranked = rank_candidates(
        db_session,
        [_candidate(basics.id), _candidate(advanced.id), _candidate(skill_gated.id)],
        {"user_id": user.id},
    )
    ranked_ids = {r["product_id"] for r in ranked}

    assert advanced.id in ranked_ids     # exact match modulo casefold
    assert skill_gated.id in ranked_ids  # matched via skills_taught of engaged course


def test_weak_events_do_not_satisfy_prerequisites(db_session):
    """Only wishlist/enroll_preview/syllabus_view count; e.g. page_view does not."""
    basics = _make_product(db_session, "Python Basics")
    advanced = _make_product(
        db_session, "Advanced Python", level="Advanced",
        prerequisites=["Python Basics"],
    )
    user = User(email=f"prereq_weak_{int(time.time())}@example.com", hashed_password="pw")
    db_session.add(user)
    db_session.commit()
    db_session.add(Event(
        user_id=user.id,
        session_id="s1",
        event_type="page_view",
        payload_json={"course_id": basics.id},
    ))
    db_session.commit()

    ranked = rank_candidates(
        db_session,
        [_candidate(basics.id), _candidate(advanced.id)],
        {"user_id": user.id},
    )

    assert advanced.id not in [r["product_id"] for r in ranked]


def test_missing_user_id_excludes_prereq_bearing_products_only(db_session):
    """None-guard: no user in profile -> no engagement evidence -> gate stays shut."""
    basics = _make_product(db_session, "Python Basics")
    advanced = _make_product(
        db_session, "Advanced Python", level="Advanced",
        prerequisites=["Python Basics"],
    )

    ranked = rank_candidates(
        db_session,
        [_candidate(basics.id), _candidate(advanced.id)],
        {},  # no user_id at all
    )

    ranked_ids = [r["product_id"] for r in ranked]
    assert ranked_ids == [basics.id]


def test_fast_path_no_event_queries_when_no_candidate_has_prerequisites(db_session):
    """Prereq-free catalogs never trigger the engagement lookup (empty profile ok)."""
    standalone_a = _make_product(db_session, "Intro to SQL")
    standalone_b = _make_product(db_session, "Intro to Docker")

    ranked = rank_candidates(
        db_session,
        [_candidate(standalone_a.id), _candidate(standalone_b.id)],
        {},  # would be unusable for an Event query; fast path must skip it entirely
    )

    assert {r["product_id"] for r in ranked} == {standalone_a.id, standalone_b.id}


def test_multi_prerequisite_requires_all_not_any(db_session):
    """A course with 2 prerequisites must not appear until BOTH are satisfied —
    satisfying only one is not enough."""
    docker_basics = _make_product(db_session, "Docker Basics")
    python_basics = _make_product(db_session, "Python Basics")
    mlops = _make_product(
        db_session, "MLOps for ML Engineers", level="Advanced",
        prerequisites=["Docker Basics", "Python Basics"],
    )

    user = User(email=f"prereq_multi_{int(time.time())}@example.com", hashed_password="pw")
    db_session.add(user)
    db_session.commit()

    # User engages with ONLY Python Basics — one of two prerequisites
    db_session.add(Event(
        user_id=user.id, session_id="s1", event_type="wishlist",
        payload_json={"course_id": python_basics.id},
    ))
    db_session.commit()

    ranked = rank_candidates(
        db_session,
        [_candidate(docker_basics.id), _candidate(python_basics.id), _candidate(mlops.id)],
        {"user_id": user.id},
    )
    ranked_ids = {r["product_id"] for r in ranked}

    # MLOps must NOT appear — only one of its two prerequisites is satisfied
    assert mlops.id not in ranked_ids

    # Now satisfy the second prerequisite too
    db_session.add(Event(
        user_id=user.id, session_id="s1", event_type="wishlist",
        payload_json={"course_id": docker_basics.id},
    ))
    db_session.commit()

    ranked_after = rank_candidates(
        db_session,
        [_candidate(docker_basics.id), _candidate(python_basics.id), _candidate(mlops.id)],
        {"user_id": user.id},
    )
    # Now that BOTH prerequisites are satisfied, MLOps becomes eligible
    assert mlops.id in {r["product_id"] for r in ranked_after}
