# Measurement freeze

Frozen at 741584e2ba22e13724de8bf920106e099065c63f (`741584e`) on 2026-08-24.
Measurement period: 30 sessions.

That commit is the fill-accounting / TRADE / SESSION record change.
Nothing in it altered entry, sizing, stops, exits, or scoring. Equity
and the SESSION line are the fill series (buy ask / sell bid). Triggers
still fire on mid. Every TRADE and SESSION line and the boot log carry
the pinned trading stamp. Oct 2's posted lines are `v7a25760`. The pin
is now `v9c3cc4d` because freeze exception 11 settles an already-expired
contract at intrinsic value. That is an exit-rule change. A dashboard
commit or the Squawk shadow does not move it. Bump that stamp only when
scoring, sizing, exits, the gate, the universe, cadence, or chain-load
behavior changes.

No changes permitted except:

- a bug that stops trading entirely
- a bug that corrupts the TRADE / SESSION record
- a security or credential issue

Anything else waits. Config/env changes also break the freeze — record
any in this file with date and reason.

Deploys reset the ledger's filesystem, so avoid deploying at all. Discord
is the durable store. Reconstruct from TRADE and SESSION lines.

## Allowed exceptions log

| Date | Reason |
|---|---|
| 2026-08-24 | Before first counted session: SESSION trailing `bp` (col 18); TRADE prints unrounded entry_mid/ask so recovered spread on $1–$2.50 names is not blurred by round(mid, 2). Trading debit/SL/TP still use rounded premium. `MAX_CONTRACT_SPREAD_PCT` still 8.0. |
| 2026-08-30 | Freeze exception 1: Aug 28 option-mark outage left two carried lots unmarked 08:55–13:01 (NVDA −4.58R vs −1.04R stop; MSFT TP luck). Underlying-based fallback stop/TP (`UNDERLYING_STOP`, fill=est) when chain is dark but spot is live; UNPROTECTED CRITICAL after MARK_BLACKOUT_MINUTES (45) with no mark and no spot; mark/kill-switch CRITICAL spam throttled (first, then double / every 10th). Exit-only no longer fans out full chains on a quote failure. |
| 2026-08-30 | Freeze exception 2: THESIS_VOID requires a clean score (pivot, ATR, pct_change, usable chain) and two consecutive clean prints below 55. Dirty open prints (no_liq_data / no_momentum_data / no_pivot_data / no_atr_data / usable=0) log THESIS_SKIP and HOLD. SL/TP/expiry unchanged. Aug 28 discarded; count restarts on the next clean session. Sizing, spread cap, and scoring formula unchanged. |
| 2026-09-29 | Freeze exception 4: night harvest looped every ~95s because the sleep broke on `time() >= 09:15`, which is true all evening. Each pass re-hit Yahoo (~21 ticker calls). Crumb HTTP 429 then quoteSummary 401, and the retries kept the IP throttled into the open, so option chains do not load. Harvest once per upcoming pre-market date; sleep until that 09:15 ET (state checks at least 60 minutes apart, exact remainder only when the pre-market is closer); crumb 429 backs off 15 min, doubling, cap 4 h, and further getcrumb calls in the window are not sent; a failed earnings fetch keeps the last-known print date, and a calendar with no known dates pages CRITICAL instead of reading as a clear book. Boot banner reads `EXIT_INTERVAL_SECONDS` / `FULL_SCAN_INTERVAL_SECONDS`. No scoring, sizing, stop, exit, universe, or cadence-knob change. |
| 2026-09-29 | Freeze exception 5: position and session records could lie before a new 30-session count. A failed paper sell removed the lot and emitted TRADE; a second sell of the same trade_id credited cash again; a buy whose active-trade write failed left the debit and the gate slot; a missing expiry mark was taken from another expiry at the same strike; EOD / 0DTE / expiry / earnings flatten with no mark closed at the entry premium; entries_today never rolled to the next Chicago session, so the daily cap stayed shut and open positions plus exit cooldowns were not wiped to fix it; a flat book (including a breaker-open pass) skipped the 14:45 BOOK/SESSION emit; that emit latched the day before Discord accepted it; an LLM deadline waited out the hung call because the executor context manager joins the worker. Failed closes keep the lot and emit no TRADE. A repeated close of the same trade_id does not credit again. A failed position write reverses the paper debit and the admit. Marks require the exact expiry. A forced flatten with no mark stays open and pages UNRESOLVED, and that EOD day is not latched. entries_today resets on the Chicago date change only. BOOK/SESSION fires on a flat book and latches only after Discord returns success. The LLM deadline returns when the budget expires. /health stays HTTP 200; /status reports whether the macro thread is alive. No scoring, sizing, stop, target, spread, universe, or cadence-knob change. |
| 2026-09-30 | Freeze exception 6: Sep 30 fetched zero option chains (Yahoo crumb HTTP 429 from the Render IP all session) and the GATE line read `BLOCK below_thr×10` with telemetry=0, so a data outage was recorded as ten weak setups. A ticker with no score card (options error, timeout, or exception before a card) is `data_unavailable`. The scan posts one CRITICAL, `NO MARKET DATA — 0/N tickers fetched, trading suspended`, and latches it for the Chicago session only after Discord accepts it. Pivot and ATR hard-fails stay `no_pivot_data` / `no_atr_data`. No scoring, sizing, stop, exit, universe, or cadence-knob change. |
| 2026-09-30 | Freeze exception 7: the night loop that was hammering Yahoo is fixed, and the Render IP needs quiet days before Yahoo is judged unusable. A full scan already ignored expiries past MAX_EXPIRY_CALENDAR_DTE. It still downloaded the expiration list (which includes the nearest chain) and then downloaded that nearest chain again, plus every other listed expiry from calendar DTE 0 through MAX. The list and the nearest chain are now one request. That nearest chain is kept when its DTE is inside 0..MAX, including today's expiry below MIN_DTE, so the scored set is the same and the selector still rejects it. Further option_chain calls are only MIN_DTE..MAX. One yfinance Ticker per symbol is kept for the Chicago date so the 5-minute exit pass does not re-download the expiration list. A held expiry outside 0..MAX stays off the scan chains: the selector ranks every loaded expiry and has no MAX cap, so that chain would be a new entry. The 5-minute pass already quotes the one held expiry. Daily history is not frozen for the session: pivot levels are already frozen, but close, pct_change, and ATR use the developing bar, and freezing that bar would change the score. Yahoo HTTP calls are spaced 0.5s. SESSION columns 1–18 are unchanged; four trailing fields are chain=ok\|blocked, news=ok\|blocked, futures=ok\|blocked, earnings=env\|yahoo\|none, so a blocked feed can be left out of the measurement. No scoring, sizing, stop, exit, universe, or cadence-knob change. |
| 2026-10-06 | Freeze exception 8, directed by the operator: Yahoo's news xhr returns 404, so the tech, macro, and politics desks save nothing. The public page https://x.com/FirstSquawk is read once per night entry and once before each full scan. A non-200 is not retried. A line that names one of the ten tickers is stored on that ticker. A Fed or macro line that names none of them is stored as FED and does not enter those ten scores. Anything else is dropped. No sizing, stop, exit, universe, or cadence change. The scoring formula is unchanged. Exception 10 keeps the stored text out of S. |
| 2026-10-06 | Freeze exception 9, directed by the operator: a single night read can miss a headline that scrolls off the public page. The night wait reads that same page between the hour sleeps (one GET, no retry, no Yahoo) and once more before the morning brief, only on the morning the brief is generated. The brief's tape starts at the prior cash close (Friday 16:00 ET when the next session is Monday) instead of a flat 15 hours. Rows stay in the database. FED rows still do not enter the ten scores. Other publishers stay on the 90-day read. A book whose only new rows are First Squawk still takes the Yahoo news fallback, the same path an empty book took on Oct 2. No lexicon change. No sizing, stop, exit, universe, or cadence change. The scoring formula is unchanged. Exception 10 is what the score does with those rows. |
| 2026-10-06 | Freeze exception 10, directed by the operator: First Squawk stays stored, and each scan logs the S those lines would have added (`squawk_s=` on the score line and the Discord telemetry bits). That contribution is 0 in the score, so it cannot move S or change who clears 70. The trading stamp was pinned at `v7a25760` (the Oct 2 session) and no longer follows git HEAD, `GIT_COMMIT`, or `RENDER_GIT_COMMIT`. Exception 11 moves that pin. The four lots left unmarked through Oct 5 and Oct 6 append `excluded_from_measurement=y` on their TRADE lines and are left out of ops.report. No sizing, stop, exit, universe, or cadence change. The scoring formula is unchanged. |
| 2026-10-06 | Freeze exception 11, directed by the operator, before the session count. Three record and schedule bugs, and one exit rule for contracts that have already expired. (1) The session criticals counter incremented on any Discord message containing the word CRITICAL, including the morning brief headers, so every session failed the go/no-go bar of zero unhandled CRITICALs. The count now increments only when a send is an explicit CRITICAL alert (`critical=True`): mark failure, UNRESOLVED, UNPROTECTED, earnings-blackout pages, account-size mismatch, durable-write failure, LLM dual-fail, the macro-loop error page, no-market-data, scan-discord failure, and score-data outage. The brief, TRADE lines, and local prints do not count. Oct 2's posted SESSION line still says `criticals 1`. Under this rule that session's count is 0: the log's only CRITICAL text is a local earnings print that was not delivered, and the brief was a normal send. (2) A contract whose expiration date is strictly before the session date has no quote. Exception 5 left that flatten open and paged UNRESOLVED, which holds a gate slot. It now settles at intrinsic value from the underlying's official close on the expiration date: call max(0, close − strike), put max(0, strike − close), per share. Reason is exactly `EXPIRED` (carry review does not prefix `CARRY_`). The lot is removed and the slot frees. A stale option mark is not the fill, including a last bid from an earlier session. Out-of-the-money intrinsic 0 still closes and is not tagged fill=est. If that daily close cannot be fetched, the lot stays open, no price is invented, and UNRESOLVED is not paged; the next exit pass tries once more, through the paced Yahoo client, and a crumb backoff is not retried. The four gap lots stay excluded by id. A later expired lot uses the same settlement and is not excluded unless its id is one of those four. This is the exit-rule change that moves the trading stamp from `v7a25760` to `v9c3cc4d`. Score, size, stops, the gate, the universe, and cadence are unchanged. Non-expired exits are unchanged. (3) The overnight wait slept a precomputed stack of hour-long chunks. macOS sleep froze that timer, so a 07:50 wake resumed the remainder and could miss the open. The live night wait now sleeps at most 60 seconds and compares the wall clock to the next 09:15 ET each time. A wake at 07:50 is back on that target within one leftover chunk. First Squawk is still read once on night entry, at most once per wall-clock hour (one catch-up after a multi-hour jump, not once per missed hour), and not after the target. The precomputed hour schedule is unchanged. This wait does not score, size, exit, or gate. |
| 2026-11-14 | Freeze exception 12, directed by the operator: a shadow news store. Fed `press_all.xml` and BLS `bls_latest.rss` are polled every 5 minutes from 07:00 through 15:00 CT on trading days. Treasury is not polled. The press page timed out and there is no press-release feed, so that source stores nothing and writes no health row. The public-page First Squawk parser is deleted. A `calendar_events` row, empty until Step 2, triggers one X API v2 recent-search call (`GET /2/tweets/search/recent`, bearer `X_BEARER_TOKEN`) at release + 3 minutes by default. The query is `from:FirstSquawk (<keywords>) -is:retweet`. The X window is release − 1 minute through release + 5 minutes by default, with per-event overrides (Warsh +30), and one retry runs at release + 8 minutes when the call returns nothing. The 13:35 CT press-conference call applies only to FOMC decision days, not minutes. HTTP 429 or a spend-cap error is recorded and X is not called again until the next event. Actual, forecast, and prior are copied only from the post text and tagged `firstsquawk`. `source_health` logs posts returned and an estimated cost of posts × $0.005. A missing token records `disabled: no token`. `python -m first_squawk` lists the last 10 posts and is not run by the bot. The 08:15 brief gains one health line and that day's events in ET and CT. The Friday report gains that Chicago week's estimated X spend and the live Yahoo chain/quote failure count. Live fetches log `source_health` source `yahoo`. A calendar event fetches Yahoo `^TNX` once, from 30 minutes before the release through 15 minutes after, and logs source `yahoo_shadow`. A failed yield fetch stores NULL. On 2026-11-13 the 1-minute last close and the daily close were both 5.154, so a print of 4.25 is 4.25 percent. The scorer does not read these tables. Old headline rows stay. No scoring, sizing, stop, exit, universe, cadence, or stamp change. The process restarts onto this shadow code and stamp `v91c6693`. |
| 2026-11-14 | Freeze exception 13, directed by the operator, safety fix before the Nov 16 session. An unpriced position could stay open past 14:45 CT because EOD flatten required a mark and did not latch the day. From 14:45 an unpriced contract quote is retried every 60s. At 14:55 CT (11:55 CT on an early close) any position still unpriced closes `EOD_FLATTEN_ESTIMATED`, `fill_est`, at the last good bid from the last 15 minutes, else the linear-delta estimate from the latest spot times 0.90, else intrinsic from that spot, floor 0.01. Discord sends `CRITICAL: EOD FORCED CLOSE` with ticker, contract, price, rule, and quote age. The day latches only when the open count is 0. A book open at boot still closes at the first clean mid; if none appears within 30 minutes it closes at the last good bid with the same alert and `fill_est`. The 14:55 deadline applies to that book, including an expired contract whose official close is still missing. Stops, targets, scoring, gating, and sizing before 14:45 are unchanged. The trading stamp moves from `vec40b2a` to `v91c6693`. yfinance stays 1.8.0 and is pinned, with pandas==2.2.3 and requests==2.32.3. The live Yahoo news fallback no longer calls Yahoo; an empty headline book still scores the sentence "No recent headlines or historical news found." |
| 2026-11-18 | Record correction, no code change. The router dropped after the 09:49 CT scan. DNS failed at 10:11 CT, and the 14:55 floor closed AMZN 265C x2 at $0.01 (`EOD_FLATTEN_ESTIMATED`, fill −$728). That price was not a print. The frozen time stop closes the lot at 10:54 CT on the 11:53 ET last sale of $3.55, `fill=est`, fill P&L −$20. The premium low of $3.05 did not reach the $2.88 stop. A replayed GOOGL call at 13:27 CT was not booked: Yahoo has no historical chain. |
| 2026-11-19 | Record assumption, no code change. The bot was down for the cash session. The operator ordered the two 09:19 CT gate admits onto the book from the 1-minute last, `fill=est`. GOOGL 287.5C 11-20 qty 1 entered 6.09 and stopped at 4.80 at 09:30 CT, fill −$129. MSFT 522.5C 11-23 qty 1 entered 6.90 and stopped at 4.60 at 10:15 CT, fill −$230. Bid and ask were not stored. Single prints were not booked. The zero SESSION_FINAL was replaced. The missed claims search was run once and stored. |
| 2026-11-25 | Freeze exception 14, directed by the operator, before the Nov 30 extension. The Nov 16–25 test failed on lost sessions. A Discord outbox row that Discord accepts keeps `delivered_at` instead of being deleted. An immediate CRITICAL send inserts a row that is already stamped. SESSION_FINAL appends `CLEAN yes` or `CLEAN no` with the reason: 12 completed scans, no exit-pass gap over 15 minutes from 08:30 through 14:55 CT, no completed scan that fetched 0/10, and the ledger digest still matches the bot's last seal. The trading stamp stays `v91c6693`. No scoring, sizing, stop, exit, gate, universe, or cadence change. |
| 2026-11-28 | Freeze exception 15, directed by the operator. A boot after the 08:15 CT prep window skipped the brief and, when the night harvest had not run, the futures and earnings rows that window reads. Scans still ran. From 08:30 through 14:44 CT, a boot or restart whose prep has not completed runs the night harvest when today's flag is missing, then the existing brief once, marked `LATE PREP at HH:MM CT (missed 08:15)`. A later restart the same day does not brief again. `prep_time` and `prep_late` are appended on the SESSION line and SESSION_FINAL. Missed scans still fail CLEAN. Stamp stays `v91c6693`. No stamped file, scoring, sizing, stop, exit, gate, universe, or cadence change. |
| 2026-11-28 | Freeze exception 16, directed by the operator. Nov 17–27 the scorer received Yahoo headlines from the nightly scrapers. `ensure_news_context` again returns only "No recent headlines or historical news found." Those rows stay in the database, tagged shadow, and are not scored. A boot that does not get that placeholder pages `NEWS PARITY BROKEN` and skips the full scan. `SESSION_FINAL` pages the same CRITICAL when the line says `news=ok`. A late-start harvest refreshes earnings and does not write a futures row. Stamp stays `v91c6693`. No stamped file. The formula, size, stops, exits, the gate, the universe, and cadence are unchanged. |
| 2026-11-28 | Freeze exception 17, directed by the operator. Shadow X search only. The statement window is release minus 1 minute through plus 10, and the call waits until 15 seconds after that close so `end_time` is in the past. A compact First Squawk print stores the number before `(EST` as the actual. A post with `ACTUAL` is preferred over an earlier preview. Confirmed December rows through December 9 are seeded when the shadow thread starts. Futures, earnings, and the scorer are unchanged. Stamp stays `v91c6693`. No stamped file. |
| 2026-11-29 | Freeze exception 18, directed by the operator. Shadow breadth only. The spark quote returns close and `previousClose` and omits open, so the batch parsed to empty. A missing 08:30 open uses `previousClose` from that same response. The scorer does not read it. A CRITICAL Discord accepts on the first try already inserts an outbox row with `delivered_at`. Stamp stays `v91c6693`. No stamped file. |
| 2026-11-29 | Freeze exception 19, directed by the operator. Shadow breadth only. Each ticker's open is the first 1-minute close at or after 08:30 CT in that spark response. `previousClose` is used only when no such close exists. `regime_marks.breadth_basis` records `open` or `prev_close`. The scorer does not read it. Stamp stays `v91c6693`. No stamped file. |
| 2026-11-29 | Freeze exception 20, directed by the operator. The sandbox executor tracks a $10,000 book. Equity is `EXECUTOR_START_EQUITY` (default 10000) plus realized P&L in `data/webull_exec.db`, not the sandbox $1,000,000 balance. That equity is the −3R daily dollar stop (−$450), the −$1,000 cumulative cap, the buying-power check, the $8,500 review, and the $7,500 hard stop. `FLAT CONFIRMED` and the daily and weekly reports print the equity line. Stamp stays `v91c6693`. No stamped file. |
| 2026-11-29 | Freeze exception 21, directed by the operator. Executor Discord only. Non-critical lines are one each, prefixed `[WEBULL SANDBOX]` (`[WEBULL LIVE]` when execution is live): ORDER (contract, limit, paper score), FILLED (fill, seconds), MISSED (unfilled 60 s, score, max_open, premium, expiry-day, after 13:45, daily stop, and the other skip reasons), STOP SET (type, stop, limit, or the fallback), and CLOSED (exit, paper close / flatten / stop hit, P&L in $ and R, equity line). A broker stop fill closes the executor row and does not send a second sell. CRITICALs are unchanged. A drill writes the lines to its notify file and does not post them. Stamp stays `v91c6693`. No stamped file. Scoring, sizing, stops, exits, the gate, the universe, and cadence are unchanged. |
| 2026-11-30 | Freeze exception 22, directed by the operator, before the Dec 1 session. Two defects, neither in a stamped file. (1) Sandbox buys at the Yahoo ask sat under the Webull ask and expired unfilled. The executor limit is now `max(paper entry_ask, Webull ask) + $0.05`, capped at `paper entry_ask × 1.05`. A cap below the Webull ask is a miss, reason `price_gap`, and no order is sent. The working buy waits 90 seconds. ORDER and MISSED lines show Yahoo bid/ask, Webull bid/ask, and both quote ages. Cancel stores the order status read at that moment. A score miss prints `score below 80`. (2) The Nov 30 night backup raised `FileNotFoundError` for `logs/bot-2026-11-30.log`. The process started Nov 29 and is still writing `logs/bot-2026-11-29.log`. The handler printed only the class name. The backup now copies that earlier log when the session-dated file is absent and the earlier file contains the session date. Stamp stays `v91c6693`. No stamped file. Scoring, sizing, stops, exits, the gate, the universe, and cadence are unchanged. |
| 2026-12-01 | Freeze exception 23, directed by the operator, before the Dec 2 session. Executor order lifecycle only, plus a shadow headline parse and a one-shot Wednesday drill. A buy is not cancelled while `PENDING` or `PENDING_SUBMIT`. The 90-second fill window starts at `SUBMITTED`. The hard cap is 4 minutes from submit. Every cancel retries every 5 seconds for up to 60 seconds and is marked cancelled only after Webull says `CANCELLED`; otherwise CRITICAL. An exit, including the 14:45 flatten, reads free quantity, prefers replacing the resting `STOP_LOSS_LIMIT` with a sell limit, and sells only after that stop is gone. The live stop stays `STOP_LOSS_LIMIT` `DAY`. Heartbeat failures log the exception text and not the URL. `parse_release_numbers` reads `TO <number>` and `RISES/FALLS TO <number>` as the actual. `tools/drill_stop_20261202.py` is a Wednesday 08:35 CT one-shot on the sandbox cash account. Stamp stays `v91c6693`. No stamped file. Scoring, sizing, stops, exits, the gate, the universe, and cadence are unchanged. |
| 2026-12-01 | Freeze exception 24, directed by the operator, before the Dec 2 session. Prospective clean rule, plus two shadow fixes. Dec 1 stays not clean under the rule as written, and no past day is rescored. From Dec 2 the scan clause is the text in the extension section below. The extension count restarts Dec 2. Post-exit `bid_15` and `bid_30` stay due until the cash close, because a two-minute window on a five-minute pass left them null. The evening reconciliation prints a shadow quote-delay line per closed trade. Stamp stays `v91c6693`. No stamped file. Scoring, sizing, stops, exits, the gate, the universe, and cadence are unchanged. |
| 2026-12-01 | Freeze exception 25, directed by the operator, before the Dec 2 session. Sandbox executor mirrors 70+ from Dec 2 to exercise the order path; real-money phase 1 stays 80+ (registered). `EXECUTOR_MIN_SCORE` defaults to 80 and is 70 in the sandbox `.env`. `EXECUTION_MODE=live` or `LIVE_TRADING_ENABLED=true` refuses to start when that value is below 80 and sends CRITICAL. The boot line and every ORDER and MISSED line show the threshold. The other executor caps are unchanged. Stamp stays `v91c6693`. No stamped file. Scoring, sizing, stops, exits, the gate, the universe, and cadence are unchanged. |
| 2026-12-01 | Freeze exception 26, directed by the operator, before the Dec 2 session. Sandbox `positions()` returned SPY with an empty option type and no strike. The call, the 742 strike, the 2026-12-04 expiry, and the contract id sit on the leg, and the leg has no quantity. The Wednesday drill and a flatten could not select that contract. `positions()` now reads those fields from each option leg when the position itself does not carry them. One option leg uses the position quantity as its size. A quantity on that leg, including zero, is the free quantity. A missing leg quantity is not zero. Two option legs stay two positions and are not given the position quantity. Reconcile, free quantity, boot flatten, the kill switch, and the Dec 2 drill match that identity. Stamp stays `v91c6693`. No stamped file. Scoring, sizing, stops, exits, the gate, the universe, and cadence are unchanged. |
| 2026-12-02 | Freeze exception 27, directed by the operator, before the Dec 3 session. Executor and drill only, plus the backup check. Sandbox order-status reads are at most one every 10 seconds per order. HTTP 429 waits 15 seconds and is retried once; a 429 is not an order status. The Thursday 08:31 CT drill on the sandbox cash account places STOP_LOSS_LIMIT DAY on the held SPY 742 call, replaces it with a limit sell at the Webull bid minus $0.05, and steps that price down $0.05 every 2 minutes for up to 6 minutes, never below the bid minus $0.25. A rejected replace cancels the stop and places the limit. If the call is still held at 08:44, the same job is loaded for Friday 08:31. The executor heartbeat uses a 10 second timeout and one retry, and logs the reason only when both fail. After each backup the paper bot opens the copied databases, compares row counts, and writes `backup ok (verified)` or `backup FAILED: <reason>` on SESSION_FINAL. Stamp stays `v91c6693`. No stamped file. Scoring, sizing, stops, exits, the gate, the universe, and cadence are unchanged. |
| 2026-12-02 | Freeze exception 28, directed by the operator, before the Dec 3 session. Shadow only. Backup verification compares each copy with the row counts taken in the same snapshot transaction. A table written after that snapshot is not a failed backup. Post-exit `bid_15`, `bid_30`, and `bid_60` store the minutes after exit at which the bid was captured, and the evening quote-delay estimate uses those minutes. A bid without them is not labeled as 15. VIX1D at the open was NULL on Dec 1 and Dec 2 because the 1-minute series had no 08:30 CT bar. The open is the daily bar's Open, fetched once per session. A missing daily open stays NULL. A later 1-minute bar is not a stand-in. Shadow fields for the delta-adjusted fill, quote age and spot, entry greeks, the underlying path, relative strength, and scores 65–69 are recorded below under Shadow data. The shadow Yahoo cap is 200 calls a day. A live Yahoo 429 or crumb error pauses shadow Yahoo calls for the rest of that Chicago day. Live calls are not paused. Stamp stays `v91c6693`. No stamped file. Scoring, sizing, stops, exits, the gate, the universe, and cadence are unchanged. |
| 2026-12-02 | Freeze exception 29, directed by the operator, before the Dec 3 session. Shadow tickers only. AMD, XLF, TLT, and SPCX are scored on each full scan by calling the live scorer. A name the live gate would admit is a hypothetical in its own table: the live strike selector, the ask, the selector stop and target, the live exit check, and the 14:45 CT flatten. The paper universe stays the ten names. The executor does not see these names. Earnings dates for AMD and SPCX, when a date is returned, black out only the hypothetical. Premium above $7.50 is flagged and is not a block. The shadow Yahoo cap stays 200 calls a day. A quiet day is 110 calls. The 14 calls left beside a full book fetch AMD and XLF on every other scan. SPCX is dropped first, then TLT. A live Yahoo 429 pauses these calls with the rest of shadow Yahoo. Stamp stays `v91c6693`. No stamped file. Scoring, sizing, stops, exits, the gate, the universe, and cadence are unchanged. |
| 2026-12-02 | Freeze exception 30, directed by the operator, before the Dec 3 session. Monitoring only. Every real HTTP send through the shared Yahoo session is counted by Chicago minute, role (`live`, `shadow`, or shadow `tickers`), endpoint (`chain`, `expiry`, `chart`, `quote`, `spark`, `news`, or `other`), and HTTP status. A synthetic crumb 429 and the shadow-pause response are not sends. `SESSION_FINAL` gains `yahoo live N / shadow N / tickers N / errors N`. The evening reconciliation prints the hourly table. The running paper process is left up, so this counter starts on the next paper restart. Stamp stays `v91c6693`. No stamped file. Scoring, sizing, stops, exits, the gate, the universe, and cadence are unchanged. |

