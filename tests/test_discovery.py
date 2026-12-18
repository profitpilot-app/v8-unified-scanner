import asyncio
from datetime import datetime
import unittest

import discovery as d


class DiscoveryTests(unittest.TestCase):
    now = datetime.fromisoformat("2026-12-16T09:45:00-06:00").timestamp()

    def snapshot(self, ticker="CSAI", move=10, close=.40, stale=0, quote=True, volume=100000):
        p = close * (1 + move / 100)
        return {"ticker": ticker, "lastTrade": {"p": p, "t": int((self.now-stale)*1e9)},
                "lastQuote": {"p": p*.995, "P": p*1.005, "t": int(self.now*1e9)} if quote else {},
                "prevDay": {"c": close}, "min": {"t": int((self.now-stale)*1000), "v": volume,
                "c": p, "vw": p, "av": volume*4}}

    def news(self, title="Company announces acquisition agreement", offset=-60):
        return [{"title": title, "article_url": "https://example.test/release",
                 "published_utc": datetime.fromtimestamp(self.now+offset, d.CT).isoformat()}]

    def classify(self, row, news=None):
        return d.classify(d.candidate(row, self.now), self.news() if news is None else news, self.now)

    def test_discovery_without_watchlist_membership(self):
        self.assertEqual(self.classify(self.snapshot())["state"], "PRECURSOR")

    def test_under_thirty_only(self):
        self.assertEqual(self.classify(self.snapshot(move=30))["state"], "EXTENDED / CHASE RISK")
        self.assertEqual(self.classify(self.snapshot("LIDR", 101, close=.5861))["state"], "EXTENDED / CHASE RISK")

    def test_stale_price_rejected(self):
        self.assertIsNone(d.candidate(self.snapshot(stale=900), self.now))

    def test_missing_quote_low_volume_and_future_news_do_not_alert(self):
        self.assertEqual(self.classify(self.snapshot(quote=False))["reason"], "FRESH_QUOTE_UNAVAILABLE")
        self.assertEqual(self.classify(self.snapshot(volume=20))["reason"], "LIQUIDITY_UNCONFIRMED")
        self.assertEqual(self.classify(self.snapshot(), self.news(offset=60))["state"], "WATCH")

    def test_financing_headline_blocks_news_candidate(self):
        news = self.news() + self.news("Company announces registered direct offering")
        self.assertEqual(self.classify(self.snapshot(), news)["reason"], "FINANCING_OR_CORPORATE_ACTION_RISK")

    def test_rank_rows_deduplicates_without_a_watchlist(self):
        rec = self.classify(self.snapshot("CSAI"))
        rows = d.rank_rows([rec, rec], self.now, {"PRECURSOR"})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sources"], ["market_discovery"])
        self.assertEqual(rows[0]["alert_id"], "2026-12-16:CSAI")

    def test_scanner_is_continuous_for_overnight_catalysts(self):
        for stamp in ["2026-12-16T03:59:00-06:00",
                      "2026-12-16T15:00:00-06:00",
                      "2026-12-19T09:30:00-06:00"]:
            self.assertTrue(d.session(datetime.fromisoformat(stamp).timestamp()))

    def test_patent_catalyst_and_affordability_are_separate(self):
        expensive = self.snapshot("MRNA", move=12, close=250)
        result = self.classify(
            expensive,
            self.news("Company granted new patent for lead program"))
        self.assertEqual(result["state"], "PRECURSOR")
        self.assertEqual(result["entry_status"], "QUALITY SIGNAL / UNAFFORDABLE")
        self.assertEqual(result["affordability"]["whole_shares"], 0)
        self.assertIn("Hold above", result["confirmation_trigger"])
        self.assertIn("Spread above", result["invalidation"])

    def test_previous_evening_news_cache_arms_symbol(self):
        outer = self
        class Provider:
            def __init__(self):
                self.cache = {}
            async def market_news(self, client, now):
                self.cache["AMIX"] = outer.news(
                    "Company granted patent for platform", offset=-(12*3600))
            def cached_news(self, ticker, now):
                return self.cache.get(ticker, [])
            async def snapshots(self, client):
                return [outer.snapshot("AMIX", move=18.9)]
            async def news(self, client, ticker):
                return []
        rows, count, failures = asyncio.run(
            d.scan(None, None, self.now, Provider()))
        self.assertEqual((count, failures), (1, 0))
        self.assertEqual(rows["AMIX"]["state"], "PRECURSOR")
        self.assertIn("patent", rows["AMIX"]["catalyst"]["title"].lower())

    def test_provider_failure_on_one_catalyst_does_not_kill_queue(self):
        outer = self
        class Provider:
            async def snapshots(self, client):
                return [outer.snapshot(), outer.snapshot("SKIL")]
            async def news(self, client, ticker):
                if ticker == "SKIL":
                    raise RuntimeError("provider unavailable")
                return outer.news()
        rows, count, failures = asyncio.run(d.scan(None, None, self.now, Provider()))
        self.assertEqual((count, failures), (2, 1))
        self.assertEqual([rows[t]["state"] for t in ("CSAI", "SKIL")], ["PRECURSOR", "WATCH"])

    def test_alpaca_normalization_keeps_quote_and_trade_timestamps(self):
        ts = datetime.fromtimestamp(self.now, d.CT).isoformat()
        row = d.AlpacaDiscovery.normalize("CSAI", {"latestTrade":{"t":ts,"p":.50},
             "latestQuote":{"t":ts,"bp":.49,"ap":.51},
             "minuteBar":{"t":ts,"c":.50,"v":100000, "vw":.50},
             "dailyBar":{"c":.50,"v":150000}, "prevDailyBar":{"c":.43}})
        candidate = d.candidate(row, self.now)
        self.assertEqual(candidate["spread_pct"], 4)
        self.assertEqual(candidate["daily_volume_usd"], 75000)


    def test_extended_gainer_retained_despite_quiet_minute(self):
        # Dec 18, 2026 JUNS regression: +213% name with tiny minute
        # dollars must stay in /signals, not fall out of top-60 retention.
        outer = self
        class Provider:
            async def snapshots(self, client):
                rows = [outer.snapshot(f"FILL{i}", move=3, volume=900000)
                        for i in range(70)]
                rows.append(outer.snapshot("JUNS", move=213, close=1.0, volume=10))
                return rows
            async def news(self, client, ticker):
                return []
        rows, count, failures = asyncio.run(
            d.scan(None, None, self.now, Provider(),
                   tracker=d.SecondChanceTracker()))
        self.assertIn("JUNS", rows)
        self.assertEqual(rows["JUNS"]["alert_label"],
                         "DO NOT CHASE — EXTREME VOLATILITY")
