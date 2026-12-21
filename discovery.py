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
# Unverified-momentum tier (Dec 17, 2026, after WIMI): price/volume
# acceleration alone alerts; no catalyst or watchlist membership required.
MOMENTUM_MIN_GAIN = 15.0
MOMENTUM_MIN_MINUTE_DOLLARS = 250_000
MOMENTUM_PRECURSOR_MIN_GAIN = 15.0
# Dec 21 AMOD regression: first seen +90% was a late entry, not early
# momentum. Unverified momentum alerts only under +60% (WIMI +51.1%
# still alerts); above that EXTENDED / second-chance tracking only.
MOMENTUM_MAX_GAIN = 60.0
DO_NOT_CHASE_GAIN = 100.0
SECOND_CHANCE_MIN_PULLBACK = 15.0
SECOND_CHANCE_MAX_PULLBACK = 25.0
ALERT_STATES = {"PRECURSOR", "UNVERIFIED MOMENTUM", "SECOND CHANCE"}
LOOKBACK = 24 * 3600
COVERAGE_LABEL = "Market-wide discovery · IEX-only real-time confirmation · not consolidated SIP coverage."
COVERAGE_NOTE = "No IEX signal does not mean nothing moved across the entire market."
# Dec 21, 2026: Daniel's cash after BOLD exit ~$59 (was stale $20.52).
# Env still overrides; affordability ranks sub-$5 first (MLYS $13.75 =
# 4 shares was correctly "not worth it").
BUDGET = float(os.getenv("SCANNER_ACCOUNT_BUDGET", "59"))
AFFORDABLE_MAX_PRICE = 5.0
LOW_SHARE_COUNT = 10  # fewer whole shares than this = not worth tying up cash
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


# Alert state machine (Dec 18, 2026, GPUS request). Legacy `state`
# strings stay for existing consumers; `alert_state` is the machine:
# OBSERVE -> EARLY MOMENTUM -> CONFIRMED, or EXTENDED past +30%
# (DO NOT CHASE past ~+100%, retained, never dropped), SECOND CHANCE
# on a controlled 15-25% pullback, INVALIDATED when structure breaks.
ALERT_STATES_MACHINE = ("OBSERVE", "EARLY MOMENTUM", "CONFIRMED",
                        "EXTENDED", "SECOND CHANCE", "INVALIDATED")


def session_label(now):
    """Exact trading session for a timestamp, Central Time."""
    stamp = datetime.fromtimestamp(now, CT)
    if stamp.weekday() >= 5:
        return "weekend_closed"
    minutes = stamp.hour * 60 + stamp.minute
    if 3 * 60 <= minutes < 8 * 60 + 30:
        return "premarket"
    if 8 * 60 + 30 <= minutes < 15 * 60:
        return "regular"
    if 15 * 60 <= minutes < 19 * 60:
        return "after_hours"
    return "overnight"


def iso_ct(ts):
    return datetime.fromtimestamp(ts, CT).isoformat() if ts else None


def split_factor(action):
    """Price multiplier for a split effective today, or None.

    A 1-for-10 reverse split (WFF, Dec 18, 2026) makes the raw prior
    close 10x too low, so the adjusted prior close is raw * 10.
    Accepts provider shapes: {old_rate, new_rate}, {split_from,
    split_to}, or an explicit {price_factor}.
    """
    if not isinstance(action, dict):
        return None
    factor = num(action.get("price_factor"))
    if factor > 0:
        return factor
    old = num(action.get("old_rate") or action.get("split_from"))
    new = num(action.get("new_rate") or action.get("split_to"))
    if old > 0 and new > 0 and old != new:
        return old / new
    return None


def adjust_prev_close(row, action):
    """Apply a verified split to prev_close and recompute the gain."""
    factor = split_factor(action)
    if not factor or factor == 1 or not row.get("raw_prev_close"):
        return row
    row = dict(row)
    row["prev_close"] = row["raw_prev_close"] * factor
    row["day_change_pct"] = round((row["price"] / row["prev_close"] - 1) * 100, 6)
    row["corporate_action"] = {
        "status": "verified_split_adjusted",
        "type": action.get("type") or "split",
        "price_factor": factor,
        "ex_date": action.get("ex_date") or action.get("effective_date"),
        "raw_prev_close": row["raw_prev_close"],
        "adjusted_prev_close": row["prev_close"],
    }
    return row


# --- Corporate-action trap check IN ENGINE (Dec 21, 2026) ---
# BOLD +158% was $2.25 special-dividend ex-date math + 1-for-30 split
# next day; CDT 1-for-80 split effective Dec 21; FLD 1-for-25 Dec 23.
# A split already effective today with an adjusted prev close (WFF) is
# verified, not a trap. Dividend ex-date, merger/ticker/CUSIP change,
# or a split effective in the next 3 calendar days IS a trap: the %
# gain is adjusted math, never clean momentum.
CORP_TRAP_WINDOW_DAYS = 3
_DIVIDEND_TYPES = ("cash_dividend", "special_dividend", "dividend",
                   "stock_dividend")
