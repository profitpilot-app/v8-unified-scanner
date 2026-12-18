"""WIMI regression (Dec 17, 2026) + momentum / second-chance tiers.

WIMI was missed because the live scanner only watched six symbols and
the catalyst-only process stayed silent with no verified news. These
tests feed the actual timeline through market-wide discovery with no
watchlist and no headlines: the momentum alert MUST fire by 5:30 AM CT.
"""
import asyncio
from datetime import datetime
import unittest

import discovery as d
from scanner import ALERTABLE


def snap(ticker, price, prev_close, minute_vol, cum_vol, now, high=None,
         minute_ts=None):
    return {"ticker": ticker,
            "lastTrade": {"p": price, "t": int(now * 1e9)},
            "lastQuote": {"p": price * .995, "P": price * 1.005,
                          "t": int(now * 1e9)},
            "prevDay": {"c": prev_close},
            "day": {"h": high or price, "l": prev_close, "v": cum_vol,
                    "vw": price},
            "min": {"t": int((minute_ts or now) * 1000), "v": minute_vol,
                    "c": price,
                    "vw": price, "av": cum_vol}}


class Provider:
    """No watchlist, no news — discovery must find it on its own."""

    def __init__(self):
        self.rows = []

    async def snapshots(self, client):
        return self.rows

    async def news(self, client, ticker):
        return []


def run(provider, tracker, stamp):
    now = datetime.fromisoformat(stamp).timestamp()
    rows, count, failures = asyncio.run(
        d.scan(None, None, now, provider, tracker=tracker))
    return rows, failures


class WimiRegressionTests(unittest.TestCase):
    def test_wimi_momentum_alert_first_data_available_no_watchlist_no_news(self):
        # Timing honesty: the 775,178-share figure is the completed
        # 5:30 AM CT candle, so the earliest honest alert time is
        # 5:31 AM CT (candle start 5:30, data available/alert 5:31).
        # Replay pass is not live proof.
        provider, tracker = Provider(), d.SecondChanceTracker()
        # 5:21 AM CT: $0.494, +23.8% off $0.399 close, volume 129,796.
        now = datetime.fromisoformat("2026-12-17T05:21:00-06:00").timestamp()
        provider.rows = [snap("WIMI", .494, .399, 40_000, 129_796, now)]
        rows, failures = run(provider, tracker, "2026-12-17T05:21:00-06:00")
        self.assertEqual(failures, 0)
        self.assertEqual(rows["WIMI"]["state"], "WATCH")
        self.assertEqual(rows["WIMI"]["reason"], "MOMENTUM_PRECURSOR")

        # Completed 5:30 AM CT candle: $0.603, +51.1%, 775,178 shares.
        # Data available / alert time: 5:31 AM CT.
        candle = datetime.fromisoformat("2026-12-17T05:30:00-06:00").timestamp()
        now = datetime.fromisoformat("2026-12-17T05:31:00-06:00").timestamp()
        provider.rows = [snap("WIMI", .603, .399, 775_178, 1_200_000, now,
                              minute_ts=candle)]
        rows, _ = run(provider, tracker, "2026-12-17T05:31:00-06:00")
        wimi = rows["WIMI"]
        self.assertEqual(wimi["state"], "UNVERIFIED MOMENTUM")
        self.assertIn(wimi["state"], ALERTABLE)
        self.assertEqual(wimi["alert_label"],
                         "UNVERIFIED MOMENTUM — EXTREME RISK")
        self.assertEqual(wimi["catalyst"]["status"], "none_verified")
        self.assertEqual(wimi["alert_state"], "EARLY MOMENTUM")
        self.assertEqual(wimi["session"], "premarket")
        self.assertEqual(wimi["alert_type"], "early_momentum")
        self.assertAlmostEqual(wimi["price"], .603)
        self.assertAlmostEqual(wimi["day_change_pct"], 51.1, places=1)
        print(f"WIMI replay alert: candle_start=05:30 CT "
              f"data_available/alert_time=05:31 CT price=${wimi['price']:.3f} "
              f"gain=+{wimi['day_change_pct']:.1f}% "
              f"type={wimi['alert_type']} label={wimi['alert_label']!r} "
              f"(replay only, not live proof)")
        self.assertEqual(
            wimi["coverage"],
            "Market-wide discovery · IEX-only real-time confirmation · "
            "not consolidated SIP coverage.")

    def test_wimi_past_100pct_is_do_not_chase_not_buy_signal(self):
        provider, tracker = Provider(), d.SecondChanceTracker()
        for stamp, price in [("2026-12-17T06:22:00-06:00", .877),   # +119.7%
                             ("2026-12-17T06:41:00-06:00", 1.33),   # +233.3%
                             ("2026-12-17T06:43:00-06:00", 2.39)]:  # +498.7%
            now = datetime.fromisoformat(stamp).timestamp()
            provider.rows = [snap("WIMI", price, .399, 900_000, 5_000_000,
                                  now, high=price)]
            rows, _ = run(provider, tracker, stamp)
            self.assertEqual(rows["WIMI"]["state"], "EXTENDED / CHASE RISK")
            self.assertEqual(rows["WIMI"]["alert_label"],
                             "DO NOT CHASE — EXTREME VOLATILITY")
            self.assertNotIn(rows["WIMI"]["state"], ALERTABLE)


