"""Tabular ledger/bill import — deterministic parsing into NormalizedStatement.

Known formats (wechat_pay) parse via a hardcoded profile; unknown schemas go
through a one-shot LLM column-role mapping (IMPORT_SCHEMA_MAP_PROMPT,
injected as a callable and structurally validated) — row parsing itself is
always code, never the LLM. Output is the same NormalizedStatement the PDF
reconcile path produces, so match_statement consumes it unchanged; source
row fields travel in StmtEntry.raw (design §3-4, LEDGER_IMPORT_DESIGN.md).
"""

from __future__ import annotations

import csv
import io
import os
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from openpyxl import load_workbook
from openpyxl.utils.datetime import from_excel

from app.agent.i18n import tr
from app.services.reconciliation import NormalizedStatement, StmtEntry

DEFAULT_MAX_ROWS = 5000
MAX_HEADER_SCAN_ROWS = 20

# Chinese/common currency words seen in ledger exports; unmapped words keep
# the row un-guessable (currency_missing) instead of defaulting
CURRENCY_WORDS = {
    "人民币": "CNY", "人民币元": "CNY", "元": "CNY", "CNY": "CNY", "RMB": "CNY",
    "港币": "HKD", "港元": "HKD", "HKD": "HKD", "HK$": "HKD",
    "日元": "JPY", "日圆": "JPY", "JPY": "JPY",
    "新台币": "TWD", "台币": "TWD", "TWD": "TWD", "NTD": "TWD", "NT$": "TWD",
    "美元": "USD", "USD": "USD", "美圆": "USD",
    "澳门元": "MOP", "葡币": "MOP", "MOP": "MOP",
    "韩元": "KRW", "KRW": "KRW",
    "泰铢": "THB", "THB": "THB",
    "新加坡元": "SGD", "SGD": "SGD",
    "英镑": "GBP", "GBP": "GBP",
    "欧元": "EUR", "EUR": "EUR",
    "澳元": "AUD", "AUD": "AUD",
    "加元": "CAD", "CAD": "CAD",
}

# Unambiguous direction-column tokens — resolved by lookup, the same way
# CURRENCY_WORDS handles the currency column; the schema mapper's LLM
# gap-fill only sees tokens this dictionary doesn't know.
DIRECTION_WORDS = {
    "收入": "income", "支出": "expense",
    "收": "income", "支": "expense",
    "转入": "income", "转出": "expense",
    "income": "income", "expense": "expense",
    "credit": "income", "debit": "expense",
    "cr": "income", "dr": "expense",
    "in": "income", "out": "expense",
}

_AMOUNT_NOISE = re.compile(r"[¥￥€£$,\s元]")
_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M",
    "%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y年%m月%d日 %H:%M", "%Y年%m月%d日",
)
_SKIP_STATUS = ("退款", "关闭")
# WeChat "neutral" rows are wallet-internal movements (transfer semantics),
# matched against 交易类型 only. 红包提现 rows (交易类型=其他) are NOT here:
# they are real income — red packet money landing in the wallet, and WeChat's
# own summary counts them under 收入
_NEUTRAL_KEYWORDS = ("零钱通", "提现", "充值", "信用卡还款", "理财通")


class TabularImportError(Exception):
    """Unrecoverable parse failure with a user-facing message."""


@dataclass
class TabularParseResult:
    statement: NormalizedStatement
    skipped_status: int = 0     # rows dropped: refunded/closed transactions
    bad_rows: int = 0           # rows dropped: amount unparseable
    truncated: bool = False     # row cap hit — later rows never read


@dataclass
class ImportChunk:
    key: str                    # "2026-10" | "2026-Q3"
    start: date
    end: date
    entries: list[StmtEntry] = field(default_factory=list)
    excluded: list[StmtEntry] = field(default_factory=list)


# ── file decoding ──────────────────────────────────────────────────────

def _decode_csv_bytes(raw: bytes, lang: str = "zh") -> list[list[str]]:
    """CSV text decode cascade: utf-8-sig → utf-16 (BOM only) → gbk.

    WeChat CSV exports arrive as UTF-8-with-BOM or GBK; UTF-16 appears on
    some Windows exporters. utf-16 is gated on a BOM because the bare
    decoder assumes little-endian and accepts almost any even-length
    garbage; gbk is last because it decodes almost anything.
    """
    try:
        return list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    except (UnicodeDecodeError, UnicodeError):
        pass
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return list(csv.reader(io.StringIO(raw.decode("utf-16"))))
    try:
        text = raw.decode("gbk")
    except UnicodeDecodeError as exc:
        raise TabularImportError(tr(lang, "imp.file_encoding")) from exc
    return list(csv.reader(io.StringIO(text)))


