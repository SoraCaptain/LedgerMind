import streamlit as st
import pandas as pd
import sys, os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from utils import api_get

st.set_page_config(page_title="Dashboard – LedgerMind", page_icon="📊", layout="wide")
st.title("📊 Dashboard")

# ── Account Balances ──────────────────────────────────────────────────────────
st.subheader("Account Balances")
balances = api_get("/reports/balance")
if balances:
    df = pd.DataFrame(balances)
    df["balance"] = df["balance"].map(lambda x: f"{x:,.2f}")
    st.dataframe(
        df.rename(columns={
            "account_name": "Account",
            "account_type": "Type",
            "balance": "Balance",
            "balance_currency": "Currency",
        })[["Account", "Type", "Balance", "Currency"]],
        use_container_width=True,
        hide_index=True,
    )
else:
    st.info("No account data yet. Add accounts and transactions first.")

st.markdown("---")

# ── Summary Strip ─────────────────────────────────────────────────────────────
col1, col2, col3, col4 = st.columns(4)
summary = api_get("/reports/summary")
if summary:
    col1.metric("Total Income", f"{float(summary['total_income']):,.2f} {summary['base_currency']}")
    col2.metric("Total Expense", f"{float(summary['total_expense']):,.2f} {summary['base_currency']}")
    net = float(summary["net"])
    col3.metric("Net", f"{net:,.2f} {summary['base_currency']}", delta=f"{net:+,.2f}")
    col4.metric("Transactions", summary["transaction_count"])

st.markdown("---")

# ── Recent Transactions ───────────────────────────────────────────────────────
st.subheader("Recent Transactions (last 10)")
txs = api_get("/transactions/", params={"limit": 10})
if txs:
    df = pd.DataFrame(txs)
    show_cols = ["id", "type", "original_amount", "currency", "base_amount",
                 "base_currency", "account_id", "category_id", "created_at"]
    show_cols = [c for c in show_cols if c in df.columns]
    st.dataframe(df[show_cols], use_container_width=True, hide_index=True)
else:
    st.info("No transactions yet.")

st.markdown("---")

# ── Jetson Orin Stats ─────────────────────────────────────────────────────────
st.subheader("🖥️ Jetson Orin Hardware Stats")
jetson = api_get("/metrics/jetson")
if jetson and jetson.get("available"):
    j1, j2, j3, j4 = st.columns(4)
    j1.metric("CPU", f"{jetson.get('cpu_percent', 0):.1f}%")
    j2.metric("GPU", f"{jetson.get('gpu_percent', 0):.1f}%")
    j3.metric("Temperature", f"{jetson.get('temperature_c', 0):.1f} °C")
    j4.metric("RAM", f"{jetson.get('ram_percent', 0):.1f}%")
else:
    reason = jetson.get("reason", "unavailable") if jetson else "backend unreachable"
    st.info(f"Jetson stats not available: {reason}")
