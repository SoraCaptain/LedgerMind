"""tabular_import — deterministic CSV/Excel parsing (ledger import P2).

Pure-function tests: no DB, the only mocked piece is the LLM schema mapper
(injected callable), exactly like the node will inject it. Real samples in
~/statement-samples (override with LEDGER_SAMPLES_DIR) are read directly
when present — they are the ground truth for both profiles.
"""

import csv
import json
from decimal import Decimal
import os
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from openpyxl import Workbook

from app.services.tabular_import import (
    TabularImportError,
    parse_tabular_file,
    split_chunks,
)
from app.services.reconciliation import StmtEntry

SAMPLES = Path(os.environ.get("LEDGER_SAMPLES_DIR", Path.home() / "statement-samples"))
WECHAT_XLSX = SAMPLES / "wechat_china_2026.xlsx"
TUANTUAN_CSV = SAMPLES / "tuantuan_2024.08.01-2026.10.08.csv"

TUANTUAN_MAP = {
    "date_col": 0, "time_in_date": True, "amount_col": 1,
    "direction_col": 2, "direction_map": {"支出": "expense", "收入": "income"},
    "account_col": 4, "currency_col": 6, "category_col": 3,
    "merchant_col": None, "title_col": None, "notes_col": 7, "date_format": None,
}


def _schema_fn(mapping: dict):
    return lambda prompt: json.dumps(mapping, ensure_ascii=False)


GENERIC_CSV_TEXT = (
    "时间,金额,收支,分类,资产账户,账本,货币,备注\n"
    "2026-09-25 20:30:46,17.1,支出,交通,八达通 w,港币,港币,\n"
    "2026-09-24 16:57:01,914,支出,旅行,恒生,港币,港币,JR\n"
    "2026-09-21 21:56:09,0.8,收入,银行利息,招行,人民币,人民币,\n"
)


def _parse_generic_csv(tmp_path, text=GENERIC_CSV_TEXT, mapping=TUANTUAN_MAP, **kw):
    p = tmp_path / "generic.csv"
    p.write_text(text, encoding="utf-8")
    return parse_tabular_file(str(p), schema_map_fn=_schema_fn(mapping),
                              safe_json_fn=json.loads, **kw)


# ── encoding cascade ────────────────────────────────────────────────────

def test_csv_gbk_decoded(tmp_path):
    p = tmp_path / "gbk.csv"
    p.write_bytes(GENERIC_CSV_TEXT.encode("gbk"))
    r = parse_tabular_file(str(p), schema_map_fn=_schema_fn(TUANTUAN_MAP),
                           safe_json_fn=json.loads)
    assert len(r.statement.entries) == 3


def test_csv_utf8_sig_decoded(tmp_path):
    p = tmp_path / "bom.csv"
    p.write_bytes(b"\xef\xbb\xbf" + GENERIC_CSV_TEXT.encode("utf-8"))
    r = parse_tabular_file(str(p), schema_map_fn=_schema_fn(TUANTUAN_MAP),
                           safe_json_fn=json.loads)
    assert len(r.statement.entries) == 3
    assert r.statement.entries[0].currency == "HKD"


def test_csv_utf16_decoded(tmp_path):
    p = tmp_path / "u16.csv"
    p.write_bytes(GENERIC_CSV_TEXT.encode("utf-16"))
    r = parse_tabular_file(str(p), schema_map_fn=_schema_fn(TUANTUAN_MAP),
                           safe_json_fn=json.loads)
    assert len(r.statement.entries) == 3


def test_csv_undecodable_raises(tmp_path):
    p = tmp_path / "bad.csv"
    p.write_bytes(b"\x80\x81\x82not-really-text")
    with pytest.raises(TabularImportError, match="编码"):
        parse_tabular_file(str(p))


# ── wechat profile (in-memory xlsx) ────────────────────────────────────

WECHAT_HEADER = ["交易时间", "交易类型", "交易对方", "商品", "收/支",
                 "金额(元)", "支付方式", "当前状态", "交易单号", "商户单号", "备注"]


def _wechat_xlsx(tmp_path, rows, currency_header="金额(元)"):
    wb = Workbook()
    ws = wb.active
    ws.append(["微信支付账单明细"])
    ws.append(["微信昵称：[test]"])
    ws.append(["----------------------微信支付账单明细列表--------------------"])
    ws.append(WECHAT_HEADER.copy()[:5] + [currency_header] + WECHAT_HEADER[6:])
    for row in rows:
        ws.append(row)
    p = tmp_path / "wx.xlsx"
    wb.save(p)
    return p


