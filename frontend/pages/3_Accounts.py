import streamlit as st
import pandas as pd
import sys, os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from utils import api_get, api_post, api_put, api_delete

st.set_page_config(page_title="Accounts – LedgerMind", page_icon="🏦", layout="wide")
st.title("🏦 Accounts")

ACCOUNT_TYPES = ["credit_card", "debit_card", "alipay", "wechat", "cash", "bank", "other"]

# ── Account List ─────────────────────────────────────────────────────────────
accounts = api_get("/accounts/") or []
if accounts:
    df = pd.DataFrame(accounts)
    df["created_at"] = pd.to_datetime(df["created_at"]).dt.strftime("%Y-%m-%d")
    st.dataframe(
        df.rename(columns={
            "id": "ID", "name": "Name", "type": "Type",
            "default_currency": "Currency", "notes": "Notes", "created_at": "Created",
        }),
        use_container_width=True,
        hide_index=True,
    )
else:
    st.info("No accounts yet. Create one below.")

st.markdown("---")

# ── Add Account ───────────────────────────────────────────────────────────────
with st.expander("➕ Add Account"):
    with st.form("add_account_form"):
        c1, c2, c3 = st.columns(3)
        name = c1.text_input("Name (e.g. 支付宝)")
        acc_type = c2.selectbox("Type", ACCOUNT_TYPES)
        _currencies = api_get("/currencies/") or []
        _currency_codes = [c["code"] for c in _currencies] or ["HKD", "CNY", "JPY", "USD"]
        currency = c3.selectbox("Default Currency", _currency_codes)
        notes = st.text_input("Notes (optional)")
        submitted = st.form_submit_button("Create Account")

    if submitted:
        if not name:
            st.error("Account name is required.")
        else:
            result = api_post(
                "/accounts/",
                json={
                    "name": name,
                    "type": acc_type,
                    "default_currency": currency,
                    "notes": notes or None,
                },
            )
            if result:
                st.success(f"✅ Account '{result['name']}' created (ID: {result['id']})")
                st.rerun()

# ── Edit Account ──────────────────────────────────────────────────────────────
with st.expander("✏️ Edit Account"):
    with st.form("edit_account_form"):
        acc_id = st.number_input("Account ID to edit", min_value=1, step=1)
        new_name = st.text_input("New name (leave blank to keep)")
        new_type = st.selectbox("New type", ["(keep)"] + ACCOUNT_TYPES)
        new_notes = st.text_input("New notes (leave blank to keep)")
        edit_submitted = st.form_submit_button("Update Account")

    if edit_submitted:
        payload: dict = {}
        if new_name:
            payload["name"] = new_name
        if new_type != "(keep)":
            payload["type"] = new_type
        if new_notes:
            payload["notes"] = new_notes
        if payload:
            result = api_put(f"/accounts/{int(acc_id)}", json=payload)
            if result:
                st.success(f"✅ Account #{acc_id} updated.")
                st.rerun()
        else:
            st.warning("No changes provided.")

# ── Delete Account ─────────────────────────────────────────────────────────────
with st.expander("🗑️ Delete Account"):
    del_id = st.number_input("Account ID to delete", min_value=1, step=1, key="del_acc")
    if st.button("Delete Account", type="primary"):
        if api_delete(f"/accounts/{int(del_id)}"):
            st.success(f"Account #{del_id} deleted.")
            st.rerun()