## Restarts

Recorded 2026-12-02. Restarts are forbidden only between 08:15 and 15:00 CT on trading days. Any other time (including evenings and nights) is allowed.

## Pre-registered decisions for session 30

Recorded 2026-11-01, before any November session is reviewed.
These are the rules for that review. They do not change scoring,
sizing, exits, the gate, the universe, cadence, or the live config.

- OVERNIGHT: if held-overnight trades still average below 0R (fill),
  switch to flattening every position at 14:45. Same-day trades
  averaged +0.36R and overnight -0.28R in October.
- EDGE: going live requires expectancy >= +0.15R AND the day-block
  90% interval's lower bound above 0.
- REGIMES: if fewer than 3 trending-up sessions have occurred by
  session 30, extend the measurement until there are 3. October had
  1, and the edge came almost entirely from falling days.
- DRAWDOWN: <= 20% on the trade-by-trade sequence.
- TICKERS: drop a ticker only if its average is below -0.30R over at
  least 20 trades.
- SQUAWK: stays shadow-only; revisit only after 30+ logged flips.
- SPREAD CAP: stays 8%. Closed. Four measured trades had a full
  spread, (ask − bid) / mid, from 6% through 8%. Fill P&L on those
  four was +320, −175, −90, and +354.

## Post-measurement candidates (do not implement during the freeze)

