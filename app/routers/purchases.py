import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.templates import make_templates
from app.dependencies import get_current_user, get_current_user_optional
from app.models.event import Event
from app.models.product import Product
from app.models.purchase import Purchase
from app.models.user import User

logger = logging.getLogger(__name__)
templates = make_templates()

# No prefix: routes below use full paths so /cart and /my-courses page URLs
# sit at the site root alongside main.py's other page routes.
router = APIRouter(tags=["purchases"])


@router.post("/api/products/{product_id}/purchase")
def purchase_product(
    product_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Record a course purchase for the current user (idempotent, race-safe).

    Writes the Purchase row and the server-side "purchase" Event in ONE commit;
    the uq_user_product_purchase unique constraint backs the IntegrityError
    fallback when two concurrent requests race the same (user, product).
    """
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    existing = (
        db.query(Purchase)
        .filter(
            Purchase.user_id == current_user.id,
            Purchase.product_id == product_id,
        )
        .first()
    )
    if existing:
        return {"status": "already_owned", "purchased_at": existing.purchased_at.isoformat()}

    purchase = Purchase(user_id=current_user.id, product_id=product_id)
    # Server-side signal: no browser session id exists here, so use a stable
    # synthetic one. events.session_id is NOT NULL.
    event = Event(
        user_id=current_user.id,
        session_id=f"purchase:{current_user.id}",
        event_type="purchase",
        payload_json={
            "product_id": product.id,
            "course_id": product.id,
            "title": product.title,
            "category": product.category,
            "level": product.level,
            "skills_taught": product.skills_taught or [],
            "price": product.price,
        },
    )
    db.add(purchase)
    db.add(event)
    try:
        db.commit()
    except IntegrityError:
        # Concurrent purchase raced us to the unique constraint — the other
        # request won; report already_owned instead of a 500.
        db.rollback()
        existing = (
            db.query(Purchase)
            .filter(
                Purchase.user_id == current_user.id,
                Purchase.product_id == product_id,
            )
            .first()
        )
        return {"status": "already_owned", "purchased_at": existing.purchased_at.isoformat()}

    return {"status": "purchased", "product_id": product_id}


@router.get("/api/my-courses")
def list_my_courses(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Courses owned by the current user, newest first."""
    rows = (
        db.query(Purchase)
        .filter(Purchase.user_id == current_user.id)
        .order_by(Purchase.purchased_at.desc())
        .all()
    )

    products_by_id = {}
    if rows:
        products_by_id = {
            p.id: p
            for p in db.query(Product)
            .filter(Product.id.in_([row.product_id for row in rows]))
            .all()
        }

    my_courses = []
    for row in rows:
        product = products_by_id.get(row.product_id)
        if product is None:
            continue
        # Explicit field dicts rather than raw ORM objects: FastAPI cannot
        # JSON-encode a bare SQLAlchemy model nested inside a plain dict
        # without a response_model + from_attributes plumbing.
        my_courses.append({
            "product": {
                "id": product.id,
                "title": product.title,
                "category": product.category,
                "level": product.level,
                "price": product.price,
                "description": product.description,
                "skills_taught": product.skills_taught or [],
            },
            "purchased_at": row.purchased_at.isoformat(),
        })
    return my_courses


# ============================================================
# Page Routes
# ============================================================


@router.get("/cart", response_class=HTMLResponse)
def page_cart(
    request: Request,
    user: Optional[User] = Depends(get_current_user_optional),
):
    """Cart page — client-side; contents live in cart.js/localStorage."""
    return templates.TemplateResponse(
        request,
        "pages/cart.html",
        {"user": user},
    )


@router.get("/my-courses", response_class=HTMLResponse)
def page_my_courses(
    request: Request,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user_optional),
):
    """Owned courses library (login required, mirrors /wishlist page route)."""
    if not user:
        return RedirectResponse(url="/login", status_code=302)

    rows = (
        db.query(Purchase)
        .filter(Purchase.user_id == user.id)
        .order_by(Purchase.purchased_at.desc())
        .all()
    )

    my_courses = []
    if rows:
        products_by_id = {
            p.id: p
            for p in db.query(Product)
            .filter(Product.id.in_([row.product_id for row in rows]))
            .all()
        }
        for row in rows:
            product = products_by_id.get(row.product_id)
            if product:
                my_courses.append({
                    "product": product,
                    "purchased_at": row.purchased_at.isoformat(),
                })

    return templates.TemplateResponse(
        request,
        "pages/my_courses.html",
        {"user": user, "my_courses": my_courses},
    )
