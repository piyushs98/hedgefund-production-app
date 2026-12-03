"""Count real Yahoo HTTP sends. Monitoring only.

A synthetic crumb 429 and the shadow-pause response are not sends.
The request path only increments memory. Disk writes happen on a
short timer and when the evening line is built. A store failure
does not change the send.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time
from datetime import datetime
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

SHADOW_TICKERS = frozenset({"AMD", "XLF", "TLT", "SPCX"})
ENDPOINTS = ("chain", "expiry", "chart", "quote", "spark", "news", "other")
ROLES = ("live", "shadow", "tickers")
EMPTY_CLAUSE = "yahoo live 0 / shadow 0 / tickers 0 / errors 0"
_CHICAGO = ZoneInfo("America/Chicago")
_FLUSH_EVERY_S = 15.0
_STORE_TIMEOUT_S = 0.05

_lock = threading.Lock()
_counts: dict[tuple, int] = {}
_last_flush = 0.0
_flush_fail = ""


def reset_for_tests() -> None:
    global _last_flush, _flush_fail
    with _lock:
        _counts.clear()
        _last_flush = 0.0
        _flush_fail = ""


def _under_test() -> bool:
    for name in sys.modules:
        if name == "tests" or name.startswith("tests."):
            return True
        if "." not in name and name.startswith("test_"):
            return True
    return False


def endpoint_of(url, kwargs=None) -> str:
    """One of chain, expiry, chart, quote, spark, news, other."""
    text = str(url or "").lower()
    params = _params(kwargs)
    if "/finance/options/" in text:
        dated = "date=" in text or _present(params.get("date"))
        return "expiry" if dated else "chain"
    if "/finance/chart/" in text or "/v8/finance/chart" in text:
        return "chart"
    if "quotesummary" in text or "/finance/quote" in text:
        return "quote"
    if "/finance/spark" in text or text.rstrip("/").endswith("/spark"):
        return "spark"
    if (
        "media.yahoo.com" in text
        or "graphql" in text
        or "/news" in text
        or _news_body(kwargs)
    ):
        return "news"
    return "other"


def mentions_shadow_ticker(url, kwargs=None) -> bool:
    return bool(_symbols(url, kwargs) & SHADOW_TICKERS)


def note_send(url, kwargs, status, *, role: str, raised: bool = False, now=None) -> None:
    """Record one real send. Never raises."""
    try:
        if "yahoo" not in str(url or "").lower():
            return
        code = _status_code(status, raised)
        endpoint = endpoint_of(url, kwargs)
        if endpoint not in ENDPOINTS:
            endpoint = "other"
        if role not in ROLES:
            role = "live"
        minute = _minute(now)
        key = (minute, role, endpoint, code)
        with _lock:
            _counts[key] = _counts.get(key, 0) + 1
        if not _under_test():
            _maybe_flush()
    except Exception:
        return


def session_clause(day, db_path=None) -> str:
    """SESSION_FINAL field. Errors are included in the three role totals."""
    try:
        live, shadow, tickers, errors = _totals(day, db_path, persist=True)
        text = (
            f"yahoo live {live} / shadow {shadow} / "
            f"tickers {tickers} / errors {errors}"
        )
    except Exception:
        text = EMPTY_CLAUSE
    if "|" in text or not text.startswith("yahoo live "):
        return EMPTY_CLAUSE
    return text


def hourly_lines(day=None, db_path=None, *, persist: bool = False) -> list:
    """Evening table. Read-only unless persist is true."""
    try:
        session = _day_text(day) or _latest_day(db_path)
        rows = _rows_for(session, db_path, persist=persist)
    except Exception as exc:
        return [
            "YAHOO REQUESTS  (monitoring only; not a live rule)",
            f"  unavailable ({type(exc).__name__})",
        ]
    header = "YAHOO REQUESTS  (monitoring only; not a live rule)"
    if session is None and not rows:
        return [header, "  no sends stored"]
    label = session or "unknown"
    if not rows:
        return [header, f"  {label}", "  no sends stored"]
    by_hour: dict[str, dict] = {}
    details: list[tuple] = []
    for minute, role, endpoint, status, calls in rows:
        hour = str(minute)[11:13]
        bucket = by_hour.setdefault(hour, _blank())
        _add(bucket, role, endpoint, status, calls)
        if _is_error(status) and calls:
            details.append((hour, role, endpoint, int(status), int(calls)))
    lines = [
        header,
        f"  {label}",
        "  errors are included in live, shadow, and tickers",
        "   CT  live  shadow  tickers  errors | chain expiry chart quote spark news other",
    ]
    grand = _blank()
    for hour in sorted(by_hour):
        bucket = by_hour[hour]
        _add_bucket(grand, bucket)
        lines.append(_row(hour, bucket))
    lines.append(_row("all", grand))
    for hour, role, endpoint, status, calls in sorted(details):
        lines.append(f"  {hour} {role} {endpoint} {status} x{calls}")
    return lines


def flush(db_path=None) -> None:
    """Write absolute per-minute counts. A locked database is skipped."""
    global _last_flush, _flush_fail
    if db_path is None and _under_test():
        return
    path = db_path or _default_db()
    if not path:
        return
    with _lock:
        rows = list(_counts.items())
    if not rows:
        _last_flush = time.monotonic()
        return
    try:
        conn = sqlite3.connect(path, timeout=_STORE_TIMEOUT_S)
        try:
            conn.execute(f"PRAGMA busy_timeout={int(_STORE_TIMEOUT_S * 1000)}")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS yahoo_request_minute (
                    minute TEXT NOT NULL,
                    role TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    http_status INTEGER NOT NULL,
                    calls INTEGER NOT NULL,
                    PRIMARY KEY (minute, role, endpoint, http_status)
                )
                """
            )
            conn.executemany(
                """
                INSERT INTO yahoo_request_minute (
                    minute, role, endpoint, http_status, calls
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(minute, role, endpoint, http_status)
                DO UPDATE SET calls=excluded.calls
                """,
                [
                    (minute, role, endpoint, int(status), int(calls))
                    for (minute, role, endpoint, status), calls in rows
                ],
            )
            conn.commit()
        finally:
            conn.close()
        _last_flush = time.monotonic()
        _flush_fail = ""
    except Exception as exc:
        name = type(exc).__name__
        if name != _flush_fail:
            _flush_fail = name
            print(f"[Yahoo] request counter store failed: {name}")