These wait until 30 sessions of TRADE/SESSION data exist. Not live
options. Not config changes. Written down so they are not lost.

1. `MAX_CONTRACT_SPREAD_PCT` 8.0 → 6.0 pending selected-contract spread
   distribution. Chain-median suggested 34% of planned_risk on Aug 24;
   selected-contract data will settle it. Left at 8.0 for the freeze
   because the 6.0 recommendation was inferred from chain-median, and
   selected bid/ask was never logged. TRADE `entry_mid` / `entry_ask`
   is the dataset.

2. 15-minute entry cadence. Today: full score/admit every 30 minutes
   (`FULL_SCAN_INTERVAL_SECONDS=1800`), exit-only marks every 5 minutes
   (`EXIT_INTERVAL_SECONDS=300`). Candidate: admit on a 15-minute clock
   so entries are not delayed a full scan after a 70+ print. Separate
   from the spread-cap question. Do not change cadence during the freeze.

3. Done 2026-10-06 as freeze exception 8, scoped by exception 9, and
   shadowed by exception 10. Public @FirstSquawk posts, read from the
   profile page because the timeline URL returns 429. Named lines are
   stored. The score contribution is 0 until the measurement ends.
   FED-only lines do not enter the ten scores.

## Measurement close (2026-11-13)

