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
from discovery import (COVERAGE_LABEL, COVERAGE_NOTE, AlpacaDiscovery, MAX_AGE,
                       ProviderPreflightError, rank_rows, scan, session)
from edgar import enumerate_filings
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
discovery = {"enabled": False, "status": "disabled", "coverage": COVERAGE_LABEL,
             "coverage_note": COVERAGE_NOTE, "last_snapshot": None,
             "universe_rows": 0, "news_errors": 0,
             "delivery": "not_configured"}


def credentials():
    return env_value("ALPACA_API_KEY"), env_value("ALPACA_API_SECRET")


async def discovery_loop(key, provider=None):
    async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
        while True:
            try:
                observed = time.time()
                rows, count, news_errors = await scan(client, key, provider=provider)
                alertable = [row for row in rows.values() if row["state"] in ALERTABLE]
                await asyncio.to_thread(alert_journal.record,
                                        alertable, observed)
                delivery = await deliver_alerts(client, alertable, observed)
                discovered.clear()
                discovered.update(rows)
                discovery.update(status="live" if not news_errors else "news_degraded",
                                 last_snapshot=time.time(), universe_rows=count,
                                 news_errors=news_errors, delivery=delivery)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                discovered.clear()
                discovery.update(status=f"unavailable:{type(exc).__name__}", universe_rows=0, news_errors=0)
            # Provider-wide Alpaca sweeps restart no later than 60 seconds
            # after completion; Massive retains its faster 15-second cadence.
            await asyncio.sleep(15 if provider is None else 60)


async def deliver_alerts(client, rows, now):
    """Server-side persistent webhook: initial alert + 3 escalations."""
    webhook = env_value("SCANNER_WEBHOOK_URL")
    if not webhook:
        return "not_configured"
    repeat = int(env_value("SCANNER_ALERT_REPEAT_SECONDS", "300"))
    max_sends = int(env_value("SCANNER_ALERT_MAX_SENDS", "4"))
    due = await asyncio.to_thread(alert_journal.due_deliveries,
                                  rows, now, repeat, max_sends)
    delivered = 0
    for item in due:
        signal = item["signal"]
        payload = {
            "alert_id": item["alert_id"],
            "delivery_number": item["delivery_number"],
            "escalation": item["escalation"],
            "ticker": signal.get("ticker"),
            "price": signal.get("price"),
            "day_change_pct": signal.get("day_change_pct"),
            "state": signal.get("state"),
            "alert_state": signal.get("alert_state"),
            "do_not_chase": signal.get("do_not_chase"),
            "session": signal.get("session"),
            "timestamp_ct": signal.get("timestamp_ct"),
            "prev_close": signal.get("prev_close"),
            "raw_prev_close": signal.get("raw_prev_close"),
            "corporate_action": signal.get("corporate_action"),
            "price_change_1m_pct": signal.get("price_change_1m_pct"),
            "price_change_5m_pct": signal.get("price_change_5m_pct"),
            "acceleration_pct_per_min": signal.get("acceleration_pct_per_min"),
            "minute_volume": signal.get("minute_volume"),
            "cumulative_volume": signal.get("cumulative_volume"),
            "minute_volume_usd": signal.get("minute_volume_usd"),
            "daily_volume_usd": signal.get("daily_volume_usd"),
            "rvol": signal.get("rvol"),
            "rvol_method": signal.get("rvol_method"),
            "quote_age_seconds": signal.get("quote_age_seconds"),
            "news_health": signal.get("news_health"),
            "why_detected": signal.get("why_detected"),
            "upgrade_conditions": signal.get("upgrade_conditions"),
            "invalidation_level": signal.get("invalidation_level"),
            "latency": signal.get("latency"),
            "alert_text": signal.get("alert_text"),
            "reason": signal.get("reason"),
            "alert_label": signal.get("alert_label"),
            "second_chance": signal.get("second_chance"),
            "coverage": COVERAGE_LABEL,
            "catalyst": signal.get("catalyst"),
            "spread_pct": signal.get("spread_pct"),
            "confirmation_trigger": signal.get("confirmation_trigger"),
            "invalidation": signal.get("invalidation"),
            "affordability": signal.get("affordability"),
            "entry_status": signal.get("entry_status"),
            "note": "Alerts only; no trade was placed.",
        }
        ok, detail = False, "not attempted"
        for attempt in range(1, 4):
            try:
                response = await client.post(webhook, json=payload, timeout=10)
                response.raise_for_status()
                ok, detail = True, f"HTTP {response.status_code} attempt {attempt}"
                break
            except Exception as exc:
                detail = type(exc).__name__
                if attempt < 3:
                    await asyncio.sleep(attempt)
        await asyncio.to_thread(alert_journal.mark_delivery,
                                item["alert_id"], now, ok, detail)
        delivered += int(ok)
    return f"configured:{delivered}/{len(due)}_due_delivered"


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
            raise RuntimeError("Scanner rollout requires enabled Alpaca IEX configuration")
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