def _maybe_flush() -> None:
    if time.monotonic() - _last_flush < _FLUSH_EVERY_S:
        return
    flush()


def _totals(day, db_path, *, persist: bool) -> tuple:
    rows = _rows_for(_day_text(day), db_path, persist=persist)
    live = shadow = tickers = errors = 0
    for _minute, role, _endpoint, status, calls in rows:
        count = int(calls or 0)
        if role == "live":
            live += count
        elif role == "shadow":
            shadow += count
        elif role == "tickers":
            tickers += count
        if _is_error(status):
            errors += count
    return live, shadow, tickers, errors


def _rows_for(day: str | None, db_path, *, persist: bool) -> list:
    if persist:
        flush(db_path)
    found: dict[tuple, int] = {}
    if db_path or not _under_test():
        for row in _read_db(db_path or _default_db(), day):
            found[row[:4]] = int(row[4])
    with _lock:
        memory = list(_counts.items())
    for (minute, role, endpoint, status), calls in memory:
        if day is not None and not str(minute).startswith(day):
            continue
        found[(minute, role, endpoint, int(status))] = int(calls)
    return [
        (minute, role, endpoint, status, calls)
        for (minute, role, endpoint, status), calls in found.items()
    ]


def _read_db(path, day: str | None) -> list:
    if not path or not os.path.isfile(path):
        return []
    uri = "file:" + os.path.abspath(path) + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=_STORE_TIMEOUT_S)
    except sqlite3.Error:
        return []
    try:
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "yahoo_request_minute" not in names:
            return []
        if day:
            query = (
                "SELECT minute, role, endpoint, http_status, calls "
                "FROM yahoo_request_minute WHERE minute>=? AND minute<?"
            )
            args = (day, _day_after(day))
        else:
            query = (
                "SELECT minute, role, endpoint, http_status, calls "
                "FROM yahoo_request_minute"
            )
            args = ()
        return list(conn.execute(query, args))
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _default_db():
    try:
        import config
        return config.NEWS_DB_PATH
    except Exception:
        return None