Measurement closed at 27 sessions on 2026-11-13 by choice, 3 short of
the pre-registered 30, to use weekend time for the go-live review. The
go/no-go decision uses these 27 sessions.

## Go-live version (2026-11-14)

The v9c3cc4d sample stays closed at 27 sessions. One new pin, `vec40b2a`,
is the first 7 hex of the sha256 of config.py, position_exits.py,
scoring_engine.py, signal_gate.py, strike_selector.py, and
virtual_broker.py after the admit-cutoff change. The digest moved because
the exit rule and the admit cutoff moved. Scoring, sizing, the stop and
target formulas, the universe, and the gate threshold, persistence,
cooldown, and caps are unchanged. `CARRY_MIN_DTE` stays 2 in config and is
no longer an exit rule. Reliability ships in the same pin because this is
one trading version. The new measured sample starts empty. v9c3cc4d is
its own section in ops.report. The day-block seed stays `0x9C3CC4D`.
Exception 13 moves the live pin from `vec40b2a` to `v91c6693`.

What this pin does:

- Every open position starts flattening at 14:45 America/Chicago, any
  DTE. The production scan does not run the morning carry review.
- A position found open at boot pages CRITICAL and closes at the first
  clean mark (bid and ask both above 0) before the hard deadline.
  Outside the flatten window the reason is BOOT_FLATTEN. If no clean mid
  appears within 30 minutes of boot, it closes at the last good bid,
  `fill_est`, and pages `CRITICAL: EOD FORCED CLOSE`. From 14:45 an
  unpriced contract is retried every 60 seconds. At 14:55 CT (11:55 CT
  on an early close) a position that still has no price closes
  `EOD_FLATTEN_ESTIMATED`, `fill_est`. The day latches only when the
  open count is 0.
