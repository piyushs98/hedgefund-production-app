"""Follow the paper book. Decisions are tested with a fake broker."""

from __future__ import annotations

from datetime import datetime, timezone

from webull_exec.clock import at_or_after, entry_block, flat_at, now_ct
from webull_exec.envfile import set_mode_off
from webull_exec.mode import orders_allowed
from webull_exec.limits import (
    DAILY_STOP_R,
    ENTRY_WAIT_S,
    EXIT_CRITICAL_S,
    EXIT_REPRICE_S,
    MAX_OPEN,
    MAX_PREMIUM,
    TICKERS,
    account_equity,
    configured_stop_type,
    cumulative_loss_cap,
    daily_loss_limit,
    equity_line,
    floor_level,
    entry_limit_price,
    money,
    other_stop_type,
    review_level,
    stop_limit_price,
)
from webull_exec.orders import entry_limit, protective_stop, sell_limit

HALT_NAME = "webull_exec.halt"


def _utc(now: datetime) -> str:
    current = now_ct(now)
    return current.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _elapsed(now: datetime, stamp: str | None) -> float | None:
    if not stamp:
        return None
    start = datetime.fromisoformat(stamp)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    current = now if now.tzinfo is not None else now_ct(now)
    return (current - start).total_seconds()


def _same(pos: dict, intent: dict) -> bool:
    try:
        return (
            str(pos.get("ticker") or "").upper() == str(intent.get("ticker") or "").upper()
            and str(pos.get("option_type") or "").upper().startswith(str(intent.get("option_type") or "X")[:1])
            and abs(float(pos.get("strike")) - float(intent.get("strike"))) < 0.001
            and str(pos.get("expiration") or "")[:10] == str(intent.get("expiration") or "")[:10]
        )
    except (TypeError, ValueError):
        return False


_MISS_TEXT = {
    "unfilled_60s": "unfilled 60 s",
    "unfilled_90s": "unfilled 90 s",
    "after_1345": "after 13:45",
    "daily_stop": "daily stop",
    "paper_close": "paper close",
    "stop_hit": "stop hit",
    "score": "score below 80",
}


def _contract(obj) -> str:
    if isinstance(obj, dict):
        ticker = obj.get("ticker")
        expiration = obj.get("expiration")
        option_type = obj.get("option_type")
        strike = obj.get("strike")
    else:
        ticker = obj.ticker
        expiration = obj.expiration
        option_type = obj.option_type
        strike = obj.strike
    kind = str(option_type or "").upper()
    if kind.startswith("C"):
        kind = "CALL"
    elif kind.startswith("P"):
        kind = "PUT"
    try:
        strike_s = f"{float(strike):g}"
    except (TypeError, ValueError):
        strike_s = str(strike)
    return f"{ticker} {str(expiration or '')[:10]} {kind} {strike_s}"


def _score(value) -> str:
    if value is None or value == "":
        return "n/a"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number == int(number):
        return str(int(number))
    return f"{number:.1f}"


def _signed_dollars(value) -> str:
    if value is None:
        return "n/a"
    number = float(value)
    sign = "+" if number >= 0 else "-"
    return f"{sign}${abs(number):,.2f}"


def _signed_r(value) -> str:
    if value is None:
        return "n/a"
    return f"{float(value):+.2f}"


def _parse_stamp(stamp) -> datetime | None:
    if stamp is None or stamp == "":
        return None
    if isinstance(stamp, datetime):
        return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)
    if isinstance(stamp, (int, float)):
        number = float(stamp)
        if number > 10_000_000_000:
            number = number / 1000.0
        return datetime.fromtimestamp(number, tz=timezone.utc)
    raw = str(stamp).strip()
    if raw.isdigit():
        return _parse_stamp(float(raw))
    raw = raw.replace("Z", "+00:00")
    if raw.endswith("+0000"):
        raw = raw[:-5] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _age_text(now: datetime, stamp) -> str:
    parsed = _parse_stamp(stamp)
    if parsed is None:
        return "n/a"
    current = now if now.tzinfo is not None else now_ct(now)
    seconds = (current - parsed).total_seconds()
    if seconds < 0:
        seconds = 0
    return f"{int(round(seconds))}s"


def _px(value) -> str:
    try:
        if value is None or value == "":
            return "n/a"
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return "n/a"


def _quote_clause(now: datetime, yahoo_bid, yahoo_ask, yahoo_at, snap: dict | None) -> str:
    snap = snap or {}
    return (
        f"yahoo {_px(yahoo_bid)}/{_px(yahoo_ask)} age {_age_text(now, yahoo_at)} "
        f"webull {_px(snap.get('bid'))}/{_px(snap.get('ask'))} age {_age_text(now, snap.get('quote_time'))}"
    )


