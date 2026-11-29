import logging
from typing import Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.templates import make_templates
from app.dependencies import get_current_user_optional
from app.models.path import Path
from app.models.purchase import Purchase
from app.models.user import User
from app.services.ranking import _load_satisfied_prereq_set, _normalized_prereqs, _prereq_satisfied

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/paths", tags=["Learning Paths"])
templates = make_templates()


def _get_owned_ids(db: Session, user: Optional[User]) -> set[int]:
    if not user:
        return set()
    try:
        rows = db.query(Purchase.product_id).filter(Purchase.user_id == user.id).all()
        return {r[0] for r in rows}
    except Exception:
        return set()


def _compute_step_unlock_map(
    db: Session,
    user: Optional[User],
    path: Path,
) -> Optional[Dict[int, bool]]:
    """
    Per-step unlock state for logged-in non-admin users, derived READ-ONLY
    from the user's strong-positive engagement (same signals ranking uses).

    Returns None for anonymous users, admins, or users without any history —
    the template then renders no lock UI at all.
    """
    if not user or getattr(user, "is_admin", False):
        return None

    satisfied = _load_satisfied_prereq_set(db, user.id)
    if not satisfied:
        return None

    unlock: Dict[int, bool] = {}
    for step in path.steps:
        product = step.product
        prereqs = _normalized_prereqs(product) if product else []
        if not prereqs:
            unlock[step.step_order] = True
            continue
        unlock[step.step_order] = all(_prereq_satisfied(p, satisfied) for p in prereqs)
    return unlock


@router.get("", response_class=HTMLResponse)
def page_paths(
    request: Request,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user_optional),
):
    """Render the Learning Paths overview page."""
    paths = db.query(Path).order_by(Path.created_at.desc()).all()
    return templates.TemplateResponse(
        request,
        "pages/paths.html",
        {"user": user, "paths": paths},
    )


@router.get("/{slug}", response_class=HTMLResponse)
def page_path_detail(
    request: Request,
    slug: str,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user_optional),
):
    """Render a single learning path with its ordered steps."""
    path = (
        db.query(Path)
        .filter(Path.slug == slug)
        .first()
    )
    if not path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Learning path not found.",
        )

    step_unlocked = _compute_step_unlock_map(db, user, path)

    return templates.TemplateResponse(
        request,
        "pages/path_detail.html",
        {
            "user": user,
            "path": path,
            "step_unlocked": step_unlocked,
            "owned_ids": _get_owned_ids(db, user),
        },
    )
