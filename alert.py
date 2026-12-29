"""Börslarm: live index quotes, historical closes and Pushover alerts."""

import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import requests


TZ = ZoneInfo("Europe/Stockholm")

HISTORY = Path("close_history.json")

URL = "https://query1.finance.yahoo.com/v8/finance/chart/"

HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json",
}

SYMBOLS = {
    "OMXSPI": "^OMXSPI",
    "Fastigheter": "^SX35GI",
    "Large": "^OMXSLCGI",
    "Mid": "^OMXSMCGI",
    "Small": "^OMXSSCGI",
}

WEIGHTS = {
    "Large": 0.30,
    "Mid": 0.50,
    "Small": 0.20,
}

THRESHOLDS = {
    "1d": {
        "OMXSPI": 1.4,
        "Fastigheter": 1.6,
        "Småbolag": 1.4,
    },
    "2d": {
        "OMXSPI": 1.4,
        "Fastigheter": 1.6,
        "Småbolag": 1.4,
    },
}


# --------------------------------------------------
# HISTORY
# --------------------------------------------------

def read_history():

    if not HISTORY.exists():
        return {}

    data = json.loads(
        HISTORY.read_text(encoding="utf-8")
    )

    if not isinstance(data, dict):
        raise ValueError(
            "close_history.json must contain a JSON object"
        )

    return data


def save_history(history):

    dates = sorted(history)

    history = {
        day: history[day]
        for day in dates[-45:]
    }

    HISTORY.write_text(
        json.dumps(
            history,
            indent=2,
            ensure_ascii=False
        ) + "\n",
        encoding="utf-8",
    )


# --------------------------------------------------
# YAHOO FINANCE
# --------------------------------------------------

def fetch(session, label, today):

    ticker = SYMBOLS[label]

    response = session.get(
        URL + requests.utils.quote(ticker, safe=""),
        params={
            "range": "1mo",
            "interval": "1d",
        },
        headers=HEADERS,
        timeout=20,
    )

    response.raise_for_status()

    chart = response.json()["chart"]

    if chart.get("error") or not chart.get("result"):
        raise ValueError(
            f"Yahoo error for {ticker}: {chart.get('error')}"
        )

    result = chart["result"][0]

    meta = result["meta"]

    current = float(meta["regularMarketPrice"])

    if current <= 0:
        raise ValueError("Invalid current price")

    updated = meta.get("regularMarketTime")

    if updated is None:
        raise ValueError("Missing quote timestamp")

    quote_time = dt.datetime.fromtimestamp(
        int(updated),
        TZ
    )

    if quote_time.date() != today:
        raise ValueError(
            f"Stale quote: {quote_time.isoformat()}"
        )

    exchange_tz = ZoneInfo(
        meta.get("exchangeTimezoneName")
        or "Europe/Stockholm"
    )

    daily = {}

    times = result.get("timestamp") or []

    closes = (
        result.get("indicators", {})
        .get("quote", [{}])[0]
        .get("close")
        or []
    )

    for stamp, close in zip(times, 
