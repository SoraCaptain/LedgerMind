"""i18n catalog parity — EN must mirror the ZH key set exactly (backend twin
of the frontend locales parity test, frontend/src/lib/i18n.test.tsx).

A key missing on either side fails HERE before it can ship; in production
tr() degrades a missing EN key to the ZH string (never an exception in the
user's face) while a missing ZH key raises — ZH is the source of truth.
"""

import pytest

from app.agent.i18n import EN, ZH, tr


def test_en_keys_mirror_zh_exactly():
    assert set(EN) == set(ZH), (
        f"missing in EN: {sorted(set(ZH) - set(EN))}; "
        f"missing in ZH: {sorted(set(EN) - set(ZH))}"
    )


def test_all_values_non_empty_strings():
    for name, catalog in (("ZH", ZH), ("EN", EN)):
        for key, value in catalog.items():
            assert isinstance(value, str) and value.strip(), f"{name}[{key}]"


def test_tr_renders_placeholders_both_langs():
    zh = tr("zh", "txn.ledger_not_found", ledger_id=7)
    en = tr("en", "txn.ledger_not_found", ledger_id=7)
    assert zh == "账本 #7 不存在或不属于你，请重试或先切换账本。"
    assert en == "Ledger #7 doesn't exist or isn't yours — please retry or switch ledger first."


def test_tr_missing_fmt_placeholder_raises():
    # placeholder keys called without their kwargs are a bug, not a fallback
    with pytest.raises(KeyError):
        tr("en", "txn.ledger_not_found")


def test_tr_zh_missing_key_raises():
    with pytest.raises(KeyError):
        tr("zh", "no.such.key")


def test_tr_en_missing_key_falls_back_to_zh(monkeypatch):
    key = "txn.ask_amount"
    monkeypatch.delitem(EN, key)  # restored after the test
    assert tr("en", key) == ZH[key] == "这笔的金额是多少？"


def test_tr_garbage_lang_renders_zh():
    # lang_of-style tolerance at the renderer too: unknown lang → zh
    assert tr("fr", "txn.ask_amount") == ZH["txn.ask_amount"]