def _read_xlsx_rows(path: str, max_rows: int, lang: str = "zh") -> tuple[list[list[Any]], bool]:
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
    except (zipfile.BadZipFile, OSError, KeyError) as exc:
        raise TabularImportError(tr(lang, "imp.file_excel_corrupt")) from exc
    rows: list[list[Any]] = []
    truncated = False
    try:
        ws = wb.active
        for row in ws.iter_rows(values_only=True):
            rows.append(list(row) if row is not None else [])
            if len(rows) >= max_rows:
                truncated = True
                break
    finally:
        wb.close()
    return rows, truncated


def _cell(row: list[Any], idx: int) -> str:
    if idx < 0 or idx >= len(row) or row[idx] is None:
        return ""
    return str(row[idx]).strip()


def _read_tabular_rows(path: str, max_rows: int, lang: str = "zh") -> tuple[list[list[Any]], bool]:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".xls":
        raise TabularImportError(tr(lang, "imp.file_xls_legacy"))
    if ext == ".csv":
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError as exc:
            raise TabularImportError(tr(lang, "imp.file_invalid")) from exc
        rows = _decode_csv_bytes(raw, lang)
        if len(rows) > max_rows:
            return rows[:max_rows], True
        return rows, False
    if ext == ".xlsx":
        return _read_xlsx_rows(path, max_rows, lang)
    raise TabularImportError(tr(lang, "imp.file_type_unsupported", ext=ext))


# ── shared row→entry helpers ───────────────────────────────────────────

def _parse_amount(raw: Any) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        try:
            return Decimal(str(raw))
        except InvalidOperation:
            return None
    cleaned = _AMOUNT_NOISE.sub("", str(raw).strip())
    if not cleaned or cleaned in {"-", "+", "/"}:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def _parse_dt(raw: Any, date_format: str | None = None) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, date):
        return datetime(raw.year, raw.month, raw.day)
    if isinstance(raw, (int, float)):    # Excel serial
        try:
            dt = from_excel(raw)
        except (ValueError, OverflowError):
            return None
        return dt if isinstance(dt, datetime) else datetime(dt.year, dt.month, dt.day)
    text = str(raw).strip()
    if not text or text == "/":
        return None
    for fmt in ([date_format] if date_format else []) + list(_DATE_FORMATS):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _finish_statement(
    doc_type: str, source: str, entries: list[StmtEntry], excluded: list[StmtEntry],
    skipped_status: int, bad_rows: int, truncated: bool,
) -> TabularParseResult:
    dated = [e.trade_date for e in entries if e.trade_date] + \
            [e.trade_date for e in excluded if e.trade_date]
    statement = NormalizedStatement(
        doc_type=doc_type,
        is_credit_card=False,
        bank=source,
        card_last4="",
        period_start=min(dated) if dated else None,
        period_end=max(dated) if dated else None,
        period_derived=True,
        entries=entries,
        excluded=excluded,
        truncated_entries=truncated,
    )
    return TabularParseResult(
        statement=statement, skipped_status=skipped_status,
        bad_rows=bad_rows, truncated=truncated,
    )


# ── wechat_pay profile ─────────────────────────────────────────────────

_WECHAT_REQUIRED = ("交易时间", "交易类型", "交易对方", "商品", "收/支", "支付方式", "当前状态")


def _wechat_header_index(rows: list[list[Any]]) -> int | None:
    for i, row in enumerate(rows[:MAX_HEADER_SCAN_ROWS]):
        cells = [str(c).strip() for c in (row or []) if c is not None and str(c).strip()]
        if all(k in cells for k in _WECHAT_REQUIRED) and "交易单号" in cells:
            return i
    return None


def _amount_header_currency(headers: list[str], lang: str = "zh") -> str:
    for h in headers:
        m = re.match(r"金额[（(]([^)）]+)[)）]", h.strip())
        if m:
            word = m.group(1).strip()
            if word in CURRENCY_WORDS:
                return CURRENCY_WORDS[word]
            raise TabularImportError(tr(lang, "imp.file_amount_currency", word=word))
    raise TabularImportError(tr(lang, "imp.file_no_amount_col"))


