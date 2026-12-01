#!/usr/bin/env python3
"""Read-only SPY Friday quote snapshot at 10:00 and 10:15 America/Chicago.

Uses data_engineer.fetch_options_data in this process only, then a Webull
sandbox snapshot of the same three contracts. Does not place orders, does
not edit the repo, and does not write the news or trade databases.
lastTradeDate is kept from the same Yahoo frame the bot path already
downloaded; the bot's returned JSON drops that column.
"""

from __future__ import annotations

import math
import os
import subprocess
import sys
import time
import traceback
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
ROOT = "/Users/markanthiny/hedgefund-production-app"
DAY = "2026-12-01"
SLOTS = ("10:00:00", "10:15:00")
GRACE_S = 60
LABEL = "com.hedgefund.quote-check-20261201"
PLIST = os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")
REPORT = os.path.join(ROOT, "logs", "quote_check_2026-12-01.txt")
LOG = (
    "/Users/markanthiny/.grok/long-running-background-tasks/"
    "spy_quote_freshness_20261201.log"
)
LOCK = (
    "/Users/markanthiny/.grok/long-running-background-tasks/"
    "spy_quote_freshness_20261201.lock"
)
WEBULL_PY = os.path.join(ROOT, ".venv-webull", "bin", "python")
SNAP_TOOL = os.path.join(ROOT, "tools", "webull_quote_snap.py")


def this_friday(day):
    return day + timedelta(days=(4 - day.weekday()) % 7)


def _missing(value):
    if value is None:
        return True
    try:
        if value != value:
            return True
    except Exception:
        return False
    return False


def cell(value):
    if _missing(value):
        return None
    if hasattr(value, "item") and not hasattr(value, "isoformat"):
        try:
            value = value.item()
        except Exception:
            pass
    if _missing(value):
        return None
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:
            pass
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, str):
        return value
    return str(value)


def nearest_row(rows, spot):
    """Minimum |strike - spot|. A tie keeps the lower strike."""
    best = None
    best_dist = None
    for row in rows:
        strike = float(row["strike"])
        dist = abs(strike - spot)
        if (
            best is None
            or dist < best_dist - 1e-9
            or (abs(dist - best_dist) <= 1e-9 and strike < float(best["strike"]))
        ):
            best = row
            best_dist = dist
    return best


def call_five_out(calls, atm_call):
    """Five listed call strikes above the chosen at-the-money call."""
    strikes = sorted({float(row["strike"]) for row in calls})
    atm = float(atm_call["strike"])
    idx = strikes.index(atm)
    if idx + 5 >= len(strikes):
        return None, strikes
    target = strikes[idx + 5]
    for row in calls:
        if abs(float(row["strike"]) - target) < 1e-9:
            return row, strikes
    return None, strikes


def liquidity_key(row):
    volume = row.get("_raw_volume")
    oi = row.get("_raw_openInterest")
    vol_n = float(volume) if isinstance(volume, (int, float)) and not _missing(volume) else -1.0
    oi_n = float(oi) if isinstance(oi, (int, float)) and not _missing(oi) else -1.0
    return (vol_n, oi_n)


def most_liquid(picked):
    """Highest raw volume, then highest raw open interest. All ties are returned."""
    ranked = sorted(picked, key=liquidity_key, reverse=True)
    top = liquidity_key(ranked[0])
    if top[0] < 0 and top[1] < 0:
        return []
    return [row for row in ranked if liquidity_key(row) == top]


def parse_when(text):
    if text is None or text == "":
        return None
    if isinstance(text, (int, float)):
        if text <= 0:
            return None
        seconds = text / 1000.0 if text > 1e12 else float(text)
        return datetime.fromtimestamp(seconds, tz=CT)
    raw = str(text).strip().replace("Z", "+00:00")
    if raw.endswith("+0000"):
        raw = raw[:-5] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(CT)


def floor_second(moment):
    return moment.astimezone(CT).replace(microsecond=0)


