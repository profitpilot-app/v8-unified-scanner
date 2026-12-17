"""Market-wide discovery lane for the existing alerts-only API."""
import asyncio
import math
import os
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
MARKET = "https://api.massive.com"
SNAPSHOTS = "/v2/snapshot/locale/us/markets/stocks/tickers"
NEWS = "/v2/reference/news"
MAX_AGE = 180
MIN_DOLLARS = 25_000
MIN_MINUTE_DOLLARS = 1_000
MAX_SPREAD = 5
LOOKBACK = 24 * 3600
BUDGET = float(os.getenv("SCANNER_ACCOUNT_BUDGET", "20.52"))
POSITIVE = re.compile(r"\b(acquir(?:e|es|ing)|acquisition|merger|earnings|financial results|"
                      r"contract|supply agreement|fda approval|phase [23]|raises guidance|"
                      r"definitive agreement|licens(?:e|ing) agreement|patent(?: issued| granted)?|"
                      r"regulatory approval|fee waiver)\b", re.I)
RISK = re.compile(r"\b(offering|dilution|reverse split|delisting|chapter 11|at.the.market|"
                  r"warrant exercise|convertible notes?)\b", re.I)


def num(value):
    try:
        x = float(value)
        return x if math.isfinite(x) else 0
    except (TypeError, ValueError):
        return 0


def epoch(value):
    x = num(value)
    return x / 1e9 if x >= 1e17 else x / 1e3 if x >= 1e12 else x


def fresh(ts, now):
    return ts > 0 and -2 <= now - ts <= MAX_AGE


def session(now):
    # Catalyst publication and overnight trading do not obey the old
    # 4:00 AM-3:00 PM CT window. Freshness checks still prevent stale rows.
    return True


def candidate(row, now):
    symbol = row.get("ticker", "")
    day, prev, minute = (row.get(k) or {} for k in ("day", "prevDay", "min"))
    trade, q = (row.get(k) or {} for k in ("lastTrade", "lastQuote"))
    trade_ts, minute_ts = epoch(trade.get("t")), epoch(minute.get("t"))
    price = num(trade.get("p")) if fresh(trade_ts, now) else num(minute.get("c"))
    ts = trade_ts if fresh(trade_ts, now) else minute_ts
    close = num(prev.get("c"))
    if not symbol or price <= 0 or close <= 0 or not fresh(ts, now):
        return None
    move = round((price / close - 1) * 100, 6)
    if move < 2:
        return None
    minute_dollars = num(minute.get("v")) * (num(minute.get("vw")) or num(minute.get("c")))
    # Snapshot cumulative volume includes premarket; dailyBar may omit it.
    av = num(minute.get("av"))
    dollars = (av * price if av > 0 else
               num(day.get("v")) * (num(day.get("vw")) or num(day.get("c"))))
    bid, ask = num(q.get("p")), num(q.get("P"))
    spread = (ask - bid) / ((ask + bid) / 2) * 100 if (
        0 < bid <= ask and fresh(epoch(q.get("t")), now)
    ) else None
    return {
        "ticker": symbol.upper(), "price": price, "day_change_pct": move,
        "daily_volume_usd": round(dollars), "minute_volume_usd": round(minute_dollars),
        "spread_pct": round(spread, 3) if spread is not None else None,
        "bid": bid or None, "ask": ask or None,
        "session_high": num(day.get("h")) or None,
        "session_low": num(day.get("l")) or None,
        "timestamp": ts, "score": 0, "source": "market_discovery",
        "minute_fresh": fresh(minute_ts, now),
    }


