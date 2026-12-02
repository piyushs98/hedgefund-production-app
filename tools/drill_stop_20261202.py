"""One-shot drill on the sandbox cash account …5FNA.

Wednesday 2026-12-02 08:35 America/Chicago. The SPY 2026-12-04 742
call is already held. Places STOP_LOSS DAY, waits until it is working,
then cancels with retries. Repeats for STOP_LOSS_LIMIT GTC and
STOP_LOSS GTC. Sells at the Webull bid minus $0.10 until filled.
Writes logs/drill_2026-12-02.txt. Uses a temp env file and a temp
database. Does not post to Discord. Does not open the margin account
…3I9A. Removes its launchd job when it finishes. Must be done by
08:44 CT.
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
DAY = "2026-12-02"
EXPIRY = "2026-12-04"
STRIKE = 742.0
SUFFIX = "5FNA"
FORBIDDEN = "3I9A"
LABEL = "com.hedgefund.drill-20261202"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
REPORT = ROOT / "logs" / "drill_2026-12-02.txt"
WORK = Path("/tmp/hedgefund-drill-20261202")
START = datetime(2026, 12, 2, 8, 35, tzinfo=CT)
DEADLINE = datetime(2026, 12, 2, 8, 44, tzinfo=CT)
_PENDING = {"PENDING", "PENDING_SUBMIT", ""}
_CANCELLED = {"CANCELLED", "CANCELED"}
_SHAPES = (
    ("STOP_LOSS DAY", "STOP_LOSS", "DAY"),
    ("STOP_LOSS_LIMIT GTC", "STOP_LOSS_LIMIT", "GTC"),
    ("STOP_LOSS GTC", "STOP_LOSS", "GTC"),
)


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


def _num(value):
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _scrub(text: str, account_id: str = "") -> str:
    from webull_exec.broker import scrub

    cleaned = scrub(text)
    if account_id and len(account_id) > 4:
        cleaned = cleaned.replace(account_id, "…" + account_id[-4:])
    return cleaned[:400]


def find_held(positions: list[dict]) -> dict | None:
    """The already-held SPY 2026-12-04 742 call. No network."""
    for pos in positions:
        if str(pos.get("ticker") or "").upper() != "SPY":
            continue
        if str(pos.get("expiration") or "")[:10] != EXPIRY:
            continue
        if not str(pos.get("option_type") or "").upper().startswith("C"):
            continue
        strike = _num(pos.get("strike"))
        if strike is None or abs(strike - STRIKE) > 0.001:
            continue
        return pos
    return None


def close_limit(qty: float, bid) -> float | None:
    """Sell limit is the Webull bid minus $0.10."""
    try:
        size = float(qty)
    except (TypeError, ValueError):
        return None
    if size < 1:
        return None
    base = _num(bid)
    if base is None or base <= 0:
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


def _place(broker, orders, lines: list[str], label: str, account_id: str):
    try:
        result = broker.place(orders, None)
    except Exception as exc:
        status = getattr(exc, "status", None)
        text = f"{label} exception status={status} {_scrub(str(exc), account_id)}"
        _say(lines, text)
        return {"ok": False, "status": status, "error": _scrub(str(exc), account_id)}
    error = _scrub(str(result.get("error") or ""), account_id)
    body = result.get("body")
    body_text = ""
    if isinstance(body, dict):
        kept = {k: v for k, v in body.items() if "account" not in str(k).lower()}
        body_text = json.dumps(kept, default=str)[:300]
    _say(lines, f"{label} ok={result.get('ok')} status={result.get('status')} error={error} body={body_text}")
    return result


def _status_line(broker, client_order_id: str, lines: list[str], label: str, account_id: str) -> dict:
    try:
        detail = broker.order_status(client_order_id)
    except Exception as exc:
        _say(lines, f"{label} status_read fail status={getattr(exc, 'status', None)} {_scrub(str(exc), account_id)}")
        return {}
    _say(
        lines,
        f"{label} status={detail.get('status')} filled_qty={detail.get('filled_qty')} "
        f"avg_price={detail.get('avg_price')}",
    )
    return detail if isinstance(detail, dict) else {}


def _wait_working(broker, client_order_id: str, lines: list[str], label: str, account_id: str) -> dict:
    """Poll until the order is not pending, or the wait budget ends."""
    deadline = time.monotonic() + min(70.0, max(5.0, _left() - 25))
    last: dict = {}
    while True:
        last = _status_line(broker, client_order_id, lines, label, account_id)
        state = str(last.get("status") or "").upper()
        if state not in _PENDING:
            _say(lines, f"{label} working_state={state or 'UNKNOWN'}")
            return last
        if time.monotonic() >= deadline or _left() < 15:
            _say(lines, f"{label} still_pending status={state or 'UNKNOWN'}")
            return last
        time.sleep(2)


def _cancel_retry(broker, client_order_id: str, lines: list[str], label: str, account_id: str) -> bool:
    """Every 5s, up to 60s. Do not send cancel while the order is pending."""
    started = time.monotonic()
    while True:
        detail = _status_line(broker, client_order_id, lines, f"{label} before_cancel", account_id)
        state = str(detail.get("status") or "").upper()
        if state in _CANCELLED:
            _say(lines, f"{label} cancel_confirmed status={state}")
            return True
        try:
            filled = float(detail.get("filled_qty") or 0)
        except (TypeError, ValueError):
            filled = 0.0
        if state == "FILLED" or filled >= 1:
            _say(lines, f"{label} filled_before_cancel status={state} filled_qty={filled}")
            return False
        if state not in _PENDING:
            try:
                result = broker.cancel(client_order_id)
            except Exception as exc:
                result = {"ok": False, "status": getattr(exc, "status", None), "error": str(exc)}
            _say(
                lines,
                f"{label} cancel ok={result.get('ok')} status={result.get('status')} "
                f"error={_scrub(str(result.get('error') or ''), account_id)}",
            )
            detail = _status_line(broker, client_order_id, lines, f"{label} after_cancel", account_id)
            state = str(detail.get("status") or "").upper()
            if state in _CANCELLED:
                _say(lines, f"{label} cancel_confirmed status={state}")
                return True
        if time.monotonic() - started >= 60 or _left() < 8:
            _say(lines, f"CRITICAL {label} cancel not confirmed status={state or 'UNKNOWN'}")
            return False
        time.sleep(5)


def _shape_orders(store, bid: float) -> list[tuple[str, dict]]:
    from webull_exec.orders import protective_stop

    stop = max(0.05, round(float(bid) * 0.50, 2)) if bid and bid > 0 else 0.50
    stop_limit = max(0.01, round(stop * 0.92, 2))
    day = DAY.replace("-", "")
    out = []
    for name, order_type, tif in _SHAPES:
        client_order_id = store.next_id(day, "s")
        payload = protective_stop(
            client_order_id=client_order_id,
            ticker="SPY",
            strike=STRIKE,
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


def _held_qty(broker, lines: list[str], account_id: str) -> float:
    try:
        positions = broker.positions()
    except Exception as exc:
        _say(lines, f"positions=fail status={getattr(exc, 'status', None)} {_scrub(str(exc), account_id)}")
        return 0.0
    found = find_held(positions)
    if found is None:
        return 0.0
    return float(found.get("qty") or 0)


def _end_state(broker, lines: list[str], account_id: str) -> None:
    try:
        orders = broker.open_orders()
        positions = broker.positions()
    except Exception as exc:
        _say(lines, f"end_state=fail status={getattr(exc, 'status', None)} {_scrub(str(exc), account_id)}")
        return
    _say(lines, f"end …{SUFFIX} open_orders={len(orders)} positions={len(positions)}")
    for order in orders:
        _say(lines, f"end order status={order.get('status')} qty={order.get('filled_qty')}")
    for pos in positions:
        _say(
            lines,
            f"end position {pos.get('ticker')} {pos.get('expiration')} {pos.get('option_type')} "
            f"{pos.get('strike')} qty={pos.get('qty')} free={pos.get('free_qty')}",
        )


def _sell_until_filled(broker, store, lines: list[str], account_id: str, symbol: str) -> None:
    from webull_exec.orders import sell_limit

    attempt = 0
    while _left() > 12:
        qty = _held_qty(broker, lines, account_id)
        if qty < 1:
            _say(lines, "sell already_flat")
            return
        try:
            snap = broker.snapshot(symbol)
        except Exception as exc:
            _say(lines, f"sell snapshot fail status={getattr(exc, 'status', None)} {_scrub(str(exc), account_id)}")
            time.sleep(2)
            continue
        bid = _num(snap.get("bid"))
        limit = close_limit(qty, bid)
        if limit is None:
            _say(lines, f"sell no_bid bid={bid} qty={qty}")
            time.sleep(2)
            continue
        attempt += 1
        client_order_id = store.next_id(DAY.replace("-", ""), "x")
        payload = sell_limit(
            client_order_id=client_order_id,
            ticker="SPY",
            strike=STRIKE,
            expiration=EXPIRY,
            option_type="CALL",
            limit_price=limit,
            qty=max(1, int(qty)),
        )
        _say(lines, f"SELL attempt={attempt} bid={bid} limit={limit:.2f} qty={int(qty)}")
        placed = _place(broker, payload, lines, f"SELL{attempt}", account_id)
        if not placed.get("ok"):
            time.sleep(2)
            continue
        deadline = time.monotonic() + min(20.0, max(4.0, _left() - 10))
        detail: dict = {}
        while True:
            detail = _status_line(broker, client_order_id, lines, f"SELL{attempt}", account_id)
            state = str(detail.get("status") or "").upper()
            try:
                filled = float(detail.get("filled_qty") or 0)
            except (TypeError, ValueError):
                filled = 0.0
            if state == "FILLED" or filled >= 1:
                _say(lines, f"SELL filled status={state} avg_price={detail.get('avg_price')} qty={filled}")
                return
            if state in ("REJECTED", "FAILED"):
                _say(lines, f"SELL rejected status={state}")
                break
            if time.monotonic() >= deadline or _left() < 12:
                break
            time.sleep(2)
        _cancel_retry(broker, client_order_id, lines, f"SELL{attempt}", account_id)
    _say(lines, "SELL unfinished at deadline")


def _clear_orders(broker, lines: list[str], account_id: str) -> None:
    try:
        orders = broker.open_orders()
    except Exception as exc:
        _say(lines, f"open_orders=fail status={getattr(exc, 'status', None)} {_scrub(str(exc), account_id)}")
        return
    for order in orders:
        client_order_id = order.get("client_order_id")
        if client_order_id:
            _cancel_retry(broker, client_order_id, lines, "leftover", account_id)


def run() -> int:
    lines = [
        "wednesday stop drill",
        f"day: {DAY}",
        "account: …5FNA",
        "forbidden: …3I9A",
        "held: SPY 2026-12-04 CALL 742",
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
        while _now() < START and _left() > 0:
            time.sleep(min(5.0, max(0.2, (START - _now()).total_seconds())))
    if _left() < 60:
        _say(lines, f"refused: {_left():.0f}s before 08:44; no order sent")
        _write(lines)
        return 2
    from webull_exec.broker import AccountSuffixError, SdkBroker
    from webull_exec.envfile import load_dotenv
    from webull_exec.ids import occ_symbol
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
    except Exception as exc:
        _say(lines, f"auth=fail status={getattr(exc, 'status', None)} {_scrub(str(exc))}")
        _write(lines)
        return 1
    account_id = str(getattr(broker, "account_id", "") or "")
    if not _guard_account(account_id, lines):
        _write(lines)
        return 2
    try:
        broker.connect_market_data()
    except Exception as exc:
        _say(lines, f"market_data=fail status={getattr(exc, 'status', None)} {_scrub(str(exc), account_id)}")
    try:
        positions = broker.positions()
    except Exception as exc:
        _say(lines, f"positions=fail status={getattr(exc, 'status', None)} {_scrub(str(exc), account_id)}")
        _write(lines)
        return 1
    held = find_held(positions)
    if held is None:
        _say(lines, "refused: SPY 2026-12-04 CALL 742 is not held; no order sent")
        _end_state(broker, lines, account_id)
        _write(lines)
        return 1
    _say(
        lines,
        f"held qty={held.get('qty')} free={held.get('free_qty')} "
        f"expiration={held.get('expiration')} strike={held.get('strike')}",
    )
    symbol = occ_symbol("SPY", EXPIRY, "CALL", STRIKE)
    try:
        snap = broker.snapshot(symbol)
        bid = _num(snap.get("bid")) or 0.0
        _say(lines, f"quote symbol={snap.get('symbol')} bid={snap.get('bid')} ask={snap.get('ask')}")
    except Exception as exc:
        bid = 0.0
        _say(lines, f"quote fail status={getattr(exc, 'status', None)} {_scrub(str(exc), account_id)}")
    store = Store(db_path)
    for name, order in _shape_orders(store, bid):
        if _left() < 40:
            _say(lines, f"deadline: skipped {name}")
            break
        _say(lines, f"step {name} stop={order.get('stop_price')} limit={order.get('limit_price')} tif={order.get('time_in_force')}")
        placed = _place(broker, [order], lines, name, account_id)
        _write(lines)
        if not placed.get("ok"):
            continue
        working = _wait_working(broker, order["client_order_id"], lines, name, account_id)
        state = str(working.get("status") or "").upper()
        if state in ("REJECTED", "FAILED"):
            _say(lines, f"{name} rejected_after_ack status={state}")
            _write(lines)
            continue
        _cancel_retry(broker, order["client_order_id"], lines, name, account_id)
        _write(lines)
    _clear_orders(broker, lines, account_id)
    _sell_until_filled(broker, store, lines, account_id, symbol)
    _clear_orders(broker, lines, account_id)
    _end_state(broker, lines, account_id)
    _say(lines, f"finished: {_now().strftime('%Y-%m-%d %H:%M:%S')} CT")
    _write(lines)
    return 0


def self_test() -> None:
    from webull_exec.store import Store

    held = find_held([
        {"ticker": "SPY", "expiration": "2026-12-04", "option_type": "CALL", "strike": 742, "qty": 1, "free_qty": 1},
        {"ticker": "SPY", "expiration": "2026-12-04", "option_type": "PUT", "strike": 742, "qty": 1},
        {"ticker": "QQQ", "expiration": "2026-12-04", "option_type": "CALL", "strike": 742, "qty": 1},
    ])
    assert held is not None and held["qty"] == 1
    assert find_held([{"ticker": "SPY", "expiration": "2026-12-04", "option_type": "CALL", "strike": 740, "qty": 1}]) is None
    assert close_limit(1, 3.16) == 3.06
    assert close_limit(0, 3.16) is None
    assert close_limit(1, None) is None
    work = Path("/tmp/hedgefund-drill-20261202-selftest")
    work.mkdir(parents=True, exist_ok=True)
    store = Store(work / "self.db")
    shapes = _shape_orders(store, 3.16)
    assert [name for name, _order in shapes] == [name for name, _kind, _tif in _SHAPES]
    assert shapes[0][1]["order_type"] == "STOP_LOSS" and shapes[0][1]["time_in_force"] == "DAY"
    assert "limit_price" not in shapes[0][1]
    assert shapes[1][1]["order_type"] == "STOP_LOSS_LIMIT" and shapes[1][1]["time_in_force"] == "GTC"
    assert shapes[2][1]["order_type"] == "STOP_LOSS" and shapes[2][1]["time_in_force"] == "GTC"
    assert SUFFIX == "5FNA" and FORBIDDEN == "3I9A"
    assert "paperbot" not in LABEL and "webull" not in LABEL
    assert DEADLINE - START == timedelta(minutes=9)
    assert str(WORK).startswith("/tmp/")
    assert "webull_exec.db" not in str(WORK)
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
            _write([f"wrong day {_now().date().isoformat()}; job removed; no order"])
            return 2
        return run()
    finally:
        if "--scheduled" in sys.argv and _now().date().isoformat() == DAY:
            remove_job()


if __name__ == "__main__":
    raise SystemExit(main())
