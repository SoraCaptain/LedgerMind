"""Currency + exchange rate tools."""

import json

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.currency import Currency
from app.services.exchange_rate import get_rate


def _sess() -> Session:
    return SessionLocal()


@tool
def add_currency_tool(code: str, name: str, config: RunnableConfig | None = None) -> str:
    """Add a new currency to the system."""
    db = _sess()
    try:
        code = code.upper()
        if db.query(Currency).filter(Currency.code == code).first():
            return json.dumps({"error": f"Currency {code} already exists"})
        c = Currency(code=code, name=name)
        db.add(c)
        db.commit()
        db.refresh(c)
        return json.dumps({"ok": True, "code": c.code, "name": c.name})
    except Exception as e:
        db.rollback()
        return json.dumps({"error": str(e)})
    finally:
        db.close()


@tool
def list_currencies_tool(config: RunnableConfig | None = None) -> str:
    """List all known currencies."""
    db = _sess()
    try:
        curs = db.query(Currency).all()
        return json.dumps([{"code": c.code, "name": c.name} for c in curs], ensure_ascii=False)
    finally:
        db.close()


@tool
def get_exchange_rate_tool(from_currency: str, to_currency: str, config: RunnableConfig | None = None) -> str:
    """
    Get the current exchange rate between two currencies.
    Returns the rate (amount of to_currency per 1 of from_currency), or an error.
    """
    rate = get_rate(from_currency.upper(), to_currency.upper())
    if rate is None:
        return json.dumps({"error": f"Could not fetch rate for {from_currency}→{to_currency}"})
    return json.dumps({"from_currency": from_currency.upper(), "to_currency": to_currency.upper(), "rate": rate})


@tool
def historical_exchange_rate_tool(
    from_currency: str, to_currency: str, on_date: str, config: RunnableConfig | None = None
) -> str:
    """
    Get the exchange rate on a specific past date (ECB daily reference via frankfurter).
    Use for backdated multi-currency records — the rate of the day the
    transaction happened, not today's. There is no fallback source for
    historical lookups: an unavailable date or pair returns an error, never
    a live rate passed off as a past day's.

    Args:
        from_currency: 3-letter code, e.g. "USD".
        to_currency: 3-letter code, e.g. "HKD".
        on_date: ISO date "YYYY-MM-DD" strictly in the past.

    Returns:
        JSON {"from_currency", "to_currency", "on_date", "rate"} or {"error"}.
    """
    rate = get_rate(from_currency.upper(), to_currency.upper(), on_date)
    if rate is None:
        return json.dumps({"error": f"No historical rate for {from_currency}→{to_currency} on {on_date}"})
    return json.dumps({
        "from_currency": from_currency.upper(),
        "to_currency": to_currency.upper(),
        "on_date": on_date,
        "rate": rate,
    })
