"""Börslarm: live index quotes, dated historical closes, Pushover notifications."""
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
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
SYMBOLS = {"OMXSPI": "^OMXSPI", "Fastigheter": "^SX35GI",
           "Large": "^OMXSLCGI", "Mid": "^OMXSMCGI", "Small": "^OMXSSCGI"}
WEIGHTS = {"Large": .30, "Mid": .50, "Small": .20}
THRESHOLDS = {"1d": {"OMXSPI": 1.4, "Fastigheter": 2.1, "Småbolag": 1.4},
              "2d": {"OMXSPI": 1.4, "Fastigheter": 2.1, "Småbolag": 1.4}}


def read_history():
    if not HISTORY.exists():
        return {}
    data = json.loads(HISTORY.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("close_history.json must contain a JSON object")
    return data


def save_history(history):
    # Save recent dates only; old entries are not needed for this alert.
    dates = sorted(history)
    history = {day: history[day] for day in dates[-45:]}
    HISTORY.write_text(json.dumps(history, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def fetch(session, label, today):
    ticker = SYMBOLS[label]
    response = session.get(URL + requests.utils.quote(ticker, safe=""),
                           params={"range": "1mo", "interval": "1d"},
                           headers=HEADERS, timeout=20)
    response.raise_for_status()
    chart = response.json()["chart"]
    if chart.get("error") or not chart.get("result"):
        raise ValueError(f"Yahoo error for {ticker}: {chart.get('error')}")
    result = chart["result"][0]
    meta = result["meta"]
    current = float(meta["regularMarketPrice"])
    if current <= 0:
        raise ValueError("Invalid current price")
    updated = meta.get("regularMarketTime")
    if updated is None:
        raise ValueError("Missing quote timestamp")
    quote_time = dt.datetime.fromtimestamp(int(updated), TZ)
    if quote_time.date() != today:
        raise ValueError(f"Stale quote: last update {quote_time.isoformat()}")
    tz = ZoneInfo(meta.get("exchangeTimezoneName") or "Europe/Stockholm")
    daily = {}
    times = result.get("timestamp") or []
    closes = result.get("indicators", {}).get("quote", [{}])[0].get("close") or []
    for stamp, close in zip(times, closes):
        if close is None or float(close) <= 0:
            continue
        day = dt.datetime.fromtimestamp(int(stamp), tz).date()
        if day < today:
            daily[day.isoformat()] = float(close)
    # The one-day baseline is available in Yahoo metadata even for symbols
    # whose chart endpoint returns no daily historical candles.
    prev = meta.get("previousClose")
    if prev is None:
        prev = meta.get("chartPreviousClose")
    try:
        prev = float(prev) if prev is not None else None
    except (ValueError, TypeError):
        prev = None
    if prev is not None and prev <= 0:
        prev = None
    return {"current": current, "updated": quote_time, "daily": daily,
            "previous_close": prev}


def get_reference_dates(history, label, today):
    # Dates from independently saved evening snapshots, not arbitrary intraday values.
    found = []
    for date_text in sorted(history, reverse=True):
        date = dt.date.fromisoformat(date_text)
        if date >= today:
            continue
        entry = history[date_text].get(label)
        if isinstance(entry, dict) and entry.get("source") == "evening_snapshot":
            value = entry.get("close")
            if isinstance(value, (int, float)) and value > 0:
                found.append((date_text, float(value)))
    return found


def reference_values(quote, history, label, today, required=2):
    """Only dated daily closes or saved after-close snapshots are trusted."""
    daily = dict(quote["daily"])
    for date_text, price in get_reference_dates(history, label, today):
        daily.setdefault(date_text, price)
    days = sorted(daily, reverse=True)
    if len(days) < required:
        raise ValueError(f"Only {len(days)} verified previous closes; need {required}")
    latest = dt.date.fromisoformat(days[0])
    # Calendar-gap guard covers ordinary weekends, but not every exchange holiday.
    if (today - latest).days > 4:
        raise ValueError(f"Latest close too old: {days[0]}")
    if required == 2 and (latest - dt.date.fromisoformat(days[1])).days > 4:
        raise ValueError(f"Gap between reference closes: {days[:2]}")
    return (daily[days[0]], daily[days[1]] if required == 2 else None, days[:required])


def get_window(now):
    if now.weekday() >= 5:
        return None
    minute = now.hour * 60 + now.minute
    if 9 * 60 + 5 <= minute <= 10 * 60 + 25:
        return "2d"
    if 10 * 60 + 45 <= minute <= 11 * 60 + 45:
        return "1d"
    if minute >= 18 * 60:
        return "evening"
    return None


def pushover(title, message):
    token, user = os.environ.get("PUSHOVER_TOKEN"), os.environ.get("PUSHOVER_USER")
    if not token or not user:
        raise RuntimeError("Missing PUSHOVER_USER or PUSHOVER_TOKEN GitHub secret")
    response = requests.post("https://api.pushover.net/1/messages.json",
                             data={"token": token, "user": user, "title": title,
                                   "message": message}, timeout=20)
    response.raise_for_status()
    answer = response.json()
    if answer.get("status") != 1:
        raise RuntimeError(f"Pushover rejected message: {answer.get('errors')}")
    print("Pushover accepted the message")


def main(args):
    now = dt.datetime.now(TZ)
    print(f"Swedish time: {now:%Y-%m-%d %H:%M:%S %Z}")
    if args.mode == "test_push":
        pushover("Börslarm test", f"Test från GitHub {now:%Y-%m-%d %H:%M}")
        return 0
    window = get_window(now) if args.mode == "live" else args.window
    if window is None:
        print("Outside allowed time window")
        return 0
    evening = window == "evening"
    mode = "2d" if evening else window
    history = read_history()
    labels = list(SYMBOLS) if not evening else ["Fastigheter", "Large", "Mid", "Small"]
    quotes, problems = {}, {}
    with requests.Session() as session:
        for label in labels:
            try:
                quotes[label] = fetch(session, label, now.date())
                q = quotes[label]
                print(f"{label}: current={q['current']:.4f}, previousClose={q['previous_close']}, updated={q['updated']:%H:%M:%S}, historical bars={len(q['daily'])}")
            except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as exc:
                problems[label] = str(exc)
                print(f"DATA ERROR {label}: {exc}")
            time.sleep(.2)
    # Only an actual evening scheduled run saves today's prices; not a manual diagnostic.
    # A closing snapshot is accepted only if quote timestamp is after 17:25 local time.
    if evening and args.mode == "live":
        day = now.date().isoformat()
        entry = history.setdefault(day, {})
        for label, quote in quotes.items():
            qt = quote["updated"]
            if qt.hour * 60 + qt.minute >= 17 * 60 + 25:
                entry[label] = {"close": quote["current"], "source": "evening_snapshot",
                                "quote_time": qt.isoformat()}
                print(f"SAVED evening close {label}: {quote['current']:.4f}")
            else:
                print(f"NOT SAVED {label}: quote timestamp {qt:%H:%M} too early")
        if entry:
            save_history(history)
    changes, details = {}, {}
    for label, quote in quotes.items():
        try:
            # Never use Yahoo meta previousClose as an unverified baseline.
            # OMXSPI has dated Yahoo bars; other symbols use saved evening snapshots.
            prev, prevprev, dates = reference_values(
                quote, history, label, now.date(),
                required=1 if mode == "1d" else 2)
            ref = prev if mode == "1d" else prevprev
            if mode == "1d" and quote["previous_close"] is not None:
                delta = 100 * (quote["previous_close"] / ref - 1)
                if abs(delta) > 0.15:
                    print(f"WARNING {label}: Yahoo previousClose differs from verified close by {delta:+.2f}% - ignored")
            changes[label] = 100 * (quote["current"] / ref - 1)
            details[label] = dates
            print(f"{label}: reference dates {dates}, return={changes[label]:+.2f}%")
        except ValueError as exc:
            problems[label] = str(exc)
            print(f"REFERENCE ERROR {label}: {exc}")
    returns = {}
    for label in ("OMXSPI", "Fastigheter"):
        if label in changes:
            returns[label] = changes[label]
    if all(label in changes for label in WEIGHTS):
        returns["Småbolag"] = sum(WEIGHTS[k] * changes[k] for k in WEIGHTS)
    limits = THRESHOLDS[mode]
    messages, triggers = [], []
    for label, threshold in limits.items():
        if evening and label == "OMXSPI":
            continue
        if label in returns:
            value = returns[label]
            hit = value > threshold
            if hit:
                triggers.append(label)
            messages.append(f"{'LARM' if hit else 'OK'} {label}: {value:+.2f}% (gräns {threshold:.2f}%)")
        else:
            messages.append(f"SAKNAS {label}: otillräckliga data")
    print("\n".join(messages))
    if problems:
        print("Problems:", problems)
    if args.mode == "diagnostic":
        print("Diagnostic only: no message, no saved history")
        return 0 if returns else 1
    if triggers:
        pushover(f"Börslarm {mode} {now:%H:%M}: {', '.join(triggers)}", "\n".join(messages))
    elif not returns:
        if evening and args.mode == "live":
            print("Evening snapshot run completed; no two-day return yet. History will still be committed.")
            return 0
        print("DATAFEL: Inga index kunde beräknas; see GitHub Actions log")
        return 1
    else:
        print("No alert")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["live", "diagnostic", "test_push"], default="live")
    parser.add_argument("--window", choices=["1d", "2d", "evening"], default="2d")
    try:
        sys.exit(main(parser.parse_args()))
    except Exception as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        sys.exit(1)