def _describe(positions: list[dict], orders: list[dict]) -> str:
    parts = []
    for pos in positions:
        parts.append(
            f"{pos.get('ticker')} {pos.get('expiration')} {pos.get('option_type')} "
            f"{pos.get('strike')} x{pos.get('qty')}"
        )
    if orders:
        parts.append(f"{len(orders)} open orders")
    return "; ".join(parts) if parts else "empty"


class Engine:
    def __init__(self, broker, store, notify, paper_opens, paper_close, env_path=None, halt_path=None):
        self.broker = broker
        self.store = store
        self.notify = notify
        self.paper_opens = paper_opens
        self.paper_close = paper_close
        self.env_path = env_path
        self.halt_path = halt_path
        self.boot_done = False
        self.boot_clearing = False
        self.baseline: set[str] = set()
        self._last_reconcile: datetime | None = None
        self._last_heartbeat: datetime | None = None
        self._sweep_marked = False
        self._sweep_open = False

    def boot(self, now: datetime) -> None:
        self.baseline = {row.trade_id for row in self.paper_opens()}
        positions = self.broker.positions()
        orders = self.broker.open_orders()
        if positions or orders:
            self.boot_clearing = True
            self.notify.critical(
                "boot-open",
                "boot found broker positions or orders and is flattening them. " + _describe(positions, orders),
            )
            self._cancel_orders(orders)
            self._sell_positions(positions, now, intent_name="boot")
        for row in self.store.open_intents():
            row["state"] = "boot_flattened"
            row["miss_reason"] = "boot"
            self.store.upsert_intent(row)
            self._note_miss(row, "boot")
        self.boot_done = True
        self._last_reconcile = now
        self._last_heartbeat = now
        self.notify.heartbeat()

    def tick(self, now: datetime) -> None:
        if not self.boot_done:
            self.boot(now)
        self._maybe_heartbeat(now)
        if self.store.killed():
            return
        if self.boot_clearing:
            self._finish_boot(now)
            if self.boot_clearing:
                return
        self._clock(now)
        self._entries(now)
        self._manage(now)
        self._finish_sweep(now)
        self._maybe_reconcile(now)
        self._loss_caps(now)

    def _finish_boot(self, now: datetime) -> None:
        positions = self.broker.positions()
        orders = self.broker.open_orders()
        if not positions and not orders:
            self.boot_clearing = False
            return
        self._cancel_orders(orders)
        self._sell_positions(positions, now, intent_name="boot")
        if _elapsed(now, self.store.get_control("boot_started")) is None:
            self.store.set_control("boot_started", _utc(now))
        age = _elapsed(now, self.store.get_control("boot_started")) or 0
        if age >= EXIT_CRITICAL_S:
            self.notify.critical(
                "boot-stuck",
                "boot flatten still open after 2 min. " + _describe(positions, orders),
            )

    def _entries(self, now: datetime) -> None:
        if self.store.disabled() or not orders_allowed():
            return
        blocked = entry_block(now)
        if blocked:
            if blocked == "after_1345":
                self._miss_unseen("after_1345", now)
            return
        day = now_ct(now).date().isoformat()
        r_today = self.store.daily_r(day)
        if r_today <= DAILY_STOP_R:
            self.notify.critical(f"daily-stop-{day}", f"daily R {r_today:.3f} blocks new entries")
            self._miss_unseen("daily_stop", now)
            return
        loss = self.store.daily_pnl(day)
        if loss <= daily_loss_limit():
            self.notify.critical(f"daily-stop-{day}", f"daily loss {loss:.2f} blocks new entries")
            self._miss_unseen("daily_stop", now)
            return
        open_n = len(self.store.open_intents())
        for paper in self.paper_opens():
            if paper.trade_id in self.baseline or paper.trade_id in self.store.known_ids():
                continue
            reason = self._skip_reason(paper, open_n, day)
            if reason:
                self._miss(paper, reason, now)
                continue
            self._submit_entry(paper, now)
            open_n += 1

    def _skip_reason(self, paper, open_n: int, session_day: str) -> str | None:
        if str(paper.expiration or "")[:10] == session_day:
            return "expiry-day"
        if paper.ticker not in TICKERS:
            return "ticker"
        if paper.entry_score is None or paper.entry_score < 80:
            return "score"
        if paper.entry_ask is None or paper.entry_ask <= 0 or paper.entry_ask > MAX_PREMIUM:
            return "premium"
        if paper.stop_loss is None or paper.stop_loss <= 0 or paper.stop_loss >= paper.entry_ask:
            return "stop"
        if open_n >= MAX_OPEN:
            return "max_open"
        debit = abs(float(paper.entry_ask)) * 100.0
        equity = account_equity(self.store.cumulative_pnl())
        if round(self._committed_debit() + debit, 2) > round(equity, 2):
            return "buying_power"
        return None

    def _committed_debit(self) -> float:
        """Premium already committed on open intents. One contract each."""
        total = 0.0
        for row in self.store.open_intents():
            raw = row.get("fill_price")
            if raw is None or raw == "":
                raw = row.get("entry_ask")
            try:
                total += abs(float(raw)) * 100.0
            except (TypeError, ValueError):
                continue
        return total

    def _miss(self, paper, reason: str, now: datetime | None = None, snap: dict | None = None) -> None:
        self.store.upsert_intent(
            {
                "trade_id": paper.trade_id,
                "ticker": paper.ticker,
                "option_type": paper.option_type,
                "strike": paper.strike,
                "expiration": paper.expiration,
                "entry_ask": paper.entry_ask,
                "stop_price": paper.stop_loss,
                "entry_score": paper.entry_score,
                "state": "miss",
                "miss_reason": reason,
                "combo": 0,
                "repriced": 0,
            }
        )
        print(f"[webull] miss {paper.ticker} {paper.trade_id} {reason}")
        self._note_miss(paper, reason, now, snap)

    def _miss_unseen(self, reason: str, now: datetime | None = None) -> None:
        for paper in self.paper_opens():
            if paper.trade_id in self.baseline or paper.trade_id in self.store.known_ids():
                continue
            self._miss(paper, reason, now)

    def _note_miss(self, obj, reason: str, now: datetime | None = None, snap: dict | None = None) -> None:
        moment = now or now_ct()
        if snap is None:
            snap = self._option_quote(obj)
        bid, ask, quoted_at = self._yahoo_parts(obj)
        clause = _quote_clause(moment, bid, ask, quoted_at, snap)
        self.notify.note(f"MISSED: {_contract(obj)} {_MISS_TEXT.get(reason, reason)} {clause}")

    def _yahoo_parts(self, obj):
        trade_id = obj.trade_id if hasattr(obj, "trade_id") else (obj.get("trade_id") if isinstance(obj, dict) else None)
        if trade_id:
            for paper in self.paper_opens():
                if paper.trade_id == trade_id:
                    return paper.entry_bid, paper.entry_ask, getattr(paper, "quoted_at", None)
        if isinstance(obj, dict):
            return obj.get("entry_bid"), obj.get("entry_ask"), obj.get("quoted_at")
        return getattr(obj, "entry_bid", None), getattr(obj, "entry_ask", None), getattr(obj, "quoted_at", None)

    def _note_filled(self, row: dict, price, now: datetime) -> None:
        elapsed = _elapsed(now, row.get("submitted_at"))
        seconds = 0 if elapsed is None else max(0, int(round(elapsed)))
        fill = "n/a"
        try:
            if price is not None and price != "":
                fill = money(float(price))
        except (TypeError, ValueError):
            fill = "n/a"
        self.notify.note(f"FILLED: {_contract(row)} fill {fill} in {seconds}s")

    def _note_stop_hit(self, row: dict, now: datetime) -> bool:
        client_id = row.get("stop_client_order_id")
        if not client_id:
            return False
        status = self.broker.order_status(client_id)
        state = str(status.get("status") or "").upper()
        qty = float(status.get("filled_qty") or 0)
        if state != "FILLED" and qty < 1:
            return False
        price = status.get("avg_price")
        if price is None or price == "":
            price = row.get("stop_price")
        self._record_flat(row, price, now, "stop_hit")
        return True

    def _submit_entry(self, paper, now: datetime) -> None:
        snap = self._option_quote(paper)
        self._save_quote(
            paper.trade_id,
            "entry",
            getattr(paper, "entry_bid", None),
            paper.entry_ask,
            snap,
        )
        limit, gap = entry_limit_price(paper.entry_ask, snap.get("ask"))
        if gap:
            self._miss(paper, gap, now, snap)
            return
        day = now_ct(now).date().strftime("%Y%m%d")
        buy_id = self.store.next_id(day, "b")
        plain = entry_limit(
            client_order_id=buy_id,
            ticker=paper.ticker,
            strike=paper.strike,
            expiration=paper.expiration,
            option_type=paper.option_type,
            entry_ask=float(limit),
        )
        row = self._row(paper, now)
        row["entry_client_order_id"] = buy_id
        row["stop_client_order_id"] = None
        row["combo"] = 0
        row["state"] = "working"
        self.store.upsert_intent(row)
        self._pending(buy_id, paper.trade_id, "entry", plain[0])
        result = self.broker.place(plain, None)
        self.store.remember_order(buy_id, paper.trade_id, "entry", plain[0], result, "ack" if result.get("ok") else "rejected")
        if result.get("ok"):
            bid, ask, quoted_at = self._yahoo_parts(paper)
            self.notify.note(
                f"ORDER: {_contract(paper)} limit {limit} score {_score(paper.entry_score)} "
                f"{_quote_clause(now, bid, ask, quoted_at, snap)}"
            )
            return
        row["state"] = "rejected"
        row["miss_reason"] = "rejected"
        self.store.upsert_intent(row)
        self._note_miss(paper, "rejected", now, snap)

    def _pending(self, client_order_id: str, trade_id: str, intent: str, request: dict) -> None:
        """Insert the id before the HTTP call so a crash cannot mint a second one."""
        self.store.remember_order(client_order_id, trade_id, intent, request, {}, "pending")

    def _row(self, paper, now: datetime) -> dict:
        return {
            "trade_id": paper.trade_id,
            "ticker": paper.ticker,
            "option_type": paper.option_type,
            "strike": paper.strike,
            "expiration": paper.expiration,
            "entry_ask": paper.entry_ask,
            "stop_price": paper.stop_loss,
            "entry_score": paper.entry_score,
            "state": "working",
            "combo": 0,
            "repriced": 0,
            "submitted_at": _utc(now),
        }

    def _manage(self, now: datetime) -> None:
        live_ids = {row.trade_id for row in self.paper_opens()}
        for row in self.store.open_intents():
            state = row["state"]
            if state == "working":
                self._manage_working(row, now, live_ids)
            elif state == "filled_unprotected":
                self._manage_unprotected(row, now, live_ids)
            elif state == "protected":
                if self._note_stop_hit(row, now):
                    continue
                if row["trade_id"] not in live_ids:
                    self._start_exit(row, now, "paper_close")
            elif state == "exiting":
                self._manage_exit(row, now)

    def _manage_working(self, row: dict, now: datetime, live_ids: set[str]) -> None:
        filled, price = self._filled(row)
        if filled:
            row["state"] = "protected" if row.get("combo") else "filled_unprotected"
            row["fill_price"] = None if price is None else str(price)
            row["filled_at"] = _utc(now)
            self.store.upsert_intent(row)
            if price is not None and row.get("entry_ask") is not None:
                self.store.add_slippage(row["entry_client_order_id"], row["trade_id"], "buy", float(row["entry_ask"]), float(price))
            self.store.mark_order(row["entry_client_order_id"], "FILLED", fill_price=row["fill_price"], filled=True)
            self._note_filled(row, price, now)
            if row["state"] == "filled_unprotected":
                self._place_stop(row, now)
            return
        status = self.broker.order_status(row["entry_client_order_id"])
        if str(status.get("status") or "").upper() == "PARTIAL":
            self._on_partial(row, status, now)
            return
        age = _elapsed(now, row.get("submitted_at")) or 0
        gone = row["trade_id"] not in live_ids and row["trade_id"] not in self.baseline
        if age >= ENTRY_WAIT_S or gone:
            self._cancel(row["entry_client_order_id"])
            if row.get("combo") and row.get("stop_client_order_id"):
                self._cancel(row["stop_client_order_id"])
            row["state"] = "miss"
            row["miss_reason"] = "unfilled_90s" if not gone else "paper_gone"
            self.store.upsert_intent(row)
            print(f"[webull] miss {row['ticker']} {row['trade_id']} {row['miss_reason']}")
            self._note_miss(row, row["miss_reason"], now)

    def _cancel(self, client_order_id: str | None) -> None:
        """Cancel, then store the order status read at that moment."""
        if not client_order_id:
            return
        self.broker.cancel(client_order_id)
        try:
            detail = self.broker.order_status(client_order_id) or {}
        except Exception:
            detail = {}
        if not isinstance(detail, dict):
            detail = {}
        state = str(detail.get("status") or "").strip().upper() or "UNKNOWN"
        self.store.mark_order(client_order_id, state, cancelled=True, response=detail)

    def _on_partial(self, row: dict, status: dict, now: datetime) -> None:
        self._cancel(row["entry_client_order_id"])
        filled_qty = float(status.get("filled_qty") or 0)
        if filled_qty >= 1:
            row["state"] = "protected" if row.get("combo") else "filled_unprotected"
            row["filled_at"] = _utc(now)
            row["fill_price"] = None if status.get("avg_price") is None else str(status.get("avg_price"))
            self.store.upsert_intent(row)
            self._note_filled(row, status.get("avg_price"), now)
            if row["state"] == "filled_unprotected":
                self._place_stop(row, now)
            return
        row["state"] = "miss"
        row["miss_reason"] = "partial"
        self.store.upsert_intent(row)
        print(f"[webull] miss {row['ticker']} {row['trade_id']} partial")
        self._note_miss(row, "partial")

    def _filled(self, row: dict) -> tuple[bool, float | None]:
        status = self.broker.order_status(row["entry_client_order_id"])
        state = str(status.get("status") or "").upper()
        filled_qty = float(status.get("filled_qty") or 0)
        if state == "FILLED" or filled_qty >= 1:
            return True, status.get("avg_price")
        for pos in self.broker.positions():
            if _same(pos, row) and int(pos.get("qty") or 0) != 0:
                return True, status.get("avg_price")
        return False, None

    def _place_stop(self, row: dict, now: datetime) -> None:
        if row.get("miss_reason") == "no_broker_stop":
            return
        preferred = configured_stop_type()
        if self._send_stop(row, now, preferred, fallback=False):
            return
        if self._send_stop(row, now, other_stop_type(preferred), fallback=True):
            return
        row["state"] = "filled_unprotected"
        row["miss_reason"] = "no_broker_stop"
        self.store.upsert_intent(row)
        self.notify.critical(f"stop-{row['trade_id']}", "POSITION WITHOUT BROKER STOP")

    def _send_stop(self, row: dict, now: datetime, order_type: str, fallback: bool = False) -> bool:
        day = now_ct(now).date().strftime("%Y%m%d")
        stop_id = self.store.next_id(day, "s")
        limit = stop_limit_price(float(row["stop_price"]))
        payload = protective_stop(
            client_order_id=stop_id,
            ticker=row["ticker"],
            strike=float(row["strike"]),
            expiration=row["expiration"],
            option_type=row["option_type"],
            stop_price=float(row["stop_price"]),
            stop_limit=limit,
            order_type=order_type,
        )
        self._pending(stop_id, row["trade_id"], "stop", payload[0])
        result = self.broker.place(payload, None)
        self.store.remember_order(stop_id, row["trade_id"], "stop", payload[0], result, "ack" if result.get("ok") else "rejected")
        row["stop_client_order_id"] = stop_id
        if result.get("ok"):
            row["state"] = "protected"
            row["miss_reason"] = None
            self.store.upsert_intent(row)
            stop = money(float(row["stop_price"]))
            if order_type == "STOP_LOSS":
                prices = f"stop {stop}"
            else:
                prices = f"stop {stop} limit {money(stop_limit_price(float(row['stop_price'])))}"
            tail = " fallback" if fallback else ""
            self.notify.note(f"STOP SET: {_contract(row)} {order_type} {prices}{tail}")
            return True
        row["state"] = "filled_unprotected"
        self.store.upsert_intent(row)
        return False

    def _manage_unprotected(self, row: dict, now: datetime, live_ids: set[str]) -> None:
        if self._note_stop_hit(row, now):
            return
        if row.get("miss_reason") == "no_broker_stop":
            if row["trade_id"] not in live_ids:
                fresh = self.store.intent(row["trade_id"]) or row
                self._start_exit(fresh, now, "paper_close")
            return
        status = {}
        if row.get("stop_client_order_id"):
            status = self.broker.order_status(row["stop_client_order_id"])
        if str(status.get("status") or "").upper() in ("WORKING", "ACK", "PENDING", "SUBMITTED"):
            row["state"] = "protected"
            self.store.upsert_intent(row)
            return
        self._place_stop(row, now)
        if row["trade_id"] not in live_ids:
            fresh = self.store.intent(row["trade_id"]) or row
            self._start_exit(fresh, now, "paper_close")

    def _option_quote(self, paper_or_row) -> dict:
        fn = getattr(self.broker, "snapshot_option", None)
        if fn is None:
            return {}
        try:
            snap = fn(
                paper_or_row.ticker if hasattr(paper_or_row, "ticker") else paper_or_row["ticker"],
                paper_or_row.expiration if hasattr(paper_or_row, "expiration") else paper_or_row["expiration"],
                paper_or_row.option_type if hasattr(paper_or_row, "option_type") else paper_or_row["option_type"],
                float(paper_or_row.strike if hasattr(paper_or_row, "strike") else paper_or_row["strike"]),
            )
        except Exception:
            return {}
        return snap if isinstance(snap, dict) else {}

    def _save_quote(self, trade_id: str, side: str, yahoo_bid, yahoo_ask, snap: dict) -> None:
        """Store the two quotes. The order price is chosen by the caller."""
        self.store.add_quote(
            trade_id,
            side,
            yahoo_bid,
            yahoo_ask,
            snap.get("bid"),
            snap.get("ask"),
            snap.get("quote_time"),
            snap.get("symbol"),
        )

    def _start_exit(self, row: dict, now: datetime, why: str) -> None:
        if why in ("paper_close", "flatten"):
            row["miss_reason"] = why
        if row.get("stop_client_order_id"):
            self._cancel(row["stop_client_order_id"])
        close = self.paper_close(row["trade_id"])
        yahoo_bid = None if close is None else close.exit_bid
        snap = self._option_quote(row)
        self._save_quote(row["trade_id"], "exit", yahoo_bid, None, snap)
        bid = yahoo_bid
        if bid is None or bid <= 0:
            bid = snap.get("bid")
        if bid is None or bid <= 0:
            self.notify.critical(f"nobid-{row['trade_id']}", f"no exit bid for {row['ticker']} {row['trade_id']} ({why})")
            row["state"] = "exiting"
            row["exit_started_at"] = row.get("exit_started_at") or _utc(now)
            self.store.upsert_intent(row)
            return
        self._send_exit(row, now, float(bid), why)

    def _send_exit(self, row: dict, now: datetime, limit: float, why: str) -> None:
        day = now_ct(now).date().strftime("%Y%m%d")
        kind = "r" if row.get("exit_client_order_id") else "x"
        if why == "flatten":
            kind = "f"
        exit_id = self.store.next_id(day, kind)
        payload = sell_limit(
            client_order_id=exit_id,
            ticker=row["ticker"],
            strike=float(row["strike"]),
            expiration=row["expiration"],
            option_type=row["option_type"],
            limit_price=limit,
        )
        self._pending(exit_id, row["trade_id"], "exit", payload[0])
        result = self.broker.place(payload, None)
        self.store.remember_order(exit_id, row["trade_id"], "exit", payload[0], result, "ack" if result.get("ok") else "rejected")
        row["exit_client_order_id"] = exit_id
        row["exit_limit"] = limit
        row["state"] = "exiting"
        row["exit_started_at"] = row.get("exit_started_at") or _utc(now)
        row["exit_order_at"] = _utc(now)
        row["paper_exit_bid"] = limit
        self.store.upsert_intent(row)

    def _manage_exit(self, row: dict, now: datetime) -> None:
        status = self.broker.order_status(row["exit_client_order_id"]) if row.get("exit_client_order_id") else {"status": "UNKNOWN", "filled_qty": 0}
        state = str(status.get("status") or "").upper()
        if state == "FILLED" or float(status.get("filled_qty") or 0) >= 1:
            self._record_flat(row, status.get("avg_price"), now, row.get("miss_reason"))
            return
        still = any(_same(pos, row) for pos in self.broker.positions())
        if row.get("exit_client_order_id") and not still and state in ("CANCELLED", "CANCELED", "FILLED"):
            self._record_flat(row, status.get("avg_price") or row.get("exit_limit"), now, row.get("miss_reason"))
            return
        age_order = _elapsed(now, row.get("exit_order_at")) or 0
        age_exit = _elapsed(now, row.get("exit_started_at")) or 0
        if not row.get("repriced") and age_order >= EXIT_REPRICE_S and row.get("exit_client_order_id"):
            self._cancel(row["exit_client_order_id"])
            snap = self._option_quote(row)
            self._save_quote(row["trade_id"], "exit", row.get("paper_exit_bid"), None, snap)
            fresh = snap.get("bid")
            limit = fresh if fresh and fresh > 0 else row.get("paper_exit_bid") or row.get("exit_limit")
            row["repriced"] = 1
            self.store.upsert_intent(row)
            if limit:
                self._send_exit(row, now, float(limit), "reprice")
            return
        if age_exit >= EXIT_CRITICAL_S:
            self.notify.critical(
                f"exit-{row['trade_id']}",
                f"still open 2 min after exit {row['ticker']} {row['expiration']} {row['option_type']} {row['strike']}",
            )

    def _record_flat(self, row: dict, fill_price, now: datetime, reason: str | None = None) -> None:
        price = None
        try:
            if fill_price is not None and fill_price != "":
                price = float(fill_price)
        except (TypeError, ValueError):
            price = None
        if price is not None and row.get("paper_exit_bid") is not None:
            self.store.add_slippage(row.get("exit_client_order_id") or "", row["trade_id"], "sell", float(row["paper_exit_bid"]), price)
        entry = float(row["entry_ask"]) if row.get("entry_ask") is not None else None
        pnl = None if price is None or entry is None else (price - entry) * 100.0
        risk = None
        if entry is not None and row.get("stop_price") is not None:
            risk = (entry - float(row["stop_price"])) * 100.0
        r_multiple = None if pnl is None or not risk else pnl / risk
        if pnl is not None:
            self.store.add_realized(row["trade_id"], now_ct(now).date().isoformat(), pnl, r_multiple)
        if row.get("exit_client_order_id"):
            self.store.mark_order(row["exit_client_order_id"], "FILLED", fill_price=None if price is None else str(price), filled=True)
        row["state"] = "flat"
        row["fill_price"] = None if price is None else str(price)
        label_key = reason or row.get("miss_reason") or "paper_close"
        if label_key in ("paper_close", "flatten", "stop_hit"):
            row["miss_reason"] = label_key
        self.store.upsert_intent(row)
        label = _MISS_TEXT.get(label_key, label_key)
        self.notify.note(
            f"CLOSED: {_contract(row)} exit {'n/a' if price is None else money(price)} "
            f"{label} pnl {_signed_dollars(pnl)} R {_signed_r(r_multiple)} "
            f"{equity_line(self.store.cumulative_pnl())}"
        )

    def _clock(self, now: datetime) -> None:
        ct = now_ct(now)
        day = ct.date()
        day_s = day.isoformat()
        if at_or_after(now, flat_at(day)) and not self.store.saw_flatten(day_s):
            self.store.mark_flatten(day_s)
            self._flatten_all(now)
        sweep = flat_at(day).hour * 60 + flat_at(day).minute + 5
        wall = ct.hour * 60 + ct.minute
        self._sweep_marked = False
        self._sweep_open = False
        if wall >= sweep and not self.store.saw_sweep(day_s):
            self.store.mark_sweep(day_s)
            self._sweep_marked = True
            positions = self.broker.positions()
            self._sweep_open = bool(positions)
            if positions:
                self.notify.critical("sweep-" + day_s, "sweep still open. " + _describe(positions, []))

    def _finish_sweep(self, now: datetime) -> None:
        """Report after exits booked on this tick are in the realized P&L."""
        if not self._sweep_marked:
            return
        ct = now_ct(now)
        line = equity_line(self.store.cumulative_pnl())
        day_s = ct.date().isoformat()
        if not self._sweep_open:
            self.notify.info("sweep-" + day_s, f"FLAT CONFIRMED (0 positions) {line}")
        report_key = "report:" + day_s
        if self.store.get_control(report_key) != "1":
            self.store.set_control(report_key, "1")
            self.notify.info("report-" + day_s, f"DAILY {day_s} {line}")
        if ct.weekday() != 4:
            return
        week = ct.strftime("%G-W%V")
        week_key = "week:" + week
        if self.store.get_control(week_key) != "1":
            self.store.set_control(week_key, "1")
            self.notify.info("week-" + week, f"WEEKLY {week} {line}")

    def _flatten_all(self, now: datetime) -> None:
        for row in list(self.store.open_intents()):
            if row["state"] == "working":
                self.broker.cancel(row["entry_client_order_id"])
                if row.get("stop_client_order_id"):
                    self.broker.cancel(row["stop_client_order_id"])
                row["state"] = "miss"
                row["miss_reason"] = "flatten"
                self.store.upsert_intent(row)
                self._note_miss(row, "flatten")
            elif row["state"] in ("protected", "filled_unprotected"):
                self._start_exit(row, now, "flatten")

    def _maybe_reconcile(self, now: datetime) -> None:
        if self._last_reconcile is not None and (_elapsed(now, _utc(self._last_reconcile)) or 0) < 60:
            return
        self._last_reconcile = now
        problems = reconcile(self.store.open_intents(), self.broker.positions(), self.broker.open_orders(), now)
        if problems:
            self.notify.critical("reconcile", "; ".join(problems))

    def _maybe_heartbeat(self, now: datetime) -> None:
        if self._last_heartbeat is not None and (_elapsed(now, _utc(self._last_heartbeat)) or 0) < 60:
            return
        self._last_heartbeat = now
        self.notify.heartbeat()

    def _disable(self) -> bool:
        """Turn the executor off once. False when it was already off."""
        if self.store.disabled():
            return False
        self.store.set_control("disabled", "1")
        self._write_halt()
        if self.env_path is not None:
            set_mode_off(self.env_path)
        return True

    def _loss_caps(self, now: datetime) -> None:
        pnl = self.store.cumulative_pnl()
        equity = account_equity(pnl)
        line = equity_line(pnl)
        if pnl <= cumulative_loss_cap() and self._disable():
            self.notify.critical("loss-cap", f"cumulative loss {pnl:.2f} disables the executor")
        if equity <= floor_level():
            self._disable()
            self.notify.critical("account-floor", f"account floor {line}")
        elif equity <= review_level():
            self.notify.critical("account-review", f"account review {line}")

    def _write_halt(self) -> None:
        if self.halt_path is None:
            return
        self.halt_path.parent.mkdir(parents=True, exist_ok=True)
        self.halt_path.write_text("disabled\n", encoding="utf-8")

    def _cancel_orders(self, orders: list[dict]) -> None:
        for order in orders:
            client_order_id = order.get("client_order_id")
            if client_order_id:
                self.broker.cancel(client_order_id)

    def _sell_positions(self, positions: list[dict], now: datetime, intent_name: str) -> None:
        day = now_ct(now).date().strftime("%Y%m%d")
        for pos in positions:
            if not pos.get("ticker") or pos.get("strike") is None or not pos.get("expiration"):
                self.notify.critical("boot-unknown", "open position missing contract fields")
                continue
            bid = self.broker.snapshot_bid(pos["ticker"], pos["expiration"], pos.get("option_type") or "CALL", float(pos["strike"]))
            if bid is None or bid <= 0:
                self.notify.critical(
                    f"{intent_name}-nobid-{pos.get('ticker')}",
                    f"no bid to flatten {pos.get('ticker')} {pos.get('expiration')} {pos.get('option_type')} {pos.get('strike')}",
                )
                continue
            exit_id = self.store.next_id(day, "f")
            payload = sell_limit(
                client_order_id=exit_id,
                ticker=pos["ticker"],
                strike=float(pos["strike"]),
                expiration=pos["expiration"],
                option_type=pos.get("option_type") or "CALL",
                limit_price=float(bid),
            )
            self._pending(exit_id, intent_name, "flatten", payload[0])
            result = self.broker.place(payload, None)
            self.store.remember_order(exit_id, intent_name, "flatten", payload[0], result, "ack" if result.get("ok") else "rejected")