def lag_seconds(fetch_time, last_trade):
    if fetch_time is None or last_trade is None:
        return None
    if fetch_time.tzinfo is None or last_trade.tzinfo is None:
        return None
    return (fetch_time - last_trade.astimezone(fetch_time.tzinfo)).total_seconds()


def fmt_lag(seconds):
    if seconds is None:
        return ""
    sign = "-" if seconds < 0 else ""
    whole = int(abs(seconds))
    hours, rem = divmod(whole, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{sign}{whole} seconds ({sign}{hours:d}:{minutes:02d}:{secs:02d})"


def fmt_num(value, places=4):
    if _missing(value) or value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if math.isnan(number):
        return ""
    return f"{number:.{places}f}"


def fmt_int(value):
    if _missing(value) or value is None or isinstance(value, str):
        return "" if value is None or _missing(value) else str(value)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.4f}"


def wait_until(target):
    while True:
        now = datetime.now(CT)
        remain = (target - now).total_seconds()
        if remain <= 0:
            return now
        time.sleep(min(30.0, remain) if remain > 0.05 else remain)


def log(line):
    moment = datetime.now(CT).strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG, "a", encoding="utf-8") as handle:
        handle.write(f"{moment} {line}\n")
        handle.flush()


def append_report(text):
    with open(REPORT, "a", encoding="utf-8") as handle:
        handle.write(text)
        if not text.endswith("\n"):
            handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def slot_done(label):
    if not os.path.exists(REPORT):
        return False
    needle = f"SLOT {label}"
    with open(REPORT, encoding="utf-8") as handle:
        return needle in handle.read()


def install_readonly_hooks():
    os.chdir(ROOT)
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    import data_engineer
    import shadow_news
    import yfinance as yf

    chain_times = {}
    original = yf.Ticker.option_chain

    def timed_option_chain(self, date=None, *args, **kwargs):
        result = original(self, date, *args, **kwargs)
        key = "nearest" if date is None else str(date)[:10]
        chain_times[key] = floor_second(datetime.now(CT))
        return result

    yf.Ticker.option_chain = timed_option_chain

    raw_fields = (
        "contractSymbol",
        "lastTradeDate",
        "volume",
        "openInterest",
        "bid",
        "ask",
        "strike",
        "lastPrice",
    )

    def clean_option_frame(df):
        if df is None or getattr(df, "empty", True):
            return []
        present = [c for c in data_engineer._CHAIN_COLUMNS if c in df.columns]
        if not present:
            return []
        cleaned = df[present].fillna(0).to_dict(orient="records")
        for index, row in enumerate(cleaned):
            for field in raw_fields:
                if field in df.columns:
                    row["_raw_" + field] = cell(df.iloc[index][field])
            if "lastTradeDate" in df.columns:
                row["lastTradeDate"] = row.get("_raw_lastTradeDate")
        return cleaned

    data_engineer._clean_option_frame = clean_option_frame

    def no_health(**_kwargs):
        return None

    shadow_news.note_yahoo_health = no_health
    return data_engineer, chain_times


