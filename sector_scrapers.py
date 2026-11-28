import os
import time
import yfinance as yf
from news_memory import save_headline, clear_expired_news
from yf_client import SESSION, TICKER_PACING_SECONDS, crumb_backoff_remaining

# Configuration variables
BYPASS_SCRAPER_WAIT = os.environ.get("BYPASS_SCRAPER_WAIT", "false").lower() == "true"

# One night harvest hits each of these once. Disabled gov/China scrapers
# are not in the list — they do not call Yahoo.
TECH_NEWS_TICKERS = ["AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA"]
MACRO_NEWS_TICKERS = ["SPY", "QQQ", "IWM"]
POLITICS_NEWS_SOURCES = ["^GSPC", "^TNX"]
FUTURES_SYMBOLS = ("ES=F", "NQ=F")


def _crumb_blocked(label: str) -> bool:
    """True when getcrumb returned 429 and the backoff window is still open."""
    remaining = crumb_backoff_remaining()
    if remaining <= 0:
        return False
    print(
        f"[Yahoo] skipping {label} — crumb backoff {remaining:.0f}s remaining"
    )
    return True

def extract_article_info(article):
    """
    Robust helper to extract the news headline title and publisher from yfinance.
    Handles both legacy (flat) and new (nested 'content' key) yfinance news structures.
    """
    if not isinstance(article, dict):
        return "Unknown Title", "Unknown Publisher"
        
    content = article.get("content", {})
    if content:
        title = content.get("title")
        provider_info = content.get("provider", {})
        publisher = provider_info.get("displayName") or provider_info.get("name") or content.get("publisher")
        if title:
            return title, publisher or "Unknown Publisher"
            
    # Fallback to legacy top-level keys
    title = article.get("title")
    publisher = article.get("publisher") or article.get("provider")
    if isinstance(publisher, dict):
        publisher = publisher.get("displayName") or publisher.get("name")
        
    return title or "Unknown Title", publisher or "Unknown Publisher"

def _flush_scrape_errors(label: str, errors: list[str]) -> None:
    if not errors:
        return
    print(f"[Employee] {label}: {len(errors)} error(s); first: {errors[0]}")


def scrape_tech_sector():
    """
    Employee Tier - Tech Scraper:
    Scrapes live news for AAPL, MSFT, NVDA, AMZN, META, GOOGL, TSLA and saves it.
    """
    tickers = list(TECH_NEWS_TICKERS)
    print("[Employee] Tech Scraper: Scanning tech sector news...")
    
    count = 0
    errors: list[str] = []
    for i, ticker in enumerate(tickers):
        if _crumb_blocked("tech news"):
            break
        try:
            stock = yf.Ticker(ticker, session=SESSION)
            articles = stock.news
            if articles:
                for article in articles:
                    title, publisher = extract_article_info(article)
                    if title and title != "Unknown Title":
                        saved = save_headline(ticker, "Tech", publisher, title, shadow=True)
                        if saved:
                            count += 1
        except Exception as e:
            errors.append(f"{ticker} ({e})")
        if i < len(tickers) - 1:
            time.sleep(TICKER_PACING_SECONDS)
    _flush_scrape_errors("Tech Scraper", errors)
    print(f"[Employee] Tech Scraper: Saved {count} new tech headlines.")

def scrape_macro_finance():
    """
    Employee Tier - Macro Scraper:
    Scrapes broad index ETFs (SPY, QQQ, IWM) for macroeconomic news.
    """
    tickers = list(MACRO_NEWS_TICKERS)
    print("[Employee] Macro Scraper: Scanning macroeconomic index news...")
    
    count = 0
    errors = []
    for i, ticker in enumerate(tickers):
        if _crumb_blocked("macro news"):
            break
        try:
            stock = yf.Ticker(ticker, session=SESSION)
            articles = stock.news
            if articles:
                for article in articles:
                    title, publisher = extract_article_info(article)
                    if title and title != "Unknown Title":
                        saved = save_headline(ticker, "Macro", publisher, title, shadow=True)
                        if saved:
                            count += 1
        except Exception as e:
            errors.append(f"{ticker} ({e})")
        if i < len(tickers) - 1:
            time.sleep(TICKER_PACING_SECONDS)
            
    _flush_scrape_errors("Macro Scraper", errors)
    print(f"[Employee] Macro Scraper: Saved {count} new macro headlines.")