- The 13:45 CT scan is the last scan that can admit. Later scans still
  run exits and log scores. New admits are `BLOCK late_session`. The
  cutoff is 14:15 America/Chicago, so the 13:45 slot still admits.
- 2026-11-27 and 2026-12-24 are early closes (cash close 12:00 CT). They
  are not holidays. No new entries those days (`BLOCK early_close`).
  Anything open starts flattening at 11:45 CT and is closed by 11:55 CT.
  2026-11-26 is already in
  `NYSE_HOLIDAYS`. A flat book on an early-close day still emits SESSION,
  so a shortened day is not another missing SESSION line.
- An 80+ name flattened at 14:45 is tracked the next session as a log-only
  shadow: stop, target, and the 90-minute time stop measured from 08:30 CT.
  The live score exempt is not applied. The shadow never calls paper_sell
  and never holds a gate slot. ops.report prints "80+ carry shadow" against
  the actual 14:45 flatten. A missed next session does not invent a fill.
- ops.report and the dashboard show every headline for all trades and
  again for entry score 80+ and 70–79.
- SESSION is written to `session_lines` before Discord. The day latches
  when that database write succeeds. This overrides freeze exception 5's
  "latches only after Discord returns success" for this path. Undelivered
  Discord chunks are queued and resent when the network returns.
  CRITICALs go first, then the rest in arrival order. A failed resend
  stops that pass so a later message does not pass an older one. A resend
  does not count another CRITICAL.