def reconcile(intents: list[dict], positions: list[dict], orders: list[dict], now: datetime) -> list[str]:
    """Return mismatch descriptions. Orders younger than 15s are not required yet."""
    mature = []
    for row in intents:
        age = _elapsed(now, row.get("submitted_at"))
        if age is not None and age < 15:
            continue
        mature.append(row)
    held = ("protected", "filled_unprotected", "exiting")
    expected_pos = [row for row in intents if row["state"] in held]
    mature_pos = [row for row in mature if row["state"] in held]
    expected_ids = set()
    for row in intents:
        if row["state"] == "working" and row.get("entry_client_order_id"):
            expected_ids.add(row["entry_client_order_id"])
            if row.get("combo") and row.get("stop_client_order_id"):
                expected_ids.add(row["stop_client_order_id"])
        if row["state"] == "protected" and row.get("stop_client_order_id"):
            expected_ids.add(row["stop_client_order_id"])
        if row["state"] == "exiting" and row.get("exit_client_order_id"):
            expected_ids.add(row["exit_client_order_id"])
    problems = []
    for pos in positions:
        if not any(_same(pos, row) for row in expected_pos):
            problems.append(
                f"broker position without a book row {pos.get('ticker')} {pos.get('expiration')} "
                f"{pos.get('option_type')} {pos.get('strike')} x{pos.get('qty')}"
            )
    for row in mature_pos:
        if not any(_same(pos, row) for pos in positions):
            problems.append(f"book row without a broker position {row.get('ticker')} {row.get('trade_id')}")
    for order in orders:
        client_order_id = order.get("client_order_id")
        if client_order_id and client_order_id not in expected_ids:
            problems.append(f"open order without a book row {client_order_id}")
    return problems
