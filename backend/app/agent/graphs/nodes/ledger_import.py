"""External ledger/bill import (CSV/Excel) — reconcile against recorded txns.

parse_statement_node routes tabular files here by extension; the PDF
pipeline stays untouched. P1 ships the entry point only — parsing, account
mapping and the chunked reconcile flow land per LEDGER_IMPORT_DESIGN.md.
Until then this stub answers explicitly instead of letting CSV/Excel files
die inside the PDF extractor.
"""

TABULAR_IMPORT_EXTS = frozenset({".csv", ".xlsx", ".xls"})


async def import_ledger_node(state: dict) -> dict:
    return {
        "reply": "已收到账单/账本文件（CSV/Excel）。导入对账功能正在开发中，"
                 "目前请先用 PDF 月结单对账。",
        "intent": "parse_statement",
    }
