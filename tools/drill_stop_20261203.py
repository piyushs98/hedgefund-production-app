"""One-shot drill on the sandbox cash account …5FNA.

Thursday 2026-12-03 08:31 America/Chicago. The SPY 2026-12-04 742
call is already held. Places STOP_LOSS_LIMIT DAY, waits until it is
working, then replaces it with a LIMIT sell at the Webull bid minus
$0.05. The sell rests up to 6 minutes and steps down $0.05 every 2
minutes, never below the bid minus $0.25. A rejected replace cancels
the stop and places that limit. Polls order status every 10 seconds.
A 429 is not a status. Writes logs/drill_2026-12-03.txt. If the call
is still held after 08:44, loads the same job for Friday 08:31.
Removes its own launchd job when it finishes. Does not open …3I9A.
"""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CT = ZoneInfo("America/Chicago")
THURSDAY = "2026-12-03"
FRIDAY = "2026-12-04"
EXPIRY = "2026-12-04"
STRIKE = 742.0
SUFFIX = "5FNA"
FORBIDDEN = "3I9A"
POLL_S = 10.0
REST_S = 6 * 60
STEP_S = 2 * 60
PY = ROOT / ".venv-webull" / "bin" / "python"
SCRIPT = ROOT / "tools" / "drill_stop_20261203.py"
DAY = THURSDAY
START = datetime(2026, 12, 3, 8, 31, tzinfo=CT)
DEADLINE = datetime(2026, 12, 3, 8, 44, tzinfo=CT)
LABEL = "com.hedgefund.drill-20261203"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
REPORT = ROOT / "logs" / "drill_2026-12-03.txt"
WORK = Path("/tmp/hedgefund-drill-20261203")
_PENDING = {"PENDING", "PENDING_SUBMIT", ""}
_CANCELLED = {"CANCELLED", "CANCELED"}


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


def apply_day(day: str) -> None:
    global DAY, START, DEADLINE, LABEL, PLIST, REPORT, WORK
    if day not in {THURSDAY, FRIDAY}:
        raise ValueError(day)
    year, month, dom = (int(part) for part in day.split("-"))
    DAY = day
    START = datetime(year, month, dom, 8, 31, tzinfo=CT)
    DEADLINE = datetime(year, month, dom, 8, 44, tzinfo=CT)
    LABEL = f"com.hedgefund.drill-{day.replace('-', '')}"
    PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    REPORT = ROOT / "logs" / f"drill_{day}.txt"
    WORK = Path(f"/tmp/hedgefund-drill-{day.replace('-', '')}")


def remove_job() -> None:
    if not LABEL.startswith("com.hedgefund.drill-"):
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


def job_spec(day: str) -> dict:
    year, month, dom = (int(part) for part in day.split("-"))
    if (year, month, dom) not in {(2026, 12, 3), (2026, 12, 4)}:
        raise ValueError(day)
    label = f"com.hedgefund.drill-{day.replace('-', '')}"
    if not label.startswith("com.hedgefund.drill-"):
        raise RuntimeError(label)
    return {
        "Label": label,
        "ProgramArguments": [str(PY), str(SCRIPT), "--scheduled"],
        "WorkingDirectory": str(ROOT),
        "RunAtLoad": False,
        "StartCalendarInterval": {"Month": month, "Day": dom, "Hour": 8, "Minute": 31},
        "StandardOutPath": str(ROOT / "logs" / f"drill_{day}.launchd.log"),
        "StandardErrorPath": str(ROOT / "logs" / f"drill_{day}.launchd.err"),
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"},
    }


def write_job(day: str) -> Path:
    spec = job_spec(day)
    path = Path.home() / "Library" / "LaunchAgents" / f"{spec['Label']}.plist"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(spec))
    return path


def load_job(path: Path, label: str) -> int:
    if not label.startswith("com.hedgefund.drill-"):
        raise RuntimeError(label)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True, text=True)
    result = subprocess.run(
        ["launchctl", "bootstrap", domain, str(path)],
        capture_output=True,
        text=True,
    )
    return result.returncode


def install_thursday() -> int:
    path = write_job(THURSDAY)
    return load_job(path, "com.hedgefund.drill-20261203")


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


def sell_limit_price(bid) -> float | None:
    """LIMIT sell at the Webull bid minus $0.05."""
    base = _num(bid)
    if base is None or base <= 0:
        return None
    return max(0.01, round(base - 0.05, 2))