def _parse_wechat(
    rows: list[list[Any]], truncated: bool, source: str, header_i: int | None = None,
    lang: str = "zh",
) -> TabularParseResult:
    if header_i is None:
        header_i = _wechat_header_index(rows)
    if header_i is None:
        raise TabularImportError(tr(lang, "imp.file_wechat_header"))
    headers = [str(c).strip() for c in rows[header_i]]
    col = {name: headers.index(name) for name in headers if name}
    amount_i = next((i for i, h in enumerate(headers) if h.startswith("金额")), None)
    if amount_i is None:
        raise TabularImportError(tr(lang, "imp.file_no_amount_col"))

    def at(row: list[Any], name: str) -> str:
        return _cell(row, col.get(name, -1))

    currency = _amount_header_currency(headers, lang)
    entries: list[StmtEntry] = []
    excluded: list[StmtEntry] = []
    skipped = 0
    bad = 0

    for row in rows[header_i + 1:]:
        if not any(str(c).strip() for c in row if c is not None):
            continue
        ts_raw, type_, counterparty = at(row, "交易时间"), at(row, "交易类型"), at(row, "交易对方")
        if not ts_raw or ts_raw == "交易时间":    # a repeated header line
            continue
        amount = _parse_amount(_cell(row, amount_i))
        if amount is None:
            bad += 1
            continue
        if any(s in at(row, "当前状态") for s in _SKIP_STATUS):
            skipped += 1
            continue
        dt = _parse_dt(row[col["交易时间"]])
        if dt is None:
            bad += 1
            continue

        neutral = any(k in type_ for k in _NEUTRAL_KEYWORDS)
        direction = at(row, "收/支")
        entry_type = {"支出": "expense", "收入": "income"}.get(direction)
        account_label = at(row, "支付方式")
        if account_label in ("", "/"):
            if direction == "收入" and ("已存入零钱" in at(row, "当前状态")
                                        or "已到账" in at(row, "当前状态")):
                account_label = "零钱"    # income landed in the wallet
            else:
                account_label = ""
        merchant = counterparty if counterparty not in ("", "/") else at(row, "商品")
        merchant = merchant if merchant not in ("", "/") else ""
        notes = at(row, "备注")
        title = at(row, "商品")
        raw = {
            "txn_dt": dt.isoformat(), "account_label": account_label or None,
            "wechat_type": type_, "ref": at(row, "交易单号"),
            "direction_raw": direction, "status": at(row, "当前状态"),
            "title": title if title not in ("", "/") else None,
        }
        entry = StmtEntry(
            type=entry_type or "expense", amount=amount, currency=currency,
            trade_date=dt.date(), post_date=None, date=dt.date(),
            merchant=merchant[:120], notes=notes if notes != "/" else "",
            kind="transfer" if neutral else "purchase", raw=raw,
            dir_conflict=entry_type is None,
            date_unparsed=False,
        )
        (excluded if neutral else entries).append(entry)

    return _finish_statement("wechat_bill", source, entries, excluded, skipped, bad, truncated)


# ── generic schema-mapped parsing ──────────────────────────────────────

_SCHEMA_KEYS = (
    "date_col", "amount_col", "direction_col", "account_col", "currency_col",
    "category_col", "merchant_col", "title_col", "notes_col", "ledger_col",
)


def _validate_schema_mapping(
    mapping: dict, headers: list[str], rows: list[list[Any]],
) -> dict | None:
    """Structural gate on the LLM's mapping: indices in range, required
    columns present, amount column actually numeric. None = rejected."""
    if not isinstance(mapping, dict):
        return None
    n = len(headers)
    for key in ("date_col", "amount_col", "direction_col"):
        v = mapping.get(key)
        if not isinstance(v, int) or not 0 <= v < n:
            return None
    for key in ("account_col", "currency_col", "category_col",
                "merchant_col", "title_col", "notes_col", "ledger_col"):
        v = mapping.get(key)
        if v is not None and (not isinstance(v, int) or not 0 <= v < n):
            return None
    direction_map = mapping.get("direction_map")
    if not isinstance(direction_map, dict) or not direction_map:
        return None
    if any(v not in ("expense", "income") for v in direction_map.values()):
        return None
    date_format = mapping.get("date_format")
    if date_format is not None and not isinstance(date_format, str):
        return None

    amount_i, numeric, seen = mapping["amount_col"], 0, 0
    for row in rows[:50]:
        cells = list(row) if row else []
        if not any(str(c).strip() for c in cells if c is not None):
            continue
        seen += 1
        if _parse_amount(cells[amount_i] if amount_i < len(cells) else None) is not None:
            numeric += 1
    if seen and numeric / seen < 0.6:
        return None
    return mapping


