"""Phase 5 tests: learning-paths feature.

Covers:
- uq_path_step_order UniqueConstraint enforcement (Path/PathStep migration)
- Dual-write retrievability of freshly created catalog products (BM25 + real Chroma)
- /paths overview + /paths/{slug} detail rendering and 404 behavior
- Per-step Unlocked / "Prerequisite in progress" annotation via strong-positive engagement
- All 13 expanded prerequisite strings still resolve through engagement satisfaction
"""
import uuid

import pytest
from sqlalchemy.exc import IntegrityError

from app.core import bm25
from app.core.security import create_access_token
from app.core.vector_store import get_products_collection
from app.models.event import Event
from app.models.path import Path, PathStep
from app.models.product import Product
from app.models.user import User
from app.services.product_service import create_product, search_products_vector
from app.services.ranking import (
    _load_satisfied_prereq_set,
    _normalized_prereqs,
    _prereq_satisfied,
)


def _uuid_hex():
    return uuid.uuid4().hex[:12]


def _bearer(user):
    token = create_access_token(subject=user.id, token_version=user.token_version)
    return {"Authorization": f"Bearer {token}"}


def _make_user(db, prefix="phase5"):
    user = User(
        email=f"{prefix}_{_uuid_hex()}@test.com",
        hashed_password="x",
        full_name="Phase5 Tester",
        token_version=0,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _make_product(db, title=None, level="Beginner", prerequisites=None, skills_taught=None):
    product = Product(
        title=title or f"Phase5 Course {_uuid_hex()}",
        category="AI & Agents",
        level=level,
        price=49.99,
        rating=4.6,
        description=f"Phase5 test course {_uuid_hex()}",
        tags=["phase5"],
        prerequisites=list(prerequisites or []),
        skills_taught=list(skills_taught or []),
    )
    db.add(product)
    db.commit()
    db.refresh(product)
    return product


def _wishlist_event(db, user, product):
    db.add(Event(
        user_id=user.id,
        session_id=f"phase5-{_uuid_hex()}",
        event_type="wishlist",
        payload_json={"course_id": product.id},
    ))
    db.commit()


# ============================================================
# 1. Migration constraint: uq_path_step_order
# ============================================================

def test_path_migration_unique_constraint_enforced(db_session):
    """Duplicate (path_id, step_order) violates uq_path_step_order on commit;
    the same path_id with a different step_order commits cleanly."""
    product_a = _make_product(db_session)
    product_b = _make_product(db_session)

    path = Path(
        slug=f"phase5-uq-{_uuid_hex()}",
        title=f"Phase5 UQ Path {_uuid_hex()}",
        description="Constraint enforcement probe",
        category="AI & Agents",
    )
    db_session.add(path)
    db_session.commit()
    db_session.refresh(path)

    first = PathStep(path_id=path.id, product_id=product_a.id, step_order=1)
    db_session.add(first)
    db_session.commit()

    duplicate = PathStep(path_id=path.id, product_id=product_b.id, step_order=1)
    db_session.add(duplicate)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    retry = PathStep(path_id=path.id, product_id=product_b.id, step_order=2)
    db_session.add(retry)
    db_session.commit()

    orders = sorted(s.step_order for s in path.steps)
    assert orders == [1, 2]


# ============================================================
# 2. Dual-write retrievability (BM25 + REAL ./chroma_data)
# ============================================================

def test_new_catalog_retrievable_via_dual_write(db_session):
    """create_product must land in SQL *and* the real local Chroma store so the
    new product is retrievable through both halves of hybrid retrieval."""
    collection = get_products_collection()
    existing_ids = collection.get().get("ids", [])
    # Floor new PKs above anything already embedded in the REAL store so the
    # mandatory cleanup below can never delete pre-existing dev vectors.
    id_floor = max((int(i) for i in existing_ids if str(i).isdigit()), default=0) + 1000

    # BM25 background corpus: with a 2-document index a term matching one doc
    # gets idf=ln(1)=0 and is filtered out by the score>0 cutoff, so seed
    # unrelated filler rows (SQL-only, wiped by the fixture teardown).
    for i in range(8):
        _make_product(
            db_session,
            title=f"Filler Pottery Handbuilding Studio {i}",
            skills_taught=["Ceramics", "Glazing"],
        )

    suffix = _uuid_hex()
    created_ids = []
    try:
        quantum = create_product(db_session, {
            "id": id_floor,
            "title": f"Phase5 Probe Quantum Widgets {suffix}",
            "category": "Quantum Computing",
            "level": "Beginner",
            "price": 19.99,
            "rating": 4.7,
            "description": f"Phase5 probe course about quantum widgets {suffix}.",
            "tags": ["phase5-probe"],
        })
        kafka = create_product(db_session, {
            "id": id_floor + 1,
            "title": f"Phase5 Probe Kafka Internals {suffix}",
            "category": "Data Engineering",
            "level": "Intermediate",
            "price": 29.99,
            "rating": 4.8,
            "description": f"Phase5 probe course about Kafka internals {suffix}.",
            "tags": ["phase5-probe"],
        })
        created_ids = [quantum.id, kafka.id]

        # needs_reindex=False proves the Chroma leg of the dual-write actually
        # succeeded rather than silently falling back to SQL-only persistence.
        assert quantum.needs_reindex is False
        assert kafka.needs_reindex is False

        bm25.build_index(force=True)
        bm25_hits = bm25.search("quantum widgets")
        assert quantum.id in [pid for pid, _score in bm25_hits]

        vector_hits = search_products_vector(
            "phase5 probe quantum widgets course", n_results=5
        )
        assert quantum.id in [c["id"] for c in vector_hits[:5]]
    finally:
        if created_ids:
            try:
                db_session.query(Product).filter(
                    Product.id.in_(created_ids)
                ).delete(synchronize_session=False)
                db_session.commit()
            except Exception:
                db_session.rollback()
            try:
                get_products_collection().delete(
                    ids=[str(pid) for pid in created_ids]
                )
            except Exception:
                pass
            bm25.build_index(force=True)


# ============================================================
# 3. Route rendering: overview, detail, 404
# ============================================================

def test_paths_routes_render_and_404(client, db_session):
    """/paths lists seeded paths, /paths/{slug} renders ordered steps, unknown slug 404s."""
    products = [
        _make_product(db_session, title=f"Phase5 Step {i} Course {_uuid_hex()}")
        for i in range(1, 4)
    ]
    path = Path(
        slug=f"phase5-render-{_uuid_hex()}",
        title=f"Phase5 Rendered Path {_uuid_hex()}",
        description="Three-step render probe",
        category="AI & Agents",
    )
    for order, product in enumerate(products, start=1):
        path.steps.append(PathStep(product_id=product.id, step_order=order))
    db_session.add(path)
    db_session.commit()

    # The TestClient override closes the shared session after every request,
    # detaching loaded instances — snapshot everything needed up front.
    path_title = path.title
    path_slug = path.slug
    first_title = products[0].title
    last_title = products[2].title

    overview = client.get("/paths")
    assert overview.status_code == 200
    assert path_title in overview.text

    detail = client.get(f"/paths/{path_slug}")
    assert detail.status_code == 200
    assert "Step 1" in detail.text
    assert first_title in detail.text
    assert last_title in detail.text

    missing = client.get(f"/paths/does-not-exist-{_uuid_hex()}")
    assert missing.status_code == 404


# ============================================================
# 4. Locked / Unlocked per-step annotation
# ============================================================

def test_locked_unlocked_annotation(client, db_session):
    """Logged-in users get per-step unlock badges derived from engagement;
    anonymous users get the bare page with no lock UI at all.

    Note: a user who engaged the gate course necessarily UNLOCKS step 2
    (_prereq_satisfied matches the prereq exactly casefolded), so both
    polarities are exercised with two users.
    """
    gate = _make_product(db_session, title=f"Phase5 Gate Course {_uuid_hex()}")
    step1_product = _make_product(db_session)
    step2_product = _make_product(
        db_session,
        prerequisites=["Phase5 Gate Course"],
        level="Advanced",
    )

    path = Path(
        slug=f"phase5-lock-{_uuid_hex()}",
        title=f"Phase5 Gated Path {_uuid_hex()}",
        description="Unlock-map probe",
        category="AI & Agents",
    )
    path.steps.append(PathStep(product_id=step1_product.id, step_order=1))
    path.steps.append(PathStep(product_id=step2_product.id, step_order=2))
    db_session.add(path)
    db_session.commit()

    gate_user = _make_user(db_session, prefix="gate")
    _wishlist_event(db_session, gate_user, gate)

    other_user = _make_user(db_session, prefix="other")
    _wishlist_event(db_session, other_user, step1_product)

    # Snapshot auth headers + slug before any request (session closes per request).
    path_slug = path.slug
    gate_headers = _bearer(gate_user)
    other_headers = _bearer(other_user)

    unlocked_page = client.get(f"/paths/{path_slug}", headers=gate_headers)
    assert unlocked_page.status_code == 200
    assert unlocked_page.text.count(">Unlocked<") == 2
    assert "Prerequisite in progress" not in unlocked_page.text

    partial_page = client.get(f"/paths/{path_slug}", headers=other_headers)
    assert partial_page.status_code == 200
    assert ">Unlocked<" in partial_page.text
    assert "Prerequisite in progress" in partial_page.text

    anon_page = client.get(f"/paths/{path_slug}")
    assert anon_page.status_code == 200
    assert "Unlocked" not in anon_page.text
    assert "Prerequisite in progress" not in anon_page.text


# ============================================================
# 5. Expanded prerequisite table regression (13 strings)
# ============================================================

PHASE5_PREREQ_STRINGS = [
    "Python Basics",
    "Docker Basics",
    "JavaScript Basics",
    "LLM APIs",
    "LangGraph",
    "Multi-Agent Architectures",
    "Pandas & Data Analysis",
    "Prompt Engineering",
    "PyTorch",
    "Deep Learning",
    "RAG",
    "REST APIs",
    "Vector Search",
]


def test_prereq_chains_still_resolve_after_expansion(db_session):
    """Every prerequisite string emitted by the expanded seed table must be
    satisfiable through strong-positive engagement (title or skills_taught)."""
    satisfiers = [
        ("Generative AI Application Development with Python",
         ["Python Basics", "LLM APIs", "Prompt Engineering"]),
        ("Production RAG Architecture & Vector DB Optimization",
         ["RAG", "Vector Search"]),
        ("Docker & Kubernetes for Machine Learning Engineers",
         ["Docker Basics"]),
        ("Web Foundations: HTML, CSS & Modern JavaScript",
         ["JavaScript Basics"]),
        ("Master Class: Agentic AI Systems with LangGraph & LangChain",
         ["LangGraph", "Multi-Agent Architectures"]),
        ("Data Analysis Foundations with Pandas & NumPy",
         ["Pandas & Data Analysis"]),
        ("Deep Learning & Neural Networks Fundamentals with PyTorch",
         ["PyTorch", "Deep Learning"]),
        ("Full-Stack LLM Applications with FastAPI & React",
         ["REST APIs"]),
    ]

    user = _make_user(db_session, prefix="chain")
    for title, skills in satisfiers:
        product = _make_product(db_session, title=title, skills_taught=skills)
        _wishlist_event(db_session, user, product)

    satisfied = _load_satisfied_prereq_set(db_session, user.id)
    assert satisfied, "expected engagement-derived prerequisite evidence"

    # Mirror production call sites: prereqs pass through _normalized_prereqs
    # (strip + casefold) before _prereq_satisfied's substring comparison.
    normalized = _normalized_prereqs(
        Product(prerequisites=PHASE5_PREREQ_STRINGS)
    )
    unresolved = [
        raw for raw, norm in zip(PHASE5_PREREQ_STRINGS, normalized)
        if not _prereq_satisfied(norm, satisfied)
    ]
    assert unresolved == []
