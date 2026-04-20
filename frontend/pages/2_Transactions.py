import streamlit as st
import pandas as pd
import sys, os
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from utils import api_get, api_post, api_delete

st.set_page_config(page_title="Transactions – LedgerMind", page_icon="💳", layout="wide")
st.title("💳 Transactions")

# ── Sidebar Filters ────────────────────────────────────────────────────────────
st.sidebar.header("Filters")
accounts = api_get("/accounts/") or []
categories = api_get("/categories/") or []

account_map = {a["name"]: a["id"] for a in accounts}
category_map = {c["name"]: c["id"] for c in categories}

selected_account = st.sidebar.selectbox(
    "Account", ["All"] + list(account_map.keys())
)
selected_type = st.sidebar.selectbox(
    "Type", ["All", "expense", "income", "transfer"]
)
from_date = st.sidebar.date_input("From date", value=None)
to_date = st.sidebar.date_input("To date", value=None)

# ── Fetch Transactions ────────────────────────────────────────────────────────
params: dict = {"limit": 200}
if selected_account != "All":
    params["account_id"] = account_map[selected_account]
if selected_type != "All":
    params["tx_type"] = selected_type
if from_date:
    params["from_date"] = str(from_date)
if to_date:
    params["to_date"] = str(to_date)

txs = api_get("/transactions/", params=params) or []

if txs:
    df = pd.DataFrame(txs)
    df["created_at"] = pd.to_datetime(df["created_at"]).dt.strftime("%Y-%m-%d %H:%M")
    st.dataframe(df, use_container_width=True, hide_index=True)
else:
    st.info("No transactions match the current filters.")

st.markdown("---")

# ── Add Transaction Form ───────────────────────────────────────────────────────
with st.expander("➕ Add Transaction"):
    with st.form("add_tx_form"):
        c1, c2 = st.columns(2)
        tx_type = c1.selectbox("Type", ["expense", "income", "transfer"])
        account_name = c2.selectbox("Account", list(account_map.keys()) if account_map else ["(no accounts)"])
        c3, c4 = st.columns(2)
        amount = c3.number_input("Amount", min_value=0.01, step=0.01, format="%.2f")
        _currencies = api_get("/currencies/") or []
        _currency_codes = [c["code"] for c in _currencies] or ["HKD", "CNY", "JPY", "USD"]
        currency = c4.selectbox("Currency", _currency_codes)
        c5, c6 = st.columns(2)
        category_name = c5.selectbox(
            "Category", ["(none)"] + list(category_map.keys())
        )
        exchange_rate_input = c6.text_input(
            "Manual exchange rate (leave blank to auto-fetch)", value=""
        )
        to_account_name = None
        if tx_type == "transfer":
            to_account_name = st.selectbox(
                "To Account", list(account_map.keys()) if account_map else ["(none)"]
            )
        notes = st.text_input("Notes")
        submitted = st.form_submit_button("Record Transaction")

    if submitted:
        if not account_map:
            st.error("Create at least one account first.")
        else:
            payload: dict = {
                "type": tx_type,
                "account_id": account_map.get(account_name),
                "original_amount": str(amount),
                "currency": currency,
                "notes": notes or None,
            }
            if category_name != "(none)":
                payload["category_id"] = category_map[category_name]
            if to_account_name:
                payload["to_account_id"] = account_map.get(to_account_name)
            if exchange_rate_input.strip():
                payload["exchange_rate"] = exchange_rate_input.strip()

            result = api_post("/transactions/", json=payload)
            if result:
                st.success(f"✅ Transaction #{result['id']} recorded. Base amount: {result['base_amount']} {result['base_currency']}")
                st.rerun()

# ── Delete Transaction ─────────────────────────────────────────────────────────
with st.expander("🗑️ Delete Transaction"):
    tx_id_del = st.number_input("Transaction ID to delete", min_value=1, step=1, key="del_tx_id")
    if st.button("Delete", type="primary"):
        if api_delete(f"/transactions/{int(tx_id_del)}"):
            st.success(f"Transaction #{tx_id_del} deleted.")
            st.rerun()
