"""get_rate source selection + caching (hermetic: fetchers monkeypatched)."""

from app.services import exchange_rate


def setup_function():
    exchange_rate.clear_cache()


def test_same_currency_short_circuits(monkeypatch):
    monkeypatch.setattr(exchange_rate, "_fetch_frankfurter", lambda *a: (_ for _ in ()).throw(AssertionError("must not fetch")))
    assert exchange_rate.get_rate("hkd", "HKD") == 1.0


def test_frankfurter_primary(monkeypatch):
    monkeypatch.setattr(exchange_rate, "_fetch_frankfurter", lambda f, t, d=None: 7.8)
    monkeypatch.setattr(exchange_rate, "_fetch_er_api", lambda *a: (_ for _ in ()).throw(AssertionError("fallback must not run")))
    assert exchange_rate.get_rate("USD", "HKD") == 7.8
    # second call served from cache
    monkeypatch.setattr(exchange_rate, "_fetch_frankfurter", lambda *a: (_ for _ in ()).throw(AssertionError("cache miss")))
    assert exchange_rate.get_rate("USD", "HKD") == 7.8


def test_historical_passed_to_frankfurter(monkeypatch):
    seen: list[tuple[str, str, str | None]] = []

    def fake(f, t, d=None):
        seen.append((f, t, d))
        return 7.5

    monkeypatch.setattr(exchange_rate, "_fetch_frankfurter", fake)
    assert exchange_rate.get_rate("USD", "HKD", "2026-09-01") == 7.5
    assert seen == [("USD", "HKD", "2026-09-01")]


def test_historical_never_falls_back_to_latest_source(monkeypatch):
    """er-api serves latest only — a historical miss must return None, not
    silently pass today's rate off as a past day's."""
    monkeypatch.setattr(exchange_rate, "_fetch_frankfurter", lambda f, t, d=None: None)
    monkeypatch.setattr(exchange_rate, "_fetch_er_api", lambda *a: (_ for _ in ()).throw(AssertionError("latest-only source must not serve historical")))
    assert exchange_rate.get_rate("USD", "HKD", "2026-09-01") is None


def test_cache_key_includes_date(monkeypatch):
    rates = {("USD", "HKD", "2026-09-01"): 7.8, ("USD", "HKD", "2026-09-02"): 7.9,
             ("USD", "HKD", None): 7.7}

    def fake(f, t, d=None):
        return rates[(f, t, d)]

    monkeypatch.setattr(exchange_rate, "_fetch_frankfurter", fake)
    assert exchange_rate.get_rate("USD", "HKD", "2026-09-01") == 7.8
    assert exchange_rate.get_rate("USD", "HKD", "2026-09-02") == 7.9  # not served from 09-01's cache
    assert exchange_rate.get_rate("USD", "HKD") == 7.7  # latest keyed separately


def test_fallback_used_when_primary_lacks_pair(monkeypatch):
    monkeypatch.setattr(exchange_rate, "_fetch_frankfurter", lambda f, t, d=None: None)  # e.g. TWD
    monkeypatch.setattr(exchange_rate, "_fetch_er_api", lambda f, t: 0.25 if (f, t) == ("TWD", "HKD") else None)
    assert exchange_rate.get_rate("TWD", "HKD") == 0.25


def test_none_when_both_sources_fail(monkeypatch):
    monkeypatch.setattr(exchange_rate, "_fetch_frankfurter", lambda f, t, d=None: None)
    monkeypatch.setattr(exchange_rate, "_fetch_er_api", lambda f, t: None)
    assert exchange_rate.get_rate("TWD", "HKD") is None