def sell_floor(bid) -> float | None:
    """Lowest limit: the Webull bid minus $0.25."""
    base = _num(bid)
    if base is None or base <= 0:
        return None
    return max(0.01, round(base - 0.25, 2))


def next_sell_price(current, bid) -> float | None:
    """One $0.05 step down. None when that would not go below the current price."""
    floor = sell_floor(bid)
    price = _num(current)
    if floor is None or price is None:
        return None
    stepped = round(price - 0.05, 2)
    if stepped < floor:
        stepped = floor
    if stepped >= price - 0.001:
        return None
    return stepped


def end_sentence(n_orders: int, n_positions: int) -> str:
    if n_orders == 0 and n_positions == 0:
        return "end state: 0 orders, 0 positions"
    return f"end state: still open orders={n_orders} positions={n_positions}"


def status_answer(detail) -> str | None:
    """A broker status. None when the read was a 429 or otherwise not an answer."""
    if not isinstance(detail, dict) or detail.get("rate_limited"):
        return None
    if "status" not in detail:
        return None
    return str(detail.get("status") or "").upper()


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


def _body_text(result: dict) -> str:
    body = result.get("body")
    if not isinstance(body, dict):
        return ""
    kept = {key: value for key, value in body.items() if "account" not in str(key).lower()}
    return json.dumps(kept, default=str)[:300]


def _place(broker, orders, lines: list[str], label: str, account_id: str):
    try:
        result = broker.place(orders, None)
    except Exception as exc:
        status = getattr(exc, "status", None)
        text = f"{label} exception status={status} {_scrub(str(exc), account_id)}"
        _say(lines, text)
        return {"ok": False, "status": status, "error": _scrub(str(exc), account_id)}
    error = _scrub(str(result.get("error") or ""), account_id)
    _say(lines, f"{label} ok={result.get('ok')} status={result.get('status')} error={error} body={_body_text(result)}")
    return result


def _log_replace(lines: list[str], label: str, result: dict, account_id: str) -> None:
    error = _scrub(str(result.get("error") or ""), account_id)
    _say(
        lines,
        f"{label} replace ok={result.get('ok')} status={result.get('status')} error={error} body={_body_text(result)}",
    )


def _status_line(broker, client_order_id: str, lines: list[str], label: str, account_id: str, fresh: bool = False) -> dict:
    from webull_exec.status_poll import is_rate_limited

    try:
        try:
            detail = broker.order_status(client_order_id, fresh=fresh)
        except TypeError:
            detail = broker.order_status(client_order_id)
    except Exception as exc:
        if is_rate_limited(exc):
            _say(lines, f"{label} status_read 429 not a final answer")
            return {"rate_limited": True}
        _say(lines, f"{label} status_read fail status={getattr(exc, 'status', None)} {_scrub(str(exc), account_id)}")
        return {}
    if not isinstance(detail, dict):
        return {"rate_limited": True}
    _say(
        lines,
        f"{label} status={detail.get('status')} filled_qty={detail.get('filled_qty')} "
        f"avg_price={detail.get('avg_price')}",
    )
    return detail


def _positions(broker, lines: list[str], account_id: str) -> list[dict] | None:
    try:
        return list(broker.positions())
    except Exception as exc:
        _say(lines, f"positions=fail status={getattr(exc, 'status', None)} {_scrub(str(exc), account_id)}")
        return None


def _log_free(broker, lines: list[str], account_id: str, label: str) -> dict | None:
    positions = _positions(broker, lines, account_id)
    if positions is None:
        return None
    found = find_held(positions)
    if found is None:
        _say(lines, f"free {label} held=none")
        return None
    _say(lines, f"free {label} qty={found.get('qty')} free={found.get('free_qty')}")
    return found


def _wait_working(broker, client_order_id: str, lines: list[str], label: str, account_id: str) -> dict:
    """Poll every 10s until the order is not pending. A 429 is not working."""
    deadline = time.monotonic() + min(70.0, max(POLL_S, _left() - 30))
    last: dict = {}
    while True:
        last = _status_line(broker, client_order_id, lines, label, account_id)
        state = status_answer(last)
        if state is None:
            _say(lines, f"{label} 429 not a final answer")
        elif state not in _PENDING:
            _say(lines, f"{label} working_state={state or 'UNKNOWN'}")
            return last
        if time.monotonic() >= deadline or _left() < 20:
            _say(lines, f"{label} still_pending status={state if state is not None else 'rate_limited'}")
            return last
        time.sleep(POLL_S)


