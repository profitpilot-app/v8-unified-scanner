import asyncio
import json
import os
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from alert_journal import AlertJournal
from audit import AlertAudit
from discovery import AlpacaDiscovery, MAX_AGE, ProviderPreflightError, rank_rows, scan, session
from scanner import ALERTABLE, UnifiedScannerV9


def env_value(name, default=None):
    value = os.getenv(name)
    if value is None:
        return default
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1].strip()
    return value or default


scanner = UnifiedScannerV9()
audit = AlertAudit()
alert_journal = AlertJournal(env_value("ALERT_EVENT_DB", "discovery_events.db"))
discovered = {}
discovery = {"enabled": False, "status": "disabled", "last_snapshot": None,
             "universe_rows": 0, "news_errors": 0}


def credentials():
    return env_value("ALPACA_API_KEY"), env_value("ALPACA_API_SECRET")


async def discovery_loop(key, provider=None):
    async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
        while True:
            if not session(time.time()):
                discovered.clear()
                discovery.update(status="outside_scan_hours", universe_rows=0, news_errors=0)
                await asyncio.sleep(15)
                continue
            try:
                rows, count, news_errors = await scan(client, key, provider=provider)
                await asyncio.to_thread(alert_journal.record,
                                        [row for row in rows.values() if row["state"] in ALERTABLE],
                                        time.time())
                discovered.clear()
                discovered.update(rows)
                discovery.update(status="live" if not news_errors else "news_degraded",
                                 last_snapshot=time.time(), universe_rows=count, news_errors=news_errors)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                discovered.clear()
                discovery.update(status=f"unavailable:{type(exc).__name__}", universe_rows=0, news_errors=0)
            await asyncio.sleep(15 if provider is None else 60)


@asynccontextmanager
async def lifespan(app):
    tasks = []
    wide_enabled = env_value("MARKET_DISCOVERY_ENABLED", "false").lower() == "true"
    mode = env_value("MARKET_DISCOVERY_PROVIDER", "alpaca").lower()
    market_key = env_value("MASSIVE_API_KEY") if wide_enabled and mode == "massive" else None
    key, secret = credentials() if wide_enabled and mode == "alpaca" else (None, None)
    assets_env = env_value("ALPACA_ASSETS_ENV", "auto")
    provider = AlpacaDiscovery(key, secret, paper=assets_env != "live",
                               allow_asset_fallback=assets_env == "auto") if key and secret else None
    discovery.update(enabled=wide_enabled, provider=mode if wide_enabled else None,
                     status="starting" if market_key or provider else
                     "missing_or_unknown_market_data_configuration" if wide_enabled else "disabled")
    gate = env_value("MARKET_DISCOVERY_REQUIRE_READY", "false").lower() == "true"
    if gate:
        if not provider:
            raise RuntimeError("Scanner rollout requires enabled Alpaca SIP configuration")
        try:
            async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
                universe = await provider.preflight(client)
        except ProviderPreflightError:
            raise
        except Exception as exc:
            raise RuntimeError(f"Scanner provider preflight failed: {type(exc).__name__}") from None
        discovery.update(preflight="passed", preflight_universe=universe)
    if market_key or provider:
        tasks.append(asyncio.create_task(discovery_loop(market_key, provider)))
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(title="Unified Early-Mover Scanner", version="9.2.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://pre-repricing-runner-scanner-v51.dannyinhouston872966.chatgpt.site",
        "http://localhost:3000",
        "http://localhost:8080",
    ],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


class Tick(BaseModel):
    ticker: str
    price: float
    previous_close: float = 0
    day_change_pct: float = 0
    daily_volume_usd: float = 0
    cumulative_volume: float = 0
    float_shares: int = 50_000_000
    post_split_shares: int | None = None
    reverse_split_sessions: int = 999
    armed_continuation: bool = False
    prior_move_pct: float = 0
    market_cap: float = 0
    spread_pct: float = 0
    depth_ok: bool = True
    rvol: float = 1
    vol_1m: float = 0
    price_vector_1m: float = 0
    price_vector_5m: float = 0
    near_breakout: bool = False
    breakout_valid: bool = False
    compression_break: bool = False
    volatility_pct: float = 3
    sec_text: str = ""
    form_type: str = ""
    asymmetry_score: int = 0
    financing_cleanup: bool = False
    halted: bool = False
    timestamp: float | None = None


