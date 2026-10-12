from typing import Optional

import httpx
import structlog
from cachetools import TTLCache

logger = structlog.get_logger()

# Cache exchange rates for 1 hour
_cache: TTLCache = TTLCache(maxsize=200, ttl=3600)

FRANKFURTER_URL = "https://api.frankfurter.app/latest"
# Fallback source: covers currencies frankfurter lacks (e.g. TWD). No API key.
ER_API_URL = "https://open.er-api.com/v6/latest"


def _fetch_frankfurter(from_currency: str, to_currency: str, on_date: str | None = None) -> Optional[float]:
    # on_date replaces /latest in the path — ECB reference rate of that day
    url = f"https://api.frankfurter.app/{on_date}" if on_date else FRANKFURTER_URL
    try:
        with httpx.Client(timeout=8.0, follow_redirects=True) as client:
            resp = client.get(
                url,
                params={"from": from_currency, "to": to_currency},
            )
            resp.raise_for_status()
            return float(resp.json()["rates"][to_currency])
    except httpx.HTTPStatusError as exc:
        logger.warning(
            "exchange_rate_http_error",
            source="frankfurter",
            status=exc.response.status_code,
            from_currency=from_currency,
            to_currency=to_currency,
        )
    except Exception as exc:
        logger.warning(
            "exchange_rate_fetch_failed",
            source="frankfurter",
            error=str(exc),
            from_currency=from_currency,
            to_currency=to_currency,
        )
    return None


def _fetch_er_api(from_currency: str, to_currency: str) -> Optional[float]:
    try:
        with httpx.Client(timeout=8.0, follow_redirects=True) as client:
            resp = client.get(f"{ER_API_URL}/{from_currency}")
            resp.raise_for_status()
            return float(resp.json()["rates"][to_currency])
    except httpx.HTTPStatusError as exc:
        logger.warning(
            "exchange_rate_http_error",
            source="er-api",
            status=exc.response.status_code,
            from_currency=from_currency,
            to_currency=to_currency,
        )
    except Exception as exc:
        logger.warning(
            "exchange_rate_fetch_failed",
            source="er-api",
            error=str(exc),
            from_currency=from_currency,
            to_currency=to_currency,
        )
    return None


def get_rate(from_currency: str, to_currency: str, on_date: str | None = None) -> Optional[float]:
    """
    Fetch the exchange rate from_currency → to_currency.
    Primary source: frankfurter; fallback: open.er-api (wider currency
    coverage, e.g. TWD). Returns None if neither source can serve the pair.
    Results are cached for 1 hour.

    on_date (ISO "YYYY-MM-DD") requests the ECB reference rate OF THAT DAY,
    for backdated multi-currency records. Historical lookups are
    frankfurter-only — the fallback source serves latest rates, so a miss
    returns None rather than silently passing off today's rate as a past
    day's.
    """
    from_currency = from_currency.upper()
    to_currency = to_currency.upper()

    if from_currency == to_currency:
        return 1.0

    cache_key = f"{from_currency}_{to_currency}_{on_date or 'latest'}"
    if cache_key in _cache:
        logger.debug("exchange_rate_cache_hit", key=cache_key)
        return _cache[cache_key]

    rate = _fetch_frankfurter(from_currency, to_currency, on_date)
    source = "frankfurter"
    if rate is None and on_date is None:
        rate, source = _fetch_er_api(from_currency, to_currency), "er-api"
    if rate is None:
        logger.error(
            "exchange_rate_unavailable",
            from_currency=from_currency,
            to_currency=to_currency,
        )
        return None

    _cache[cache_key] = rate
    logger.info(
        "exchange_rate_fetched",
        source=source,
        from_currency=from_currency,
        to_currency=to_currency,
        rate=rate,
    )
    return rate


def clear_cache() -> None:
    """Clear the rate cache (useful in tests)."""
    _cache.clear()


def get_rate_series(
    from_currency: str, to_currency: str, start: str, end: str,
) -> Optional[dict[str, float]]:
    """Daily rates for a date range, ONE frankfurter timeseries call.

    Import reconcile needs rates for hundreds of backdated entries; a
    per-entry lookup would hammer the API (and each miss re-falls-back to
    latest). Returns {ISO date: rate} or None on any failure — callers
    decide their own degradation (the ledger-import path parks the entry
    as 未核对 rather than converting at a wrong rate). Cached 1h.
    """
    from_currency = from_currency.upper()
    to_currency = to_currency.upper()
    if from_currency == to_currency:
        return {}          # callers treat same-currency as no conversion

    cache_key = f"series_{from_currency}_{to_currency}_{start}_{end}"
    if cache_key in _cache:
        return _cache[cache_key]

    try:
        # frankfurter.app 301s to api.frankfurter.dev — redirects must follow
        resp = httpx.get(
            f"https://api.frankfurter.app/{start}..{end}",
            params={"from": from_currency, "to": to_currency},
            timeout=10, follow_redirects=True,
        )
        resp.raise_for_status()
        payload = resp.json()
        rates = payload.get("rates") or {}
        series = {
            day: float(v[to_currency])
            for day, v in rates.items() if isinstance(v, dict) and to_currency in v
        }
        _cache[cache_key] = series
        return series
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        logger.warning("rate_series_unavailable", from_=from_currency, to=to_currency,
                       error=str(exc))
        return None