def _blank() -> dict:
    bucket = {role: 0 for role in ROLES}
    bucket["errors"] = 0
    for name in ENDPOINTS:
        bucket[name] = 0
    return bucket


def _add(bucket, role, endpoint, status, calls) -> None:
    count = int(calls or 0)
    if role in ROLES:
        bucket[role] += count
    name = endpoint if endpoint in ENDPOINTS else "other"
    bucket[name] += count
    if _is_error(status):
        bucket["errors"] += count


def _add_bucket(total, bucket) -> None:
    for key in list(ROLES) + ["errors", *ENDPOINTS]:
        total[key] += bucket[key]


def _row(label: str, bucket: dict) -> str:
    return (
        f"  {label:>3}  {bucket['live']:4}  {bucket['shadow']:6}  "
        f"{bucket['tickers']:7}  {bucket['errors']:6} | "
        f"{bucket['chain']:5} {bucket['expiry']:6} {bucket['chart']:5} "
        f"{bucket['quote']:5} {bucket['spark']:5} {bucket['news']:4} "
        f"{bucket['other']:5}"
    )


def _is_error(status) -> bool:
    try:
        code = int(status)
    except (TypeError, ValueError):
        return False
    return code == 0 or code >= 400


def _status_code(status, raised: bool) -> int:
    if raised:
        return 0
    try:
        return int(status)
    except (TypeError, ValueError):
        return -1


def _minute(now) -> str:
    moment = now or datetime.now(_CHICAGO)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_CHICAGO)
    else:
        moment = moment.astimezone(_CHICAGO)
    return moment.strftime("%Y-%m-%dT%H:%M")


def _latest_day(db_path) -> str | None:
    latest = ""
    with _lock:
        for minute, _role, _endpoint, _status in _counts:
            text = str(minute)[:10]
            if text > latest:
                latest = text
    for minute, _role, _endpoint, _status, _calls in _read_db(db_path or _default_db(), None):
        text = str(minute)[:10]
        if text > latest:
            latest = text
    return latest or None


def _day_after(day: str) -> str:
    from datetime import date, timedelta
    found = date.fromisoformat(str(day)[:10])
    return (found + timedelta(days=1)).isoformat()


def _day_text(day) -> str | None:
    if day is None:
        return None
    if hasattr(day, "isoformat"):
        return day.isoformat()
    text = str(day).strip()
    return text or None


def _params(kwargs) -> dict:
    if not isinstance(kwargs, dict):
        return {}
    raw = kwargs.get("params")
    return raw if isinstance(raw, dict) else {}


def _present(value) -> bool:
    return value not in (None, "")


def _news_body(kwargs) -> bool:
    if not isinstance(kwargs, dict):
        return False
    parts = []
    for key in ("json", "data", "body"):
        value = kwargs.get(key)
        if value is not None:
            parts.append(str(value).lower())
    blob = " ".join(parts)
    return "financetickerlistnews" in blob or "ticker-news" in blob


def _symbols(url, kwargs) -> set:
    found = set()
    parsed = urlparse(str(url or ""))
    parts = [part for part in parsed.path.split("/") if part]
    markers = {"options", "chart", "quotesummary", "timeseries", "spark"}
    for index, part in enumerate(parts):
        if part.lower() in markers and index + 1 < len(parts):
            found.add(parts[index + 1].split("?")[0].upper())
    queries = [parse_qs(parsed.query)]
    params = _params(kwargs)
    if params:
        queries.append({key: [value] for key, value in params.items()})
    for query in queries:
        for key in ("symbol", "symbols", "ticker"):
            for raw in query.get(key, []):
                for item in str(raw).split(","):
                    name = item.strip().upper()
                    if name:
                        found.add(name)
    return found
