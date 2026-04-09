import streamlit as st

st.set_page_config(
    page_title="LedgerMind",
    page_icon="💰",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.sidebar.title("💰 LedgerMind")
st.sidebar.caption("Vibe-Led Multi-Currency Finance System")
st.sidebar.markdown("---")
st.sidebar.markdown(
    """
    **Navigation**
    - 📊 Dashboard
    - 💳 Transactions
    - 🏦 Accounts
    - 📈 Reports
    """
)

st.title("Welcome to LedgerMind")
st.markdown(
    """
    > **Multi-currency bookkeeping, optimised for NVIDIA Jetson Orin.**

    Use the sidebar to navigate between pages:

    | Page | Description |
    |------|-------------|
    | 📊 Dashboard | Balance overview + Jetson hardware stats |
    | 💳 Transactions | Add, search and manage transactions |
    | 🏦 Accounts | CRUD for accounts (Alipay, Credit Card, etc.) |
    | 📈 Reports | Monthly charts + CSV export |

    ---
    **Signal Messenger** integration is active. Send a message in the format:

    ```
    支出 饮食 50 CNY 支付宝
    收入 工资 10000 CNY 工商银行
    ```
    """
)
