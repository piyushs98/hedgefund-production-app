import os
import re
import sqlite3
import traceback

import broadcaster
import llm_chain
import night_mode

# Gemini primary (free tier via llm_chain); DeepSeek only as failover backup.
# Keys live in env / config — never hardcode.
LLM_TIMEOUT_S = int(os.environ.get("LLM_CALL_TIMEOUT_S", "90"))

# Prefer shared config path when available; fall back to script-relative DB.
try:
    import config as _config
    _DEFAULT_DB = getattr(_config, "NEWS_DB_PATH", None)
except Exception:
    _DEFAULT_DB = None

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
NEWS_DB_PATH = _DEFAULT_DB or os.path.join(_SCRIPT_DIR, "data", "news_room.db")

# Cap overnight context so the model is not overloaded (token / request limits).
MAX_OVERNIGHT_CHARS = 24000
MAX_HEADLINE_ROWS = 120
MAX_INNOVATION_ROWS = 80


def _sanitize_db_text(value) -> str:
    """Strip control chars for prompt-safe database text."""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(value or "")).strip()


def _tape_predicate(hours_ago, since_utc):
    """SQL fragment and its time parameter. since_utc wins when it is set."""
    if since_utc:
        return "timestamp >= ?", since_utc
    return "timestamp >= datetime('now', ?)", f"-{int(hours_ago)} hours"


def get_overnight_data(hours_ago=15, *, since_utc=None):
    """
    Query overnight headlines (news/futures) AND innovation_data (China macro,
    gov policy, earnings scrapes). Returns one labeled context string.

    since_utc is the prior cash close as UTC 'YYYY-MM-DD HH:MM:SS'. Rows from
    that instant through now are this session's tape, including Friday's
    close when the brief runs on Monday. hours_ago is the fallback when no
    close is passed.
    """
    db_path = NEWS_DB_PATH
    if not os.path.exists(db_path):
        return "No news memory database exists yet."

    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    where_sql, time_arg = _tape_predicate(hours_ago, since_utc)
    headline_rows = []
    innovation_rows = []

    try:
        cursor.execute(f"""
        SELECT timestamp, ticker, sector, publisher, title
        FROM headlines
        WHERE {where_sql}
        ORDER BY timestamp DESC
        LIMIT ?
        """, (time_arg, MAX_HEADLINE_ROWS))
        headline_rows = cursor.fetchall()
    except sqlite3.Error as e:
        print(
            f"[Chief of Staff] SQLite error reading overnight headlines: "
            f"{type(e).__name__}: {e}"
        )
        traceback.print_exc()

    try:
        cursor.execute(f"""
        SELECT timestamp, ticker, source_tag, content
        FROM innovation_data
        WHERE {where_sql}
        ORDER BY timestamp DESC
        LIMIT ?
        """, (time_arg, MAX_INNOVATION_ROWS))
        innovation_rows = cursor.fetchall()
    except sqlite3.Error as e:
        print(
            f"[Chief of Staff] SQLite error reading overnight innovation_data: "
            f"{type(e).__name__}: {e}"
        )
        traceback.print_exc()
    finally:
        conn.close()

    # --- Headlines / futures section ---
    if headline_rows:
        headline_entries = []
        for row in headline_rows:
            timestamp, ticker, sector, publisher, title = row
            title_clean = _sanitize_db_text(title)
            ticker_clean = _sanitize_db_text(ticker) or "N/A"
            sector_clean = _sanitize_db_text(sector) or "N/A"
            publisher_clean = _sanitize_db_text(publisher) or "N/A"
            ts_clean = _sanitize_db_text(timestamp)
            headline_entries.append(
                f"[{ts_clean}] [{ticker_clean}] ({sector_clean}) "
                f"{title_clean} ({publisher_clean})"
            )
        headlines_text = "\n".join(headline_entries)
    else:
        headlines_text = "No news headlines or futures data were collected overnight."

    # --- Innovation hub: China macro / gov policy / earnings ---
    if innovation_rows:
        innovation_entries = []
        for row in innovation_rows:
            timestamp, ticker, source_tag, content = row
            ts_clean = _sanitize_db_text(timestamp)
            ticker_clean = _sanitize_db_text(ticker) or "N/A"
            tag_clean = _sanitize_db_text(source_tag) or "UNKNOWN"
            content_clean = _sanitize_db_text(content)
            innovation_entries.append(
                f"[{ts_clean}] [{ticker_clean}] [{tag_clean}] {content_clean}"
            )
        innovation_text = "\n".join(innovation_entries)
    else:
        innovation_text = (
            "No China macro, government policy, or earnings innovation rows "
            "were collected overnight."
        )

    text = (
        "=== OVERNIGHT HEADLINES & FUTURES ===\n"
        f"{headlines_text}\n\n"
        "=== INNOVATION HUB (CHINA MACRO / GOV POLICY / EARNINGS) ===\n"
        f"{innovation_text}"
    )
    if len(text) > MAX_OVERNIGHT_CHARS:
        text = text[:MAX_OVERNIGHT_CHARS] + "\n...[truncated for model context limit]"
    return text


