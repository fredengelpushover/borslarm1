"""Swedish index alerts: intraday vs previous and penultimate trading close."""
import argparse
import datetime as dt
import os
import sys
import time
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Europe/Stockholm")
BASE = "https://query1.finance.yahoo.com/v8/finance/chart/"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; MarketAlert/1.0)", "Accept": "application/json"}
TICKERS = {
    "OMXSPI": "^OMXSPI",
    "Fastigheter": "^SX35GI",
    "Large": "^OMXSLCGI",
    "Mid": "^OMXSMCGI",
    "Small": "^OMXSSCGI",
}
WEIGHTS = {"Large": 0.30, "Mid": 0.50, "Small": 0.20}
THRESHOLDS = {
    "1d": {"OMXSPI": 1.4, "Fastigheter": 2.1, "Småbolag": 1.4},
    "2d": {"OMXSPI": 1.4, "Fastigheter": 2.1, "Småbolag": 1.4},
}


def request_chart(session, ticker, today):
    """Read latest price and two prior COMPLETED daily bars, by dated timestamps."""
    response = session.get(BASE + requests.utils.quote(ticker, safe=""),
                           params={"range": "1mo", "interval": "1d"},
                           headers=HEADERS, timeout=20)
    response.raise_for_status()
    payload = response.json().get("chart", {})
    if payload.get("error") or not payload.get("result"):
        raise ValueError(f"Yahoo chart error: {payload.get('error')}")
    item = payload["result"][0]
    meta = item["meta"]
    current = float(meta["regularMarketPrice"])
    if current <= 0:
        raise ValueError("Invalid current price")
    # Reject quotes whose latest market update is not from today's Swedish date.
    updated = meta.get("regularMarketTime")
    if updated is None:
        raise ValueError("Missing regularMarketTime; quote freshness unknown")
    quote_date = dt.datetime.fromtimestamp(int(updated), TZ).date()
    if quote_date != today:
        raise ValueError(f"Stale quote dated {quote_date}, expected {today}")
    times = item.get("timestamp") or []
    closes = item["indicators"]["quote"][0]["close"]
    exchange_tz = ZoneInfo(meta.get("exchangeTimezoneName") or "Europe/Stockholm")
    dated = {}
    for ts, close in zip(times, closes):
        if close is None or float(close) <= 0:
            continue
        bar_date = dt.datetime.fromtimestamp(int(ts), exchange_tz).date()
        if bar_date < today:
            dated[bar_date] = float(close)
    dates = sorted(dated, reverse=True)
    if len(dates) < 2:
        raise ValueError(f"Only {len(dates)} prior daily closes available")
    if (today - dates[0]).days > 5 or (today - dates[1]).days > 7:
        raise ValueError(f"Historical closes stale: {dates[:2]}")
    return {"current": current, "prior": dated[dates[0]],
            "penultimate": dated[dates[1]], "dates": dates[:2],
            "updated": dt.datetime.fromtimestamp(int(updated), TZ)}


def select_mode(now):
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


def calculate(data, mode, evening=False):
    key = "prior" if mode == "1d" else "penultimate"
    changes, errors = {}, {}
    for label in ("OMXSPI", "Fastigheter"):
        if evening and label == "OMXSPI":
            continue  # Keep previous evening behavior: only property and small-cap.
        if label not in data:
            errors[label] = "no usable data"
        else:
            d = data[label]
            changes[label] = 100 * (d["current"] / d[key] - 1)
    if all(k in data for k in WEIGHTS):
        changes["Småbolag"] = sum(w * 100 * (data[k]["current"] / data[k][key] - 1)
                                    for k, w in WEIGHTS.items())
    else:
        errors["Småbolag"] = "missing one or more component indices"
    return changes, errors


def send_pushover(title, message):
    token, user = os.getenv("PUSHOVER_TOKEN"), os.getenv("PUSHOVER_USER")
    if not token or not user:
        raise RuntimeError("PUSHOVER_TOKEN/PUSHOVER_USER missing from GitHub Secrets")
    response = requests.post("https://api.pushover.net/1/messages.json",
                             data={"token": token, "user": user, "title": title,
                                   "message": message}, timeout=20)
    response.raise_for_status()
    result = response.json()
    if result.get("status") != 1:
        raise RuntimeError(f"Pushover rejected message: {result.get('errors', 'unknown')}")
    print("Pushover accepted notification")


def run(args):
    now = dt.datetime.now(TZ)
    print(f"Swedish time: {now:%Y-%m-%d %H:%M:%S %Z}")
    if args.mode == "test_push":
        send_pushover("Börslarm test", f"Test från GitHub Actions {now:%Y-%m-%d %H:%M} svensk tid")
        return 0
    window = select_mode(now) if args.mode == "live" else (args.window or "2d")
    if window is None:
        print("Outside allowed time window; no action")
        return 0
    evening = window == "evening"
    mode = "2d" if evening else window
    print(f"Window={window}; calculation={mode}; dry_run={args.mode == 'diagnostic'}")
    labels = ["Fastigheter", "Large", "Mid", "Small"] if evening else list(TICKERS)
    data, failures = {}, {}
    with requests.Session() as session:
        for label in labels:
            try:
                data[label] = request_chart(session, TICKERS[label], now.date())
                d = data[label]
                print(f"{label}: now={d['current']:.4f} prev={d['prior']:.4f} "
                      f"prevprev={d['penultimate']:.4f} dates={d['dates']} "
                      f"quote_updated={d['updated']:%H:%M:%S}")
            except (requests.RequestException, ValueError, KeyError, TypeError, IndexError) as exc:
                failures[label] = str(exc)
                print(f"DATA ERROR {label}: {exc}")
            time.sleep(0.2)
    changes, errors = calculate(data, mode, evening)
    thresholds = THRESHOLDS[mode]
    lines, triggers = [], []
    for label in thresholds:
        if evening and label == "OMXSPI":
            continue
        if label in changes:
            value = changes[label]
            hit = value > thresholds[label]
            if hit:
                triggers.append(label)
            lines.append(f"{'LARM' if hit else 'OK'} {label}: {value:+.2f}% (gräns {thresholds[label]:.2f}%)")
        else:
            lines.append(f"SAKNAS {label}: kan inte beräknas")
    print("\n".join(lines))
    if failures:
        print("Missing ticker details:", failures)
    if errors:
        print("Missing index details:", errors)
    if args.mode == "diagnostic":
        print("Diagnostic mode: no Pushover message sent")
        return 0 if changes else 1
    if triggers:
        send_pushover(f"Börslarm {mode} {now:%H:%M} | {', '.join(triggers)}",
                      "\n".join(lines))
    elif not changes:
        # Do not silently miss every index due to an upstream failure.
        send_pushover("Börslarm: DATAFEL", "Alla index saknar användbara data. Kontrollera GitHub Actions-loggen.")
        return 1
    else:
        print("No threshold exceeded; no alert")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["live", "diagnostic", "test_push"], default="live")
    parser.add_argument("--window", choices=["1d", "2d", "evening"],
                        help="Only for diagnostic mode; bypasses time window")
    args = parser.parse_args()
    try:
        sys.exit(run(args))
    except Exception as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        sys.exit(1)