def _cancel_retry(
    broker,
    client_order_id: str,
    lines: list[str],
    label: str,
    account_id: str,
    *,
    ignore_deadline: bool = False,
) -> bool:
    """Status every 10s, up to 60s. Do not cancel while pending or on a 429."""
    started = time.monotonic()
    while True:
        detail = _status_line(broker, client_order_id, lines, f"{label} before_cancel", account_id)
        state = status_answer(detail)
        if state is None:
            _say(lines, f"{label} 429 not a final answer")
        elif state in _CANCELLED:
            _say(lines, f"{label} cancel_confirmed status={state}")
            return True
        elif state == "FILLED" or _num(detail.get("filled_qty")) and _num(detail.get("filled_qty")) >= 1:
            _say(lines, f"{label} filled_before_cancel status={state} filled_qty={detail.get('filled_qty')}")
            return False
        elif state not in _PENDING:
            try:
                result = broker.cancel(client_order_id)
            except Exception as exc:
                result = {"ok": False, "status": getattr(exc, "status", None), "error": str(exc)}
            _say(
                lines,
                f"{label} cancel ok={result.get('ok')} status={result.get('status')} "
                f"error={_scrub(str(result.get('error') or ''), account_id)}",
            )
            detail = _status_line(
                broker, client_order_id, lines, f"{label} after_cancel", account_id, fresh=True
            )
            state = status_answer(detail)
            if state in _CANCELLED:
                _say(lines, f"{label} cancel_confirmed status={state}")
                return True
            if state is None:
                _say(lines, f"{label} 429 not a final answer")
        if time.monotonic() - started >= 60 or (not ignore_deadline and _left() < 8):
            shown = state if state is not None else "rate_limited"
            _say(lines, f"CRITICAL {label} cancel not confirmed status={shown}")
            return False
        time.sleep(POLL_S)


def _bid(broker, symbol: str, lines: list[str], account_id: str):
    try:
        snap = broker.snapshot(symbol)
    except Exception as exc:
        _say(lines, f"quote fail status={getattr(exc, 'status', None)} {_scrub(str(exc), account_id)}")
        return None
    _say(lines, f"quote symbol={snap.get('symbol')} bid={snap.get('bid')} ask={snap.get('ask')}")
    return _num(snap.get("bid"))


def _stop_order(store, bid: float) -> dict:
    from webull_exec.orders import protective_stop

    stop = max(0.05, round(float(bid) * 0.50, 2)) if bid and bid > 0 else 0.50
    stop_limit = max(0.01, round(stop * 0.92, 2))
    client_order_id = store.next_id(DAY.replace("-", ""), "s")
    payload = protective_stop(
        client_order_id=client_order_id,
        ticker="SPY",
        strike=STRIKE,
        expiration=EXPIRY,
        option_type="CALL",
        stop_price=stop,
        stop_limit=stop_limit,
        order_type="STOP_LOSS_LIMIT",
    )[0]
    payload["time_in_force"] = "DAY"
    return payload


def _replace_limit(broker, client_order_id: str, qty: int, price: float, lines: list[str], label: str, account_id: str) -> dict:
    from webull_exec.orders import limit_replace

    modify = limit_replace(client_order_id=client_order_id, quantity=max(1, int(qty)), limit_price=price)
    try:
        result = broker.replace(client_order_id, modify)
    except Exception as exc:
        result = {"ok": False, "status": getattr(exc, "status", None), "error": _scrub(str(exc), account_id)}
    if not isinstance(result, dict):
        result = {"ok": False, "error": "replace returned no dict"}
    _log_replace(lines, label, result, account_id)
    return result