_MERGER_TYPES = ("merger", "name_change", "ticker_change",
                 "cusip_change", "symbol_change", "acquisition")


def _action_date(action):
    raw = (action.get("ex_date") or action.get("effective_date")
           or action.get("payable_date") or action.get("date"))
    try:
        return datetime.fromisoformat(str(raw)[:10]).date()
    except (TypeError, ValueError):
        return None


def assess_corporate_actions(row, actions, now):
    """Check dividend/split/merger actions; adjust prev close; label trap.

    `actions` is a dict or list of provider action dicts. Returns a new
    row with corporate_action detail and corporate_action_trap bool.
    """
    if isinstance(actions, dict):
        actions = [actions]
    actions = [a for a in (actions or []) if isinstance(a, dict)]
    if not actions:
        return row
    row = dict(row)
    today = datetime.fromtimestamp(now, CT).date()
    raw = row.get("raw_prev_close") or row.get("prev_close")
    adjusted, trap_reasons, details = raw, [], []
    for action in actions:
        kind = str(action.get("type") or "").lower()
        when = _action_date(action)
        days = (when - today).days if when else None
        in_window = days is not None and 0 <= days <= CORP_TRAP_WINDOW_DAYS
        detail = {"type": kind or "unknown",
                  "ex_date": when.isoformat() if when else None,
                  "days_until": days}
        if any(t in kind for t in _DIVIDEND_TYPES):
            cash = num(action.get("cash_amount") or action.get("amount")
                       or action.get("rate"))
            detail["cash_amount"] = cash or None
            if days == 0 and cash > 0 and raw and raw > cash:
                # Ex-date today: exchanges adjust prev close down by
                # the dividend; unadjusted gain is fabricated.
                adjusted = raw - cash
                trap_reasons.append(
                    f"${cash:g} dividend ex-date today; gain is "
                    "dividend-adjusted math")
            elif in_window:
                trap_reasons.append("dividend ex-date within "
                                    f"{CORP_TRAP_WINDOW_DAYS} days")
        elif "split" in kind:
            factor = split_factor(action)
            detail["price_factor"] = factor
            if days == 0 and factor and raw:
                adjusted = raw * factor  # already trading adjusted
            elif in_window:
                trap_reasons.append(
                    f"split effective {when} (not yet adjusted)")
        elif any(t in kind for t in _MERGER_TYPES):
            if in_window or days is None:
                trap_reasons.append(f"{kind} effective {when or 'soon'}")
        details.append(detail)
    if adjusted and adjusted != row.get("prev_close"):
        row["prev_close"] = adjusted
        row["day_change_pct"] = round(
            (row["price"] / adjusted - 1) * 100, 6)
    trap = bool(trap_reasons)
    row["corporate_action"] = {
        "status": ("corporate_action_trap" if trap
                   else "verified_split_adjusted"
                   if adjusted != raw else "checked_action_no_trap"),
        "actions": details,
        "trap_reasons": trap_reasons,
        "label": "CORPORATE ACTION — DO NOT CHASE" if trap else None,
        "raw_prev_close": raw,
        "adjusted_prev_close": adjusted,
    }
    row["corporate_action_trap"] = trap
    if trap:
        row["prev_close_verified"] = True
    return row


def candidate(snapshot, now):
    row = snapshot
    input_action = row.get("corporate_action")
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
    minute_dollars = num(minute.get("v")) * (num(minute.get("vw")) or num(minute.get("c")))
    # Snapshot cumulative volume includes premarket; dailyBar may omit it.
    av = num(minute.get("av"))
    dollars = (av * price if av > 0 else
               num(day.get("v")) * (num(day.get("vw")) or num(day.get("c"))))
    bid, ask = num(q.get("p")), num(q.get("P"))
    quote_ts = epoch(q.get("t"))
    spread = (ask - bid) / ((ask + bid) / 2) * 100 if (
        0 < bid <= ask and fresh(quote_ts, now)
    ) else None
    cumulative = av or num(day.get("v"))
    prev_volume = num(prev.get("v"))
    minute_volume = num(minute.get("v"))
    row = {
        "ticker": symbol.upper(), "price": price, "day_change_pct": move,
        "daily_volume_usd": round(dollars), "minute_volume_usd": round(minute_dollars),
        "spread_pct": round(spread, 3) if spread is not None else None,
        "bid": bid or None, "ask": ask or None,
        "prev_close": close, "raw_prev_close": close,
        "prev_close_verified": False,
        "corporate_action": {"status": "not_checked",
                             "raw_prev_close": close,
                             "adjusted_prev_close": close},
        "minute_volume": minute_volume,
        "cumulative_volume": cumulative,
        "prev_day_volume": prev_volume or None,
        # RVOL vs prior day: cumulative share of yesterday's volume,
        # and this minute vs yesterday's average minute (390/day).
        # Labeled by method; None when prior volume is unavailable,
        # never silently presented as a same-time-of-day RVOL.
        "rvol": (round(cumulative / prev_volume, 3)
                 if prev_volume > 0 else None),
        "minute_rvol": (round(minute_volume / (prev_volume / 390), 3)
                        if prev_volume > 0 else None),
        "rvol_method": ("cumulative_vs_prior_day_volume"
                        if prev_volume > 0 else "unavailable_no_prior_volume"),
        "session_high": num(day.get("h")) or None,
        "session_low": num(day.get("l")) or None,
        "session_open": num(day.get("o")) or None,
        "timestamp": ts, "timestamp_ct": iso_ct(ts),
        "session": session_label(now),
        "quote_timestamp": quote_ts or None,
        "quote_age_seconds": round(now - quote_ts, 1) if quote_ts else None,
        "trade_age_seconds": round(now - ts, 1),
        "quote_fresh": fresh(quote_ts, now),
        "feed": "IEX", "sip": False,
        "score": 0, "source": "market_discovery",
        "minute_fresh": fresh(minute_ts, now),
    }
    # A split supplied with the snapshot (or fetched in scan()) fixes
    # the WFF/ZNB unadjusted-prev-close distortion before classify().
    # Full dividend/split/merger assessment runs here too so a trap
    # supplied with the snapshot is labeled before any alert.
    if input_action:
        row = assess_corporate_actions(row, input_action, now)
    # Keep very active names even if the raw gain is negative: BOLD's
    # unadjusted prev close made it look down while the board showed
    # +158% dividend-adjusted. scan() corporate-checks these.
    if (row["day_change_pct"] >= 2 or row.get("corporate_action_trap")
            or row["minute_volume_usd"] >= MOMENTUM_MIN_MINUTE_DOLLARS):
        return row
    return None


