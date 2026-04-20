"""
LedgerMind – Shared API client used by all frontend pages.
"""

import os
from typing import Any, Optional

import httpx
import streamlit as st

BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8000")
_API_BASE = f"{BACKEND_URL}/api/v1"


def _client() -> httpx.Client:
    return httpx.Client(base_url=_API_BASE, timeout=15.0)


def api_get(path: str, params: Optional[dict] = None) -> Optional[Any]:
    try:
        with _client() as c:
            resp = c.get(path, params=params)
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPStatusError as e:
        st.error(f"API error {e.response.status_code}: {e.response.text}")
    except Exception as e:
        st.error(f"Cannot reach backend: {e}")
    return None


def api_post(path: str, json: dict) -> Optional[Any]:
    try:
        with _client() as c:
            resp = c.post(path, json=json)
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPStatusError as e:
        st.error(f"API error {e.response.status_code}: {e.response.text}")
    except Exception as e:
        st.error(f"Cannot reach backend: {e}")
    return None


def api_put(path: str, json: dict) -> Optional[Any]:
    try:
        with _client() as c:
            resp = c.put(path, json=json)
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPStatusError as e:
        st.error(f"API error {e.response.status_code}: {e.response.text}")
    except Exception as e:
        st.error(f"Cannot reach backend: {e}")
    return None


def api_delete(path: str) -> bool:
    try:
        with _client() as c:
            resp = c.delete(path)
            resp.raise_for_status()
            return True
    except httpx.HTTPStatusError as e:
        st.error(f"API error {e.response.status_code}: {e.response.text}")
    except Exception as e:
        st.error(f"Cannot reach backend: {e}")
    return False
