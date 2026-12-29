"""Fragments that refresh at the dashboard's configured rate (config.AUTO_REFRESH)."""

import functools

import streamlit as st

import config

DEFAULT_REFRESH_S = 2


def refresh_interval() -> int:
    """Seconds between view refreshes: the Settings value, at least 1."""
    try:
        return max(1, int(getattr(config, "AUTO_REFRESH", DEFAULT_REFRESH_S)))
    except (TypeError, ValueError):
        return DEFAULT_REFRESH_S


def live_fragment(func):
    """Like @st.fragment(run_every=N), with N read from config on every full rerun.

    A changed refresh rate in Settings takes effect after the next full rerun
    (saving Settings triggers one), without restarting the dashboard.
    """
    fragments = {}

    @functools.wraps(func)
    def render(*args, **kwargs):
        interval = refresh_interval()
        if interval not in fragments:
            fragments[interval] = st.fragment(run_every=interval)(func)
        return fragments[interval](*args, **kwargs)

    return render
