"""Budgets — per-ledger monthly budget CRUD.

Upsert semantics on POST match the agent's set_budget_tool: one budget per
(user_id, ledger_id, period), with an optional overall limit and per-category
limits stored as JSON.
"""

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.budget import Budget
from app.models.ledger import Ledger
from app.schemas.budget import BudgetCreate, BudgetRead

router = APIRouter(prefix="/budgets", tags=["budgets"])
logger = structlog.get_logger()


@router.get("/", response_model=list[BudgetRead])
def list_budgets(
    user_id: int = Query(...),
    ledger_id: int | None = Query(None),
    period: str | None = Query(None),
    db: Session = Depends(get_db),
):
    """List budgets for a user, optionally filtered by ledger and/or period."""
    q = db.query(Budget).filter(Budget.user_id == user_id)
    if ledger_id is not None:
        q = q.filter(Budget.ledger_id == ledger_id)
    if period is not None:
        q = q.filter(Budget.period == period)
    return q.order_by(Budget.period.desc(), Budget.id.desc()).all()


@router.post("/", response_model=BudgetRead, status_code=status.HTTP_201_CREATED)
def upsert_budget(payload: BudgetCreate, db: Session = Depends(get_db)):
    """Create or update the budget for (user, ledger, period). Returns 404 if
    the ledger does not exist or is not owned by the user."""
    ledger = db.get(Ledger, payload.ledger_id)
    if not ledger or ledger.owner_id != payload.user_id:
        raise HTTPException(
            status_code=404, detail="Ledger not found or not owned by user."
        )

    existing = (
        db.query(Budget)
        .filter(
            Budget.user_id == payload.user_id,
            Budget.ledger_id == payload.ledger_id,
            Budget.period == payload.period,
        )
        .first()
    )

    if existing:
        if payload.total_limit is not None:
            existing.total_limit = payload.total_limit
        if payload.per_category_limits is not None:
            existing.per_category_limits = payload.per_category_limits
        budget = existing
        logger.info(
            "budget_updated",
            budget_id=budget.id,
            user_id=payload.user_id,
            ledger_id=payload.ledger_id,
            period=payload.period,
        )
    else:
        budget = Budget(
            user_id=payload.user_id,
            ledger_id=payload.ledger_id,
            period=payload.period,
            total_limit=payload.total_limit,
            per_category_limits=payload.per_category_limits or {},
        )
        db.add(budget)
        logger.info(
            "budget_created",
            user_id=payload.user_id,
            ledger_id=payload.ledger_id,
            period=payload.period,
        )

    db.commit()
    db.refresh(budget)
    return budget


@router.delete("/{budget_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_budget(budget_id: int, db: Session = Depends(get_db)):
    """Remove a budget by ID."""
    budget = db.get(Budget, budget_id)
    if not budget:
        raise HTTPException(status_code=404, detail="Budget not found")
    db.delete(budget)
    db.commit()
    logger.info("budget_deleted", budget_id=budget_id)
