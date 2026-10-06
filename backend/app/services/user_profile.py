"""L2 user profile — LLM-summarized spending portrait, persisted per user.

Regenerated from transaction aggregates (never hand-edited): recurring
patterns come from the shared habit aggregation (services/suggestions),
topped up with per-category totals. The prose summary is injected into the
classifier prompt (state.profile_context) as richer, longer-horizon context
on top of the deterministic habit line.

Refresh policy: stale after PROFILE_TTL_H (24h); runtime.chat triggers a
fire-and-forget refresh — never blocks the chat path, failures keep the old
summary.
"""

import asyncio
import json
from datetime import datetime, timedelta

import structlog
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.agent.local_models import get_text_llm
from app.models.category import Category
from app.models.transaction import Transaction, TransactionType
from app.models.user import User
from app.models.user_profile import UserProfile
from app.services.suggestions import _fmt_amount, _get_groups_cached, _mode_or_recent

logger = structlog.get_logger()

PROFILE_TTL_H = 24
SUMMARY_MAX_CHARS = 120

_SUMMARY_PROMPT = """你是记账助手的用户画像生成器。根据以下用户消费统计，用一句中文概括这个用户的记账/消费画像（不超过{max_chars}字）。
重点：常用支付方式、高频消费类别与典型金额、固定周期支出（房租/订阅等）、消费水平。只输出画像文本，不要任何前缀或 JSON。

统计数据：
{stats}"""


def _profile_stats(db: Session, user: User) -> dict:
    """Deterministic aggregates fed to the summarizer."""
    groups = _get_groups_cached(db, user)
    lookback = datetime.utcnow() - timedelta(days=90)
    cat_rows = (
        db.query(
            Category.name,
            Transaction.base_currency,
            func.sum(Transaction.base_amount),
            func.count(Transaction.id),
        )
        .join(Transaction, Transaction.category_id == Category.id)
        .filter(
            Transaction.user_id == user.id,
            Transaction.type == TransactionType.expense,
            Transaction.txn_date >= lookback,
        )
        # per (category, currency): base_amount is booked per-ledger currency,
        # so sums must not mix; order_by/limit stay FX-unnormalized
        .group_by(Category.name, Transaction.base_currency)
        .order_by(func.sum(Transaction.base_amount).desc())
        .limit(5)
        .all()
    )
    return {
        "recurring": [
            {
                "item": g.subject,
                "category": g.category_name,
                "account": g.account_name,
                "typical_amount": f"{_fmt_amount(_mode_or_recent(g.amounts))} {g.currency}",
                "count_90d": len(g.amounts),
            }
            for g in sorted(groups, key=lambda g: len(g.amounts), reverse=True)[:10]
        ],
        "top_categories_90d": [
            {"category": name, "currency": cur, "total": float(total or 0), "count": count}
            for name, cur, total, count in cat_rows
        ],
    }


async def refresh_profile(db: Session, user: User) -> str:
    """Regenerate and persist the summary; returns it. Raises on LLM failure —
    callers decide whether that's fatal (endpoint: yes) or backgrounded."""
    stats = _profile_stats(db, user)
    llm = get_text_llm(temperature=0.2)
    resp = await llm.ainvoke([
        {"role": "user", "content": _SUMMARY_PROMPT.format(
            max_chars=SUMMARY_MAX_CHARS, stats=json.dumps(stats, ensure_ascii=False, default=str)
        )},
    ])
    summary = (resp.content or "").strip()[:SUMMARY_MAX_CHARS]
    if not summary:
        raise ValueError("empty profile summary from LLM")

    row = db.get(UserProfile, user.id)
    if row is None:
        row = UserProfile(user_id=user.id, summary=summary, updated_at=datetime.utcnow())
        db.add(row)
    else:
        row.summary = summary
        row.updated_at = datetime.utcnow()
    db.commit()
    return summary


def get_profile_summary(db: Session, user_id: int) -> str:
    row = db.get(UserProfile, user_id)
    return row.summary if row else ""


def is_stale(db: Session, user_id: int) -> bool:
    row = db.get(UserProfile, user_id)
    return row is None or datetime.utcnow() - row.updated_at > timedelta(hours=PROFILE_TTL_H)


async def maybe_refresh_async(user_id: int):
    """Fire-and-forget staleness refresh — opens its own session, swallows
    (logs) failures: a background refresh must never break the chat path."""
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        if not is_stale(db, user_id):
            return
        user = db.get(User, user_id)
        if user is None:
            return
        await refresh_profile(db, user)
        logger.info("user_profile_refreshed", user_id=user_id)
    except Exception as exc:
        logger.warning("user_profile_refresh_failed", user_id=user_id, error=str(exc))
    finally:
        db.close()