class SecondChanceTests(unittest.TestCase):
    def scan_at(self, provider, tracker, minute, price, high):
        stamp = f"2026-12-17T{minute}:00-06:00"
        now = datetime.fromisoformat(stamp).timestamp()
        provider.rows = [snap("TEST", price, 1.00, 50_000, 2_000_000,
                              now, high=high)]
        rows, _ = run(provider, tracker, stamp)
        return rows["TEST"]

    def test_pullback_alert_then_invalidation_no_realert(self):
        provider, tracker = Provider(), d.SecondChanceTracker()
        # Runs to +60% (high $1.60): armed, extended, no second chance yet.
        row = self.scan_at(provider, tracker, "08:00", 1.60, 1.60)
        self.assertEqual(row["state"], "EXTENDED / CHASE RISK")
        # Pulls back 20% to $1.28, above prior close: SECOND CHANCE.
        row = self.scan_at(provider, tracker, "08:15", 1.28, 1.60)
        self.assertEqual(row["state"], "SECOND CHANCE")
        self.assertIn(row["state"], ALERTABLE)
        # Bounces, then breaks the $1.28 pullback low: invalidated.
        self.scan_at(provider, tracker, "08:20", 1.34, 1.60)
        row = self.scan_at(provider, tracker, "08:25", 1.26, 1.60)
        self.assertEqual(row["state"], "WATCH")
        self.assertEqual(row["reason"], "SECOND_CHANCE_INVALIDATED")
        # Back in the zone later: still no re-alert this session.
        row = self.scan_at(provider, tracker, "09:00", 1.30, 1.60)
        self.assertNotEqual(row["state"], "SECOND CHANCE")

    def test_too_deep_pullback_no_alert(self):
        provider, tracker = Provider(), d.SecondChanceTracker()
        self.scan_at(provider, tracker, "08:00", 1.60, 1.60)
        row = self.scan_at(provider, tracker, "08:15", 1.10, 1.60)  # -31%
        self.assertNotEqual(row["state"], "SECOND CHANCE")
        self.assertEqual(row["second_chance"]["status"], "too_deep")

    def test_shallow_pullback_no_alert(self):
        provider, tracker = Provider(), d.SecondChanceTracker()
        self.scan_at(provider, tracker, "08:00", 1.60, 1.60)
        row = self.scan_at(provider, tracker, "08:15", 1.50, 1.60)  # -6%
        self.assertNotEqual(row["state"], "SECOND CHANCE")


if __name__ == "__main__":
    unittest.main()
