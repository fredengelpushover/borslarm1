"""Borslarm: Swedish index alerts using Yahoo Finance and Pushover."""
import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo
import requests

TZ = ZoneInfo('Europe/Stockholm')
HISTORY = Path('close_history.json')
URL = 'https://query1.finance.yahoo.com/v8/finance/chart/'
HEADERS = {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'}
SYMBOLS = {'OMXSPI': '^OMXSPI', 'Fastigheter': '^SX35GI', 'Large': '^OMXSLCGI', 'Mid': '^OMXSMCGI', 'Small': '^OMXSSCGI'}
WEIGHTS = {'Large': 0.30, 'Mid': 0.50, 'Small': 0.20}
THRESHOLDS = {'1d': {'OMXSPI': 1.4, 'Fastigheter': 1.6, 'Småbolag': 1.4}, '2d': {'OMXSPI': 1.4, 'Fastigheter': 1.6, 'Småbolag': 1.4}}


def read_history():
    if not HISTORY.exists():
        return {}
    data = json.loads(HISTORY.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError('Invalid close_history.json')
    return data


def save_history(history):
    dates = sorted(history)
    trimmed = {day: history[day] for day in dates[-45:]}
    HISTORY.write_text(json.dumps(trimmed, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')


def fetch(session, label, today):
    ticker = SYMBOLS[label]
    response = session.get(URL + requests.utils.quote(ticker, safe=''), params={'range': '1mo', 'interval': '1d'}, headers=HEADERS, timeout=20)
    response.raise_for_status()
    chart = response.json()['chart']
    if chart.get('error') or not chart.get('result'):
        raise ValueError(f"Yahoo error: {chart.get('error')}")
    result = chart['result'][0]
    meta = result['meta']
    current = float(meta['regularMarketPrice'])
    if current <= 0:
        raise ValueError('Invalid current price')
    updated = meta.get('regularMarketTime')
    if updated is None:
        raise ValueError('Missing quote timestamp')
    quote_time = dt.datetime.fromtimestamp(int(updated), TZ)
    if quote_time.date() != today:
        raise ValueError(f'Stale quote: {quote_time.isoformat()}')
    exchange_tz = ZoneInfo(meta.get('exchangeTimezoneName') or 'Europe/Stockholm')
    daily = {}
    times = result.get('timestamp') or []
    indicators = result.get('indicators', {})
    quote_list = indicators.get('quote') or [{}]
    closes = quote_list[0].get('close') or []
    for stamp, close in zip(times, closes):
        if close is None:
            continue
        close = float(close)
        if close <= 0:
            continue
        day = dt.datetime.fromtimestamp(int(stamp), exchange_tz).date()
        if day < today:
            daily[day.isoformat()] = close
    previous = meta.get('previousClose')
    if previous is None:
        previous = meta.get('chartPreviousClose')
    try:
        previous = float(previous) if previous is not None else None
    except (ValueError, TypeError):
        previous = None
    if previous is not None and previous <= 0:
        previous = None
    return {'current': current, 'updated': quote_time, 'daily': daily, 'previous_close': previous}


def saved_closes(history, label, today):
    found = {}
    for date_text in sorted(history, reverse=True):
        try:
            date = dt.date.fromisoformat(date_text)
        except ValueError:
            continue
        if date >= today:
            continue
        day_entry = history[date_text]
        if not isinstance(day_entry, dict):
            continue
        entry = day_entry.get(label)
        if not isinstance(entry, dict) or entry.get('source') != 'evening_snapshot':
            continue
        value = entry.get('close')
        if isinstance(value, (int, float)) and value > 0:
            found[date_text] = float(value)
    return found


def reference_values(quote, history, label, today, mode):
    daily = dict(quote['daily'])
    for date_text, price in saved_closes(history, label, today).items():
        daily.setdefault(date_text, price)
    days = sorted(daily, reverse=True)
    previous = quote['previous_close']
    if mode == '1d':
        if days:
            latest = dt.date.fromisoformat(days[0])
            if (today - latest).days <= 4:
                reference = daily[days[0]]
                if previous is not None:
                    difference = 100 * (previous / reference - 1)
                    if abs(difference) > 0.15:
                        print(f'WARNING {label}: Yahoo previousClose differs by {difference:+.2f}%; verified close used')
                return reference, [days[0]], 'verified'
        if previous is not None:
            print(f'WARNING {label}: using unverified Yahoo previousClose')
            return previous, [], 'Yahoo previousClose (unverified)'
        raise ValueError('No usable previous close')
    # Two-day return is today's move plus the previous trading day's move.
    # Require a close for the immediately preceding trading session; never
    # silently shift the window back when that close is missing.
    previous_day = today - dt.timedelta(days=1)
    while previous_day.weekday() >= 5:
        previous_day -= dt.timedelta(days=1)
    previous_text = previous_day.isoformat()
    if previous_text not in daily:
        raise ValueError(f'Missing previous trading close: {previous_text}')
    earlier = [day for day in days if day < previous_text]
    if not earlier:
        raise ValueError('Missing close before previous trading day')
    # Holidays may create gaps, but never accept an arbitrarily old close.
    baseline_day = earlier[0]
    if (previous_day - dt.date.fromisoformat(baseline_day)).days > 6:
        raise ValueError(f'Baseline close too old: {baseline_day}')
    return daily[baseline_day], [previous_text, baseline_day], 'verified'


def get_window(now):
    if now.weekday() >= 5:
        return None
    minute = now.hour * 60 + now.minute
    if 9 * 60 + 25 <= minute <= 10 * 60:
        return '2d'
    if 11 * 60 + 5 <= minute <= 11 * 60 + 40:
        return '1d'
    if minute >= 18 * 60:
        return 'evening'
    return None


def pushover(title, message):
    token = os.environ.get('PUSHOVER_TOKEN')
    user = os.environ.get('PUSHOVER_USER')
    if not token or not user:
        raise RuntimeError('Missing Pushover GitHub secrets')
    response = requests.post('https://api.pushover.net/1/messages.json', data={'token': token, 'user': user, 'title': title, 'message': message}, timeout=20)
    response.raise_for_status()
    answer = response.json()
    if answer.get('status') != 1:
        raise RuntimeError(f"Pushover error: {answer.get('errors')}")
    print('Pushover accepted the message')


def main(args):
    now = dt.datetime.now(TZ)
    print(f'Swedish time: {now:%Y-%m-%d %H:%M:%S %Z}')
    if args.mode == 'test_push':
        pushover('Börslarm test', f'Test från GitHub {now:%Y-%m-%d %H:%M}')
        return 0
    window = get_window(now) if args.mode == 'live' else args.window
    if window is None:
        print('Outside allowed time window')
        return 0
    evening = window == 'evening'
    mode = '2d' if evening else window
    print(f'Window={window}; calculation={mode}')
    history = read_history()
    labels = ['Fastigheter', 'Large', 'Mid', 'Small'] if evening else list(SYMBOLS)
    quotes, problems = {}, {}
    with requests.Session() as session:
        for label in labels:
            try:
                quote = fetch(session, label, now.date())
                quotes[label] = quote
                print(f"{label}: current={quote['current']:.4f}, previousClose={quote['previous_close']}, updated={quote['updated']:%H:%M:%S}, historical bars={len(quote['daily'])}")
            except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as exc:
                problems[label] = str(exc)
                print(f'DATA ERROR {label}: {exc}')
            time.sleep(0.2)
    if evening and args.mode == 'live':
        day = now.date().isoformat()
        entry = history.setdefault(day, {})
        for label, quote in quotes.items():
            qt = quote['updated']
            if qt.hour * 60 + qt.minute >= 17 * 60 + 25:
                entry[label] = {'close': quote['current'], 'source': 'evening_snapshot', 'quote_time': qt.isoformat()}
                print(f"SAVED evening close {label}: {quote['current']:.4f}")
            else:
                print(f'NOT SAVED {label}: quote timestamp too early')
        if entry:
            save_history(history)
    changes = {}
    for label, quote in quotes.items():
        try:
            reference, dates, source = reference_values(quote, history, label, now.date(), mode)
            change = 100 * (quote['current'] / reference - 1)
            changes[label] = change
            print(f'{label}: reference dates={dates}, source={source}, return={change:+.2f}%')
        except ValueError as exc:
            problems[label] = str(exc)
            print(f'REFERENCE ERROR {label}: {exc}')
    returns = {label: changes[label] for label in ('OMXSPI', 'Fastigheter') if label in changes}
    if all(label in changes for label in WEIGHTS):
        returns['Småbolag'] = sum(WEIGHTS[label] * changes[label] for label in WEIGHTS)
    messages, triggers = [], []
    for label, threshold in THRESHOLDS[mode].items():
        if evening and label == 'OMXSPI':
            continue
        if label in returns:
            value = returns[label]
            hit = value > threshold
            if hit:
                triggers.append(label)
            messages.append(f"{'LARM' if hit else 'OK'} {label}: {value:+.2f}% (gräns {threshold:.2f}%)")
        else:
            messages.append(f'SAKNAS {label}: otillräckliga data')
    print('\n'.join(messages))
    if problems:
        print('Problems:', problems)
    if args.mode == 'diagnostic':
        print('Diagnostic only: no message, no saved history')
        return 0 if returns else 1
    if triggers:
        pushover(f"Börslarm {mode} {now:%H:%M}: {', '.join(triggers)}", '\n'.join(messages))
    elif not returns:
        if evening and args.mode == 'live':
            print('Evening snapshot completed')
            return 0
        print('DATAFEL: No usable index returns')
        return 1
    else:
        print('No alert')
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--mode', choices=['live', 'diagnostic', 'test_push'], default='live')
    parser.add_argument('--window', choices=['1d', '2d', 'evening'], default='2d')
    args = parser.parse_args()
    try:
        sys.exit(main(args))
    except Exception as exc:
        print(f'FATAL: {exc}', file=sys.stderr)
        sys.exit(1)
