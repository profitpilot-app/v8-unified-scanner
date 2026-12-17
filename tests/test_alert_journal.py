from datetime import datetime

from fastapi.testclient import TestClient
import httpx
import pytest

from alert_journal import AlertJournal
from discovery import AlpacaDiscovery, ProviderPreflightError
import main


def test_a_slower_client_recovers_one_event_after_live_row_expires(monkeypatch, tmp_path):
    first = datetime.fromisoformat("2026-12-16T09:45:00-06:00").timestamp()
    row = {"ticker": "CSAI", "state": "PRECURSOR", "score": 50, "timestamp": first,
           "alert_id": "2026-12-16:CSAI"}
    path = tmp_path / "alerts.db"
    journal = AlertJournal(path)
    journal.record([row], first)
    journal.record([{**row, "score": 60}], first + 10)
    # Reopen from disk and move 15 minutes past the qualifying event.
    monkeypatch.setattr(main, "alert_journal", AlertJournal(path))
    monkeypatch.setattr(main, "discovered", {"CSAI": row})
    monkeypatch.setattr(main.time, "time", lambda: first + 900)
    with TestClient(main.app) as c:
        assert c.get("/alerts").json() == []
        page = c.get("/alert-events?after=0&limit=1").json()
        assert len(page["events"]) == 1 and not page["has_more"]
        assert page["events"][0]["first_seen"] == first
        assert page["events"][0]["signal"] == row
        assert c.get("/alert-events", params={"after": page["next_cursor"]}).json()["events"] == []


def test_data_denial_names_provider_step_without_secret():
    import asyncio
    provider = AlpacaDiscovery("test-only", "do-not-print")
    def handle(request):
        return httpx.Response(403, text="do-not-print")
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False) as client:
            await provider.preflight(client)
    with pytest.raises(ProviderPreflightError) as error:
        asyncio.run(run())
    assert str(error.value) == "Scanner provider preflight sip_snapshot: HTTP 403"


def test_persistent_delivery_repeats_until_acknowledged(tmp_path):
    journal = AlertJournal(tmp_path / "alerts.db")
    first = datetime.fromisoformat("2026-12-17T06:48:00-06:00").timestamp()
    row = {"ticker": "XPON", "state": "PRECURSOR", "score": 52,
           "timestamp": first, "alert_id": "2026-12-17:XPON"}
    due = journal.due_deliveries([row], first)
    assert due[0]["delivery_number"] == 1 and due[0]["escalation"] == 0
    journal.mark_delivery(row["alert_id"], first, True, "HTTP 200")
    assert journal.due_deliveries([row], first + 299) == []
    due = journal.due_deliveries([row], first + 300)
    assert due[0]["delivery_number"] == 2 and due[0]["escalation"] == 1
    assert journal.acknowledge(row["alert_id"], first + 301)
    assert journal.due_deliveries([row], first + 900) == []
    assert journal.delivery_status(row["alert_id"])["acknowledged"] is True

