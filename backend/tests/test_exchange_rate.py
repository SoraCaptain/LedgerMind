"""get_rate source selection + caching (hermetic: fetchers monkeypatched)."""

from app.services import exchange_rate


def setup_function():
    exchange_rate.clear_cache()


def test_same_currency_short_circuits(monkeypatch):
    monkeypatch.setattr(exchange_rate, "_fetch_frankfurter", lambda *a: (_ for _ in ()).throw(AssertionError("must not fetch")))
    assert exchange_rate.get_rate("hkd", "HKD") == 1.0


def test_frankfurter_primary(monkeypatch):
    monkeypatch.setattr(exchange_rate, "_fetch_frankfurter", lambda f, t: 7.8)
    monkeypatch.setattr(exchange_rate, "_fetch_er_api", lambda *a: (_ for _ in ()).throw(AssertionError("fallback must not run")))
    assert exchange_rate.get_rate("USD", "HKD") == 7.8
    # second call served from cache
    monkeypatch.setattr(exchange_rate, "_fetch_frankfurter", lambda *a: (_ for _ in ()).throw(AssertionError("cache miss")))
    assert exchange_rate.get_rate("USD", "HKD") == 7.8


def test_fallback_used_when_primary_lacks_pair(monkeypatch):
    monkeypatch.setattr(exchange_rate, "_fetch_frankfurter", lambda f, t: None)  # e.g. TWD
    monkeypatch.setattr(exchange_rate, "_fetch_er_api", lambda f, t: 0.25 if (f, t) == ("TWD", "HKD") else None)
    assert exchange_rate.get_rate("TWD", "HKD") == 0.25


def test_none_when_both_sources_fail(monkeypatch):
    monkeypatch.setattr(exchange_rate, "_fetch_frankfurter", lambda f, t: None)
    monkeypatch.setattr(exchange_rate, "_fetch_er_api", lambda f, t: None)
    assert exchange_rate.get_rate("TWD", "HKD") is None
