import os
# Suppress ChromaDB telemetry error logs
os.environ["ANONYMIZED_TELEMETRY"] = "False"

import asyncio  # Rev5: for flush loop task
import json
import logging
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Request, Depends, status, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy import or_, func, cast, String
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.database import engine, Base, get_db
from app.core.templates import make_templates
from app.config import settings
from app.dependencies import get_current_user_optional, get_admin_user
from app.models.agent_run import AgentRun
from app.models.product import Product
from app.models.user import User
from app.models.event import Event
from app.models.recommendation import Recommendation
from app.models.user_profile import UserProfile
from app.models.wishlist import WishlistItem
from app.models.anonymous_session import AnonymousSession
from app.models.purchase import Purchase
from app.routers import auth, products, events, admin, wishlist
from app.routers import purchases as purchases_router
from app.routers import paths as paths_router
from app.scheduler.daily_digest import start_scheduler
from app.services.product_service import list_products
from app.services.signals import build_user_profile
from app.agent.nodes_v2 import _classify_strategy
from app.core import event_buffer  # Rev5: async event buffer
from app.services import dispatcher  # Rev5 Phase 3: agent dispatcher
from app.jobs import stale_run_sweep  # Rev5 Phase 3: stale-run sweep
from app.core.csrf import CSRFMiddleware

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("coursestore")


# ============================================================
# Security Headers Middleware (Bug #10)
# ============================================================
class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    # Authenticated/dynamic routes must never be cached by browsers or proxies
    _NO_STORE_PREFIXES = ("/auth", "/api", "/dashboard", "/profile", "/admin", "/wishlist")

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith(self._NO_STORE_PREFIXES):
            response.headers["Cache-Control"] = "no-store"
        elif request.url.path.startswith("/static"):
            # Always revalidate static assets (ETag -> 304 when unchanged).
            # Prevents browsers from running stale JS after deployments —
            # the root cause of "old frontend keeps failing CSRF" bugs.
            response.headers["Cache-Control"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        # Practical CSP for this app (self + CDNs used by frontend)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com https://cdn.jsdelivr.net; "
            "img-src 'self' data: https:; "
            "connect-src 'self' https://api.groq.com https://api.meshapi.ai; "
            "frame-ancestors 'none';"
        )
        return response