def _parse_generic(
    truncated: bool, source: str, mapping: dict,
    header_i: int, headers: list[str], data_rows: list[list[Any]],
    lang: str = "zh",
) -> TabularParseResult:
    # header location is prepare_tabular's job; all callers pass it in
    if not headers or not data_rows:
        raise TabularImportError(tr(lang, "imp.file_no_table"))

    m = _validate_schema_mapping(mapping, headers, data_rows)
    if m is None:
        raise TabularImportError(tr(lang, "imp.file_no_mapping"))
    entries: list[StmtEntry] = []
    excluded: list[StmtEntry] = []
    skipped = 0
    bad = 0
    for row in data_rows:
        amount = _parse_amount(row[m["amount_col"]] if m["amount_col"] < len(row) else None)
        if amount is None:
            bad += 1
            continue
        dt = _parse_dt(
            row[m["date_col"]] if m["date_col"] < len(row) else None,
            m.get("date_format"),
        )
        if dt is None:
            bad += 1
            continue
        direction_raw = str(row[m["direction_col"]] if m["direction_col"] < len(row) else "").strip()
        entry_type = m["direction_map"].get(direction_raw)
        currency_word = str(row[m["currency_col"]]).strip() if m.get("currency_col") is not None else ""
        currency = CURRENCY_WORDS.get(currency_word) if currency_word else None
        merchant = (str(row[m["merchant_col"]]).strip()[:120]
                    if m.get("merchant_col") is not None else "")
        title = str(row[m["title_col"]]).strip()[:120] if m.get("title_col") is not None else ""
        notes = str(row[m["notes_col"]]).strip() if m.get("notes_col") is not None else ""
        raw = {
            "txn_dt": dt.isoformat(), "direction_raw": direction_raw,
            "account_label": (str(row[m["account_col"]]).strip() or None)
            if m.get("account_col") is not None else None,
            "category": (str(row[m["category_col"]]).strip() or None)
            if m.get("category_col") is not None else None,
            "ledger": (str(row[m["ledger_col"]]).strip() or None)
            if m.get("ledger_col") is not None else None,
            "title": title or None, "merchant": merchant or None,
        }
        entries.append(StmtEntry(
            type=entry_type or "expense", amount=amount, currency=currency,
            trade_date=dt.date(), post_date=None, date=dt.date(),
            merchant=merchant, notes=notes, kind="purchase", raw=raw,
            dir_conflict=entry_type is None,
            currency_missing=bool(currency_word) and currency is None,
        ))
    return _finish_statement("ledger_export", source, entries, excluded, skipped, bad, truncated)


# ── entry point ────────────────────────────────────────────────────────

@dataclass
class PreparedTabular:
    """Rows read + header located; ready for profile parse or LLM mapping."""
    rows: list[list[Any]]
    truncated: bool
    is_wechat: bool
    header_i: int
    headers: list[str]
    data_rows: list[list[Any]]


def prepare_tabular(path: str, max_rows: int = DEFAULT_MAX_ROWS,
                    lang: str = "zh") -> PreparedTabular:
    """Phase 1: decode/locate header. wechat detection decides whether the
    caller needs an LLM column mapping before phase 2 (parse_prepared)."""
    rows, truncated = _read_tabular_rows(path, max_rows, lang)
    if not rows:
        raise TabularImportError(tr(lang, "imp.file_empty"))
    header_i = _wechat_header_index(rows)
    if header_i is not None:
        headers = [str(c).strip() for c in rows[header_i]]
        data_rows = [list(r) for r in rows[header_i + 1:] if r and any(
            str(c).strip() for c in r if c is not None)]
        return PreparedTabular(rows, truncated, True, header_i, headers, data_rows)
    header_i = next(
        (i for i, row in enumerate(rows[:MAX_HEADER_SCAN_ROWS])
         if row and any(str(c).strip() for c in row if c is not None)), 0)
    headers = [str(c).strip() for c in (rows[header_i] or [])]
    data_rows = [list(r) for r in rows[header_i + 1:] if r and any(
        str(c).strip() for c in r if c is not None)]
    if not headers or not data_rows:
        raise TabularImportError(tr(lang, "imp.file_no_table"))
    return PreparedTabular(rows, truncated, False, header_i, headers, data_rows)