def _rest_sell(broker, client_order_id: str, lines: list[str], account_id: str, symbol: str, price: float, bid) -> bool:
    """Up to 6 minutes. Step the limit down $0.05 every 2 minutes."""
    started = time.monotonic()
    last_step = started
    current = price
    last_bid = bid
    while True:
        if time.monotonic() - started >= REST_S or _left() < 12:
            _say(lines, f"SELL rest_ended limit={current:.2f}")
            return False
        detail = _status_line(broker, client_order_id, lines, "SELL", account_id)
        state = status_answer(detail)
        if state is None:
            time.sleep(POLL_S)
            continue
        filled = _num(detail.get("filled_qty")) or 0
        if state == "FILLED" or filled >= 1:
            _say(lines, f"SELL filled status={state} avg_price={detail.get('avg_price')} qty={filled}")
            return True
        if state in {"REJECTED", "FAILED"}:
            _say(lines, f"SELL rejected status={state}")
            return False
        if time.monotonic() - last_step >= STEP_S:
            fresh = _bid(broker, symbol, lines, account_id)
            if fresh is not None:
                last_bid = fresh
            nxt = next_sell_price(current, last_bid)
            if nxt is None:
                _say(lines, f"SELL step_skipped limit={current:.2f} bid={last_bid}")
            else:
                result = _replace_limit(broker, client_order_id, 1, nxt, lines, "SELL", account_id)
                if result.get("ok"):
                    current = nxt
                    _say(lines, f"SELL stepped limit={current:.2f} bid={last_bid}")
            last_step = time.monotonic()
        time.sleep(POLL_S)


def _wait_until_deadline(broker, client_order_id: str, lines: list[str], account_id: str) -> bool:
    while _left() >= 12:
        detail = _status_line(broker, client_order_id, lines, "SELL", account_id)
        state = status_answer(detail)
        if state is None:
            time.sleep(POLL_S)
            continue
        filled = _num(detail.get("filled_qty")) or 0
        if state == "FILLED" or filled >= 1:
            _say(lines, f"SELL filled status={state} avg_price={detail.get('avg_price')} qty={filled}")
            return True
        if state in {"REJECTED", "FAILED", *_CANCELLED}:
            return False
        time.sleep(POLL_S)
    return False


def _clear_orders(broker, lines: list[str], account_id: str) -> None:
    try:
        orders = broker.open_orders()
    except Exception as exc:
        _say(lines, f"open_orders=fail status={getattr(exc, 'status', None)} {_scrub(str(exc), account_id)}")
        return
    for order in orders:
        client_order_id = order.get("client_order_id")
        if client_order_id:
            _cancel_retry(broker, client_order_id, lines, "leftover", account_id, ignore_deadline=True)


def _end_state(broker, lines: list[str], account_id: str) -> list[dict] | None:
    try:
        orders = broker.open_orders()
        positions = broker.positions()
    except Exception as exc:
        _say(lines, f"end_state=fail status={getattr(exc, 'status', None)} {_scrub(str(exc), account_id)}")
        return None
    _say(lines, end_sentence(len(orders), len(positions)))
    _say(lines, f"end …{SUFFIX} open_orders={len(orders)} positions={len(positions)}")
    for order in orders:
        _say(
            lines,
            f"end order client_order_id={order.get('client_order_id')} status={order.get('status')} "
            f"qty={order.get('filled_qty')} type={order.get('order_type')}",
        )
    for pos in positions:
        _say(
            lines,
            f"end position {pos.get('ticker')} {pos.get('expiration')} {pos.get('option_type')} "
            f"{pos.get('strike')} qty={pos.get('qty')} free={pos.get('free_qty')}",
        )
    return positions


def _maybe_friday(positions: list[dict] | None, lines: list[str]) -> None:
    if positions is None:
        _say(lines, "friday not scheduled; position read failed")
        return
    if find_held(positions) is None:
        _say(lines, "friday not scheduled")
        return
    if DAY != THURSDAY:
        _say(lines, "friday not scheduled; expiry day")
        return
    path = write_job(FRIDAY)
    code = load_job(path, "com.hedgefund.drill-20261204")
    _say(lines, f"scheduled friday {FRIDAY} 08:31 CT load_exit={code} plist={path.name}")


def _sell_path(broker, store, lines, account_id, symbol, client_order_id, qty, bid) -> bool:
    from webull_exec.orders import sell_limit

    price = sell_limit_price(bid)
    if price is None:
        _say(lines, f"SELL no_bid bid={bid}")
        return False
    _say(lines, f"SELL limit={price:.2f} bid={bid} qty={qty}")
    payload = sell_limit(
        client_order_id=client_order_id,
        ticker="SPY",
        strike=STRIKE,
        expiration=EXPIRY,
        option_type="CALL",
        limit_price=price,
        qty=max(1, int(qty)),
    )
    placed = _place(broker, payload, lines, "SELL", account_id)
    if not placed.get("ok"):
        return False
    if _rest_sell(broker, client_order_id, lines, account_id, symbol, price, bid):
        return True
    return _wait_until_deadline(broker, client_order_id, lines, account_id)


