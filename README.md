# Unified Scanner v9.2 — market-wide only

One U.S. market discovery queue, no fixed-symbol watch or WebSocket subscription.
The old LIVE_FEED_ENABLED and SCAN_SYMBOLS flags do not start any watch.
The old scoring engine remains for isolated manual diagnostics (/tick and
/self-test); manual diagnostics do not enter the live discovery queue.
This service never submits trades, and the visual preview is illustrative.

## Run locally

    python -m pip install -r requirements.txt
    python -m pytest -q
    uvicorn main:app --host 127.0.0.1 --port 8080

Discovery requires MARKET_DISCOVERY_ENABLED=true and existing real-time data
entitlements. Set production credentials securely, not in code or chat.

- Default provider: Alpaca. Set ALPACA_API_KEY, ALPACA_API_SECRET and
  ALPACA_ASSETS_ENV to match your existing paper or live keys (auto tries the alternate host only on an auth rejection). The only account
  API used lists active U.S. equities read-only; data comes from SIP stock
  snapshots in batches and Alpaca news. It starts the next sweep 60 seconds
  after the prior sweep ends. IEX is not used as a full-market fallback.
- Optional: with an existing real-time Massive plan, set
  MARKET_DISCOVERY_PROVIDER=massive and MASSIVE_API_KEY. Poll delay is 15 seconds
  after a sweep, and quotes and news require entitlements.

Discovery checks weekday 4:00 a.m.–3:00 p.m. Central. No OTC coverage. An alert
requires a reported catalyst, fresh corroborating recent trading and a fresh
spread no wider than 5%, dollar-volume checks, and a move of at least 2% but
under 30%. Unknown, stale and extended candidates don't generate alerts.
Dollar volume may be estimated and headline checks are not due diligence.
Up to 12 ranked eligible symbols per sweep get news checks. Polling and provider
limits mean some fast moves can still be missed.

/signals is the unified queue, /alerts is its eligible subset, and /health
reports coverage state. Each ticker appears once with a stable Central-date
alert_id. A notification client must persist alert IDs to prevent repeat pings;
this release does not install such a client, deploy the service, or set a
separate reminder. No brokerage order routes.

For an Alpaca rollout, set MARKET_DISCOVERY_REQUIRE_READY=true before deploying.
Startup then verifies SIP snapshot access, listed universe size and news API
access using the configured provider, without recording credentials or sending
alerts. Passing preflight verifies access, not opening-session alert delivery.

For slower read-only consumers, /alert-events?after=0 returns observed watch
events by sequence with next_cursor. A row can be recovered even after it
disappears from /alerts. The event keeps the first observed time, not an
inferred replay time; older events are not current setups. Persist the cursor
and use alert_id as the consumer's idempotency key. Events are stored in SQLite
for up to seven days, surviving process restarts on the same persistent
filesystem. Render Free has ephemeral storage, so events may be lost on sleep,
restart, or deploy. cursor_may_be_reset flags a cursor ahead of the current
database. No notification transport or exactly-once delivery is installed.