def _parse_futures_from_context(overnight_context: str) -> dict:
    """Pull latest ES=F / NQ=F pct moves from scraped headline titles when present."""
    result = {}
    for symbol in ("ES=F", "NQ=F"):
        # Titles look like: "S&P 500 E-mini Futures is trending UP by +0.14% ..."
        # or contain the ticker tag in the formatted line.
        pattern = re.compile(
            rf"\[{re.escape(symbol)}\].*?([+-]?\d+(?:\.\d+)?)\s*%",
            re.IGNORECASE,
        )
        m = pattern.search(overnight_context)
        if m:
            try:
                result[symbol] = float(m.group(1))
            except ValueError:
                pass
    return result


def _gap_label(pct: float | None) -> str:
    if pct is None:
        return "Unknown"
    if pct >= 0.25:
        return "Gap Up"
    if pct <= -0.25:
        return "Gap Down"
    return "Flat"


def _build_live_data_briefing(overnight_context: str) -> str:
    """
    Live briefing from overnight DB rows (not hardcoded market numbers).
    Used only when DeepSeek returns no usable text after a successful API call path,
    or as a last-resort structured summary when the API hard-fails.
    """
    futures = _parse_futures_from_context(overnight_context)
    es = futures.get("ES=F")
    nq = futures.get("NQ=F")

    if es is not None or nq is not None:
        es_str = f"{es:+.2f}%" if es is not None else "n/a"
        nq_str = f"{nq:+.2f}%" if nq is not None else "n/a"
        if es is not None and nq is not None:
            primary = (es + nq) / 2.0
        else:
            primary = es if es is not None else nq
        gap = _gap_label(primary)
        futures_line = (
            f"S&P 500 futures (ES=F) {es_str} and Nasdaq futures (NQ=F) {nq_str} "
            f"→ **{gap}** open bias from overnight prints."
        )
    else:
        futures_line = (
            "No recent ES=F / NQ=F futures prints found in overnight headlines; "
            "treat the open gap as unknown until fresh futures data arrives."
        )

    # Top non-futures headlines for the alerts section
    alerts = []
    for line in overnight_context.splitlines():
        if not line.strip():
            continue
        if "[ES=F]" in line or "[NQ=F]" in line:
            continue
        # Keep the human-readable tail after the first "] "
        display = line
        if "] " in line:
            # drop first two bracket tags roughly: [ts] [ticker] ...
            parts = line.split("] ", 2)
            display = parts[-1] if parts else line
        alerts.append(f"- {display.strip()}")
        if len(alerts) >= 3:
            break
    if not alerts:
        if "No news" in overnight_context or "does not exist" in overnight_context:
            alerts = [f"- {overnight_context.strip()}"]
        else:
            alerts = ["- Overnight tape available but no non-futures headlines ranked."]

    headline_count = max(0, overnight_context.count("\n") + (1 if overnight_context.strip() else 0))
    if "No news" in overnight_context or "does not exist" in overnight_context:
        sentiment = overnight_context.strip()
    else:
        sentiment = (
            f"Scanned {headline_count} overnight database entries across macro, "
            f"sector, and portfolio tickers. Directional bias inferred from futures "
            f"and headline mix above — verify at the open."
        )

    return (
        "📊 **MORNING HEDGE FUND BRIEFING**\n\n"
        f"**Global Market Sentiment**: {sentiment}\n"
        f"**US Pre-Market Futures Status**: {futures_line}\n"
        "**Top Critical News Alerts**:\n"
        + "\n".join(alerts)
    )