def test_wechat_profile_rules(tmp_path):
    """Card payment, wallet income account inference (已存入零钱 AND 已到账
    红包提现 — real income, not neutral), neutral exclusion, refund skip,
    and a '/' direction that is neither neutral nor resolvable → dir_conflict."""
    p = _wechat_xlsx(tmp_path, [
        [46300.5, "商户消费", "株式会社ＮＡＡ", "CHANEL", "支出", 906.96,
         "招商银行储蓄卡(7211)", "支付成功", "42001", "/", "/"],
        [46296.5, "转账", "唐敏 (饭)", "转账备注:微信转账", "收入", 1200,
         "/", "已存入零钱", "10001", "/", "/"],
        [46300.49, "转入零钱通-来自零钱", "/", "/", "/", 1207.67,
         "零钱", "支付成功", "45000", "/", "/"],
        [46296.1, "其他", "第1轮红包提现", "/", "收入", 4.86,
         "/", "已到账", "53001", "/", "/"],
        [46290.0, "商户消费", "某商户", "已退款商品", "支出", 39.0,
         "零钱", "已退款", "42002", "/", "/"],
        [46280.0, "其他", "神秘", "/", "/", 5.0,
         "零钱", "支付成功", "53002", "/", "/"],
    ])
    r = parse_tabular_file(str(p))
    st = r.statement

    assert st.doc_type == "wechat_bill" and st.bank == "微信支付"
    entries, excluded = st.entries, st.excluded
    assert len(excluded) == 1                        # 转入零钱通 only
    assert excluded[0].kind == "transfer"
    assert r.skipped_status == 1                     # 已退款
    assert r.bad_rows == 0
    assert len(entries) == 4

    card = next(e for e in entries if e.amount == Decimal("906.96"))
    assert card.type == "expense" and card.currency == "CNY"
    assert card.raw["account_label"] == "招商银行储蓄卡(7211)"
    assert card.raw["txn_dt"] == "2026-10-05T12:00:00"   # serial 46300.5 keeps time

    income = next(e for e in entries if e.amount == Decimal("1200"))
    assert income.type == "income"
    assert income.raw["account_label"] == "零钱"       # '/' + 已存入零钱 → wallet

    redpkt = next(e for e in entries if e.amount == Decimal("4.86"))
    assert redpkt.type == "income"                    # 红包提现 = real income
    assert redpkt.raw["account_label"] == "零钱"       # 已到账 → wallet

    odd = next(e for e in entries if e.amount == 5)
    assert odd.dir_conflict is True                    # '/' direction unresolved


def test_wechat_serial_date_epoch_anchor(tmp_path):
    """Independent anchor: Excel serial 25569 == 1970-01-01 (Unix epoch),
    .5 == noon — proves the converter without circular arithmetic."""
    p = _wechat_xlsx(tmp_path, [
        [25569.5, "商户消费", "x", "y", "支出", 1.0, "零钱", "支付成功", "1", "/", "/"],
        [25569.0, "商户消费", "x", "y", "支出", 2.0, "零钱", "支付成功", "2", "/", "/"],
    ])
    r = parse_tabular_file(str(p))
    dts = sorted(e.raw["txn_dt"] for e in r.statement.entries)
    assert dts == ["1970-01-01T00:00:00", "1970-01-01T12:00:00"]


def test_wechat_hkd_currency_header(tmp_path):
    p = _wechat_xlsx(tmp_path, [
        [46300.5, "商户消费", "x", "y", "支出", 90.0, "零钱", "支付成功", "1", "/", "/"],
    ], currency_header="金额(HK$)")
    r = parse_tabular_file(str(p))
    assert r.statement.entries[0].currency == "HKD"


def test_wechat_unknown_currency_header_raises(tmp_path):
    p = _wechat_xlsx(tmp_path, [
        [46300.5, "商户消费", "x", "y", "支出", 90.0, "零钱", "支付成功", "1", "/", "/"],
    ], currency_header="金额(火星币)")
    with pytest.raises(TabularImportError, match="币种"):
        parse_tabular_file(str(p))


def test_xls_rejected_with_actionable_message(tmp_path):
    p = tmp_path / "old.xls"
    p.write_bytes(b"\xd0\xcf\x11\xe0garbage")
    with pytest.raises(TabularImportError, match="xls"):
        parse_tabular_file(str(p))


# ── generic schema mapping ──────────────────────────────────────────────