- `HEARTBEAT_URL` is fetched after each completed scan and exit pass during
  market hours, and once at the 08:15 CT prep. A failed ping is logged and
  ignored. Once per session, a normal Discord warning fires if the Mac is
  on battery. That warning is not a halt.
- Scan ids, exit ids, and the live clock banners use America/Chicago and
  say CT. The 08:45 first scan, the 13:00 0DTE flatten, the 13:45 cutoff,
  and the 14:45 flatten do not use a fixed UTC-5 offset. News and Squawk
  scoring are unchanged. Yahoo and scraper errors print one line per pass.
- `run_detached.sh` and `launchd/com.hedgefund.paperbot.plist` start the
  bot with no Terminal window and write logs to `logs/`. That agent is
  not loaded by this note. Bootout `com.hedgefund.bot` and stop the
  current gunicorn before the first bootstrap. launchd cannot read
  `~/Desktop` until Full Disk Access is granted. caffeinate does not
  cover lid-close sleep. The AC `pmset` commands are an operator step.
  Restarts are forbidden only between 08:15 and 15:00 CT on trading days.
  Any other time (including evenings and nights) is allowed.

## Pre-registered for the Nov 16-25 test (8 sessions)

Recorded 2026-11-14, before the new sample's first session. These rules
do not change the live config.

