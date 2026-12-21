# Unified Scanner v10.0 — continuous market-wide discovery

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
  API used lists active U.S. equities read-only; data comes from IEX stock
  snapshots in batches and Alpaca news. It starts the next sweep 60 seconds
  after the prior sweep ends. A market-wide news cache arms symbols for 24
  hours, including headlines published the previous evening. Coverage:
  "Market-wide discovery · IEX-only real-time confirmation · not consolidated SIP coverage."
  No IEX signal does not mean nothing moved across the entire market.
- Optional: with an existing real-time Massive plan, set
  MARKET_DISCOVERY_PROVIDER=massive and MASSIVE_API_KEY. Poll delay is 15 seconds
  after a sweep, and quotes and news require entitlements.

Discovery runs continuously; fresh-quote checks prevent stale rows outside
active trading. No OTC coverage. Three alert tiers (Dec 17, 2026, after
WIMI was missed outside the old six-symbol watchlist):

1. **Catalyst precursor** — reported catalyst, fresh trading, spread no
   wider than 5%, dollar-volume checks, move at least 2% but under 30%.
2. **Unverified momentum — extreme risk** — price/volume acceleration
   alone (gain at least 15% with at least $250K traded in the latest
   minute, liquid, spread within 5%). No catalyst or watchlist
   membership required. This is an alert, not a buy signal; a weaker
   move shows as a momentum precursor watch. Past +100% the label flips
   to **DO NOT CHASE — EXTREME VOLATILITY**, a warning only.
3. **Second chance** — a name that ran over +30% is not dropped. It
   re-alerts only on a 15-25% pullback off its intraday high while
   holding above the prior close with real volume and a sane spread.
   Deeper than 25% is a falling knife: no alert. Breaking the pullback
   low after an alert invalidates the setup, with no re-alert that
   session.

WIMI (Dec 17, 2026) is a mandatory regression test
(tests/test_momentum_second_chance.py): prior close $0.399, precursor
5:21 AM CT at $0.494 (+23.8%), and the completed 5:30 AM CT candle
($0.603, +51.1%, 775,178 shares) must produce an unverified-momentum
alert at its data-available time, 5:31 AM CT — candle-start vs alert
time is labeled honestly. A replay pass is not live proof: the deployed
service must still prove it discovers tickers outside the old watchlist
and that a labeled test alert reaches Daniel.

Coverage limits, honestly: "Market-wide discovery · IEX-only real-time
confirmation · not consolidated SIP coverage." IEX prints evaluate every
eligible symbol, but activity on other exchanges can be missed; full
consolidated coverage requires SIP entitlement, which this account does
not have. No IEX signal does not mean nothing moved across the entire
market. Dollar volume may be estimated and headline checks are not due
diligence. Up to 12 ranked eligible symbols per sweep get direct news
checks in addition to the market-wide cache. Polling and provider limits
mean some fast moves can still be missed.

/signals is the unified queue, /alerts is its eligible subset, and /health
reports coverage state. Each ticker appears once with a stable Central-date
alert_id. A notification client may still poll the queue. When
SCANNER_WEBHOOK_URL is configured, the backend sends each qualified alert with
three short delivery retries, then repeats it every five minutes up to three
escalations until the alert ID is acknowledged at POST /ack/{alert_id}. Every
payload includes price, move, catalyst, spread, confirmation trigger,
invalidation and affordability. SCANNER_ACCOUNT_BUDGET defaults to $59 and
labels affordability without ever hiding a higher-priced quality signal. No
brokerage order routes.

For an Alpaca rollout, set MARKET_DISCOVERY_REQUIRE_READY=true before deploying.
Startup then verifies IEX snapshot access, listed universe size and news API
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
database. Webhook delivery state uses the same database and shares the Render
Free ephemeral-storage limitation; exactly-once delivery is not guaranteed.


## Alert explanation fields and state machine (Dec 18, 2026)

Every row carries `alert_state` (OBSERVE / EARLY MOMENTUM / CONFIRMED /
EXTENDED / SECOND CHANCE / INVALIDATED; legacy `state` unchanged for
existing consumers), `timestamp_ct` + `session`
(premarket/regular/after_hours/overnight/weekend_closed),
split-adjusted `prev_close` with `raw_prev_close` and
`corporate_action.status` (verified_split_adjusted /
checked_no_split_today / lookup_unavailable / not_checked),
`price_change_1m_pct` / `price_change_5m_pct` /
`acceleration_pct_per_min` from session history, minute + cumulative
volume, dollar volume, `rvol` labeled by `rvol_method` (cumulative vs
prior-day volume; unavailable when prior volume is missing), spread
with `quote_age_seconds`, `catalyst` {status: verified /
none_verified / news_unavailable / not_checked / risk_headline,
source, published_ct}, `news_health`, `why_detected`,
`upgrade_conditions`, numeric `invalidation_level`, `latency`
{first_seen, first_qualified, alert_created, phone_received}, and
`delivery` status. `alert_text` renders the human version. Names past
+30% are retained and reclassified EXTENDED; past +100% they are
DO NOT CHASE, never silently dropped. A news-feed failure shows as
news_unavailable — never as "no news" — and never suppresses an
unverified-momentum alert. Extreme gainers (>=+100%) get a
corporate-action lookup so a reverse split (WFF/ZNB pattern) adjusts
the prior close instead of fabricating a four-digit gain; a failed
lookup is labeled lookup_unavailable. Discovery is not delivery:
`delivery_confirmed_at` is set only by webhook success and
`phone_received_at` only by POST /ack/{alert_id}. Regressions:
tests/test_alert_explanation.py (GPUS, JUNS, WFF, ZNB) plus the WIMI
replay in tests/test_momentum_second_chance.py. A replay pass is not
live proof.

## Dec 21, 2026 upgrade (BOLD/CDT/FLD/MLYS regressions)

- Corporate-action check in engine before alert: dividend ex-date,
  split today/tomorrow (+3d window), merger/ticker/CUSIP change.
  Trap = `CORPORATE ACTION — DO NOT CHASE`, never an alert state.
  Split already effective today adjusts prev close (WFF verified).
- Affordability: budget default $59 (`SCANNER_ACCOUNT_BUDGET`
  overrides), sub-$5 ranked first, low share count (<10, e.g. MLYS
  $13.75 = 4 shares) and unaffordable ranked last with share count.
- Unverified momentum capped under +60% (AMOD first seen +90% is
  EXTENDED, WIMI +51.1% still alerts).
- Stale quote = Watch only, spread null labeled unavailable.
  Degraded news labeled `news_degraded`, never checked-empty.
- `GET /filings?window_minutes=15`: exhaustive EDGAR 8-K/6-K
  enumeration (getcurrent pages, ~5 req/s), `complete=false` with
  labeled gaps when capped/failed. Dec 21 6:33-6:48 AM CT window:
  7 filings (4x 8-K, 3x 6-K incl. KNOP 6:35:55 AM CT).
- Alerts only. IEX-only, not SIP. Delivery not_configured until
  webhook + phone ack proven.