def test_generic_mapping_basic(tmp_path):
    r = _parse_generic_csv(tmp_path)
    st = r.statement
    assert st.doc_type == "ledger_export"
    assert st.period_start == date(2026, 9, 21) and st.period_end == date(2026, 9, 25)
    first = next(e for e in st.entries if e.amount == Decimal("17.1"))
    assert first.type == "expense" and first.currency == "HKD"
    assert first.raw["account_label"] == "八达通 w"
    assert first.raw["category"] == "交通"
    assert first.raw["txn_dt"] == "2026-09-25T20:30:46"   # time preserved
    income = next(e for e in st.entries if e.amount == Decimal("0.8"))
    assert income.type == "income" and income.currency == "CNY"
    assert income.raw["account_label"] == "招行"


def test_generic_unknown_currency_word_flags_uncertain(tmp_path):
    text = GENERIC_CSV_TEXT.replace("港币,", "港币,", 1).replace(
        "2026-09-21 21:56:09,0.8,收入,银行利息,招行,人民币,人民币,",
        "2026-09-21 21:56:09,0.8,收入,银行利息,招行,人民币,火星币,")
    r = _parse_generic_csv(tmp_path, text=text)
    odd = next(e for e in r.statement.entries if e.amount == Decimal("0.8"))
    assert odd.currency is None and odd.currency_missing is True


def test_generic_unmapped_direction_flags_conflict(tmp_path):
    text = GENERIC_CSV_TEXT.replace("2026-09-21 21:56:09,0.8,收入",
                                    "2026-09-21 21:56:09,0.8,其他")
    r = _parse_generic_csv(tmp_path, text=text)
    odd = next(e for e in r.statement.entries if e.amount == Decimal("0.8"))
    assert odd.dir_conflict is True


def test_generic_schema_index_out_of_range_rejected(tmp_path):
    bad = dict(TUANTUAN_MAP, amount_col=99)
    with pytest.raises(TabularImportError, match="列含义"):
        _parse_generic_csv(tmp_path, mapping=bad)


def test_generic_schema_bad_direction_enum_rejected(tmp_path):
    bad = dict(TUANTUAN_MAP, direction_map={"支出": "out", "收入": "income"})
    with pytest.raises(TabularImportError):
        _parse_generic_csv(tmp_path, mapping=bad)


def test_generic_schema_non_numeric_amount_col_rejected(tmp_path):
    bad = dict(TUANTUAN_MAP, amount_col=7)   # notes column — mostly empty
    with pytest.raises(TabularImportError):
        _parse_generic_csv(tmp_path, mapping=bad)


def test_generic_row_cap_truncates(tmp_path):
    r = _parse_generic_csv(tmp_path, max_rows=3)   # header + 2 data rows
    assert r.truncated is True
    assert len(r.statement.entries) == 2


def test_generic_bad_amount_row_counted_not_crashed(tmp_path):
    text = GENERIC_CSV_TEXT + "2026-09-20 10:00:00,abc,支出,交通,零钱,港币,港币,\n"
    r = _parse_generic_csv(tmp_path, text=text)
    assert r.bad_rows == 1
    assert len(r.statement.entries) == 3


def test_no_llm_fn_for_unknown_schema_raises(tmp_path):
    p = tmp_path / "generic.csv"
    p.write_text(GENERIC_CSV_TEXT, encoding="utf-8")
    with pytest.raises(TabularImportError):
        parse_tabular_file(str(p))


def test_empty_file_raises(tmp_path):
    p = tmp_path / "empty.csv"
    p.write_text("", encoding="utf-8")
    with pytest.raises(TabularImportError, match="空"):
        parse_tabular_file(str(p))


# ── chunk splitting ─────────────────────────────────────────────────────

def _entry(day: str, amount="10") -> StmtEntry:
    return StmtEntry(type="expense", amount=amount, currency="CNY",
                     trade_date=date.fromisoformat(day), post_date=None,
                     merchant="x", notes="", kind="purchase")


def test_split_chunks_month_boundaries():
    entries = [_entry("2026-09-28"), _entry("2026-10-01"), _entry("2026-10-31")]
    chunks = split_chunks(entries, [], "month")
    assert [c.key for c in chunks] == ["2026-09", "2026-10"]
    assert chunks[0].start == date(2026, 9, 1) and chunks[0].end == date(2026, 9, 30)
    assert chunks[1].end == date(2026, 10, 31)
    assert [len(c.entries) for c in chunks] == [1, 2]


def test_split_chunks_quarter_and_december():
    entries = [_entry("2026-12-31"), _entry("2026-07-02")]
    excluded = [_entry("2026-10-05")]
    chunks = split_chunks(entries, excluded, "quarter")
    assert [c.key for c in chunks] == ["2026-Q3", "2026-Q4"]
    assert chunks[0].start == date(2026, 7, 1) and chunks[0].end == date(2026, 9, 30)
    assert chunks[1].end == date(2026, 12, 31)
    assert [len(c.excluded) for c in chunks] == [0, 1]