- Paper trades every score >= 70. Real money will take >= 80 only.
- Test passes if: no session is lost or cut short, no position is held
  overnight, every CRITICAL is delivered, total fill P&L is above -$1,000,
  and the 80+ bucket's mean R is above 0.
- A fail means extend the test, not change the rules.
- Real-money phase 1: 1 contract, max 3 positions, score >= 80, flat by
  14:45, no new trades after -3R on the day, halt at -15%.

Phase 1 is text only. Those limits are not live knobs.

## shadow hypotheses, pre-registered 2026-11-14

Recorded 2026-11-14, before the Nov 16 session. Shadow only. This rule
does not change the live score, the gate, size, or exits.

For an inflation release (CPI, PPI, PCE/personal income, import prices),
compare actual to forecast on headline month-over-month and, separately,
on core month-over-month. actual > forecast is bearish: context_adj is
−8 for a CALL and +8 for a PUT. actual < forecast is bullish: +8 for a
CALL and −8 for a PUT. actual == forecast is 0. A missing actual or
forecast stays null, and that print is not labeled in line. The two
series are not summed. The top-level context_adj, would_flip, and
would_flip_80 come from headline month-over-month. would_flip tests
whether that adjustment crosses 70. would_flip_80 is the same test at
80. Core month-over-month records the same flags on its own fields.
Tier 1 sets shadow would_block inside [release−30 min, release+15 min].
Tier 2 does not. would_block is not a live gate.

## SESSION_FINAL for the Nov 16-25 review

Recorded 2026-11-14, after the isolated Monday rehearsal. Shadow records
only. The score, the gate, size, stops, and exits are unchanged. The
trading stamp stays `v91c6693`.

The 14:45 SESSION line is unchanged. When the main loop enters night mode
after the flatten window, a separate line is built with
`fill_accounting.format_session_line` from that Chicago day's ledger,
prefixed `SESSION_FINAL`, and stored in `session_lines` with kind
`final`. It is also posted to Discord. For the test review, SESSION_FINAL
supersedes SESSION when both exist.

If positions are still open when night mode starts, the line is written
anyway with `incomplete=1` and Discord gets
`CRITICAL: SESSION_FINAL incomplete — open positions remain at night mode.`
A later flat book updates that same row. A second call for a day that
already has a complete final row writes nothing.

A paper open on the 30-minute scan records a shadow open tag, including
`next_event_name` and `minutes_to_next_event`. `would_block` is true when
the entry time sits inside any Tier 1 window, including a release that
has not printed yet. Each paper close that day gets a shadow close-tag
row for every calendar event released between entry and exit, with parsed
actual, forecast, prior, surprise, and SPY/QQQ reaction. A failure logs
and sends one non-critical Discord note. It does not change the fill.

## Shadow data

