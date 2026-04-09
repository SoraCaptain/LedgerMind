import sys, os
from datetime import date

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from utils import api_get

st.set_page_config(page_title="Reports – LedgerMind", page_icon="📈", layout="wide")
st.title("📈 Reports")

# ── Date Range Filter ─────────────────────────────────────────────────────────
col1, col2 = st.columns(2)
from_date = col1.date_input("From", value=date(date.today().year, 1, 1))
to_date = col2.date_input("To", value=date.today())

# ── Summary ───────────────────────────────────────────────────────────────────
st.subheader("Summary")
summary = api_get(
    "/reports/summary",
    params={"from_date": str(from_date), "to_date": str(to_date)},
)
if summary:
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Income", f"{float(summary['total_income']):,.2f} {summary['base_currency']}")
    m2.metric("Expense", f"{float(summary['total_expense']):,.2f} {summary['base_currency']}")
    net = float(summary["net"])
    m3.metric("Net", f"{net:,.2f} {summary['base_currency']}", delta=f"{net:+,.2f}")
    m4.metric("Count", summary["transaction_count"])
else:
    st.info("No summary data for selected range.")

st.markdown("---")

# ── Monthly Bar Chart ──────────────────────────────────────────────────────────
st.subheader(f"Monthly Breakdown — {from_date.year}")
monthly = api_get("/reports/monthly", params={"year": from_date.year})
if monthly and monthly.get("months"):
    df_m = pd.DataFrame(monthly["months"])
    fig = go.Figure()
    fig.add_bar(
        x=df_m["month"], y=df_m["income"], name="Income",
        marker_color="#22C55E",
    )
    fig.add_bar(
        x=df_m["month"], y=df_m["expense"], name="Expense",
        marker_color="#EF4444",
    )
    fig.add_scatter(
        x=df_m["month"], y=df_m["net"], name="Net",
        line=dict(color="#A78BFA", width=2), mode="lines+markers",
    )
    fig.update_layout(
        barmode="group",
        plot_bgcolor="#0F172A",
        paper_bgcolor="#0F172A",
        font=dict(color="#F1F5F9"),
        xaxis=dict(
            tickmode="array",
            tickvals=list(range(1, 13)),
            ticktext=["Jan","Feb","Mar","Apr","May","Jun",
                      "Jul","Aug","Sep","Oct","Nov","Dec"],
            gridcolor="#1E293B",
        ),
        yaxis=dict(gridcolor="#1E293B"),
        legend=dict(bgcolor="#1E293B"),
        margin=dict(l=20, r=20, t=30, b=20),
    )
    st.plotly_chart(fig, use_container_width=True)
else:
    st.info("No monthly data available.")

st.markdown("---")

# ── Account Balances ──────────────────────────────────────────────────────────
st.subheader("Account Balances")
balances = api_get("/reports/balance") or []
if balances:
    df_b = pd.DataFrame(balances)
    fig2 = go.Figure(
        go.Bar(
            x=df_b["account_name"],
            y=df_b["balance"],
            marker_color=["#22C55E" if b >= 0 else "#EF4444" for b in df_b["balance"]],
        )
    )
    fig2.update_layout(
        plot_bgcolor="#0F172A",
        paper_bgcolor="#0F172A",
        font=dict(color="#F1F5F9"),
        yaxis=dict(gridcolor="#1E293B"),
        margin=dict(l=20, r=20, t=30, b=20),
    )
    st.plotly_chart(fig2, use_container_width=True)

st.markdown("---")

# ── CSV Export ────────────────────────────────────────────────────────────────
st.subheader("Export Transactions")
txs = api_get(
    "/transactions/",
    params={
        "limit": 5000,
        "from_date": str(from_date),
        "to_date": str(to_date),
    },
) or []
if txs:
    df_tx = pd.DataFrame(txs)
    csv = df_tx.to_csv(index=False).encode("utf-8")
    st.download_button(
        label="⬇️ Download CSV",
        data=csv,
        file_name=f"ledgermind_{from_date}_{to_date}.csv",
        mime="text/csv",
    )
else:
    st.info("No transactions in selected date range to export.")
