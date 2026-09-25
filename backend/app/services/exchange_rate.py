from typing import Optional

import httpx
import structlog
from cachetools import TTLCache

logger = structlog.get_logger()

# Cache exchange rates for 1 hour
_cache: TTLCache = TTLCache(maxsize=200, ttl=3600)

FRANKFURTER_URL = "https://api.frankfurter.app/latest"


def get_rate(from_currency: str, to_currency: str) -> Optional[float]:
    """
    Fetch the exchange rate from_currency → to_currency.
    Returns None if the rate cannot be fetched (network error, unsupported pair).
    Results are cached for 1 hour.
    """
    from_currency = from_currency.upper()
    to_currency = to_currency.upper()

    if from_currency == to_currency:
        return 1.0

    cache_key = f"{from_currency}_{to_currency}"
    if cache_key in _cache:
        logger.debug("exchange_rate_cache_hit", key=cache_key)
        return _cache[cache_key]

    try:
        with httpx.Client(timeout=8.0, follow_redirects=True) as client:
            resp = client.get(
                FRANKFURTER_URL,
                params={"from": from_currency, "to": to_currency},
            )
            resp.raise_for_status()
            data = resp.json()

        rate: float = data["rates"][to_currency]
        _cache[cache_key] = rate
        logger.info(
            "exchange_rate_fetched",
            from_currency=from_currency,
            to_currency=to_currency,
            rate=rate,
        )
        return rate

    except httpx.HTTPStatusError as exc:
        logger.warning(
            "exchange_rate_http_error",
            status=exc.response.status_code,
            from_currency=from_currency,
            to_currency=to_currency,
        )
    except Exception as exc:
        logger.error(
            "exchange_rate_fetch_failed",
            error=str(exc),
            from_currency=from_currency,
            to_currency=to_currency,
        )

    return None


def clear_cache() -> None:
    """Clear the rate cache (useful in tests)."""
    _cache.clear()