def classify(row, articles, now):
    row = dict(row)
    gain = row["day_change_pct"]
    state, reason = "WATCH", "CATALYST_UNVERIFIED"
    for article in articles:
        title = article.get("title") or ""
        try:
            published = datetime.fromisoformat(article["published_utc"].replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError, KeyError, AttributeError):
            continue
        if not now - LOOKBACK <= published <= now or not article.get("article_url"):
            continue
        if RISK.search(title):
            reason = "FINANCING_OR_CORPORATE_ACTION_RISK"
            break
        if POSITIVE.search(title):
            row.setdefault("catalyst", {"title": title, "timestamp": published,
                                      "url": article["article_url"]})
    if gain >= 500:
        reason = "VERIFY_PRIOR_CLOSE_AND_CORPORATE_ACTION"
    elif reason == "FINANCING_OR_CORPORATE_ACTION_RISK":
        pass
    elif gain >= 30:
        state, reason = "EXTENDED / CHASE RISK", "ABOVE_DISCOVERY_CAP"
    elif not row["minute_fresh"] or row["daily_volume_usd"] < MIN_DOLLARS or row["minute_volume_usd"] < MIN_MINUTE_DOLLARS:
        reason = "LIQUIDITY_UNCONFIRMED"
    elif row["spread_pct"] is None:
        reason = "FRESH_QUOTE_UNAVAILABLE"
    elif row["spread_pct"] > MAX_SPREAD:
        reason = "WIDE_SPREAD"
    elif "catalyst" in row:
        state, reason = "PRECURSOR", "MARKET_DISCOVERY_WATCH"
        row["score"] = min(60, 40 + int(gain))
    reference = row.get("ask") or row.get("price") or 0
    shares = int(BUDGET // reference) if reference > 0 and BUDGET > 0 else 0
    qualified = state == "PRECURSOR"
    row.update(
        affordability={"budget": BUDGET, "whole_shares": shares,
                       "status": "AFFORDABLE" if shares else "UNAFFORDABLE"},
        entry_status=("ACTIONABLE ALERT — CONFIRMATION REQUIRED" if qualified and shares else
                      "QUALITY SIGNAL / UNAFFORDABLE" if qualified else
                      "WATCH ONLY / NO ENTRY"),
        confirmation_trigger=(
            f'Hold above ${reference:.4g} for two consecutive scans with spread <= {MAX_SPREAD:.1f}%'
            if qualified and reference > 0 else
            "No entry trigger until catalyst, price, liquidity and spread qualify"
        ),
        invalidation=(f"Spread above {MAX_SPREAD:.1f}% or two-scan price hold fails"),
        state=state, reason=reason, watch_only=True,
               alert_id=f'{datetime.fromtimestamp(now, CT).date()}:{row["ticker"]}')
    return row


async def fetch(client, key, path, **params):
    response = await client.get(MARKET + path, headers={"Authorization": f"Bearer {key}"}, params=params)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or data.get("status") in {"ERROR", "NOT_AUTHORIZED", "DELAYED"}:
        raise ValueError("market data unavailable or delayed")
    return data


async def scan(client, key, now=None, provider=None):
    now = now if now is not None else time.time()
    market_news_error = 0
    if provider and hasattr(provider, "market_news"):
        try:
            await provider.market_news(client, now)
        except Exception:
            market_news_error = 1
    if provider:
        snapshots = await provider.snapshots(client)
    else:
        data = await fetch(client, key, SNAPSHOTS, include_otc="false")
        snapshots = data.get("tickers")
    if not isinstance(snapshots, list) or not snapshots:
        raise ValueError("empty market snapshot")
    ranked = sorted((c for r in snapshots if (c := candidate(r, now))),
                    key=lambda c: c["minute_volume_usd"], reverse=True)
    # Lookup headlines for potential early alerts first; retain extended movers for review.
    eligible = [c for c in ranked if 2 <= c["day_change_pct"] < 30 and c["minute_fresh"]
                and c["daily_volume_usd"] >= MIN_DOLLARS and c["minute_volume_usd"] >= MIN_MINUTE_DOLLARS
                and c["spread_pct"] is not None and c["spread_pct"] <= MAX_SPREAD]
    enriched = {}
    sem = asyncio.Semaphore(4)
    async def enrich(row):
        async with sem:
            if provider:
                cached = (provider.cached_news(row["ticker"], now)
                          if hasattr(provider, "cached_news") else [])
                live = await provider.news(client, row["ticker"])
                enriched[row["ticker"]] = cached + [n for n in live if n not in cached]
            else:
                payload = await fetch(client, key, NEWS, ticker=row["ticker"], limit=12,
                                      order="desc", sort="published_utc")
                enriched[row["ticker"]] = payload.get("results") or []
    outcomes = await asyncio.gather(*(enrich(c) for c in eligible[:12]), return_exceptions=True)
    return ({c["ticker"]: classify(c, enriched.get(c["ticker"], []), now)
             for c in ranked[:60] + eligible[:12]}, len(snapshots),
            market_news_error + sum(isinstance(o, Exception) for o in outcomes))


def rank_rows(discoveries, now, alertable):
    rows = {rec["ticker"]: dict(rec, sources=["market_discovery"],
                                alert_id=f'{datetime.fromtimestamp(now, CT).date()}:{rec["ticker"]}')
            for rec in discoveries}
    return sorted(rows.values(), key=lambda row: (row["state"] in alertable, row.get("score", 0)), reverse=True)


def iso_epoch(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.timestamp() if stamp.tzinfo else 0
    except (ValueError, TypeError, AttributeError):
        return 0


class ProviderPreflightError(RuntimeError):
    def __init__(self, step, error):
        status = getattr(getattr(error, "response", None), "status_code", None)
        super().__init__(f"Scanner provider preflight {step}: " +
                         (f"HTTP {status}" if status else type(error).__name__))


class AlpacaDiscovery:
    """Use already-entitled SIP credentials, not IEX or delayed data."""

    def __init__(self, key, secret, paper=True, allow_asset_fallback=False):
        self.headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
        self.host = "https://paper-api.alpaca.markets" if paper else "https://api.alpaca.markets"
        self.allow_asset_fallback = allow_asset_fallback
        self.tickers = []
        self.refresh_at = 0
        self.news_cache = {}

    async def get(self, client, url, **params):
        response = await client.get(url, headers=self.headers, params=params)
        response.raise_for_status()
        return response.json()

    async def preflight(self, client):
        """Require a SIP response, a listed universe and reachable news."""
        step = "sip_snapshot"
        try:
            sample = await self.get(client, "https://data.alpaca.markets/v2/stocks/snapshots",
                                    symbols="AAPL,SPY", feed="sip")
            data = sample.get("snapshots") or sample
            if not all((data.get(ticker) or {}).get("latestQuote") for ticker in ("AAPL", "SPY")):
                raise ValueError("SIP quote sample incomplete")
            step = "listed_assets"
            await self.refresh_universe(client)
            if len(self.tickers) < 1000:
                raise ValueError("U.S. market universe incomplete")
            step = "news"
            await self.news(client, "AAPL")
        except Exception as exc:
            raise ProviderPreflightError(step, exc) from None
        return len(self.tickers)

    async def refresh_universe(self, client):
        try:
            assets = await self.get(client, self.host + "/v2/assets", status="active", asset_class="us_equity")
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if not self.allow_asset_fallback or status not in {401, 403}:
                raise
            target = ("https://api.alpaca.markets" if self.host == "https://paper-api.alpaca.markets"
                      else "https://paper-api.alpaca.markets")
            assets = await self.get(client, target + "/v2/assets", status="active", asset_class="us_equity")
            self.host = target
        self.tickers = sorted({a["symbol"] for a in assets if a.get("symbol")
                               and a.get("exchange") not in {None, "OTC"}})
        self.refresh_at = time.monotonic() + 14400

    async def snapshots(self, client):
        if time.monotonic() >= self.refresh_at or not self.tickers:
            await self.refresh_universe(client)
        sem = asyncio.Semaphore(4)
        async def batch(tickers):
            async with sem:
                data = await self.get(client, "https://data.alpaca.markets/v2/stocks/snapshots",
                                      symbols=",".join(tickers), feed="sip")
            return [self.normalize(symbol, snap) for symbol, snap in (data.get("snapshots") or data).items()
                    if isinstance(snap, dict)]
        groups = [self.tickers[i:i+100] for i in range(0, len(self.tickers), 100)]
        # A partial provider batch failure must not be reported as complete coverage.
        results = await asyncio.gather(*(batch(g) for g in groups), return_exceptions=True)
        if any(isinstance(group, BaseException) for group in results):
            raise ValueError("incomplete Alpaca snapshot sweep")
        return [row for group in results for row in group]

    @staticmethod
    def normalize(symbol, snap):
        trade, quote = (snap.get(k) or {} for k in ("latestTrade", "latestQuote"))
        minute = dict(snap.get("minuteBar") or {})
        minute["t"] = iso_epoch(minute.get("t"))
        return {"ticker": symbol, "day": snap.get("dailyBar"), "prevDay": snap.get("prevDailyBar"),
                "min": minute, "lastTrade": {"p": trade.get("p"), "t": iso_epoch(trade.get("t"))},
                "lastQuote": {"p": quote.get("bp"), "P": quote.get("ap"), "t": iso_epoch(quote.get("t"))}}

    async def news(self, client, ticker):
        data = await self.get(client, "https://data.alpaca.markets/v1beta1/news",
                              symbols=ticker, limit=12, sort="desc")
        return [{"title": n.get("headline"), "article_url": n.get("url"),
                 "published_utc": n.get("created_at")} for n in data.get("news", [])]

    async def market_news(self, client, now):
        """Cache the latest market-wide headlines before a ticker moves."""
        data = await self.get(client, "https://data.alpaca.markets/v1beta1/news",
                              limit=50, sort="desc", exclude_content="true")
        cutoff = now - LOOKBACK
        for item in data.get("news", []) or []:
            published = iso_epoch(item.get("created_at"))
            if not cutoff <= published <= now + 120:
                continue
            article = {"title": item.get("headline"), "article_url": item.get("url"),
                       "published_utc": item.get("created_at")}
            for raw in item.get("symbols", []) or []:
                symbol = str(raw).upper().strip()
                if symbol:
                    bucket = self.news_cache.setdefault(symbol, [])
                    if article not in bucket:
                        bucket.insert(0, article)
        self.news_cache = {
            symbol: [a for a in articles
                     if iso_epoch(a.get("published_utc")) >= cutoff][:20]
            for symbol, articles in self.news_cache.items()
        }
        return sum(len(v) for v in self.news_cache.values())

    def cached_news(self, ticker, now):
        cutoff = now - LOOKBACK
        return [a for a in self.news_cache.get(ticker, [])
                if iso_epoch(a.get("published_utc")) >= cutoff]