def test_split_chunks_rejects_unknown_granularity():
    with pytest.raises(ValueError):
        split_chunks([], [], "week")


# ── real samples (skip when absent) ─────────────────────────────────────

@pytest.mark.skipif(not WECHAT_XLSX.exists(), reason="sample xlsx not present")
def test_real_wechat_sample():
    r = parse_tabular_file(str(WECHAT_XLSX))
    st = r.statement
    # 96 data rows = 95 entries + 1 neutral (转入零钱通); the 2 红包提现
    # rows are real income per WeChat's own summary (收入 22 = 20 + 2 提现)
    assert len(st.entries) == 95
    assert len(st.excluded) == 1
    assert r.skipped_status == 0 and r.bad_rows == 0 and not r.truncated
    assert st.period_start <= date(2026, 1, 31)
    assert st.period_end >= date(2026, 10, 1)
    incomes = [e for e in st.entries if e.type == "income"]
    assert len(incomes) == 22
    assert all(e.raw["account_label"] == "零钱" for e in incomes)
    assert all(e.currency == "CNY" for e in st.entries)
    labels = {e.raw["account_label"] for e in st.entries} - {None}
    assert {"零钱", "零钱通", "招商银行储蓄卡(7211)", "工商银行储蓄卡(8971)",
            "WeChat Pay HK"} <= labels


@pytest.mark.skipif(not TUANTUAN_CSV.exists(), reason="sample csv not present")
def test_real_tuantuan_sample():
    r = parse_tabular_file(str(TUANTUAN_CSV),
                           schema_map_fn=_schema_fn(TUANTUAN_MAP),
                           safe_json_fn=json.loads)
    st = r.statement
    assert len(st.entries) == 4452
    assert r.bad_rows == 0 and not r.truncated
    assert {e.currency for e in st.entries} == {"HKD", "CNY", "JPY", "TWD", "USD"}
    assert not any(e.dir_conflict for e in st.entries)
    assert st.period_start == date(2024, 8, 1) and st.period_end <= date(2026, 10, 8)

    chunks = split_chunks(st.entries, st.excluded, "month")
    with open(TUANTUAN_CSV, newline="", encoding="utf-8") as f:
        months = {row["时间"][:7] for row in csv.DictReader(f)}
    assert [c.key for c in chunks] == sorted(months)
    assert sum(len(c.entries) for c in chunks) == 4452


def test_wechat_title_survives_independent_of_merchant(tmp_path):
    """交易对方非空时商品列也必须保留 — P4 补记的 title 来源（设计 §3.1）。"""
    p = _wechat_xlsx(tmp_path, [
        [46300.5, "商户消费", "株式会社ＮＡＡ", "CHANEL F-B T2 N", "支出", 906.96,
         "招商银行储蓄卡(7211)", "支付成功", "42001", "/", "/"],
    ])
    r = parse_tabular_file(str(p))
    e = r.statement.entries[0]
    assert e.merchant == "株式会社ＮＡＡ"
    assert e.raw["title"] == "CHANEL F-B T2 N"


def test_wechat_missing_optional_column_reads_empty_not_last():
    """缺备注列（-1 哨兵）不得读到最后一列 — 负索引曾是静默错数据源。"""
    from app.services.tabular_import import _cell
    assert _cell(["a", "b"], -1) == ""
    assert _cell(["a", "b"], 5) == ""


def test_generic_date_format_must_be_string(tmp_path):
    bad = dict(TUANTUAN_MAP, date_format={"pattern": "%Y%m%d"})
    with pytest.raises(TabularImportError, match="列含义"):
        _parse_generic_csv(tmp_path, mapping=bad)


def test_csv_even_length_gbk_not_eaten_by_utf16(tmp_path):
    """BOM gate earns its keep: an even-length GBK payload would decode as
    (garbage) utf-16 if the cascade trusted the bare decoder — the gate
    routes it to GBK instead."""
    text = GENERIC_CSV_TEXT + "2026-09-20 10:00:00,5,支出,交通,零钱,港币,港币,x\n"
    raw = text.encode("gbk")
    assert len(raw) % 2 == 0                      # the dangerous shape
    p = tmp_path / "even-gbk.csv"
    p.write_bytes(raw)
    r = parse_tabular_file(str(p), schema_map_fn=_schema_fn(TUANTUAN_MAP),
                           safe_json_fn=json.loads)
    assert len(r.statement.entries) == 4
    assert r.statement.entries[0].raw["account_label"] == "八达通 w"   # decoded as GBK, not utf-16 garbage
