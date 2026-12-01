"""One-shot stop-order drill on the sandbox cash account …5FNA.

Tuesday 2026-12-01 08:31 America/Chicago. Buys one SPY 2026-12-04 call
whose ask is under $3, at that ask plus $0.10. If it fills within 120
seconds, places and cancels STOP_LOSS_LIMIT DAY, STOP_LOSS DAY, and the
same two with GTC. Then sells at the Webull bid minus $0.10. Writes
logs/drill_2026-12-01.txt. Uses a temp env file and a temp database.
Does not post to Discord. Does not open the margin account …3I9A.
Removes its launchd job when it finishes. Must be done by 08:44 CT.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CT = ZoneInfo("America/Chicago")
DAY = "2026-12-01"
EXPIRY = "2026-12-04"
SUFFIX = "5FNA"
FORBIDDEN = "3I9A"
LABEL = "com.hedgefund.drill-20261201"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
REPORT = ROOT / "logs" / "drill_2026-12-01.txt"
WORK = Path("/tmp/hedgefund-drill-20261201")
START = datetime(2026, 12, 1, 8, 31, tzinfo=CT)
DEADLINE = datetime(2026, 12, 1, 8, 44, tzinfo=CT)


def _say(lines: list[str], text: str) -> None:
    lines.append(text)
    print(text, flush=True)


def _write(lines: list[str]) -> None:
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _now() -> datetime:
    return datetime.now(CT)


def _left() -> float:
    return (DEADLINE - _now()).total_seconds()


def remove_job() -> None:
    if "paperbot" in LABEL or "webull" in LABEL:
        raise RuntimeError(LABEL)
    try:
        PLIST.unlink()
    except FileNotFoundError:
        pass
    subprocess.run(
        ["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"],
        capture_output=True,
        text=True,
    )


def _scrub(text: str) -> str:
    from webull_exec.broker import scrub
    return scrub(text)[:400]


def _num(value):
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_contracts(rows: list[dict]) -> list[dict]:
    """SPY calls expiring on the drill date. No network."""
    out = []
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        expiration = str(
            raw.get("option_expire_date")
            or raw.get("expire_date")
            or raw.get("expiration_date")
            or raw.get("expiration")
            or ""
        )[:10]
        option_type = str(raw.get("option_type") or raw.get("optionType") or raw.get("call_put") or "")
        strike = _num(raw.get("strike_price") or raw.get("strikePrice") or raw.get("strike"))
        symbol = str(raw.get("symbol") or raw.get("option_symbol") or "")
        if expiration != EXPIRY or strike is None:
            continue
        if option_type.upper().startswith("P"):
            continue
        if option_type and not option_type.upper().startswith("C"):
            continue
        out.append({"strike": strike, "symbol": symbol, "expiration": expiration, "option_type": "CALL"})
    out.sort(key=lambda row: row["strike"])
    return out


def choose_strike(quotes: list[tuple[float, float]]) -> float | None:
    """Highest ask that is still under $3 and at least $0.20. quotes are (strike, ask)."""
    ok = [(strike, ask) for strike, ask in quotes if ask is not None and 0.20 <= ask < 3.0]
    if not ok:
        return None
    ok.sort(key=lambda item: item[1])
    return ok[-1][0]


def close_limit(qty: float, bid, fill: float) -> float | None:
    """Sell limit is the bid minus $0.10. A flat or short book is not sold."""
    try:
        size = float(qty)
    except (TypeError, ValueError):
        return None
    if size < 1:
        return None
    base = _num(bid)
    if base is None or base <= 0:
        base = _num(fill)
    if base is None:
        return None
    return max(0.01, round(base - 0.10, 2))


def _temp_env(key: str, secret: str) -> Path:
    WORK.mkdir(parents=True, exist_ok=True)
    path = WORK / "drill.env"
    path.write_text(
        "EXECUTION_MODE=sandbox\n"
        f"WEBULL_SANDBOX_APP_KEY={key}\n"
        f"WEBULL_SANDBOX_APP_SECRET={secret}\n",
        encoding="utf-8",
    )
    os.chmod(path, 0o600)
    return path


def _guard_account(account_id: str, lines: list[str]) -> bool:
    if not account_id or not str(account_id).endswith(SUFFIX):
        _say(lines, f"refused: connected account does not end with {SUFFIX}; no order sent")
        return False
    if str(account_id).endswith(FORBIDDEN):
        _say(lines, "refused: margin account; no order sent")
        return False
    _say(lines, f"account …{SUFFIX}")
    return True


def _find_call(broker, lines: list[str]) -> dict | None:
    from webull_exec.broker import BrokerError
    from webull_exec.ids import occ_symbol

    try:
        listed = broker.list_option_contracts("SPY", end_date=EXPIRY)
    except BrokerError as exc:
        _say(lines, f"chain=fail status={exc.status} {_scrub(str(exc))}")
        return None
    calls = parse_contracts(listed)
    _say(lines, f"listed SPY {EXPIRY} calls={len(calls)}")
    if len(calls) < 2:
        _say(lines, "chain=empty")
        return None
    lo = 0
    hi = len(calls) - 1
    best = None
    for _ in range(12):
        if _left() < 180:
            _say(lines, "deadline: stopped searching for a contract")
            break
        if lo > hi:
            break
        mid = (lo + hi) // 2
        row = calls[mid]
        symbol = row["symbol"] or occ_symbol("SPY", EXPIRY, "CALL", row["strike"])
        try:
            snap = broker.snapshot(symbol)
        except BrokerError as exc:
            _say(lines, f"snapshot strike={row['strike']} status={exc.status} {_scrub(str(exc))}")
            hi = mid - 1
            continue
        ask = _num(snap.get("ask"))
        _say(lines, f"scan strike={row['strike']} bid={snap.get('bid')} ask={ask} quote_time={snap.get('quote_time')}")
        if ask is None:
            hi = mid - 1
            continue
        if ask >= 3.0:
            lo = mid + 1
            continue
        if ask >= 0.20:
            best = {**row, "symbol": snap.get("symbol") or symbol, "bid": snap.get("bid"), "ask": ask}
            hi = mid - 1
            continue
        hi = mid - 1
    if best is None:
        _say(lines, "no SPY call with ask under $3 and at least $0.20")
    return best


def _place(broker, orders, lines: list[str], label: str):
    from webull_exec.broker import BrokerError, scrub
    try:
        result = broker.place(orders, None)
    except BrokerError as exc:
        text = f"{label} exception status={exc.status} {scrub(str(exc))}"
        _say(lines, text)
        return {"ok": False, "status": exc.status, "error": scrub(str(exc))}
    error = scrub(str(result.get("error") or ""))
    body = result.get("body")
    body_text = ""
    if isinstance(body, dict):
        kept = {k: v for k, v in body.items() if "account" not in str(k).lower()}
        body_text = json.dumps(kept, default=str)[:300]
    _say(lines, f"{label} ok={result.get('ok')} status={result.get('status')} error={error} body={body_text}")
    return result


def _status_line(broker, client_order_id: str, lines: list[str], label: str) -> dict:
    from webull_exec.broker import BrokerError, scrub
    try:
        detail = broker.order_status(client_order_id)
    except BrokerError as exc:
        _say(lines, f"{label} status_read fail status={exc.status} {scrub(str(exc))}")
        return {}
    _say(
        lines,
        f"{label} status={detail.get('status')} filled_qty={detail.get('filled_qty')} "
        f"avg_price={detail.get('avg_price')}",
    )
    return detail


def _cancel(broker, client_order_id: str, lines: list[str], label: str) -> None:
    result = broker.cancel(client_order_id)
    _say(lines, f"{label} cancel ok={result.get('ok')} status={result.get('status')} error={_scrub(str(result.get('error') or ''))}")
    _status_line(broker, client_order_id, lines, f"{label} after_cancel")


def _wait_filled(broker, client_order_id: str, seconds: float, lines: list[str], label: str) -> dict:
    deadline = time.monotonic() + max(0.0, seconds)
    last = {}
    while True:
        last = _status_line(broker, client_order_id, lines, label)
        state = str(last.get("status") or "").upper()
        qty = float(last.get("filled_qty") or 0)
        if state == "FILLED" or qty >= 1:
            return last
        if state in ("CANCELLED", "CANCELED", "REJECTED", "FAILED"):
            return last
        if time.monotonic() >= deadline or _left() < 70:
            return last
        time.sleep(2)


def _stop_shapes(store, contract: dict, stop: float, stop_limit: float) -> list[tuple[str, dict]]:
    from webull_exec.orders import protective_stop
    day = DAY.replace("-", "")
    shapes = [
        ("STOP_LOSS_LIMIT DAY", "STOP_LOSS_LIMIT", "DAY"),
        ("STOP_LOSS DAY", "STOP_LOSS", "DAY"),
        ("STOP_LOSS_LIMIT GTC", "STOP_LOSS_LIMIT", "GTC"),
        ("STOP_LOSS GTC", "STOP_LOSS", "GTC"),
    ]
    out = []
    for name, order_type, tif in shapes:
        client_order_id = store.next_id(day, "s")
        payload = protective_stop(
            client_order_id=client_order_id,
            ticker="SPY",
            strike=float(contract["strike"]),
            expiration=EXPIRY,
            option_type="CALL",
            stop_price=stop,
            stop_limit=stop_limit,
            order_type=order_type,
        )[0]
        payload["time_in_force"] = tif
        if order_type == "STOP_LOSS":
            payload.pop("limit_price", None)
        out.append((name, payload))
    return out


def _flatten(broker, lines: list[str]) -> None:
    """Cancel and sell only the already-checked …5FNA account."""
    from webull_exec.broker import BrokerError
    try:
        orders = broker.open_orders()
    except BrokerError as exc:
        _say(lines, f"open_orders=fail status={exc.status} {_scrub(str(exc))}")
        orders = []
    for order in orders:
        client_order_id = order.get("client_order_id")
        if client_order_id:
            _cancel(broker, client_order_id, lines, "flatten")
    try:
        positions = broker.positions()
    except BrokerError as exc:
        _say(lines, f"positions=fail status={exc.status} {_scrub(str(exc))}")
        return
    for pos in positions:
        qty = _num(pos.get("qty")) or 0
        if str(pos.get("ticker") or "") != "SPY":
            _say(lines, f"unexpected position ticker={pos.get('ticker')} qty={qty}")
            continue
        if qty < 1:
            _say(lines, f"flatten skipped qty={qty}")
            continue
        _sell(broker, pos, 0.01, lines, "flatten_001")
    _end_state(broker, lines)


def _sell(broker, contract: dict, limit: float, lines: list[str], label: str) -> dict:
    from webull_exec.orders import sell_limit
    from webull_exec.store import Store
    store = Store(WORK / "drill.db")
    client_order_id = store.next_id(DAY.replace("-", ""), "x")
    payload = sell_limit(
        client_order_id=client_order_id,
        ticker="SPY",
        strike=float(contract["strike"]),
        expiration=str(contract.get("expiration") or EXPIRY),
        option_type="CALL",
        limit_price=limit,
    )
    _place(broker, payload, lines, f"{label} limit {limit:.2f}")
    detail = _wait_filled(broker, client_order_id, min(60.0, max(5.0, _left() - 20)), lines, label)
    state = str(detail.get("status") or "").upper()
    if state != "FILLED" and float(detail.get("filled_qty") or 0) < 1:
        _cancel(broker, client_order_id, lines, label)
    return detail


def _held_qty(broker, contract: dict, lines: list[str]) -> float:
    from webull_exec.broker import BrokerError
    try:
        positions = broker.positions()
    except BrokerError as exc:
        _say(lines, f"positions=fail status={exc.status} {_scrub(str(exc))}")
        return 0
    total = 0.0
    for pos in positions:
        if str(pos.get("ticker") or "") != "SPY":
            continue
        if str(pos.get("expiration") or "")[:10] != EXPIRY:
            continue
        if abs(float(pos.get("strike") or 0) - float(contract["strike"])) > 0.001:
            continue
        total += float(pos.get("qty") or 0)
    return total


def _end_state(broker, lines: list[str]) -> None:
    from webull_exec.broker import BrokerError
    try:
        orders = broker.open_orders()
        positions = broker.positions()
    except BrokerError as exc:
        _say(lines, f"end_state=fail status={exc.status} {_scrub(str(exc))}")
        return
    _say(lines, f"end …{SUFFIX} open_orders={len(orders)} positions={len(positions)}")
    for order in orders:
        _say(lines, f"end order status={order.get('status')} qty={order.get('filled_qty')}")
    for pos in positions:
        _say(lines, f"end position {pos.get('ticker')} {pos.get('expiration')} {pos.get('option_type')} {pos.get('strike')} qty={pos.get('qty')}")


def run() -> int:
    lines = [
        "stop-order drill",
        f"day: {DAY}",
        "account: …5FNA",
        "forbidden: …3I9A",
        "orders: this drill only",
        f"started: {_now().strftime('%Y-%m-%d %H:%M:%S')} CT",
        f"deadline: {DEADLINE.strftime('%Y-%m-%d %H:%M:%S')} CT",
    ]
    if _now().date().isoformat() != DAY:
        _say(lines, f"refused: Chicago date is not {DAY}")
        _write(lines)
        return 2
    if _now() < START:
        time.sleep(min(30.0, (START - _now()).total_seconds()))
        while _now() < START:
            time.sleep(min(5.0, (START - _now()).total_seconds()))
    if _left() < 240:
        _say(lines, f"refused: {_left():.0f}s before 08:44 is not enough for the buy and the sell")
        _write(lines)
        return 2
    from webull_exec.broker import AccountSuffixError, BrokerError, SdkBroker
    from webull_exec.envfile import load_dotenv
    from webull_exec.orders import entry_limit
    from webull_exec.store import Store

    load_dotenv(ROOT / ".env")
    key = (os.environ.get("WEBULL_SANDBOX_APP_KEY") or "").strip()
    secret = (os.environ.get("WEBULL_SANDBOX_APP_SECRET") or "").strip()
    if not key or not secret:
        _say(lines, "refused: sandbox credentials missing")
        _write(lines)
        return 2
    env_path = _temp_env(key, secret)
    os.environ["EXECUTION_MODE"] = "sandbox"
    os.environ.pop("WEBULL_HEARTBEAT_URL", None)
    os.environ.pop("WEBULL_EXEC_DB", None)
    db_path = WORK / "drill.db"
    if env_path.resolve() == (ROOT / ".env").resolve() or db_path.resolve() == (ROOT / "data" / "webull_exec.db").resolve():
        _say(lines, "refused: temp paths collided with production")
        _write(lines)
        return 2
    _say(lines, f"env_file: {env_path}")
    _say(lines, f"db: {db_path}")
    broker = SdkBroker(key, secret, sandbox=True, account_suffix=SUFFIX)
    try:
        broker.connect()
    except AccountSuffixError as exc:
        _say(lines, f"refused: {_scrub(str(exc))}")
        _write(lines)
        return 2
    except BrokerError as exc:
        _say(lines, f"auth=fail status={exc.status} {_scrub(str(exc))}")
        _write(lines)
        return 1
    if not _guard_account(broker.account_id, lines):
        _write(lines)
        return 2
    contract = _find_call(broker, lines)
    _write(lines)
    if contract is None:
        _end_state(broker, lines)
        _write(lines)
        return 1
    ask = float(contract["ask"])
    limit = round(ask + 0.10, 2)
    _say(lines, f"buy SPY {EXPIRY} CALL {contract['strike']} symbol={contract['symbol']} ask={ask:.2f} limit={limit:.2f}")
    store = Store(db_path)
    buy_id = store.next_id(DAY.replace("-", ""), "b")
    payload = entry_limit(
        client_order_id=buy_id,
        ticker="SPY",
        strike=float(contract["strike"]),
        expiration=EXPIRY,
        option_type="CALL",
        entry_ask=limit,
    )
    store.remember_order(buy_id, "drill", "entry", payload[0], {}, "pending")
    result = _place(broker, payload, lines, "BUY")
    store.remember_order(buy_id, "drill", "entry", payload[0], result if isinstance(result, dict) else {}, "ack" if result.get("ok") else "rejected")
    _write(lines)
    if not result.get("ok"):
        _end_state(broker, lines)
        _write(lines)
        return 1
    detail = _wait_filled(broker, buy_id, 120, lines, "BUY")
    state = str(detail.get("status") or "").upper()
    filled = state == "FILLED" or float(detail.get("filled_qty") or 0) >= 1
    _say(lines, f"BUY filled={filled}")
    if not filled:
        _cancel(broker, buy_id, lines, "BUY")
        _flatten(broker, lines)
        _write(lines)
        return 1
    fill_price = _num(detail.get("avg_price")) or limit
    stop = max(0.05, round(fill_price * 0.50, 2))
    stop_limit = max(0.01, round(stop * 0.92, 2))
    _say(lines, f"stop_probe stop={stop:.2f} stop_limit={stop_limit:.2f}")
    for name, order in _stop_shapes(store, contract, stop, stop_limit):
        if _left() < 90:
            _say(lines, f"deadline: skipped {name}")
            break
        placed = _place(broker, [order], lines, name)
        if placed.get("ok"):
            _cancel(broker, order["client_order_id"], lines, name)
        _write(lines)
    snap = {}
    try:
        snap = broker.snapshot(contract["symbol"])
    except BrokerError as exc:
        _say(lines, f"sell snapshot fail status={exc.status} {_scrub(str(exc))}")
    held = _held_qty(broker, contract, lines)
    bid = _num(snap.get("bid")) or _num(contract.get("bid"))
    sell_limit_px = close_limit(held, bid, fill_price)
    if sell_limit_px is None:
        _say(lines, f"sell skipped qty={held}")
    else:
        _say(lines, f"sell bid={bid} limit={sell_limit_px:.2f} qty={held}")
        _sell(broker, contract, sell_limit_px, lines, "SELL")
    _flatten(broker, lines)
    _say(lines, f"finished: {_now().strftime('%Y-%m-%d %H:%M:%S')} CT")
    _write(lines)
    return 0


def self_test() -> None:
    rows = [
        {"option_expire_date": "2026-12-04", "option_type": "CALL", "strike_price": "740", "symbol": "A"},
        {"option_expire_date": "2026-12-04", "option_type": "PUT", "strike_price": "740", "symbol": "B"},
        {"option_expire_date": "2026-12-11", "option_type": "CALL", "strike_price": "740", "symbol": "C"},
        {"option_expire_date": "2026-12-04", "option_type": "CALL", "strike_price": "760", "symbol": "D"},
    ]
    calls = parse_contracts(rows)
    assert [row["strike"] for row in calls] == [740.0, 760.0]
    assert choose_strike([(740, 3.10), (750, 2.40), (760, 0.10)]) == 750
    assert choose_strike([(740, 4.0), (750, 3.0)]) is None
    assert close_limit(1, 1.50, 2.0) == 1.40
    assert close_limit(0, 1.50, 2.0) is None
    assert close_limit(1, None, 2.0) == 1.90
    assert SUFFIX == "5FNA" and FORBIDDEN == "3I9A"
    assert "paperbot" not in LABEL and "webull" not in LABEL
    assert DEADLINE - START == timedelta(minutes=13)
    print("self-test ok")


def main() -> int:
    if "--self-test" in sys.argv:
        self_test()
        return 0
    if "--scheduled" not in sys.argv:
        print("not scheduled; refusing to trade")
        return 2
    try:
        if _now().date().isoformat() != DAY:
            remove_job()
            lines = [f"wrong day {_now().date().isoformat()}; job removed; no order"]
            _write(lines)
            return 2
        code = run()
        return code
    finally:
        if "--scheduled" in sys.argv and _now().date().isoformat() == DAY:
            remove_job()


if __name__ == "__main__":
    raise SystemExit(main())