@app.get("/")
def root():
    return {"name": "Unified Early-Mover Scanner", "version": "9.2.0", "feed": {"coverage": "market_wide", "mode": discovery["status"]}, "discovery": discovery, "signals": len(signals()), "execution": "alerts_only_no_trading"}


@app.get("/health")
def health():
    return {"ok": True, "feed": {"coverage": "market_wide", "mode": discovery["status"]}, "discovery": discovery, "symbols": len(scanner.mem), "signal_count": len(signals())}


@app.get("/config")
def config():
    return {
        "version": "9.2.0",
        "symbols": [],
        "coverage": "U.S. market-wide discovery only; no fixed ticker list",
        "discovery": discovery,
        "alert_delivery": "dashboard polling and browser notifications while the page is open",
        "trade_execution": False,
    }


@app.post("/tick")
def tick(tick: Tick):
    data = tick.model_dump()
    data["timestamp"] = data["timestamp"] or time.time()
    result = scanner.process_tick(data)
    audit.record(result, "manual_tick")
    return result


@app.get("/signals")
def signals():
    now = time.time()
    active = [row for row in discovered.copy().values() if now - row["timestamp"] <= MAX_AGE and session(now)]
    return rank_rows(active, now, ALERTABLE)


@app.get("/signal/{ticker}")
def signal(ticker: str):
    return next((row for row in signals() if row["ticker"] == ticker.upper()),
                {"ticker": ticker.upper(), "state": "UNKNOWN"})


@app.get("/alerts")
def alerts():
    return [item for item in signals() if item.get("state") in ALERTABLE]


@app.get("/alert-events")
def alert_events(after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    """Captured watch events, including those that are no longer current."""
    return alert_journal.read(after, limit, time.time())


@app.get("/audit/{ticker}")
def audit_history(ticker: str):
    return {"ticker": ticker.upper(), "alerts": audit.history(ticker)}


@app.post("/audit/mover/{ticker}")
def audit_mover(ticker: str, price: float, gain: float):
    return audit.audit_mover(ticker, price, gain)


@app.post("/self-test")
def self_test():
    base = {
        "ticker": "V8TEST", "price": 1.0, "previous_close": .97, "day_change_pct": 3.09,
        "daily_volume_usd": 750_000, "cumulative_volume": 600_000, "float_shares": 2_500_000,
        "market_cap": 25_000_000, "spread_pct": 1.0, "rvol": 6.0, "vol_1m": 120_000,
        "price_vector_1m": 1.8, "price_vector_5m": 3.1, "near_breakout": True,
        "breakout_valid": True, "compression_break": True, "volatility_pct": 3.0,
        "sec_text": "definitive agreement contract award", "form_type": "", "asymmetry_score": 8,
        "halted": False, "timestamp": time.time(),
    }
    result = scanner.process_tick(base)
    jagx = scanner.process_tick({
        **base, "ticker": "JAGXTEST", "price": .11, "previous_close": .107,
        "day_change_pct": 2.8, "daily_volume_usd": 50_000, "cumulative_volume": 2_132_000,
        "float_shares": 520_088, "post_split_shares": 520_088, "reverse_split_sessions": 4,
        "rvol": 4.1, "price_vector_1m": .8, "price_vector_5m": 2.2,
        "sec_text": "reverse split fda fee waiver",
    })
    return {
        "ok": result.get("trigger_price") is not None and jagx.get("trigger_price") is not None and jagx.get("first_alert_move_pct") == 2.8,
        "general_result": result,
        "jagx_benchmark": jagx,
        "feed_config": dict(discovery),
    }
