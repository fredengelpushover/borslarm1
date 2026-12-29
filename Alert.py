"""Swedish stock index alerts via Yahoo Finance and Pushover."""

import argparse
import datetime as dt
import os
import sys
import time
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Europe/Stockholm")
BASE = "https://query1.finance.yahoo.com/v8/finance/chart/"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; MarketAlert/1.0)",
    "Accept": "application/json",
}

TICKERS = {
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
        "Fastigheter": 2.1,
        "Småbolag": 1.4,
    },
    "2d": {
        "OMXSPI": 1.4,
        "Fastigheter": 2.1,
        "Småbolag": 1.4,
    },
}


def request_chart(session, ticker, today):
    response = session.get(
        BASE + requests.utils.quote(ticker, safe=""),
        params={"range": "1mo", "interval": "1d"},
        headers=HEADERS,
        timeout=20,
    )
    response.raise_for_status()

    payload = response.json().get("chart", {})

    if payload.get("error") or not payload.get("result"):
        raise ValueError(f"Yahoo chart error: {payload.get('error')}")

    item = payload["result"][0]
    meta = item["meta"]

    current = float(meta["regularMarketPrice"])

    if current <= 0:
        raise ValueError("Invalid current price")

    updated = meta.get("regularMarketTime")

    if updated is None:
        raise ValueError("Missing quote timestamp")

    updated_dt = dt.datetime.fromtimestamp(int(updated), TZ)

    if updated_dt.date() != today:
        raise ValueError(
            f"Stale quote: {updated_dt.date()}, expected {today}"
        )

    # Read historical daily closing prices.
    times = item.get("timestamp") or []
    closes = (
        item.get("indicators", {})
        .get("quote", [{}])[0]
        .get("close", [])
    )

    exchange_tz = ZoneInfo(
        meta.get("exchangeTimezoneName") or "Europe/Stockholm"
    )

    dated = {}

    for timestamp, close in zip(times, closes):
        if close is None:
            continue

        close = float(close)

        if close <= 0:
            continue

        bar_date = dt.datetime.fromtimestamp(
            int(timestamp), exchange_tz
        ).date()

        if bar_date < today:
            dated[bar_date] = close

    dates = sorted(dated, reverse=True)

    # Yahoo's previousClose is a fallback for 1d only.
    yahoo_previous = meta.get("chartPreviousClose")

    if yahoo_previous is None:
        yahoo_previous = meta.get("previousClose")

    if yahoo_previous is not None:
        yahoo_previous = float(yahoo_previous)
        if yahoo_previous <= 0:
            yahoo_previous = None

    historical_previous = None
    historical_penultimate = None

    if dates:
        historical_previous = dated[dates[0]]

    if len(dates) >= 2:
        historical_penultimate = dated[dates[1]]

    return {
        "current": current,
        "historical_previous": historical_previous,
        "historical_penultimate": historical_penultimate,
        "yahoo_previous": yahoo_previous,
        "dates": dates[:2],
        "updated": updated_dt,
    }


def select_mode(now):
    if now.weekday() >= 5:
        return None

    minute = now.hour * 60 + now.minute

    # Allow small GitHub scheduling delays.
    if 9 * 60 + 25 <= minute <= 10 * 60:
        return "2d"

    if 11 * 60 + 5 <= minute <= 11 * 60 + 40:
        return "1d"

    if minute >= 18 * 60:
        return "evening"

    return None


def get_reference(data, mode, today):
    dates = data["dates"]

    if mode == "1d":
        # Prefer a recent historical daily close.
        if dates and (today - dates[0]).days <= 4:
            return data["historical_previous"], "historical"

        # Fallback when Yahoo provides no usable daily history.
        if data["yahoo_previous"] is not None:
            return data["yahoo_previous"], "Yahoo previousClose (unverified)"

        raise ValueError("No previous close available")

    # Two-day returns require two dated historical closes.
    if len(dates) < 2:
        raise ValueError("Two historical closes unavailable")

    if (today - dates[0]).days > 4:
        raise ValueError("Latest historical close too old")

    if (today - dates[1]).days > 7:
        raise ValueError("Penultimate historical close too old")

    return data["historical_penultimate"], "historical"


def calculate(data, mode, today, evening=False):
    changes = {}
    errors = {}

    component_returns = {}

    for label in data:
        try:
            reference, source = get_reference(data[label], mode, today)

            value = 100 * (data[label]["current"] / reference - 1)

            print(
                f"{label}: {mode} return={value:+.2f}%, "
                f"reference={reference:.4f}, source={source}"
            )

            if label in ("OMXSPI", "Fastigheter"):
                if not (evening and label == "OMXSPI"):
                    changes[label] = value

            if label in WEIGHTS:
                component_returns[label] = value

        except (ValueError, TypeError, ZeroDivisionError) as exc:
            errors[label] = str(exc)
            print(f"REFERENCE ERROR {label}: {exc}")

    if all(label in component_returns for label in WEIGHTS):
        changes["Småbolag"] = sum(
            WEIGHTS[label] * component_returns[label]
            for label in WEIGHTS
        )
    else:
        errors["Småbolag"] = "Missing component returns"

    return changes, errors


def send_pushover(title, message):
    token = os.getenv("PUSHOVER_TOKEN")
    user = os.getenv("PUSHOVER_USER")

    if not token or not user:
        raise RuntimeError("Pushover secrets missing")

    response = requests.post(
        "https://api.pushover.net/1/messages.json",
        data={
            "token": token,
            "user": user,
            "title": title,
            "message": message,
        },
        timeout=20,
    )

    response.raise_for_status()

    result = response.json()

    if result.get("status") != 1:
        raise RuntimeError(
            f"Pushover rejected message: {result.get('errors')}"
        )

    print("Pushover accepted notification")


def run(args):
    now = dt.datetime.now(TZ)

    print(f"Swedish time: {now:%Y-%m-%d %H:%M:%S %Z}")

    if args.mode == "test_push":
        send_pushover(
            "Börslarm test",
            f"Test från GitHub Actions {now:%Y-%m-%d %H:%M}"
        )
        return 0

    window = (
        select_mode(now)
        if args.mode == "live"
        else (args.window or "2d")
    )

    if window is None:
        print("Outside allowed time window; no action")
        return 0

    evening = window == "evening"
    mode = "2d" if evening else window

    print(f"Window={window}; calculation={mode}")

    labels = (
        ["Fastigheter", "Large", "Mid", "Small"]
        if evening
        else list(TICKERS)
    )

    data = {}
    failures = {}

    with requests.Session() as session:
        for label in labels:
            try:
                data[label] = request_chart(
                    session, TICKERS[label], now.date()
                )

                d = data[label]

                print(
                    f"{label}: current={d['current']:.4f}, "
                    f"Yahoo previousClose={d['yahoo_previous']}, "
                    f"historical dates={d['dates']}, "
                    f"updated={d['updated']:%H:%M:%S}"
         