Recorded 2026-12-02, before the Dec 3 session. Shadow only.
The trading stamp stays `v91c6693`. These fields do not change a score,
the gate, a size, a stop, or an exit. A missing input stays NULL.

no adoption without the 30-session out-of-sample rule

- Delta-adjusted fill. At a paper entry the quote used is the ask. At a
  paper exit it is the bid. `est_real_price` is that quote plus delta
  times the ticker's move from the option quote's 1-minute bar to the
  ticker price at the fill. The evening quote-delay block prints
  `est_real R` beside the capture-minute estimate. It is not on
  SESSION_FINAL.
- Quote age and spot. The option `lastTradeDate` age in seconds, and
  the ticker spot, are stored at entry and at exit.
- Entry greeks. Delta, gamma, theta, and vega come from Black-Scholes
  using the chain IV, the spot, calendar days to expiry, and the
  recorded risk-free rate. The rate is the latest 13-week T-bill
  (`^IRX` close divided by 100). If that print is missing, the rate is
  the fixed 4.5% and the source is recorded. Theta is per calendar day.
- Underlying path. Each exit pass stores the ticker spot next to the
  option bid and mid of every position still open.
- Relative strength. At entry, the ticker's percent since the 08:30 CT
  open minus SPY's percent since the open. The sign matches a call when
  it is positive and a put when it is negative.
- Near misses. Scores from 65 through 69 are stored with the
  gate-blocked names. They share the 5-per-scan and 15-per-day caps.
  They do not add a Yahoo call.

## Shadow tickers

AMD, XLF, TLT, SPCX are shadow-only from Dec 3 (or the first session after this ships); joining the traded universe requires the 30-session out-of-sample rule and a new version with its own test.

## Shadow hypotheses, pre-registered 2026-11-26

Recorded 2026-11-26, before any row in `regime_marks`. Shadow only.
The trading stamp stays `v91c6693`. These logs do not change the live
score, the gate, size, stops, exits, the universe, or cadence.

H1 (alignment): entries with `aligned_with_spy_move` = true have higher
mean R_fill than entries with `aligned_with_spy_move` = false.

H2 (chop filter): if the SPY range by 10:00 CT is under a threshold
chosen ONLY from the first 15 sessions of this log, then entries after
10:00 CT that day have mean R_fill < 0. Tested on the next 15 sessions.
The 10:00 CT range is the latest `regime_marks.spy_range_pct` whose
`scanned_at` is at or before 10:00 CT that session. A session with no
such row is not scored. The threshold is not chosen in code.

H3 (volatility): puts entered while VIX1D is up since the open have
higher mean R_fill than puts entered while VIX1D is down since the
open, and the reverse for calls.

Adoption bar for any rule: at least 30 logged sessions, including at
least 3 trend_days and 3 chop_days; a day-block bootstrap 90% CI of
the improvement excludes zero; the result holds in both halves of the
sample; then a separate shadow-only confirmation period before any
live change. No other hypothesis may be discovered in this data and
adopted without the same out-of-sample step.

Evaluation note, no change now: the 70–79 bucket beat 80+ in both the
measurement and the test. Compare again at 30 sessions. This note does
not change the gate.

## Test extension, pre-registered 2026-11-25

Recorded 2026-11-25, before the Nov 30 session. The trading stamp stays
`v91c6693`. These rules do not change the live score, the gate, size,
stops, exits, the universe, or cadence.

- Result of Nov 16–25: FAIL on lost/partial sessions (Nov 18 network
  outage, Nov 19 machine down). Nov 18–19 are excluded from scoring.
- Extension: 8 consecutive clean sessions. The original pre-registration
  started Mon 2026-11-30. Dec 1 is not clean. The count restarts Dec 2.
  Nov 27 (early close) does not count. A lost or partial session resets
  the count after its cause is fixed.
- Clean session: all 12 scheduled scans ran; no gap > 15 min between
  exit passes 08:30–14:55 CT; no scan with 0/10 tickers fetched; ledger
  and SESSION_FINAL written only by the bot; no manual or simulated
  edits to production databases.
- 2026-11-25. Clarification before the extension starts: 'all 12 scheduled scans ran' is measured as >= 12 completed full scans 08:45–14:55 CT with no gap > 45 min, because the scheduler is interval-based and drifts.
- Strategy criteria unchanged, scored on all clean sessions together
  (6 from Nov 16–25 + the 8 new): fill P&L > −$1,000, 80+ bucket mean
  R_fill > 0, no overnight holds, every CRITICAL delivered with a
  recorded delivery time.
- Production databases are written only by the bot. Simulations only
  through tools/rehearsal.py on copies.
- 2026-11-28. Parity failure found: Nov 17–27 the scorer received Yahoo headlines from the nightly scrapers. Restored before the extension. Strategy criteria are scored on news-off sessions only: Nov 16 plus the 8 extension sessions. Nov 17–25 are reported separately as a news-on comparison and do not count toward pass/fail. Reliability criteria are unchanged.
- 2026-12-01, before the Dec 2 session. Dec 1 is NOT clean under the rule as written (12th scan completed 14:57:21, outside 08:45–14:55). The extension count resets; Dec 2 is day 1. From Dec 2 the scan clause is: first full scan starts by 09:00 CT; no gap > 45 min between consecutive completed full scans through 14:15 CT; at least one completed full scan starting at or after 14:00 CT. Reason: the scheduler drifts and the last scan is a late-session scan that cannot admit. All other clean clauses are unchanged. No past day is rescored.
