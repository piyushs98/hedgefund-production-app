"""Print one sandbox option snapshot per symbol. No orders and no account.

Each stdout line is one JSON object: symbol, bid, ask, quote_time,
delay_minutes, status. Credentials and account ids are not printed.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from webull_exec.broker import BrokerError, SdkBroker  # noqa: E402
from webull_exec.envfile import load_dotenv  # noqa: E402


def main(symbols: list[str]) -> int:
    load_dotenv(ROOT / ".env")
    key = (os.environ.get("WEBULL_SANDBOX_APP_KEY") or "").strip()
    secret = (os.environ.get("WEBULL_SANDBOX_APP_SECRET") or "").strip()
    if not key or not secret:
        print(json.dumps({"error": "sandbox credentials missing"}))
        return 2
    broker = SdkBroker(key, secret, sandbox=True)
    try:
        broker.connect_market_data()
    except BrokerError as exc:
        print(json.dumps({"error": "auth", "status": exc.status}))
        return 1
    code = 0
    for symbol in symbols:
        try:
            snap = broker.snapshot(symbol)
        except BrokerError as exc:
            code = 1
            print(json.dumps({"symbol": symbol, "error": "snapshot", "status": exc.status}))
            continue
        print(json.dumps({
            "symbol": snap.get("symbol") or symbol,
            "bid": snap.get("bid"),
            "ask": snap.get("ask"),
            "quote_time": snap.get("quote_time"),
            "delay_minutes": snap.get("delay_minutes"),
            "status": snap.get("status"),
        }, default=str))
    return code


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(json.dumps({"error": "symbol required"}))
        raise SystemExit(2)
    raise SystemExit(main(sys.argv[1:]))