def run() -> int:
    lines = [
        "thursday stop drill" if DAY == THURSDAY else "friday stop drill",
        f"day: {DAY}",
        "account: …5FNA",
        "forbidden: …3I9A",
        "held: SPY 2026-12-04 CALL 742",
        "orders: this drill only",
        f"poll_s: {int(POLL_S)}",
        f"started: {_now().strftime('%Y-%m-%d %H:%M:%S')} CT",
        f"deadline: {DEADLINE.strftime('%Y-%m-%d %H:%M:%S')} CT",
    ]
    if _now() < START:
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
    symbol = occ_symbol("SPY", EXPIRY, "CALL", STRIKE)
    opened = _positions(broker, lines, account_id)
    if opened is None:
        _say(lines, "refused: positions unreadable; no order sent")
        _write(lines)
        return 1
    held = find_held(opened)
    if held is None:
        _say(lines, "free before_stop held=none")
        _say(lines, "refused: SPY 2026-12-04 CALL 742 is not held; no order sent")
        _end_state(broker, lines, account_id)
        _say(lines, "friday not scheduled")
        _write(lines)
        return 1
    _say(lines, f"free before_stop qty={held.get('qty')} free={held.get('free_qty')}")
    try:
        qty = max(1, int(float(held.get("qty") or 1)))
    except (TypeError, ValueError):
        qty = 1
    bid = _bid(broker, symbol, lines, account_id) or 0.0
    store = Store(db_path)
    order = _stop_order(store, bid)
    _say(
        lines,
        f"step STOP_LOSS_LIMIT DAY stop={order.get('stop_price')} limit={order.get('limit_price')} "
        f"tif={order.get('time_in_force')}",
    )
    placed = _place(broker, [order], lines, "STOP_LOSS_LIMIT DAY", account_id)
    _write(lines)
    client_order_id = order["client_order_id"]
    sold = False
    if placed.get("ok"):
        working = _wait_working(broker, client_order_id, lines, "STOP_LOSS_LIMIT DAY", account_id)
        state = status_answer(working)
        filled_qty = _num(working.get("filled_qty")) or 0
        if state is not None and state not in _PENDING and state != "FILLED" and filled_qty < 1:
            _log_free(broker, lines, account_id, "while_working")
        if state == "FILLED" or filled_qty >= 1:
            _say(
                lines,
                f"STOP_LOSS_LIMIT DAY filled status={state} avg_price={working.get('avg_price')} qty={filled_qty}",
            )
            sold = True
        elif state in {"REJECTED", "FAILED"}:
            _say(lines, f"STOP_LOSS_LIMIT DAY rejected_after_ack status={state}")
        elif state is not None and state not in _PENDING:
            price = sell_limit_price(bid if bid else _bid(broker, symbol, lines, account_id))
            if price is None:
                _say(lines, "replace skipped; no bid")
            else:
                _say(lines, f"replace LIMIT bid={bid} limit={price:.2f}")
                replaced = _replace_limit(
                    broker, client_order_id, qty, price, lines, "STOP_LOSS_LIMIT DAY", account_id
                )
                _log_free(broker, lines, account_id, "after_stop")
                _write(lines)
                if replaced.get("ok"):
                    sold = _rest_sell(broker, client_order_id, lines, account_id, symbol, price, bid)
                    if not sold:
                        sold = _wait_until_deadline(broker, client_order_id, lines, account_id)
                else:
                    _say(lines, "replace rejected; cancel then LIMIT sell")
                    if _cancel_retry(broker, client_order_id, lines, "STOP_LOSS_LIMIT DAY", account_id):
                        _log_free(broker, lines, account_id, "after_cancel")
                        fresh = _bid(broker, symbol, lines, account_id)
                        if fresh is not None:
                            bid = fresh
                        sell_id = store.next_id(DAY.replace("-", ""), "x")
                        sold = _sell_path(broker, store, lines, account_id, symbol, sell_id, qty, bid)
        else:
            _say(lines, "stop did not reach working; no replace sent")
    _log_free(broker, lines, account_id, "after")
    _clear_orders(broker, lines, account_id)
    positions = _end_state(broker, lines, account_id)
    if positions is not None and find_held(positions) is not None and _left() > 0:
        _say(lines, f"still held with {_left():.0f}s left; waiting until 08:44")
        while _left() > 0:
            time.sleep(min(POLL_S, max(0.2, _left())))
        _clear_orders(broker, lines, account_id)
        positions = _end_state(broker, lines, account_id)
    _maybe_friday(positions, lines)
    _say(lines, f"finished: {_now().strftime('%Y-%m-%d %H:%M:%S')} CT sold={'yes' if sold else 'no'}")
    _write(lines)
    return 0