class SecondChanceTracker:
    """Session state for names that ran over +30% (Dec 17, 2026).

    Such names are not dropped: they arm Second-Chance Watch and
    re-alert only on a 15-25% pullback off the intraday high while
    holding above the prior close with real volume and a sane spread.
    Deeper than 25% is a falling knife: no alert. Once alerted,
    breaking the pullback low invalidates the setup and there is no
    re-alert that session.
    """

    def __init__(self):
        self.session_date = None
        self.names = {}

    def observe(self, row, now):
        date = datetime.fromtimestamp(now, CT).date()
        if date != self.session_date:
            self.session_date, self.names = date, {}
        price = row["price"]
        high = max(price, row.get("session_high") or price)
        rec = self.names.setdefault(row["ticker"], {
            "high": high, "armed": False, "alerted": False,
            "invalidated": False, "spent": False, "pullback_low": None})
        rec["high"] = max(rec["high"], high)
        prev_close = row.get("prev_close") or 0
        high_gain = (rec["high"] / prev_close - 1) * 100 if prev_close else 0
        if row["day_change_pct"] >= 30 or high_gain >= 30:
            rec["armed"] = True
        pullback = (rec["high"] - price) / rec["high"] * 100 if rec["high"] else 0
        info = {"armed": rec["armed"], "intraday_high": rec["high"],
                "pullback_pct": round(pullback, 2), "status": "watching",
                "pullback_low": rec["pullback_low"]}
        if not rec["armed"]:
            return info
        if rec["invalidated"]:
            info["status"] = "invalidated"
            return info
        if rec["alerted"]:
            if price < rec["pullback_low"]:
                rec["invalidated"] = True
                info["status"] = "invalidated"
                return info
            rec["pullback_low"] = min(rec["pullback_low"], price)
            if SECOND_CHANCE_MIN_PULLBACK <= pullback <= SECOND_CHANCE_MAX_PULLBACK:
                info["status"] = "alert"
            else:
                rec["spent"] = True  # left the zone; no re-alert today
            return info
        if rec["spent"]:
            return info
        if pullback > SECOND_CHANCE_MAX_PULLBACK:
            info["status"] = "too_deep"
            return info
        volume_ok = (row["minute_fresh"]
                     and row["daily_volume_usd"] >= MIN_DOLLARS
                     and row["minute_volume_usd"] >= MIN_MINUTE_DOLLARS)
        spread_ok = row["spread_pct"] is not None and row["spread_pct"] <= MAX_SPREAD
        if (SECOND_CHANCE_MIN_PULLBACK <= pullback <= SECOND_CHANCE_MAX_PULLBACK
                and prev_close and price > prev_close and volume_ok and spread_ok):
            rec["alerted"] = True
            rec["pullback_low"] = price
            info["pullback_low"] = price
            info["status"] = "alert"
        return info


SECOND_CHANCE = SecondChanceTracker()


