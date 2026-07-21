"""Streamlit deployment entry point for the Skylark Drones BI Agent."""

from __future__ import annotations

import os

import streamlit as st

from main import answer_question, build_agent


def load_streamlit_secrets() -> None:
    """Make Community Cloud secrets available to the existing service layer."""
    for key in (
        "GROQ_API_KEY",
        "MONDAY_API_TOKEN",
        "MONDAY_WORK_ORDERS_BOARD_NAME",
        "MONDAY_DEALS_BOARD_NAME",
        "GROQ_MODEL",
    ):
        if not os.getenv(key) and key in st.secrets:
            os.environ[key] = str(st.secrets[key])


@st.cache_resource(show_spinner=False)
def get_agent():
    """Reuse API clients across Streamlit reruns without caching answers or data."""
    load_streamlit_secrets()
    return build_agent()


def main() -> None:
    st.set_page_config(page_title="Skylark Drones BI Agent", page_icon="🚁", layout="centered")
    st.title("🚁 Skylark Drones BI Agent")
    st.caption("Founder-level answers from live Monday.com Work Orders and Deals data.")

    with st.form("founder-question"):
        question = st.text_area(
            "Founder question",
            placeholder="Example: Give me pipeline health for the Deals board.",
            max_chars=2_000,
            height=120,
        )
        submitted = st.form_submit_button("Analyze live data", type="primary")

    if not submitted:
        return
    if not question.strip():
        st.warning("Enter a question before analyzing data.")
        return

    try:
        client, monday_tools = get_agent()
        with st.spinner("Reading live Monday.com data and preparing the analysis…"):
            answer = answer_question(client, monday_tools, question.strip())
        st.markdown(answer)
    except Exception as exc:
        # Display setup errors safely, without exposing credential values.
        st.error(f"Unable to complete the request: {exc}")


if __name__ == "__main__":
    main()