def scrape_politics_government():
    """
    Employee Tier - Politics/Gov Scraper:
    Scrapes major economic policy announcements and Federal Reserve news.
    Uses broad index feeds (^GSPC, ^TNX) and filters for policy/macro economic keywords.
    """
    print("[Employee] Politics/Gov Scraper: Scanning broad feeds for economic policy & Fed news...")
    source_tickers = list(POLITICS_NEWS_SOURCES)
    keywords = ["fed", "federal reserve", "powell", "yellen", "tariff", "policy", "rate", "inflation", "economic", "treasury", "government", "white house", "congress"]
    
    count = 0
    errors = []
    for i, source in enumerate(source_tickers):
        if _crumb_blocked("politics news"):
            break
        try:
            stock = yf.Ticker(source, session=SESSION)
            articles = stock.news
            if articles:
                for article in articles:
                    title, publisher = extract_article_info(article)
                    if title and title != "Unknown Title":
                        title_lower = title.lower()
                        # Verify if the headline matches macro policy keywords
                        if any(kw in title_lower for kw in keywords):
                            # Save under a unified "FED" symbol in the Politics sector
                            saved = save_headline("FED", "Politics", publisher, title, shadow=True)
                            if saved:
                                count += 1
        except Exception as e:
            errors.append(f"{source} ({e})")
        if i < len(source_tickers) - 1:
            time.sleep(TICKER_PACING_SECONDS)
            
    _flush_scrape_errors("Politics Scraper", errors)
    print(f"[Employee] Politics Scraper: Saved {count} new economic policy headlines.")

def fetch_overnight_futures():
    """
    Employee Tier - Futures Scraper:
    Fetches pre-market percentage changes for S&P 500 E-mini futures (ES=F)
    and Nasdaq 100 E-mini futures (NQ=F) via yfinance.
    Saves percentage change and pricing details to the memory database.
    """
    print("[Employee] Futures Scraper: Scraping overnight global futures...")
    futures = {
        "ES=F": "S&P 500 E-mini Futures",
        "NQ=F": "Nasdaq 100 E-mini Futures",
    }
    
    count = 0
    errors = []
    futures_items = [(symbol, futures[symbol]) for symbol in FUTURES_SYMBOLS]
    for i, (symbol, name) in enumerate(futures_items):
        if _crumb_blocked("overnight futures"):
            break
        try:
            ticker = yf.Ticker(symbol, session=SESSION)
            info = ticker.info
            pct_change = info.get("regularMarketChangePercent")
            current_price = info.get("regularMarketPrice")
            
            # If regularMarketChangePercent is missing, try calculating it from close
            if pct_change is None:
                prev_close = info.get("regularMarketPreviousClose") or info.get("previousClose")
                if current_price and prev_close:
                    pct_change = ((current_price - prev_close) / prev_close) * 100.0
                    
            # History as last real source — never invent 0.00%.
            if pct_change is None:
                hist = ticker.history(period="1d")
                if not hist.empty:
                    current_price = hist["Close"].iloc[-1]
                    prev_close = ticker.info.get("previousClose")
                    if current_price and prev_close:
                        pct_change = ((current_price - prev_close) / prev_close) * 100.0

            if pct_change is None or current_price is None:
                print(
                    f"[Employee] Futures Scraper: {name} ({symbol}) — "
                    "no live % or price; writing nothing."
                )
                continue

            pct_change = float(pct_change)
            current_price = float(current_price)
            if current_price <= 0:
                print(
                    f"[Employee] Futures Scraper: {name} ({symbol}) — "
                    "non-positive price; writing nothing."
                )
                continue

            direction = "UP" if pct_change >= 0 else "DOWN"
            title = (
                f"{name} is trending {direction} by {pct_change:+.2f}% "
                f"(Price: ${current_price:,.2f})"
            )
            saved = save_headline(
                symbol, "Macro", "Yahoo Finance", title, sentiment_score=pct_change
            )
            try:
                import fill_accounting
                fill_accounting.note_futures_ok()
            except Exception:
                pass
            if saved:
                count += 1
                print(f"[Employee] Futures Scraper: Saved {name} pre-market headline.")
        except Exception as e:
            errors.append(f"{symbol} ({e})")
        if i < len(futures_items) - 1:
            time.sleep(TICKER_PACING_SECONDS)
            
    _flush_scrape_errors("Futures Scraper", errors)
    print(f"[Employee] Futures Scraper: Saved {count} futures data points.")


# ==========================================
# 🚀 SCRAPER DAEMON LOOP
# ==========================================
if __name__ == "__main__":
    print("\n--- INITIATING NEWS HARVESTING DAEMON LOOP ---")
    
    # Run once daily or scan interval configurations
    sleep_interval = 2 if BYPASS_SCRAPER_WAIT else 1200 # 20 minutes sleep standard
    
    while True:
        start_time = time.time()
        print(f"\n[System] Starting news harvest cycle at {time.strftime('%Y-%m-%d %H:%M:%S')}...")
        
        # Execute employee scrapers
        scrape_tech_sector()
        scrape_macro_finance()
        scrape_politics_government()
        fetch_overnight_futures()
        
        # Run expired cleanup (older than 90 days)
        clear_expired_news()
        
        duration = time.time() - start_time
        print(f"[System] News harvest completed in {duration:.2f} seconds.")
        
        # Exit if test bypass variable is true
        if BYPASS_SCRAPER_WAIT:
            print("[System] Test bypass activated. Exiting daemon cycle.")
            break
            
        print(f"Sleeping {sleep_interval // 60} minutes until next cycle...")
        time.sleep(sleep_interval)