def schema_map_prompt(prepared: PreparedTabular) -> str:
    """The user-message half of the LLM schema-mapping call."""
    sample = "\n".join(
        ",".join("" if c is None else str(c) for c in row[:len(prepared.headers)])
        for row in prepared.data_rows[:3])
    return (
        f"表头（第 {prepared.header_i + 1} 行）：\n{','.join(prepared.headers)}\n\n"
        f"前3行样本：\n{sample}"
    )


def parse_prepared(
    prepared: PreparedTabular, mapping: dict | None, source: str,
    lang: str = "zh",
) -> TabularParseResult:
    """Phase 2: deterministic row parse. mapping is the validated LLM
    output for unknown schemas (re-validated here); ignored for wechat."""
    if prepared.is_wechat:
        return _parse_wechat(
            prepared.rows, prepared.truncated, "微信支付", header_i=prepared.header_i,
            lang=lang)
    if not isinstance(mapping, dict):
        raise TabularImportError(tr(lang, "imp.file_no_mapping"))
    return _parse_generic(
        prepared.truncated, source, mapping,
        header_i=prepared.header_i, headers=prepared.headers, data_rows=prepared.data_rows,
        lang=lang)


def parse_tabular_file(
    path: str,
    *,
    schema_map_fn: Callable[[str], str] | None = None,
    safe_json_fn: Callable[[str], Any | None] | None = None,
    max_rows: int = DEFAULT_MAX_ROWS,
) -> TabularParseResult:
    """Parse a CSV/XLSX ledger export. wechat_pay profile first; anything
    else needs a schema_map_fn (LLM) whose output passes validation."""
    prepared = prepare_tabular(path, max_rows=max_rows)
    source = os.path.splitext(os.path.basename(path))[0]
    mapping: dict | None = None
    if not prepared.is_wechat:
        if schema_map_fn is None or safe_json_fn is None:
            raise TabularImportError("该文件格式暂不支持：没有可用的列映射能力。")
        raw_resp = schema_map_fn(schema_map_prompt(prepared))
        mapping = _validate_schema_mapping(
            safe_json_fn(raw_resp) or {}, prepared.headers, prepared.data_rows)
    return parse_prepared(prepared, mapping, source)


def split_chunks(
    entries: list[StmtEntry], excluded: list[StmtEntry], granularity: str,
) -> list[ImportChunk]:
    """Bucket entries into calendar months ('month') or quarters ('quarter').

    Chunks are ordered oldest→newest and skip empty periods; the walk order
    (newest first) is the node's policy, not the splitter's.
    """
    if granularity not in ("month", "quarter"):
        raise ValueError(f"granularity must be 'month' or 'quarter', got {granularity!r}")
    buckets: dict[str, ImportChunk] = {}

    def _bucket(d: date) -> ImportChunk:
        if granularity == "month":
            key = f"{d.year:04d}-{d.month:02d}"
            start = date(d.year, d.month, 1)
            end = (date(d.year, 12, 31) if d.month == 12
                   else date(d.year, d.month + 1, 1) - timedelta(days=1))
        else:
            q = (d.month - 1) // 3 + 1
            key = f"{d.year:04d}-Q{q}"
            start = date(d.year, 3 * q - 2, 1)
            end = date(d.year + (q == 4), 3 * q % 12 + 1, 1) - timedelta(days=1)
        chunk = buckets.get(key)
        if chunk is None:
            chunk = ImportChunk(key=key, start=start, end=end)
            buckets[key] = chunk
        return chunk

    for e in entries:
        if e.trade_date:
            _bucket(e.trade_date).entries.append(e)
    for e in excluded:
        if e.trade_date:
            _bucket(e.trade_date).excluded.append(e)
    return [buckets[k] for k in sorted(buckets)]


# ── month-range expressions (design §7): recognized in the granularity
# answer, the chunk navigation, and the note accompanying the file ──