def build_table(payload, chain_times, entered, returned, friday):
    import json

    body = json.loads(payload)
    if body.get("error"):
        return f"error: {body.get('error')}\n", []
    spot = body.get("current_price")
    try:
        spot_f = float(spot)
    except (TypeError, ValueError):
        return f"current_price: {spot}\n", []
    chains = body.get("chains") or {}
    friday_key = friday.isoformat()
    chain = chains.get(friday_key)
    if chain is None:
        keys = ", ".join(sorted(chains))
        return f"friday {friday_key} not in payload. expiries: {keys}\n", []
    calls = list(chain.get("calls") or [])
    puts = list(chain.get("puts") or [])
    atm_call = nearest_row(calls, spot_f)
    atm_put = nearest_row(puts, spot_f)
    five, listed = (None, [])
    if atm_call is not None:
        five, listed = call_five_out(calls, atm_call)
    fetch_time = chain_times.get(friday_key) or floor_second(returned)
    rows = []
    if atm_call is not None:
        atm_call = dict(atm_call)
        atm_call["_role"] = "atm call"
        rows.append(atm_call)
    if atm_put is not None:
        atm_put = dict(atm_put)
        atm_put["_role"] = "atm put"
        rows.append(atm_put)
    if five is not None:
        five = dict(five)
        five["_role"] = "call 5 strikes out"
        rows.append(five)
    lines = []
    lines.append(f"fetch_options_data entered: {floor_second(entered).strftime('%Y-%m-%d %H:%M:%S')} CT")
    lines.append(f"fetch_options_data returned: {floor_second(returned).strftime('%Y-%m-%d %H:%M:%S')} CT")
    lines.append(f"friday chain returned: {fetch_time.strftime('%Y-%m-%d %H:%M:%S')} CT")
    lines.append(f"current_price: {spot_f:.2f}")
    lines.append(f"expiry: {friday_key}")
    lines.append(f"call strikes listed: {len(listed)}")
    if atm_call is not None and five is None:
        lines.append("call 5 strikes out: not enough listed strikes above the atm call")
    lines.append("")
    lines.append("| role | contract | strike | bid | ask | lastTradeDate | volume | openInterest | fetch_time_CT |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    fetch_text = fetch_time.strftime("%Y-%m-%d %H:%M:%S")
    for row in rows:
        lines.append(
            "| {role} | {contract} | {strike} | {bid} | {ask} | {ltd} | {vol} | {oi} | {fetch} |".format(
                role=row["_role"],
                contract=row.get("_raw_contractSymbol") or "",
                strike=fmt_num(row.get("_raw_strike"), 2),
                bid=fmt_num(row.get("_raw_bid")),
                ask=fmt_num(row.get("_raw_ask")),
                ltd=row.get("_raw_lastTradeDate") or "",
                vol=fmt_int(row.get("_raw_volume")),
                oi=fmt_int(row.get("_raw_openInterest")),
                fetch=fetch_text,
            )
        )
    lines.append("")
    winners = most_liquid(rows)
    if not winners:
        lines.append("most liquid: no volume and no open interest on the selected contracts")
    for row in winners:
        parsed = parse_when(row.get("_raw_lastTradeDate"))
        lag = lag_seconds(fetch_time, parsed)
        ltd_ct = ""
        if parsed is not None and parsed.tzinfo is not None:
            ltd_ct = parsed.astimezone(CT).strftime("%Y-%m-%d %H:%M:%S CT")
        elif parsed is not None:
            ltd_ct = "no timezone"
        lines.append(
            "most liquid: {role} {contract} strike {strike}".format(
                role=row["_role"],
                contract=row.get("_raw_contractSymbol") or "",
                strike=fmt_num(row.get("_raw_strike"), 2),
            )
        )
        lines.append(f"lastTradeDate_CT: {ltd_ct}")
        lines.append("lag = friday_chain_fetch_time - lastTradeDate")
        lines.append(f"lag: {fmt_lag(lag)}")
    lines.append("")
    lines.append(webull_block(rows, fetch_time))
    return "\n".join(lines) + "\n", rows


def webull_block(rows, fetch_time):
    """Webull bid/ask, quote_time, and delay_minutes for the same contracts."""
    symbols = []
    roles = []
    for row in rows:
        symbol = row.get("_raw_contractSymbol") or ""
        if not symbol:
            continue
        symbols.append(str(symbol))
        roles.append(row.get("_role") or "")
    header = [
        "webull snapshot (same contracts, sandbox, no orders)",
        "| role | contract | bid | ask | quote_time | delay_minutes | age_s |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    if not symbols:
        header.append("|  |  |  |  | no contract symbol on the Yahoo rows |  |  |")
        return "\n".join(header)
    if not os.path.isfile(WEBULL_PY) or not os.path.isfile(SNAP_TOOL):
        header.append("|  |  |  |  | webull snap tool missing |  |  |")
        return "\n".join(header)
    try:
        result = subprocess.run(
            [WEBULL_PY, SNAP_TOOL, *symbols],
            capture_output=True,
            text=True,
            timeout=45,
            cwd=ROOT,
        )
    except Exception as exc:
        header.append(f"|  |  |  |  | snap failed: {type(exc).__name__} |  |  |")
        return "\n".join(header)
    import json
    by_symbol = {}
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        by_symbol[str(item.get("symbol") or "")] = item
    if result.returncode != 0 and not by_symbol:
        err = (result.stderr or result.stdout or "").strip().replace("\n", " ")[:180]
        header.append(f"|  |  |  |  | snap exit {result.returncode} {err} |  |  |")
        return "\n".join(header)
    fetched = floor_second(datetime.now(CT))
    for role, symbol in zip(roles, symbols):
        item = by_symbol.get(symbol) or {}
        quote_time = item.get("quote_time")
        age = lag_seconds(fetched, parse_when(quote_time))
        age_text = "" if age is None else str(int(round(age)))
        header.append(
            "| {role} | {symbol} | {bid} | {ask} | {qt} | {delay} | {age} |".format(
                role=role,
                symbol=symbol,
                bid=fmt_num(item.get("bid")),
                ask=fmt_num(item.get("ask")),
                qt="" if quote_time is None else quote_time,
                delay="" if item.get("delay_minutes") is None else item.get("delay_minutes"),
                age=age_text,
            )
        )
    if result.returncode != 0:
        err = (result.stderr or "").strip().replace("\n", " ")[:180]
        header.append(f"snap exit {result.returncode} {err}")
    header.append(f"webull snapshot fetched: {fetched.strftime('%Y-%m-%d %H:%M:%S')} CT")
    header.append(f"yahoo friday chain: {fetch_time.strftime('%Y-%m-%d %H:%M:%S')} CT")
    return "\n".join(header)


def run_slot(label, friday):
    if slot_done(label):
        log(f"skip {label}; already in report")
        return
    target = datetime.strptime(f"{DAY} {label}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=CT)
    now = datetime.now(CT)
    if now < target:
        log(f"waiting for {label}")
        wait_until(target)
    late = (datetime.now(CT) - target).total_seconds()
    if late > GRACE_S:
        started = floor_second(datetime.now(CT)).strftime("%Y-%m-%d %H:%M:%S")
        append_report(
            f"SLOT {label}\n"
            f"not fetched; process time {started} CT is {int(late)} seconds after {label}\n\n"
        )
        log(f"skipped late {label} late_s={late:.1f}")
        return
    data_engineer, chain_times = install_readonly_hooks()
    entered = datetime.now(CT)
    log(f"call {label} late_s={late:.3f}")
    try:
        payload = data_engineer.fetch_options_data("SPY")
    except Exception:
        returned = datetime.now(CT)
        detail = traceback.format_exc()
        log(f"fetch failed {label}")
        append_report(
            f"SLOT {label}\n"
            f"fetch_options_data entered: {floor_second(entered).strftime('%Y-%m-%d %H:%M:%S')} CT\n"
            f"fetch_options_data returned: {floor_second(returned).strftime('%Y-%m-%d %H:%M:%S')} CT\n"
            f"exception:\n{detail}\n"
        )
        return
    returned = datetime.now(CT)
    table, _rows = build_table(payload, chain_times, entered, returned, friday)
    append_report(f"SLOT {label}\n{table}")
    log(f"wrote {label}")


def run():
    friday = this_friday(datetime.strptime(DAY, "%Y-%m-%d").date())
    if not os.path.exists(REPORT):
        append_report(
            "SPY quote freshness\n"
            "stamp: v91c6693\n"
            "path: data_engineer.fetch_options_data\n"
            "orders: none\n"
            f"friday: {friday.isoformat()}\n"
            "atm rule: minimum absolute distance from payload current_price; tie keeps the lower strike\n"
            "call 5 strikes out: five listed call strikes above that atm call\n"
            "most liquid: highest raw volume, then highest raw open interest\n"
            "bid, ask, lastTradeDate, volume, and open interest are the Yahoo frame values before zero-fill\n"
            "webull: sandbox option snapshot of those three contracts, no orders\n"
            "\n"
        )
    for label in SLOTS:
        try:
            run_slot(label, friday)
        except Exception:
            log("slot crashed")
            append_report(f"SLOT {label}\nexception:\n{traceback.format_exc()}\n")
    log("done")


def remove_job():
    """Unload and delete only this one-shot agent."""
    if "paperbot" in LABEL or "webull" in LABEL:
        raise RuntimeError(LABEL)
    try:
        os.remove(PLIST)
        log("removed plist")
    except FileNotFoundError:
        log("plist already absent")
    result = subprocess.run(
        ["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"],
        capture_output=True,
        text=True,
    )
    err = (result.stderr or "").strip().replace("\n", " ")
    log(f"bootout {LABEL} rc={result.returncode} {err[:180]}")


def acquire_lock():
    import fcntl
    fd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    return fd


def scheduled():
    fd = acquire_lock()
    if fd is None:
        log("another instance holds the lock; job left loaded")
        return
    try:
        today = datetime.now(CT).date().isoformat()
        if today != DAY:
            log(f"wrong day {today}; removing job without a fetch")
            remove_job()
            return
        if all(slot_done(label) for label in SLOTS):
            log("both slots already written; removing job")
            remove_job()
            return
        run()
        remove_job()
    finally:
        os.close(fd)


def self_test():
    friday = this_friday(datetime(2026, 12, 1).date())
    assert friday.isoformat() == "2026-12-04", friday
    calls = [
        {"strike": 680, "_raw_volume": 10, "_raw_openInterest": 1},
        {"strike": 681, "_raw_volume": 50, "_raw_openInterest": 1},
        {"strike": 682, "_raw_volume": 5, "_raw_openInterest": 9},
        {"strike": 683, "_raw_volume": 1, "_raw_openInterest": 1},
        {"strike": 684, "_raw_volume": 1, "_raw_openInterest": 1},
        {"strike": 685, "_raw_volume": 1, "_raw_openInterest": 1},
        {"strike": 686, "_raw_volume": 80, "_raw_openInterest": 2},
    ]
    puts = [
        {"strike": 680, "_raw_volume": 3, "_raw_openInterest": 1},
        {"strike": 681, "_raw_volume": 4, "_raw_openInterest": 1},
    ]
    atm = nearest_row(calls, 680.6)
    assert atm["strike"] == 681
    tied = nearest_row(
        [{"strike": 680}, {"strike": 682}],
        681,
    )
    assert tied["strike"] == 680
    five, _listed = call_five_out(calls, atm)
    assert five["strike"] == 686
    put = nearest_row(puts, 680.6)
    picked = [dict(atm, _role="atm call"), dict(put, _role="atm put"), dict(five, _role="call 5 strikes out")]
    winners = most_liquid(picked)
    assert len(winners) == 1 and winners[0]["strike"] == 686
    fetch = datetime(2026, 11, 30, 10, 0, 4, tzinfo=CT)
    trade = datetime(2026, 11, 30, 9, 59, 1, tzinfo=CT)
    assert lag_seconds(fetch, trade) == 63
    assert fmt_lag(63) == "63 seconds (0:01:03)"
    naive = datetime(2026, 11, 30, 9, 59, 1)
    assert lag_seconds(fetch, naive) is None
    assert parse_when("2026-11-30T15:00:01+00:00").tzinfo is not None
    assert REPORT.endswith("logs/quote_check_2026-12-01.txt")
    assert LABEL == "com.hedgefund.quote-check-20261201"
    assert "paperbot" not in LABEL and "webull" not in LABEL
    print("self-test ok")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    elif "--scheduled" in sys.argv:
        scheduled()
    else:
        print("not scheduled; refusing to fetch")
        raise SystemExit(2)