class SignalHistory:
    """Per-session observations: acceleration + alert latency stamps.

    first_seen = first scan the name qualified as a candidate;
    first_qualified = first scan it reached an alert state;
    alert_created = when that alert row was built. phone_received is
    only set by an acknowledgment (alert_journal), never inferred
    from discovery — discovery without delivery is not an alert.
    """

    def __init__(self):
        self.session_date = None
        self.names = {}

    def observe(self, row, now):
        date = datetime.fromtimestamp(now, CT).date()
        if date != self.session_date:
            self.session_date, self.names = date, {}
        rec = self.names.setdefault(row["ticker"], {
            "first_seen": now, "first_qualified": None,
            "alert_created": None, "observations": []})
        obs = rec["observations"]
        if not obs or now - obs[-1][0] >= 20:
            obs.append((now, row["price"], row["minute_volume"],
                        row["cumulative_volume"]))
            del obs[:-40]
        def change(seconds):
            past = [o for o in obs
                    if seconds - 30 <= now - o[0] <= seconds + 60]
            if not past or past[-1][1] <= 0:
                return None
            return round((row["price"] / past[-1][1] - 1) * 100, 3)
        one, five = change(60), change(300)
        return {
            "price_change_1m_pct": one,
            "price_change_5m_pct": five,
            # Acceleration: last minute's rate vs the 5-minute average.
            "acceleration_pct_per_min": (
                round(one - five / 5, 3)
                if one is not None and five is not None else None),
            "observations": len(obs),
            "latency": {
                "first_seen": rec["first_seen"],
                "first_seen_ct": iso_ct(rec["first_seen"]),
                "first_qualified": rec["first_qualified"],
                "first_qualified_ct": iso_ct(rec["first_qualified"]),
                "alert_created": rec["alert_created"],
                "alert_created_ct": iso_ct(rec["alert_created"]),
                "phone_received": None,
                "phone_received_ct": None,
            },
            "_rec": rec,
        }

    @staticmethod
    def mark_qualified(history, now):
        rec = history.pop("_rec", None)
        if rec is not None and rec["first_qualified"] is None:
            rec["first_qualified"] = now
            rec["alert_created"] = now
            history["latency"].update(
                first_qualified=now, first_qualified_ct=iso_ct(now),
                alert_created=now, alert_created_ct=iso_ct(now))
        return history


HISTORY = SignalHistory()