class MaxBodySizeMiddleware(BaseHTTPMiddleware):
    """Reject oversized write requests before their body is read into memory."""

    async def dispatch(self, request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH"):
            # Content-Length check
            content_length = request.headers.get("content-length")
            if content_length:
                try:
                    is_too_large = int(content_length) > 1_000_000
                except ValueError:
                    is_too_large = True
                if is_too_large:
                    return HTMLResponse("Payload too large", status_code=413)

            # Chunked transfer-encoding bypasses Content-Length entirely
            transfer_encoding = request.headers.get("transfer-encoding", "").lower()
            if "chunked" in transfer_encoding:
                return HTMLResponse("Chunked request bodies are not allowed", status_code=413)

        return await call_next(request)


def recommendation_to_dict(rec: Optional[Recommendation]) -> Optional[Dict[str, Any]]:
    """
    Normalize ORM Recommendation → template-safe dict.
    Templates expect product_ids (not product_ids_json).
    """
    if not rec:
        return None
    meta = getattr(rec, "metadata_json", None) or {}
    reasons = getattr(rec, "product_reasons", None)
    if reasons is None and isinstance(meta, dict):
        reasons = meta.get("product_reasons") or meta.get("reasons") or []
    return {
        "id": rec.id,
        "narrative": rec.narrative or "",
        "product_ids": rec.product_ids_json or [],
        "product_reasons": reasons or [],
        "quality_score": rec.quality_score,
        "trigger_reason": rec.trigger_reason,
        "refetch_count": getattr(rec, "refetch_count", 0) or 0,
        "metadata_json": meta,
        "created_at": rec.created_at,
    }


# ============================================================
# Explainability / transparency helpers (Rev5 Phase 4)
# Pure functions below are DB-free and unit-testable; only
# _get_explain_for_rec touches the database.
# ============================================================
STRATEGY_EXPLANATIONS = {
    "cold_start": "You're just getting started, so Course Store is showing a broad mix of popular courses while it learns what you're into.",
    "progression": "You've been consistently engaging with one topic area, so Course Store is going deeper into that path.",
    "explorer": "You've been browsing a wide range of topics, so Course Store is surfacing variety rather than narrowing in.",
    "balanced": "Course Store is balancing a few different interest areas it's picked up from your activity.",
}
AGENT_NODE_SEQUENCE = ["analyze", "retrieve", "grade", "refine", "generate", "validate", "persist"]


def _get_explain_for_rec(db: Session, rec_row):
    """(explain_run, candidate_breakdown, fit_scores) for the AgentRun that produced rec_row.

    fit_scores: {product_id: final_score}. Safe-parse candidate_scores_json
    (same defensive pattern as admin.py's _json.loads try/except).
    """
    explain_run = (
        db.query(AgentRun)
        .filter(AgentRun.recommendation_id == rec_row.id)
        .order_by(AgentRun.created_at.desc())
        .first()
    )
    candidate_breakdown = []
    if explain_run:
        try:
            parsed = json.loads(explain_run.candidate_scores_json)
        except (ValueError, TypeError):
            parsed = []
        candidate_breakdown = parsed if isinstance(parsed, list) else []
    fit_scores = {
        c["product_id"]: c.get("final_score")
        for c in candidate_breakdown
        if isinstance(c, dict) and c.get("product_id") is not None
    }
    return explain_run, candidate_breakdown, fit_scores


def _compute_interest_bars(live_profile):
    """Top-5 category bars normalized to % of max: [{"category": k, "pct": int}] sorted desc."""
    category_scores = live_profile.get("category_scores", {}) if live_profile else {}
    max_score = max(category_scores.values(), default=1.0) or 1.0
    bars = [
        {"category": k, "pct": round((v / max_score) * 100)}
        for k, v in category_scores.items()
    ]
    bars.sort(key=lambda b: b["pct"], reverse=True)
    return bars[:5]


def _compute_rec_diff(previous_rec, current_rec):
    """None if either side missing or no change; else {"added": int, "removed": int}."""
    if not previous_rec or not current_rec:
        return None
    prev = set(previous_rec.product_ids_json or [])
    curr = set(current_rec.product_ids_json or [])
    added = curr - prev
    removed = prev - curr
    if not (added or removed):
        return None
    return {"added": len(added), "removed": len(removed)}


def build_user_stats(db: Session, user_id: int) -> Dict[str, int]:
    # SQL-side distinct count; COUNT ignores NULL extractions automatically.
    # Portable JSON indexing: payload_json["course_id"] compiles to
    # json_extract(...) on SQLite and ->>'course_id' on PostgreSQL; cast
    # normalizes both to a comparable string for DISTINCT.
    courses_viewed = (
        db.query(
            func.count(func.distinct(cast(Event.payload_json["course_id"], String)))
        )
        .filter(
            Event.user_id == user_id,
            Event.event_type == "course_view",
        )
        .scalar()
    ) or 0
    return {
        "courses_viewed": int(courses_viewed),
        "events": db.query(Event).filter(Event.user_id == user_id).count(),
        "recommendations": db.query(Recommendation)
        .filter(Recommendation.user_id == user_id)
        .count(),
    }


def build_recently_viewed(db: Session, user_id: int, limit: int = 8) -> List[Dict[str, Any]]:
    """
    Last unique course_view events for the user, newest first.
    Returns template-safe dicts with product fields when the course still exists.
    """
    events = (
        db.query(Event)
        .filter(
            Event.user_id == user_id,
            Event.event_type == "course_view",
        )
        .order_by(Event.created_at.desc())
        .limit(40)
        .all()
    )

    seen = set()
    ordered_ids: List[int] = []
    titles_fallback: Dict[int, str] = {}
    viewed_at: Dict[int, Any] = {}

    for ev in events:
        payload = ev.payload_json if isinstance(ev.payload_json, dict) else {}
        raw_id = payload.get("course_id")
        if raw_id is None:
            continue
        try:
            cid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if cid in seen:
            continue
        seen.add(cid)
        ordered_ids.append(cid)
        titles_fallback[cid] = str(payload.get("title") or "")
        viewed_at[cid] = ev.created_at
        if len(ordered_ids) >= limit:
            break

    if not ordered_ids:
        return []

    products = (
        db.query(Product)
        .filter(Product.id.in_(ordered_ids))
        .all()
    )
    by_id = {p.id: p for p in products}

    result: List[Dict[str, Any]] = []
    for cid in ordered_ids:
        product = by_id.get(cid)
        if product:
            result.append(
                {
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
                    "viewed_at": viewed_at.get(cid),
                }
            )
        else:
            # Course removed but still show a trail entry
            result.append(
                {
                    "id": cid,
                    "title": titles_fallback.get(cid) or f"Course #{cid}",
                    "category": "",
                    "level": "",
                    "price": None,
                    "rating": None,
                    "description": "",
                    "skills_taught": [],
                    "tags": [],
                    "metadata_json": {},
                    "viewed_at": viewed_at.get(cid),
                }
            )
    return result


# ============================================================
# Signal counts — all-time totals of the meaningful behavioral
# signals that drive the trigger engine and the recommendation
# agent. One GROUP BY query, zero N+1, noise-filtered.
# ============================================================
SIGNAL_EVENT_TYPES = (
    "course_view", "search", "course_click",
    "wishlist", "syllabus_view", "faq_expand",
)


def build_signal_counts(db: Session, user_id: int) -> Dict[str, int]:
    """All-time per-type counts of the meaningful behavioral signals."""
    counts = {t: 0 for t in SIGNAL_EVENT_TYPES}
    rows = (
        db.query(Event.event_type, func.count(Event.id))
        .filter(Event.user_id == user_id, Event.event_type.in_(SIGNAL_EVENT_TYPES))
        .group_by(Event.event_type)
        .all()
    )
    for etype, n in rows:
        counts[etype] = n
    return counts


def _get_owned_ids(db: Session, user: Optional[User]) -> set[int]:
    """Single-query owned set for the current user — used by every page that renders course cards."""
    if not user:
        return set()
    try:
        rows = db.query(Purchase.product_id).filter(Purchase.user_id == user.id).all()
        return {r[0] for r in rows}
    except Exception:
        return set()


def _default_clause_for(column) -> str:
    """SQLite needs a non-NULL DEFAULT when ADD COLUMN declares NOT NULL."""
    if column.nullable is not False:
        return ""
    default = getattr(column, "default", None)
    if default is not None and getattr(default, "is_scalar", False) and default.arg is not None:
        return f" DEFAULT {default.arg!r}" if isinstance(default.arg, str) else f" DEFAULT {default.arg}"
    from sqlalchemy.sql.sqltypes import Boolean, Integer, Float, String
    if isinstance(column.type, Boolean):
        return " DEFAULT 0"
    if isinstance(column.type, (Integer, Float)):
        return " DEFAULT 0"
    if isinstance(column.type, String):
        return " DEFAULT ''"
    # Unknown safe default — add the column as nullable instead of failing
    return ""


def _sync_schema_columns() -> None:
    """
    Add model columns that are missing from existing tables.

    Base.metadata.create_all only creates MISSING TABLES — it never alters
    existing ones. This walks every mapped table, compares PRAGMA table_info
    against the model metadata, and ALTERs absent columns in. Idempotent,
    model-driven (new model columns migrate automatically on boot), and LOUD:
    unexpected failures are logged as errors instead of being swallowed.

    SQLite-only by design: PRAGMA table_info doesn't exist on other dialects.
    On PostgreSQL the schema is owned by Alembic migrations, so this no-ops.
    """
    from sqlalchemy import text

    if not settings.DATABASE_URL.startswith("sqlite"):
        logger.info(
            "Schema column-sync skipped: dialect '%s' is managed via Alembic migrations.",
            engine.dialect.name,
        )
        return

    with engine.connect() as conn:
        for table in Base.metadata.sorted_tables:
            existing = {
                row[1]
                for row in conn.execute(text(f'PRAGMA table_info("{table.name}")'))
            }
            if not existing:
                continue  # table does not exist yet — create_all owns it

            for column in table.columns:
                if column.name in existing:
                    continue
                col_type = column.type.compile(engine.dialect)
                ddl = (
                    f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" '
                    f"{col_type}{_default_clause_for(column)}"
                )
                try:
                    conn.execute(text(ddl))
                    conn.commit()
                    logger.info(f"Migrated schema: added {table.name}.{column.name}")
                except Exception as e:
                    if "duplicate column" in str(e).lower():
                        continue
                    logger.error(
                        f"Schema migration FAILED for {table.name}.{column.name} "
                        f"({ddl}): {e}"
                    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifecycle: create tables, reindex, start scheduler, start event buffer, start dispatcher + sweep."""
    Base.metadata.create_all(bind=engine)

    try:
        _sync_schema_columns()
    except Exception as e:
        logger.error(f"Schema sync failed (app may be missing columns): {e}")

    try:
        from app.services.product_service import reindex_needs_reindex_products

        reindexed = reindex_needs_reindex_products()
        if reindexed:
            logger.info(f"Startup reindex recovered {reindexed} product(s)")
    except Exception as e:
        logger.warning(f"Startup reindex failed (will retry on next boot): {e}")

    testing = getattr(settings, "TESTING", False)

    if not testing:
        logger.info("Starting APScheduler Daily Digest Background Job...")
        try:
            start_scheduler()
        except Exception as e:
            logger.warning(f"Scheduler start skipped or already active: {str(e)}")

    # Rev5: Start event buffer flush loop (C1 — on app loop)
    flush_task = asyncio.create_task(event_buffer.flush_loop())
    logger.info("[Lifespan] Event buffer flush loop started")

    # Rev5 Phase 3: Start dispatcher loop + stale-run sweep
    dispatcher_task = dispatcher.start()
    logger.info("[Lifespan] Agent dispatcher loop started")

    if not testing:
        stale_run_sweep.start_sweep_scheduler()

        try:
            recovered = dispatcher.recover_orphaned_runs()
            if recovered:
                logger.info(f"[Lifespan] Recovered {recovered} orphaned agent run(s)")
        except Exception as e:
            logger.warning(f"[Lifespan] Run recovery failed: {e}")

    yield

    # Rev5: Drain pending events before cancelling the flush loop (shutdown safety)
    try:
        for _ in range(40):
            if await event_buffer.drain_once() == 0:
                break
    except Exception as e:
        logger.warning(f"[Lifespan] Final event drain failed: {e}")

    # Rev5: Cancel flush loop + dispatcher, stop sweep on shutdown
    flush_task.cancel()
    dispatcher_task.cancel()
    try:
        await flush_task
    except asyncio.CancelledError:
        pass
    try:
        await dispatcher_task
    except asyncio.CancelledError:
        pass
    stale_run_sweep.stop_sweep_scheduler()
    logger.info("[Lifespan] Event buffer flush loop stopped")
    logger.info("[Lifespan] Agent dispatcher loop stopped")
    logger.info("Shutting down CourseStore 2026 application...")


app = FastAPI(
    title="Course Store — Agentic Course Recommendation System",
    description="Educational course platform with LangGraph self-correcting agent and Groq LLM inference.",
    version="1.0.0",
    lifespan=lifespan,
)

# Register security headers middleware
_allowed_origins = [
    origin.strip().rstrip("/")
    for origin in settings.CORS_ORIGINS.split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(MaxBodySizeMiddleware)
app.add_middleware(CSRFMiddleware)

os.makedirs("app/static", exist_ok=True)
app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = make_templates()

app.include_router(auth.router)
app.include_router(products.router)
app.include_router(events.router)
from app.routers import recommendations_v2
app.include_router(recommendations_v2.router)
app.include_router(admin.router)
app.include_router(wishlist.router)
app.include_router(purchases_router.router)
app.include_router(paths_router.router)


# ============================================================
# Frontend Page Routes
# ============================================================

@app.get("/", response_class=HTMLResponse)
def page_homepage(
    request: Request,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user_optional),
):
    """Root: logged-in users → dashboard; others → landing."""
    if user:
        return RedirectResponse(url="/dashboard", status_code=302)

    courses = list_products(db=db, limit=4)
    return templates.TemplateResponse(
        request,
        "pages/landing.html",
        {
            "user": user,
            "courses": courses,
            "recommendation": None,
            "owned_ids": _get_owned_ids(db, user),
        },
    )


@app.get("/landing", response_class=HTMLResponse)
def page_landing(
    request: Request,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user_optional),
):
    courses = list_products(db=db, limit=4)
    return templates.TemplateResponse(
        request,
        "pages/landing.html",
        {
            "user": user,
            "courses": courses,
            "recommendation": None,
            "owned_ids": _get_owned_ids(db, user),
        },
    )


@app.get("/dashboard", response_class=HTMLResponse)
def page_dashboard(
    request: Request,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user_optional),
):
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    courses = list_products(db=db, limit=4)

    rec_row = (
        db.query(Recommendation)
        .filter(
            Recommendation.user_id == user.id,
            Recommendation.is_active == True,  # noqa: E712
        )
        .order_by(Recommendation.created_at.desc())
        .first()
    )

    recently_viewed = build_recently_viewed(db, user.id, limit=8)

    explain_run, candidate_breakdown, fit_scores = (None, [], {})
    if rec_row:
        explain_run, candidate_breakdown, fit_scores = _get_explain_for_rec(db, rec_row)

    previous_rec = (
        db.query(Recommendation)
        .filter(
            Recommendation.user_id == user.id,
            Recommendation.is_active == False,  # noqa: E712
        )
        .order_by(Recommendation.created_at.desc())
        .first()
    )
    rec_diff = _compute_rec_diff(previous_rec, rec_row)

    return templates.TemplateResponse(
        request,
        "pages/dashboard.html",
        {
            "user": user,
            "courses": courses,
            "recommendation": recommendation_to_dict(rec_row),
            "stats": build_user_stats(db, user.id),
            "recently_viewed": recently_viewed,
            "fit_scores": fit_scores,
            "rec_diff": rec_diff,
            "owned_ids": _get_owned_ids(db, user),
        },
    )


@app.get("/catalog", response_class=HTMLResponse)
def page_catalog(
    request: Request,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user_optional),
):
    courses = list_products(db=db, limit=50)
    return templates.TemplateResponse(
        request,
        "pages/catalog.html",
        {
            "user": user,
            "courses": courses,
            "owned_ids": _get_owned_ids(db, user),
        },
    )


@app.get("/course/{course_id}", response_class=HTMLResponse)
def page_course_detail(
    course_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user_optional),
):
    course = db.query(Product).filter(Product.id == course_id).first()
    if not course:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Course not found")

    in_wishlist = False
    if user:
        in_wishlist = (
            db.query(WishlistItem)
            .filter(
                WishlistItem.user_id == user.id,
                WishlistItem.product_id == course.id,
            )
            .first()
            is not None
        )

    return templates.TemplateResponse(
        request,
        "pages/course_detail.html",
        {
            "user": user,
            "course": course,
            "in_wishlist": in_wishlist,
        },
    )


@app.get("/paths", response_class=HTMLResponse)
def page_paths(
    request: Request,
    user: Optional[User] = Depends(get_current_user_optional),
):
    return templates.TemplateResponse(
        request,
        "pages/paths.html",
        {
            "user": user,
        },
    )


@app.get("/about", response_class=HTMLResponse)
def page_about(
    request: Request,
    user: Optional[User] = Depends(get_current_user_optional),
):
    return templates.TemplateResponse(
        request,
        "pages/about.html",
        {
            "user": user,
        },
    )


@app.get("/wishlist", response_class=HTMLResponse)
def page_wishlist(
    request: Request,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user_optional),
):
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    items = (
        db.query(WishlistItem)
        .filter(WishlistItem.user_id == user.id)
        .order_by(WishlistItem.created_at.desc())
        .all()
    )
    courses = []
    if items:
        product_ids = [it.product_id for it in items]
        products_by_id = {
            p.id: p
            for p in db.query(Product).filter(Product.id.in_(product_ids)).all()
        }
        for it in items:
            p = products_by_id.get(it.product_id)
            if p:
                courses.append(p)

    return templates.TemplateResponse(
        request,
        "pages/wishlist.html",
        {"user": user, "courses": courses},
    )


@app.get("/profile", response_class=HTMLResponse)
def page_profile(
    request: Request,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user_optional),
):
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    rec_row = (
        db.query(Recommendation)
        .filter(
            Recommendation.user_id == user.id,
            Recommendation.is_active == True,  # noqa: E712
        )
        .order_by(Recommendation.created_at.desc())
        .first()
    )

    explain_run, candidate_breakdown, fit_scores = (None, [], {})
    if rec_row:
        explain_run, candidate_breakdown, fit_scores = _get_explain_for_rec(db, rec_row)
    live_profile = build_user_profile(db, user.id)
    total_events = db.query(Event).filter(Event.user_id == user.id).count()
    current_strategy = _classify_strategy(live_profile, total_events)
    strategy_explanation = STRATEGY_EXPLANATIONS.get(current_strategy, STRATEGY_EXPLANATIONS["balanced"])
    interest_bars = _compute_interest_bars(live_profile)

    user_profile = (
        db.query(UserProfile).filter(UserProfile.user_id == user.id).first()
    )

    recent_events = (
        db.query(Event)
        .filter(Event.user_id == user.id)
        .order_by(Event.created_at.desc())
        .limit(10)
        .all()
    )

    return templates.TemplateResponse(
        request,
        "pages/profile.html",
        {
            "user": user,
            "recommendation": recommendation_to_dict(rec_row),
            "user_profile": user_profile,
            "recent_events": recent_events,
            "stats": build_user_stats(db, user.id),
            "signals": build_signal_counts(db, user.id),
            "explain_run": explain_run,
            "candidate_breakdown": candidate_breakdown,
            "current_strategy": current_strategy,
            "strategy_explanation": strategy_explanation,
            "interest_bars": interest_bars,
            "agent_node_sequence": AGENT_NODE_SEQUENCE,
            "fit_scores": fit_scores,
        },
    )


@app.get("/search", response_class=HTMLResponse)
def page_search(
    request: Request,
    q: str = Query(default="", max_length=200),
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user_optional),
):
    courses = []
    if q.strip():
        # Escape LIKE wildcards so user input can't match everything
        q_esc = q.replace("%", r"\%").replace("_", r"\_")
        courses = (
            db.query(Product)
            .filter(
                or_(
                    Product.title.ilike(f"%{q_esc}%", escape="\\"),
                    Product.description.ilike(f"%{q_esc}%", escape="\\"),
                    Product.category.ilike(f"%{q_esc}%", escape="\\"),
                )
            )
            .limit(20)
            .all()
        )

    return templates.TemplateResponse(
        request,
        "pages/search.html",
        {
            "user": user,
            "query": q,
            "courses": courses,
            "owned_ids": _get_owned_ids(db, user),
        },
    )


@app.get("/login", response_class=HTMLResponse)
def page_login(
    request: Request,
    user: Optional[User] = Depends(get_current_user_optional),
):
    if user:
        return RedirectResponse(url="/dashboard", status_code=302)
    return templates.TemplateResponse(
        request,
        "pages/login.html",
        {
            "user": user,
        },
    )


@app.get("/register", response_class=HTMLResponse)
def page_register(
    request: Request,
    user: Optional[User] = Depends(get_current_user_optional),
):
    if user:
        return RedirectResponse(url="/dashboard", status_code=302)
    return templates.TemplateResponse(
        request,
        "pages/register.html",
        {
            "user": user,
        },
    )


# ============================================================
# Admin Pages (require admin)
# ============================================================

@app.get("/admin/dashboard", response_class=HTMLResponse)
def page_admin_dashboard(
    request: Request,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user_optional),
):
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    if not user.is_admin:
        return RedirectResponse(url="/dashboard", status_code=302)

    product_count = db.query(Product).count()
    event_count = db.query(Event).count()
    rec_count = db.query(Recommendation).count()

    recent_events = (
        db.query(Event).order_by(Event.created_at.desc()).limit(10).all()
    )

    # Compute recommendation outcome metrics
    from app.routers.admin import _compute_recommendation_outcomes
    outcomes = _compute_recommendation_outcomes(db)

    return templates.TemplateResponse(
        request,
        "admin/dashboard.html",
        {
            "user": user,
            "product_count": product_count,
            "event_count": event_count,
            "rec_count": rec_count,
            "recent_events": recent_events,
            "total_clicks": outcomes["total_clicks"],
            "total_dismisses": outcomes["total_dismisses"],
            "overall_ctr": outcomes["overall_ctr"],
            "rec_metrics": outcomes["rec_metrics"],
        },
    )


@app.get("/admin/products", response_class=HTMLResponse)
def page_admin_manage_products(
    request: Request,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user_optional),
):
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    if not user.is_admin:
        return RedirectResponse(url="/dashboard", status_code=302)

    products_list = db.query(Product).order_by(Product.id.desc()).all()
    return templates.TemplateResponse(
        request,
        "admin/products.html",
        {
            "user": user,
            "products": products_list,
        },
    )


@app.get("/admin/trace/{user_id}", response_class=HTMLResponse)
def page_admin_trace(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user_optional),
):
    if not user:
        return RedirectResponse(url="/login", status_code=302)
    if not user.is_admin:
        return RedirectResponse(url="/dashboard", status_code=302)

    target_user = db.query(User).filter(User.id == user_id).first()
    if target_user is None:
        raise HTTPException(status_code=404, detail="User not found")

    rec_row = (
        db.query(Recommendation)
        .filter(Recommendation.user_id == user_id)
        .order_by(Recommendation.created_at.desc())
        .first()
    )

    recent_events = (
        db.query(Event)
        .filter(Event.user_id == user_id)
        .order_by(Event.created_at.desc())
        .limit(15)
        .all()
    )

    return templates.TemplateResponse(
        request,
        "admin/trace.html",
        {
            "user": user,
            "user_id": user_id,
            "target_user": target_user,
            "recommendation": recommendation_to_dict(rec_row),
            "recent_events": recent_events,
        },
    )


# ============================================================
# Error handlers
# ============================================================

@app.exception_handler(404)
async def not_found_handler(request: Request, exc):
    # API/auth clients get JSON errors, browsers get the HTML page
    if request.url.path.startswith(("/api/", "/auth/")):
        return JSONResponse({"detail": "Not found"}, status_code=404)
    return templates.TemplateResponse(
        request,
        "pages/404.html",
        {"user": None},
        status_code=404,
    )


@app.exception_handler(500)
async def server_error_handler(request: Request, exc):
    logger.exception("Unhandled server error: %s", exc)
    # API/auth clients get JSON errors, browsers get the HTML page
    if request.url.path.startswith(("/api/", "/auth/")):
        return JSONResponse({"detail": "Internal server error"}, status_code=500)
    return templates.TemplateResponse(
        request,
        "pages/500.html",
        {"user": None},
        status_code=500,
    )


# ============================================================
# Entry point
# ============================================================

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=settings.DEBUG)