def self_test() -> None:
    from webull_exec.orders import limit_replace
    from webull_exec.store import Store

    held = find_held([
        {"ticker": "SPY", "expiration": "2026-12-04", "option_type": "CALL", "strike": 742, "qty": 1, "free_qty": 1.0},
        {"ticker": "SPY", "expiration": "2026-12-04", "option_type": "PUT", "strike": 742, "qty": 1},
        {"ticker": "QQQ", "expiration": "2026-12-04", "option_type": "CALL", "strike": 742, "qty": 1},
    ])
    assert held is not None and held["qty"] == 1
    assert find_held([{"ticker": "SPY", "expiration": "2026-12-04", "option_type": "CALL", "strike": 740, "qty": 1}]) is None
    assert sell_limit_price(2.92) == 2.87
    assert sell_floor(2.92) == 2.67
    assert next_sell_price(2.87, 2.92) == 2.82
    assert next_sell_price(2.72, 2.92) == 2.67
    assert next_sell_price(2.67, 2.92) is None
    assert sell_limit_price(None) is None
    assert sell_limit_price(0) is None
    assert status_answer({"rate_limited": True, "status": "REJECTED"}) is None
    assert status_answer({"status": "SUBMITTED"}) == "SUBMITTED"
    assert end_sentence(0, 0) == "end state: 0 orders, 0 positions"
    assert end_sentence(1, 1) == "end state: still open orders=1 positions=1"
    work = Path("/tmp/hedgefund-drill-20261203-selftest")
    work.mkdir(parents=True, exist_ok=True)
    store = Store(work / "self.db")
    order = _stop_order(store, 2.92)
    assert order["order_type"] == "STOP_LOSS_LIMIT"
    assert order["time_in_force"] == "DAY"
    assert order["stop_price"] == "1.46"
    price = sell_limit_price(2.92)
    body = limit_replace(client_order_id=order["client_order_id"], quantity=1, limit_price=price)
    assert body["order_type"] == "LIMIT"
    assert body["limit_price"] == "2.87"
    assert body["client_order_id"] == order["client_order_id"]
    thursday = job_spec(THURSDAY)
    friday = job_spec(FRIDAY)
    assert thursday["StartCalendarInterval"] == {"Month": 12, "Day": 3, "Hour": 8, "Minute": 31}
    assert friday["StartCalendarInterval"] == {"Month": 12, "Day": 4, "Hour": 8, "Minute": 31}
    assert thursday["RunAtLoad"] is False
    assert "KeepAlive" not in thursday
    assert thursday["ProgramArguments"][-1] == "--scheduled"
    assert thursday["ProgramArguments"][0].endswith(".venv-webull/bin/python")
    assert thursday["Label"] == "com.hedgefund.drill-20261203"
    assert friday["Label"] == "com.hedgefund.drill-20261204"
    assert "paperbot" not in thursday["Label"] and "webull" not in thursday["Label"]
    assert SUFFIX == "5FNA" and FORBIDDEN == "3I9A"
    assert POLL_S == 10
    assert (DEADLINE - START).total_seconds() == 13 * 60
    assert str(WORK).startswith("/tmp/")
    assert "webull_exec.db" not in str(WORK)
    print("self-test ok")


def main() -> int:
    if "--self-test" in sys.argv:
        self_test()
        return 0
    if "--install" in sys.argv:
        code = install_thursday()
        print(f"thursday drill load exit={code}")
        return code
    if "--scheduled" not in sys.argv:
        print("not scheduled; refusing to trade")
        return 2
    today = _now().date().isoformat()
    if today not in {THURSDAY, FRIDAY}:
        remove_job()
        _write([f"wrong day {today}; job removed; no order"])
        return 2
    apply_day(today)
    try:
        return run()
    finally:
        remove_job()


if __name__ == "__main__":
    raise SystemExit(main())