# lookarounds keep a range regex from biting into "2026-03" ("6-0")
_RE_MONTH_FULL = re.compile(r"(?<!\d)(\d{4})\s*[-年/\s]\s*(\d{1,2})\s*月?(?!\d)")
# bare month searched anywhere in the text — notes like 对一下5月的账 must hit
_RE_MONTH_BARE = re.compile(r"(?<!\d)(\d{1,2})\s*月(?!\d)")
_RE_MONTH_RANGE = re.compile(
    r"(?<!\d)(\d{1,2})\s*月?\s*[-~到至]\s*(\d{1,2})\s*月?(?!\d)")
_RE_FULL_RANGE = re.compile(
    r"(?<!\d)(\d{4})\s*[-年/\s]\s*(\d{1,2})\s*月?\s*[-~到至]\s*(?:(\d{4})\s*[-年/\s]\s*)?(\d{1,2})\s*月?(?!\d)")


def _months_in_span(span: tuple[date, date], year: int, m1: int, m2: int) -> list[str]:
    out = []
    for m in range(m1, m2 + 1):
        if not 1 <= m <= 12:
            continue
        first = date(year, m, 1)
        if span[0].replace(day=1) <= first <= span[1].replace(day=1):
            out.append(f"{year:04d}-{m:02d}")
    return out


def _latest_year_for(span: tuple[date, date], m1: int, m2: int) -> int:
    """Prefer the most recent year whose range months stay inside the span;
    fall back year by year so partial coverage still works."""
    for year in range(span[1].year, span[0].year - 1, -1):
        if _months_in_span(span, year, m1, min(m2, 12)):
            return year
    return span[1].year


def parse_month_range(text: str, span: tuple[date, date], lang: str = "zh") -> tuple[list[str] | None, str | None]:
    """Extract a month expression from free text against the file's span.

    Returns (months, error): months is a sorted YYYY-MM list when the text
    carries a month expression (None when it doesn't), error explains
    invalid/out-of-span expressions. Bare months resolve to the most recent
    matching year inside the span.
    """
    text = (text or "").strip()
    if not text:
        return None, None

    m = _RE_FULL_RANGE.search(text)
    if m:
        y1 = int(m.group(1))
        m1, m2 = int(m.group(2)), int(m.group(4))
        y2 = int(m.group(3)) if m.group(3) else (y1 + 1 if m2 < m1 else y1)
        if m2 < m1 and not m.group(3):
            y1, y2 = y1 - 1, y1      # wrap-around range like 11-1月
        months: list[str] = []
        for y in range(y1, y2 + 1):
            months.extend(_months_in_span(span, y, m1 if y == y1 else 1,
                                          m2 if y == y2 else 12))
        months = sorted(set(months))
        if not months:
            return None, tr(lang, "imp.mr_full_range_oob", y1=y1, m1=m1, m2=m2)
        return months, None

    m = _RE_MONTH_RANGE.search(text)
    if m:
        m1, m2 = int(m.group(1)), int(m.group(2))
        if not (1 <= m1 <= 12 and 1 <= m2 <= 12):
            return None, tr(lang, "imp.mr_invalid_month")
        if m2 >= m1:
            year = _latest_year_for(span, m1, m2)
            months = _months_in_span(span, year, m1, m2)
        else:
            # wrap-around (11-1月): tail of one year + head of the next
            year = _latest_year_for(span, m1, 12)
            months = _months_in_span(span, year, m1, 12) + \
                _months_in_span(span, year + 1, 1, m2)
        months = sorted(set(months))
        if not months:
            return None, tr(lang, "imp.mr_range_oob", m1=m1, m2=m2)
        return months, None

    mm = _RE_MONTH_FULL.search(text)
    if mm:
            y, mo = int(mm.group(1)), int(mm.group(2))
            if not 1 <= mo <= 12:
                return None, tr(lang, "imp.mr_invalid_token", token=mm.group(0))
            got = _months_in_span(span, y, mo, mo)
            if not got:
                return None, tr(lang, "imp.mr_token_oob", token=mm.group(0))
            return got, None
    bm = _RE_MONTH_BARE.search(text)
    if bm:
        mo = int(bm.group(1))
        if not 1 <= mo <= 12:
            return None, tr(lang, "imp.mr_invalid_token", token=bm.group(0))
        year = _latest_year_for(span, mo, mo)
        got = _months_in_span(span, year, mo, mo)
        if got:
            return got, None
        return None, tr(lang, "imp.mr_token_oob_span", token=bm.group(0),
                        span=f"{span[0]:%Y-%m}~{span[1]:%Y-%m}")
    return None, None
