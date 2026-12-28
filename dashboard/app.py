"""Streamlit dashboard: hygiene bot state at a glance.

Run locally:
    pip install streamlit
    streamlit run dashboard/app.py

Reads directly from the DynamoDB tracking tables using the same repository
class as the bot, so what you see is exactly what the lifecycle manager did.
Set AWS credentials/profile via the normal env vars or ~/.aws/credentials.
"""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.services import Services  # noqa: E402
from src.settings import load_config  # noqa: E402

st.set_page_config(page_title="Cloud Hygiene Bot", page_icon="🧹",
                   layout="wide")
st.title("🧹 Cloud Hygiene & Cost Optimization Bot")


@st.cache_resource(ttl=300)
def get_services() -> Services:
    return Services(load_config())


try:
    services = get_services()
except Exception as exc:  # noqa: BLE001
    st.error(f"Could not connect to DynamoDB: {exc}")
    st.info("Check AWS credentials and that the tables exist "
            "(see infrastructure/template.yaml).")
    st.stop()

resources = services.repo.list_resources()
audit = services.repo.list_audit(limit=200)

# --------------------------------------------------------------------- KPIs
col1, col2, col3, col4 = st.columns(4)
col1.metric("Total discovered", len(resources))
savings = sum(float(r.get("estimated_monthly_cost", 0)) for r in resources
              if not r.get("protected") and r.get("environment") != "production")
col2.metric("Est. monthly savings", f"${savings:,.2f}")
pending = sum(1 for r in resources
              if r.get("state") in ("PENDING_APPROVAL", "NOTIFIED"))
col3.metric("Awaiting approval", pending)
cleaned = sum(1 for r in resources if r.get("state") == "CLEANED_UP")
col4.metric("Cleaned up", cleaned)

st.caption("Savings are estimates from configured price lists, not actual "
           "AWS billing.")

# ------------------------------------------------------------------ breakdown
if resources:
    df = pd.DataFrame(resources)

    left, right = st.columns(2)
    with left:
        st.subheader("Resources by type")
        st.bar_chart(df["resource_type"].value_counts())
    with right:
        st.subheader("Resources by lifecycle state")
        st.bar_chart(df["state"].value_counts())

    st.subheader("Tracked resources")
    view_cols = ["resource_id", "resource_type", "region", "owner",
                 "environment", "state", "estimated_monthly_cost",
                 "protected"]
    st.dataframe(df[[c for c in view_cols if c in df.columns]],
                 use_container_width=True)

    searchable = st.selectbox("Filter by resource ID",
                              ["(all)"] + sorted(df["resource_id"].unique()))
    if searchable != "(all)":
        st.dataframe(df[df["resource_id"] == searchable],
                     use_container_width=True)
else:
    st.info("No resources tracked yet. Run the scanner first: "
            "`python run_bot.py scan`")

# --------------------------------------------------------------------- audit
st.subheader("Historical cleanup activity (audit log)")
if audit:
    audit_df = pd.DataFrame(audit)
    keep = [c for c in ["sort_key", "action", "resource_id", "resource_type",
                        "region", "actor"] if c in audit_df.columns]
    st.dataframe(audit_df[keep], use_container_width=True)
else:
    st.info("No audit entries yet.")