def affordability(price, shares=None):
    """Rank for Daniel's ~$59 cash: sub-$5 first, low share count last.

    MLYS regression: $13.75 = 4 shares, a +10% day is ~$5.50 — labeled
    LOW_SHARE_COUNT_NOT_WORTH_IT, ranked below affordable names.
    """
    if shares is None:
        shares = int(BUDGET // price) if price > 0 and BUDGET > 0 else 0
    if shares <= 0:
        status, rank = "UNAFFORDABLE", 3
    elif shares < LOW_SHARE_COUNT:
        status, rank = "LOW_SHARE_COUNT_NOT_WORTH_IT", 2
    elif price <= AFFORDABLE_MAX_PRICE:
        status, rank = "AFFORDABLE_SUB5", 0
    else:
        status, rank = "AFFORDABLE", 1
    return {"budget": BUDGET, "whole_shares": shares, "status": status,
            "rank": rank,
            "line": (f"{shares} shares max on ${BUDGET:g} cash"
                     + (" — not worth tying up cash" if rank == 2 else
                        " — unaffordable" if rank == 3 else ""))}


def classify(row, articles, now, second_chance=None,
             news_status="not_checked", history=None):
    row = dict(row)
    gain = row["day_change_pct"]
    state, reason = "WATCH", "CATALYST_UNVERIFIED"
    # News-feed failure is displayed, never read as "no news", and it
    # never suppresses an unverified-momentum alert.
    catalyst = {"status": ("news_unavailable" if news_status == "unavailable"
                           else "news_degraded" if news_status == "degraded"
                           else "not_checked" if news_status == "not_checked"
                           else "none_verified"),
                "title": None, "source": None, "url": None,
                "published_at": None, "published_ct": None}
    for article in articles or []:
        title = article.get("title") or ""
        try:
            published = datetime.fromisoformat(article["published_utc"].replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError, KeyError, AttributeError):
            continue
        if not now - LOOKBACK <= published <= now or not article.get("article_url"):
            continue
        if RISK.search(title):
            reason = "FINANCING_OR_CORPORATE_ACTION_RISK"
            catalyst.update(status="risk_headline", title=title,
                            source=article.get("source"),
                            url=article["article_url"],
                            published_at=published,
                            published_ct=iso_ct(published))
            break
        if POSITIVE.search(title) and catalyst["status"] != "verified":
            catalyst = {"status": "verified", "title": title,
                        "source": article.get("source"),
                        "url": article["article_url"],
                        "published_at": published,
                        "published_ct": iso_ct(published)}
    row["catalyst"] = catalyst
    row["news_health"] = {"status": news_status,
                          "degraded": news_status in {"unavailable", "degraded"}}
    liquid = (row["minute_fresh"] and row["daily_volume_usd"] >= MIN_DOLLARS
              and row["minute_volume_usd"] >= MIN_MINUTE_DOLLARS)
    # Stale quote = Watch only, never qualified (Dec 21: live signals
    # carried quote_age ~231,881s with spread null). Spread null is
    # "unavailable", never 0.
    quote_fresh = bool(row.get("quote_fresh"))
    spread_ok = (quote_fresh and row["spread_pct"] is not None
                 and row["spread_pct"] <= MAX_SPREAD)
    row["spread_status"] = ("unavailable_stale_quote" if not quote_fresh
                            else "unavailable" if row["spread_pct"] is None
                            else "wide" if row["spread_pct"] > MAX_SPREAD
                            else "ok")
    sc = second_chance or {}
    trap = bool(row.get("corporate_action_trap"))
    # Price/volume acceleration alone; no catalyst required (WIMI rule).
    momentum = (MOMENTUM_MIN_GAIN <= gain < MOMENTUM_MAX_GAIN and liquid and spread_ok
                and not trap
                and row["minute_volume_usd"] >= MOMENTUM_MIN_MINUTE_DOLLARS)
    if trap:
        state, reason = "EXTENDED / CHASE RISK", "CORPORATE_ACTION_DO_NOT_CHASE"
    elif gain >= 500:
        state, reason = "EXTENDED / CHASE RISK", "VERIFY_PRIOR_CLOSE_AND_CORPORATE_ACTION"
    elif gain >= DO_NOT_CHASE_GAIN:
        state, reason = "EXTENDED / CHASE RISK", "DO_NOT_CHASE_EXTREME_VOLATILITY"
    elif reason == "FINANCING_OR_CORPORATE_ACTION_RISK":
        pass
    elif sc.get("status") == "alert":
        state, reason = "SECOND CHANCE", "SECOND_CHANCE_PULLBACK"
        row["score"] = 58
    elif sc.get("status") == "invalidated":
        state, reason = "WATCH", "SECOND_CHANCE_INVALIDATED"
    elif momentum:
        state, reason = "UNVERIFIED MOMENTUM", "UNVERIFIED_MOMENTUM_EXTREME_RISK"
        row["score"] = 55
    elif gain >= 30:
        state, reason = "EXTENDED / CHASE RISK", "ABOVE_DISCOVERY_CAP"
    elif not liquid:
        reason = "LIQUIDITY_UNCONFIRMED"
    elif row["spread_pct"] is None:
        reason = "FRESH_QUOTE_UNAVAILABLE"
    elif row["spread_pct"] > MAX_SPREAD:
        reason = "WIDE_SPREAD"
    elif catalyst["status"] == "verified":
        state, reason = "PRECURSOR", "MARKET_DISCOVERY_WATCH"
        row["score"] = min(60, 40 + int(gain))
    elif gain >= MOMENTUM_PRECURSOR_MIN_GAIN:
        reason = "MOMENTUM_PRECURSOR"
    if sc:
        row["second_chance"] = sc
    labels = {
        "PRECURSOR": "CATALYST PRECURSOR",
        "UNVERIFIED MOMENTUM": "UNVERIFIED MOMENTUM — EXTREME RISK",
        "SECOND CHANCE": "SECOND CHANCE — PULLBACK ALERT",
    }
    alert_label = labels.get(state, state)
    if reason == "CORPORATE_ACTION_DO_NOT_CHASE":
        alert_label = "CORPORATE ACTION — DO NOT CHASE"
    elif reason in {"DO_NOT_CHASE_EXTREME_VOLATILITY",
                    "VERIFY_PRIOR_CLOSE_AND_CORPORATE_ACTION"}:
        alert_label = "DO NOT CHASE — EXTREME VOLATILITY"
    reference = row.get("ask") or row.get("price") or 0
    shares = int(BUDGET // reference) if reference > 0 and BUDGET > 0 else 0
    qualified = state in ALERT_STATES
    if state == "UNVERIFIED MOMENTUM":
        entry_status = "UNVERIFIED MOMENTUM — EXTREME RISK / NOT A BUY SIGNAL"
        trigger = ("No catalyst verified. Momentum alert only; any entry "
                   "needs fresh confirmation and a defined exit")
        invalidation = "Momentum breaks or spread widens; do not chase past +100%"
    elif state == "SECOND CHANCE":
        entry_status = ("SECOND CHANCE ALERT — CONFIRMATION REQUIRED" if shares
                        else "SECOND CHANCE / UNAFFORDABLE")
        trigger = (f'Pullback {sc.get("pullback_pct")}% off intraday high '
                   f'${sc.get("intraday_high", 0):.4g}, holding above prior close')
        invalidation = "Break of the pullback low invalidates; no re-alert this session"
    else:
        entry_status = ("ACTIONABLE ALERT — CONFIRMATION REQUIRED" if qualified and shares else
                        "QUALITY SIGNAL / UNAFFORDABLE" if qualified else
                        "WATCH ONLY / NO ENTRY")
        trigger = (f'Hold above ${reference:.4g} for two consecutive scans with spread <= {MAX_SPREAD:.1f}%'
                   if qualified and reference > 0 else
                   "No entry trigger until catalyst, price, liquidity and spread qualify")
        invalidation = f"Spread above {MAX_SPREAD:.1f}% or two-scan price hold fails"
    # --- State machine + explanation (why / upgrade / invalidate) ---
    if sc.get("status") == "invalidated":
        alert_state = "INVALIDATED"
    elif state == "SECOND CHANCE":
        alert_state = "SECOND CHANCE"
    elif gain >= DO_NOT_CHASE_GAIN or state == "EXTENDED / CHASE RISK":
        # Retained past +30% and reclassified, never dropped; a live
        # unverified-momentum alert (WIMI +51%) stays EARLY MOMENTUM.
        alert_state = "EXTENDED"
    elif state == "PRECURSOR" or (momentum and catalyst["status"] == "verified"):
        alert_state = "CONFIRMED"
    elif state == "UNVERIFIED MOMENTUM":
        alert_state = "EARLY MOMENTUM"
    else:
        alert_state = "OBSERVE"
    do_not_chase = gain >= DO_NOT_CHASE_GAIN or trap
    hist = history or {"price_change_1m_pct": None,
                       "price_change_5m_pct": None,
                       "acceleration_pct_per_min": None,
                       "observations": 0,
                       "latency": {"first_seen": now,
                                   "first_seen_ct": iso_ct(now),
                                   "first_qualified": None,
                                   "first_qualified_ct": None,
                                   "alert_created": None,
                                   "alert_created_ct": None,
                                   "phone_received": None,
                                   "phone_received_ct": None}}
    if state in ALERT_STATES:
        hist = SignalHistory.mark_qualified(hist, now)
    else:
        hist.pop("_rec", None)
    why = (f"+{gain:.1f}% vs prior close ${row['prev_close']:.4g} with "
           f"${row['minute_volume_usd']:,} traded in the latest minute "
           f"(${row['daily_volume_usd']:,} cumulative IEX dollar volume)")
    if catalyst["status"] == "verified":
        why += f"; verified catalyst: {catalyst['title']}"
    elif catalyst["status"] == "news_unavailable":
        why += "; catalyst unknown — news feed unavailable, not 'no news'"
    elif catalyst["status"] == "news_degraded":
        why += "; catalyst unverified — news feed degraded (news_degraded), not checked-empty"
    elif catalyst["status"] == "none_verified":
        why += "; no catalyst verified"
    else:
        why += "; catalyst not checked for this row"
    if alert_state == "EXTENDED":
        upgrade = ["No upgrade while extended; only a controlled "
                   "15-25% pullback off the intraday high with volume "
                   "holding becomes SECOND CHANCE"]
        if do_not_chase:
            upgrade = ["DO NOT CHASE past +100%; retained for "
                       "second-chance tracking only"]
    elif alert_state in {"EARLY MOMENTUM", "OBSERVE"}:
        upgrade = [
            "Volume continues for two consecutive scans",
            f"Spread at or below {MAX_SPREAD:.1f}% on a fresh quote",
            f"Price holds above ${row['price']:.4g}",
            "Verified catalyst with source and publication time "
            "upgrades EARLY MOMENTUM to CONFIRMED",
        ]
    elif alert_state == "SECOND CHANCE":
        upgrade = ["Pullback low holds and price reclaims the "
                   "pullback-zone high on expanding volume"]
    elif alert_state == "INVALIDATED":
        upgrade = ["None this session; pullback low broke, no re-alert"]
    else:
        upgrade = ["Liquidity and spread hold for two consecutive scans"]
    invalidation_level = (
        sc.get("pullback_low") if state == "SECOND CHANCE"
        else row["prev_close"])
    delivery_status = ("pending" if os.getenv("SCANNER_WEBHOOK_URL")
                       else "not_configured")
    row.update(
        alert_state=alert_state,
        do_not_chase=do_not_chase,
        trigger_reason=why,
        why_detected=why,
        upgrade_conditions=upgrade,
        invalidation_level=invalidation_level,
        price_change_1m_pct=hist["price_change_1m_pct"],
        price_change_5m_pct=hist["price_change_5m_pct"],
        acceleration_pct_per_min=hist["acceleration_pct_per_min"],
        history_observations=hist["observations"],
        latency=hist["latency"],
        delivery={"status": delivery_status,
                  "confirmed_at": None, "phone_received_at": None,
                  "note": ("Discovery is not delivery; confirmed only "
                           "by webhook success, phone receipt only "
                           "by acknowledgment")},
        data_health={"feed": "IEX", "sip": False,
                     "coverage": COVERAGE_LABEL,
                     "news_status": news_status,
                     "quote_fresh": row.get("quote_fresh"),
                     "quote_age_seconds": row.get("quote_age_seconds")},
        affordability=affordability(row["price"], shares),
        entry_status=entry_status,
        confirmation_trigger=trigger,
        invalidation=invalidation,
        alert_label=alert_label,
        alert_type={"PRECURSOR": "catalyst_precursor",
                    "UNVERIFIED MOMENTUM": "early_momentum",
                    "SECOND CHANCE": "second_chance"}.get(state, "none"),
        coverage=COVERAGE_LABEL,
        state=state, reason=reason, watch_only=True,
               alert_id=f'{datetime.fromtimestamp(now, CT).date()}:{row["ticker"]}')
    row["alert_text"] = format_alert(row)
    return row


def _fmt(value, suffix=""):
    return "unavailable" if value is None else f"{value}{suffix}"


def format_alert(row):
    """Human alert explaining why, what upgrades, what invalidates."""
    cat = row.get("catalyst") or {}
    catalyst_line = {
        "verified": f"{cat.get('title')} ({cat.get('source') or 'source unavailable'}, "
                    f"{cat.get('published_ct') or 'time unavailable'})",
        "none_verified": "None verified",
        "news_degraded": "Unverified — news feed degraded (news_degraded, not checked-empty)",
        "news_unavailable": "Unknown — news feed unavailable (not 'no news')",
        "risk_headline": f"Risk headline: {cat.get('title')}",
    }.get(cat.get("status"), "Not checked")
    stamp = datetime.fromtimestamp(row["timestamp"], CT)
    lines = [
        f"⚠️ {row['ticker']} — {row.get('alert_state', 'OBSERVE')}"
        + (", UNVERIFIED" if cat.get("status") != "verified" else "")
        + (" — DO NOT CHASE" if row.get("do_not_chase") else ""),
        f"${row['price']:.4g} | +{row['day_change_pct']:.1f}% | "
        f"{row.get('session', 'session unavailable')} | "
        f"{stamp:%I:%M %p} CT ({row.get('timestamp_ct')})",
        f"Why detected: {row.get('why_detected')}",
        f"Catalyst: {catalyst_line}",
        f"Prior close: ${row['prev_close']:.4g} "
        f"(raw ${row.get('raw_prev_close', row['prev_close']):.4g}, "
        f"corporate action: {(row.get('corporate_action') or {}).get('status')})",
        f"Spread: {_fmt(row.get('spread_pct'), '%')} "
        f"({row.get('spread_status', 'unknown')}) | "
        f"RVOL: {_fmt(row.get('rvol'), 'x')} ({row.get('rvol_method')}) | "
        f"1m volume: {row.get('minute_volume'):,.0f} | "
        f"cumulative: {row.get('cumulative_volume'):,.0f}",
        f"1m change: {_fmt(row.get('price_change_1m_pct'), '%')} | "
        f"5m change: {_fmt(row.get('price_change_5m_pct'), '%')} | "
        f"acceleration: {_fmt(row.get('acceleration_pct_per_min'), '%/min')}",
        "Data: IEX confirmation; not consolidated SIP; "
        f"news: {(row.get('news_health') or {}).get('status')}; "
        f"quote age: {_fmt(row.get('quote_age_seconds'), 's')}",
        f"Status: {row.get('entry_status')}",
        "Upgrades if: " + "; ".join(row.get("upgrade_conditions") or []),
        f"Invalidated below ${row.get('invalidation_level') or 0:.4g} "
        "or if volume collapses / spread widens beyond "
        f"{MAX_SPREAD:.1f}%.",
        f"Delivery: {(row.get('delivery') or {}).get('status')} "
        "(discovery is not delivery)",
    ]
    corp = row.get("corporate_action") or {}
    if corp.get("trap_reasons"):
        lines.append("CORPORATE ACTION — DO NOT CHASE: "
                     + "; ".join(corp["trap_reasons"]))
    aff = row.get("affordability") or {}
    if aff.get("line"):
        lines.append(f"Affordability: {aff['line']} ({aff.get('status')})")
    if row["price"] < 0.25:
        lines.append("Risk: Sub-$0.25 security, extreme volatility, "
                     "dilution and halt risk. Do not chase.")
    return "\n".join(lines)


async def fetch(client, key, path, **params):
    response = await client.get(MARKET + path, headers={"Authorization": f"Bearer {key}"}, params=params)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or data.get("status") in {"ERROR", "NOT_AUTHORIZED", "DELAYED"}:
        raise ValueError("market data unavailable or delayed")
    return data


async def scan(client, key, now=None, provider=None, tracker=None,
               history=None):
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
    # Corporate-action check IN ENGINE before alert (Dec 21, 2026):
    # every >=15% gainer and every very active name (BOLD looked down
    # on raw prev close), not just >=100%. Dividend ex-date, split
    # today/tomorrow, merger/ticker/CUSIP change -> trap label.
    # Verified split today adjusts prev_close (WFF/ZNB); a failed
    # lookup is labeled, never silently treated as verified.
    extreme = [c for c in ranked
               if c["day_change_pct"] >= MOMENTUM_MIN_GAIN
               or c["minute_volume_usd"] >= MOMENTUM_MIN_MINUTE_DOLLARS][:50]
    if extreme and provider and hasattr(provider, "corporate_actions"):
        try:
            actions = await provider.corporate_actions(
                client, [c["ticker"] for c in extreme], now)
            checked = {e["ticker"] for e in extreme}
            ranked = [assess_corporate_actions(c, actions.get(c["ticker"]), now)
                      if c["ticker"] in checked else c for c in ranked]
            for c in ranked:
                if c["ticker"] in checked and \
                        c["corporate_action"]["status"] == "not_checked":
                    c["corporate_action"]["status"] = "checked_no_action_window"
                    c["prev_close_verified"] = True
        except Exception:
            for c in extreme:
                if c["corporate_action"]["status"] == "not_checked":
                    c["corporate_action"]["status"] = "lookup_unavailable"
    elif extreme:
        for c in extreme:
            if c["corporate_action"]["status"] == "not_checked":
                c["corporate_action"]["status"] = "lookup_unavailable"
    ranked.sort(key=lambda c: c["minute_volume_usd"], reverse=True)
    # Headlines for early alerts AND extended movers (JUNS catalyst
    # must be checked, not skipped for being past +30%).
    eligible = [c for c in ranked if c["day_change_pct"] >= 2 and c["minute_fresh"]
                and c["daily_volume_usd"] >= MIN_DOLLARS and c["minute_volume_usd"] >= MIN_MINUTE_DOLLARS
                and c["spread_pct"] is not None and c["spread_pct"] <= MAX_SPREAD]
    eligible.sort(key=lambda c: (c["day_change_pct"] >= 30,
                                 -c["minute_volume_usd"]))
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
    checked = eligible[:12]
    outcomes = await asyncio.gather(*(enrich(c) for c in checked),
                                    return_exceptions=True)
    news_failed = {c["ticker"] for c, o in zip(checked, outcomes)
                   if isinstance(o, Exception)}
    tracker = tracker if tracker is not None else SECOND_CHANCE
    history = history if history is not None else HISTORY
    def news_status(ticker):
        if ticker in news_failed:
            return "unavailable"
        if ticker in enriched:
            return "degraded" if market_news_error else "ok"
        return "degraded" if market_news_error else "not_checked"
    classified = {c["ticker"]: classify(
        c, enriched.get(c["ticker"], []), now, tracker.observe(c, now),
        news_status=news_status(c["ticker"]),
        history=history.observe(c, now)) for c in ranked}
    keep = {c["ticker"] for c in ranked[:60] + eligible[:12]}
    keep |= {t for t, r in classified.items() if r["state"] in ALERT_STATES}
    # Dec 18, 2026: JUNS/WFF/OMSW/TKLF vanished from /signals because
    # retention was top-60 by minute dollars only and EXTENDED names are
    # not alert states. Always retain the day's biggest gainers and every
    # extended/second-chance-armed name so do-not-chase and pullback
    # tracking stay visible even in a quiet minute.
    by_gain = sorted(ranked, key=lambda c: c["day_change_pct"], reverse=True)
    keep |= {c["ticker"] for c in by_gain[:25]}
    keep |= {t for t, r in classified.items()
             if r["day_change_pct"] >= 30
             or (r.get("second_chance") or {}).get("armed")}
    return ({t: classified[t] for t in keep}, len(snapshots),
            market_news_error + sum(isinstance(o, Exception) for o in outcomes))


def rank_rows(discoveries, now, alertable):
    """Affordable sub-$5 first; unaffordable/low-share separate last.

    Within an affordability tier, alertable states and score lead.
    Corporate-action traps never rank as entries.
    """
    rows = {rec["ticker"]: dict(rec, sources=["market_discovery"],
                                alert_id=f'{datetime.fromtimestamp(now, CT).date()}:{rec["ticker"]}')
            for rec in discoveries}
    def key(row):
        aff = row.get("affordability") or affordability(row.get("price") or 0)
        return (bool(row.get("corporate_action_trap")),
                aff.get("rank", 3),
                row["state"] not in alertable,
                -row.get("score", 0),
                -row.get("minute_volume_usd", 0))
    return sorted(rows.values(), key=key)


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
    """Use IEX real-time confirmation; the account has no SIP entitlement."""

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
        """Require an IEX response, a listed universe and reachable news."""
        step = "iex_snapshot"
        try:
            sample = await self.get(client, "https://data.alpaca.markets/v2/stocks/snapshots",
                                    symbols="AAPL,SPY", feed="iex")
            data = sample.get("snapshots") or sample
            if not all((data.get(ticker) or {}).get("latestQuote") for ticker in ("AAPL", "SPY")):
                raise ValueError("IEX quote sample incomplete")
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
                                      symbols=",".join(tickers), feed="iex")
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
                 "source": n.get("source"),
                 "published_utc": n.get("created_at")} for n in data.get("news", [])]

    async def corporate_actions(self, client, symbols, now):
        """Dividend/split/merger actions today..+3d, list per symbol.

        Dec 21, 2026: BOLD dividend ex-date + split tomorrow and FLD
        split in 2 days must be visible before any alert, so the
        window and types go beyond splits-today. Unknown type names
        from the provider are kept; assess_* decides trap vs verified.
        """
        from datetime import timedelta
        today = datetime.fromtimestamp(now, CT).date()
        data = await self.get(
            client, "https://data.alpaca.markets/v1beta1/corporate-actions",
            symbols=",".join(symbols),
            # Only Alpaca-supported type names; an invalid type
            # 400s the whole lookup (live lookup_unavailable Dec 21).
            types=("reverse_split,forward_split,unit_split,"
                   "cash_dividend,stock_dividend,spin_off,"
                   "cash_merger,stock_merger,stock_and_cash_merger,"
                   "name_change,reorganization"),
            start=today.isoformat(),
            end=(today + timedelta(days=CORP_TRAP_WINDOW_DAYS)).isoformat())
        actions = {}
        groups = data.get("corporate_actions") or {}
        for kind, items in groups.items():
            for item in items or []:
                symbol = str(item.get("symbol") or "").upper()
                if symbol:
                    actions.setdefault(symbol, []).append(
                        dict(item, type=kind))
        return actions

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
                       "source": item.get("source"),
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