def _morning_briefing_prompts(overnight_context: str):
    """System + user prompts for the CoS morning briefing (provider-agnostic)."""
    system_instruction = (
        "You are the Chief of Staff (CoS) of a quantitative hedge fund. "
        "This morning briefing is designed to warn the CEO trading bot of potential "
        "liquidity vacuums and whipsaws around scheduled macro event windows. "
        "The CEO bot MUST know exact times so it can halt trading around those windows. "
        "Be precise, structured, and operational — not narrative fluff."
    )

    user_prompt = (
        "Analyze the overnight news headlines, pre-market futures data, AND the "
        "Innovation Hub rows (China Macro scrapes tagged CHINA_MACRO, Government "
        "Policy scrapes tagged GOV_POLICY, and EARNINGS calendar notes) collected "
        "in the database.\n\n"
        "Overnight Database Context:\n"
        f"{overnight_context}\n\n"
        "Your Task:\n"
        "Synthesize a high-level executive morning briefing. Your briefing MUST "
        "be formatted beautifully for Discord and include:\n"
        "1. **📊 MORNING HEDGE FUND BRIEFING** (Header)\n"
        "2. **Global Market Sentiment**: Summarize overnight activity and macro "
        "direction (Europe/Asia sentiment summary).\n"
        "3. **US Pre-Market Futures Status**: Detail the current S&P 500 (ES=F) "
        "and Nasdaq (NQ=F) futures percentage changes, explicitly indicating if "
        "we have a \"Gap Up\", \"Gap Down\", or \"Flat\" market. Use the exact "
        "percentages from the Overnight Database Context when present.\n"
        "4. **Top 3 Critical News Alerts**: Select the 3 most important news "
        "headlines impacting our portfolio tickers (SPY, QQQ, IWM, AAPL, MSFT, "
        "NVDA, AMZN, META, GOOGL, TSLA). List them clearly.\n"
        "5. **🌏 Critical Macro / Policy Shifts (Innovation Hub)**: Highlight ANY "
        "material China supply-chain, hardware, tariff, or government-policy "
        "signals from the INNOVATION HUB section (source tags CHINA_MACRO, "
        "GOV_POLICY, EARNINGS). Call out ticker-level impact for our book. "
        "If the Innovation Hub has no actionable rows, say so explicitly.\n"
        "6. **⚠️ Scheduled Macro / Liquidity Risk Windows**: Critically analyze "
        "the provided news/headlines AND innovation rows and highlight ANY "
        "upcoming economic data releases (CPI, PPI, NFP, GDP, jobless claims, "
        "retail sales, etc.), Fed speeches / FOMC speakers, central bank "
        "decisions, earnings windows, or other macro events. "
        "For each event, extract the EXACT TIMINGS (e.g., 8:30 AM EST, 10:00 AM EST). "
        "If a time is stated without a timezone, assume US Eastern and label it EST. "
        "If no timed macro events are found, explicitly say so. Frame each window "
        "as a halt-trading advisory for the CEO bot due to liquidity vacuums and "
        "whipsaw risk.\n\n"
        "Keep the entire briefing concise, structured, and under 5 sentences per "
        "section so it is quickly readable on a phone.\n"
        "Do NOT invent futures percentages that are not in the database context.\n"
        "Do NOT invent China/gov/earnings events that are not in the Innovation Hub "
        "or headline sections.\n"
        "Do NOT invent event times that are not supported by the data; if "
        "timing is ambiguous, say so clearly.\n"
    )
    return system_instruction, user_prompt


