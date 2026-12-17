from datetime import datetime
from fastapi.testclient import TestClient

import main


def test_api_only_returns_current_market_wide_rows(monkeypatch):
    ts = datetime.fromisoformat("2026-12-16T09:45:00-06:00").timestamp()
    monkeypatch.setattr(main.time, "time", lambda: ts)
    monkeypatch.setenv("LIVE_FEED_ENABLED", "true")
    monkeypatch.setenv("SCAN_SYMBOLS", "JAGX,TCRT")
    monkeypatch.delenv("MARKET_DISCOVERY_ENABLED", raising=False)
    monkeypatch.setattr(main, "discovered", {
        "CSAI": {"ticker": "CSAI", "state": "PRECURSOR", "score": 50, "timestamp": ts},
        "LIDR": {"ticker": "LIDR", "state": "EXTENDED / CHASE RISK", "score": 0, "timestamp": ts},
        "STALE": {"ticker": "STALE", "state": "PRECURSOR", "score": 60, "timestamp": ts-900},
    })
    with TestClient(main.app) as client:
        assert [r["ticker"] for r in client.get("/alerts").json()] == ["CSAI"]
        assert [r["ticker"] for r in client.get("/signals").json()] == ["CSAI", "LIDR"]
        assert client.get("/signal/CSAI").json()["alert_id"] == "2026-12-16:CSAI"
        assert client.get("/config").json()["symbols"] == []
        assert client.get("/health").json()["discovery"]["enabled"] is False
        assert client.post("/tick", json={"ticker": "JAGX", "price": 4}).status_code == 200
        assert client.get("/signal/JAGX").json()["state"] == "UNKNOWN"
        assert client.get("/").json()["execution"] == "alerts_only_no_trading"


def test_required_data_gate_refuses_disabled_rollout(monkeypatch):
    import pytest

    monkeypatch.setenv("MARKET_DISCOVERY_REQUIRE_READY", "true")
    monkeypatch.setenv("MARKET_DISCOVERY_ENABLED", "false")
    with pytest.raises(RuntimeError, match="requires enabled Alpaca SIP"):
        with TestClient(main.app):
            pass


def test_required_data_gate_passes_with_preflight(monkeypatch):
    async def mocked_preflight(self, client):
        return 7000

    async def idle_loop(*args):
        return None

    monkeypatch.setenv("MARKET_DISCOVERY_REQUIRE_READY", "true")
    monkeypatch.setenv("MARKET_DISCOVERY_ENABLED", "true")
    monkeypatch.setenv("ALPACA_API_KEY", "fixture-only")
    monkeypatch.setenv("ALPACA_API_SECRET", "fixture-only")
    monkeypatch.setattr(main.AlpacaDiscovery, "preflight", mocked_preflight)
    monkeypatch.setattr(main, "discovery_loop", idle_loop)
    with TestClient(main.app) as client:
        result = client.get("/health").json()["discovery"]
        assert result["preflight"] == "passed"
        assert result["preflight_universe"] == 7000
