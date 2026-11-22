from typing import List, Optional

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.database import get_db
from app.models.category import Category
from app.models.scheduled_txn import ScheduledTxn
from app.models.transaction import Transaction
from app.models.user import User
from app.schemas.category import CategoryCreate, CategoryRead, CategoryUpdate

router = APIRouter(prefix="/categories", tags=["categories"])
logger = structlog.get_logger()


@router.get("/", response_model=List[CategoryRead])
def list_categories(
    user: User = Depends(get_current_user),
    skip: int = 0, limit: int = 200,
    db: Session = Depends(get_db),
):
    """List the current user's categories."""
    return (
        db.query(Category)
        .filter(Category.user_id == user.id)
        .offset(skip)
        .limit(limit)
        .all()
    )


@router.post("/", response_model=CategoryRead, status_code=status.HTTP_201_CREATED)
def create_category(payload: CategoryCreate, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Create a category. Duplicate check is per (user_id, name).
    Identity comes from the token — a user_id in the body is ignored."""
    owner_id = user.id
    existing = (
        db.query(Category)
        .filter(
            Category.name == payload.name,
            Category.user_id == owner_id,
        )
        .first()
    )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Category '{payload.name}' already exists for this user.",
        )
    category = Category(
        name=payload.name,
        type=payload.type,
        user_id=owner_id,
    )
    db.add(category)
    db.commit()
    db.refresh(category)
    logger.info("category_created", category_id=category.id, user_id=owner_id, name=category.name)
    return category


@router.get("/{category_id}", response_model=CategoryRead)
def get_category(category_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    category = db.query(Category).filter(Category.id == category_id, Category.user_id == user.id).first()
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")
    return category


@router.put("/{category_id}", response_model=CategoryRead)
def update_category(
    category_id: int, payload: CategoryUpdate, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    category = db.query(Category).filter(Category.id == category_id, Category.user_id == user.id).first()
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")
    updates = payload.model_dump(exclude_unset=True)
    new_name = updates.get("name")
    if new_name is not None and new_name != category.name:
        # UNIQUE(user_id, name) would surface as a raw IntegrityError — fail fast
        # with the same conflict shape as create instead.
        dup = (
            db.query(Category)
            .filter(Category.user_id == user.id, Category.name == new_name, Category.id != category_id)
            .first()
        )
        if dup:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Category '{new_name}' already exists for this user.",
            )
    for field, value in updates.items():
        setattr(category, field, value)
    db.commit()
    db.refresh(category)
    logger.info("category_updated", category_id=category_id)
    return category


@router.delete("/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_category(category_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    category = db.query(Category).filter(Category.id == category_id, Category.user_id == user.id).first()
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")
    # Categories are user-scoped but referenced by transactions across all
    # ledgers — deleting one in use would hit the FK as a raw IntegrityError.
    use_count = db.query(Transaction).filter(Transaction.category_id == category_id).count()
    sched_count = db.query(ScheduledTxn).filter(ScheduledTxn.category_id == category_id).count()
    if use_count or sched_count:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Category '{category.name}' is used by {use_count} transaction(s) "
                f"and {sched_count} scheduled rule(s); re-categorize or delete them first."
            ),
        )
    db.delete(category)
    db.commit()
    logger.info("category_deleted", category_id=category_id)