def generate_morning_briefing(api_key=None, *, banner: str | None = None):
    """
    Chief of Staff (CoS) Agent - Executive Tier:
    Queries SQLite for overnight data, synthesizes an executive summary briefing
    via Gemini (primary free-tier) with automatic DeepSeek failover, and
    broadcasts the formatted alert to Discord.

    Scheduled by master_bot.run_macro_loop() during the 09:15–09:29 EST
    pre-market prep window (once per trading day). LLM failures fall back to a
    live overnight-data briefing so the prep meeting never crashes the macro
    loop, and Discord CRITICAL the first dual-provider fail this session.

    Args:
        api_key: Unused (kept for call-site compatibility). Keys come from env
            via llm_chain (GEMINI_API_KEY primary, DEEPSEEK_API_KEY backup).

    Returns:
        str: Synthesized briefing text (Gemini, DeepSeek, or DB fallback).
    """
    _ = api_key  # legacy kwarg; llm_chain owns provider keys
    print("[Chief of Staff] 📋 CoS Agent (AI): Querying database for overnight data...")

    # 1. Fetch the tape since the prior cash close, not a flat 15 hours.
    from master_bot import NYSE_HOLIDAYS
    tape_start, _tape_end = night_mode.squawk_window(None, NYSE_HOLIDAYS)
    since_utc = night_mode.sqlite_utc(tape_start)
    print(f"[Chief of Staff] Overnight tape starts at prior cash close {since_utc} UTC")
    overnight_context = get_overnight_data(since_utc=since_utc)
    print(
        f"[Chief of Staff] Overnight context: {len(overnight_context)} chars "
        f"from {NEWS_DB_PATH}"
    )

    print(
        "[Chief of Staff] 📋 CoS Agent (AI): Synthesizing Morning Briefing "
        f"(Gemini primary → DeepSeek backup, model={llm_chain.GEMINI_MODEL})..."
    )
    briefing_text = None
    system_instruction, user_prompt = _morning_briefing_prompts(overnight_context)

    try:
        briefing_text = llm_chain.generate_text(
            user_prompt,
            primary="gemini",
            step="pre_market_cos",
            system=system_instruction,
            timeout_s=LLM_TIMEOUT_S,
        )
        if not briefing_text:
            print(
                "[Chief of Staff] ERROR: LLM chain returned empty text after "
                "successful call path."
            )
            print(
                "[Chief of Staff] Falling back to live overnight-data briefing "
                "(not the hardcoded template)."
            )
            llm_chain.alert_llm_dual_fail(
                "pre_market_cos",
                RuntimeError("empty text after successful call"),
            )
            briefing_text = _build_live_data_briefing(overnight_context)
        else:
            print(
                f"[Chief of Staff] Morning briefing OK ({len(briefing_text)} chars)."
            )
    except Exception as e:
        print(f"[Pre-Market] LLM chain failed: {e}")
        traceback.print_exc()
        print(
            "[Chief of Staff] Generating live data-driven briefing from overnight "
            "DB (Fallback Mode label only if data also empty)."
        )
        llm_chain.alert_llm_dual_fail("pre_market_cos", e)
        briefing_text = _build_live_data_briefing(overnight_context)
        # Only tag Fallback Mode when we truly have no overnight tape
        if (
            "No news headlines" in overnight_context
            or "does not exist" in overnight_context
        ):
            briefing_text = briefing_text.replace(
                "📊 **MORNING HEDGE FUND BRIEFING**",
                "📊 **MORNING HEDGE FUND BRIEFING (Fallback Mode)**",
                1,
            )

    # Appended after the model text so the brief cannot paraphrase it.
    try:
        import shadow_news
        shadow_line = shadow_news.brief_line()
        if shadow_line:
            briefing_text = (briefing_text or "").rstrip() + "\n\n" + shadow_line
    except Exception as shadow_err:
        print(f"[Chief of Staff] shadow brief line skipped: {type(shadow_err).__name__}")

    try:
        import shadow_regime
        regime_line = shadow_regime.brief_prior_line()
        if regime_line:
            briefing_text = (briefing_text or "").rstrip() + "\n" + regime_line
    except Exception as regime_err:
        print(f"[Chief of Staff] regime brief line skipped: {type(regime_err).__name__}")

    # 2. Broadcast to Discord (never raises; returns False on webhook failure).
    # A late boot passes the mark; the scheduled 08:15 call leaves it off.
    if banner:
        briefing_text = f"{str(banner).strip()}\n\n{(briefing_text or '').lstrip()}"
    print("[Chief of Staff] 📋 CoS Agent (AI): Broadcasting morning briefing to Discord...")
    broadcaster.send_discord_alert(briefing_text)

    # 3. Persist morning baseline for zero-Gemini midday delta scans
    try:
        from midday_delta import store_morning_briefing
        store_morning_briefing(briefing_text)
    except Exception as base_err:
        print(f"[Chief of Staff] WARNING: could not store midday baseline: {base_err}")

    return briefing_text


if __name__ == "__main__":
    print("[Chief of Staff] Standalone run: Generating morning briefing...")

    # Allow env webhook override when running this module directly.
    discord_webhook = os.environ.get("DISCORD_WEBHOOK")
    if discord_webhook:
        broadcaster.WEBHOOK_URL = discord_webhook

    result = generate_morning_briefing()
    print("\n--- GENERATED MORNING BRIEFING ---\n")
    print(result)
    print("\n----------------------------------")