app = FastAPI(title="Unified Early-Mover Scanner", version="10.0.0", lifespan=lifespan)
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
    return {"name": "Unified Early-Mover Scanner", "version": "10.0.0", "feed": {"coverage": COVERAGE_LABEL, "coverage_note": COVERAGE_NOTE, "mode": discovery["status"]}, "discovery": discovery, "signals": len(signals()), "execution": "alerts_only_no_trading"}


@app.get("/health")
def health():
    return {"ok": True, "feed": {"coverage": COVERAGE_LABEL, "coverage_note": COVERAGE_NOTE, "mode": discovery["status"]}, "discovery": discovery, "symbols": len(scanner.mem), "signal_count": len(signals())}


@app.get("/config")
def config():
    return {
        "version": "10.0.0",
        "symbols": [],
        "coverage": COVERAGE_LABEL,
        "coverage_note": COVERAGE_NOTE,
        "discovery": discovery,
        "alert_delivery": "dashboard polling plus optional persistent server webhook with acknowledgment",
        "polling": "continuous: 60 seconds Alpaca, 15 seconds Massive",
        "catalyst_lookback_hours": 24,
        "alert_tiers": ["OBSERVE (unusual activity, insufficient confirmation)",
                        "EARLY MOMENTUM (price/volume accelerating, catalyst may be unverified)",
                        "CONFIRMED (liquidity, spread and/or verified catalyst qualify)",
                        "EXTENDED (past +30%, retained; DO NOT CHASE past +100%)",
                        "SECOND CHANCE (15-25% pullback after a +30% run)",
                        "INVALIDATED (structure/pullback low broke, no re-alert)"],
        "alert_fields": ["timestamp_ct", "session", "prev_close",
                         "corporate_action", "price_change_1m_pct",
                         "price_change_5m_pct", "rvol", "spread_pct",
                         "quote_age_seconds", "catalyst", "news_health",
                         "why_detected", "upgrade_conditions",
                         "invalidation_level", "latency", "delivery",
                         "alert_text"],
        "account_budget_context": float(env_value("SCANNER_ACCOUNT_BUDGET", "59")),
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


@app.get("/filings")
async def filings(window_minutes: int = Query(15, ge=1, le=720)):
    """Exhaustive EDGAR 8-K/6-K enumeration for the window (Dec 21).

    complete=False means a page cap/fetch gap stopped enumeration;
    the gap is labeled, completeness never implied.
    """
    now = time.time()
    async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
        return await enumerate_filings(
            client, now - window_minutes * 60, now)


@app.get("/alerts")
def alerts():
    return [item for item in signals() if item.get("state") in ALERTABLE]


@app.get("/alert-events")
def alert_events(after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    """Captured watch events, including those that are no longer current."""
    return alert_journal.read(after, limit, time.time())


@app.post("/ack/{alert_id}")
def acknowledge_alert(alert_id: str):
    ok = alert_journal.acknowledge(alert_id, time.time())
    return {"alert_id": alert_id, "acknowledged": ok}


@app.get("/delivery/{alert_id}")
def delivery_status(alert_id: str):
    return alert_journal.delivery_status(alert_id)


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

