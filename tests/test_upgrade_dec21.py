"""Dec 21, 2026 upgrade regressions (replay fixtures, labeled replay).

BOLD dividend/split trap, CDT 1-for-80, FLD 1-for-25 Dec 23, MLYS
affordability, stale quote, degraded news, EDGAR enumeration,
AMOD/WIMI replay labels. Replay proves logic on past data, not live
coverage.
"""
import asyncio
from datetime import datetime
import unittest

import discovery as d
import edgar


def snap(ticker, price, prev_close, minute_vol, cum_vol, now,
         quote_age=0, action=None):
    row = {"ticker": ticker,
           "lastTrade": {"p": price, "t": int(now * 1e9)},
           "lastQuote": {"p": price * .995, "P": price * 1.005,
                         "t": int((now - quote_age) * 1e9)},
           "prevDay": {"c": prev_close, "v": 1_000_000},
           "day": {"h": price, "l": prev_close, "v": cum_vol, "vw": price},
           "min": {"t": int(now * 1000), "v": minute_vol, "c": price,
                   "vw": price, "av": cum_vol}}
    if action:
        row["corporate_action"] = action
    return row


class Provider:
    def __init__(self, rows, actions=None):
        self.rows, self._actions = rows, actions or {}

    async def snapshots(self, client):
        return self.rows

    async def news(self, client, ticker):
        return []

    async def corporate_actions(self, client, symbols, now):
        return self._actions


def run(provider, stamp):
    now = datetime.fromisoformat(stamp).timestamp()
    rows, _c, _f = asyncio.run(d.scan(
        None, None, now, provider,
        tracker=d.SecondChanceTracker(), history=d.SignalHistory()))
    return rows


class CorporateTrapTests(unittest.TestCase):
    def test_bold_dividend_split_trap_replay(self):
        # Replay Dec 21: $1.059 board +158% was $2.25 dividend ex-date
        # (raw prev ~$2.66 -> adjusted ~$0.41) + 1-for-30 split Dec 22.
        stamp = "2026-12-21T07:04:00-06:00"
        now = datetime.fromisoformat(stamp).timestamp()
        actions = {"BOLD": [
            {"type": "special_dividend", "cash_amount": 2.25,
             "ex_date": "2026-12-21"},
            {"type": "reverse_split", "old_rate": 30, "new_rate": 1,
             "ex_date": "2026-12-22"}]}
        rows = run(Provider(
            [snap("BOLD", 1.059, 2.66, 5_000_000, 50_000_000, now)],
            actions), stamp)
        bold = rows["BOLD"]
        self.assertTrue(bold["corporate_action_trap"])
        self.assertEqual(bold["alert_label"],
                         "CORPORATE ACTION — DO NOT CHASE")
        self.assertTrue(bold["do_not_chase"])
        self.assertNotIn(bold["state"], d.ALERT_STATES)
        self.assertAlmostEqual(bold["prev_close"], 0.41, places=2)
        self.assertIn("CORPORATE ACTION — DO NOT CHASE",
                      bold["alert_text"])

    def test_cdt_split_today_assessed_replay(self):
        # Replay Dec 21: CDT 1-for-80 effective today. Split already
        # trading adjusted = verified, prev close x80, labeled action.
        stamp = "2026-12-21T07:20:00-06:00"
        now = datetime.fromisoformat(stamp).timestamp()
        row = {"ticker": "CDT", "price": 1.49, "prev_close": 0.0186,
               "raw_prev_close": 0.0186, "day_change_pct": 7910.0}
        out = d.assess_corporate_actions(row, [
            {"type": "reverse_split", "old_rate": 80, "new_rate": 1,
             "ex_date": "2026-12-21"}], now)
        self.assertAlmostEqual(out["prev_close"], 1.488, places=3)
        self.assertEqual(out["corporate_action"]["status"],
                         "verified_split_adjusted")
        self.assertFalse(out["corporate_action_trap"])

    def test_fld_split_dec23_trap_replay(self):
        stamp = "2026-12-21T07:20:00-06:00"
        now = datetime.fromisoformat(stamp).timestamp()
        rows = run(Provider(
            [snap("FLD", 0.1878, 0.15, 3_000_000, 36_000_000, now)],
            {"FLD": [{"type": "reverse_split", "old_rate": 25,
                      "new_rate": 1, "ex_date": "2026-12-23"}]}), stamp)
        self.assertTrue(rows["FLD"]["corporate_action_trap"])
        self.assertNotIn(rows["FLD"]["state"], d.ALERT_STATES)


class AffordabilityTests(unittest.TestCase):
    def test_mlys_not_worth_it_replay(self):
        aff = d.affordability(13.75)
        self.assertEqual(aff["whole_shares"], 4)  # $59 cash
        self.assertEqual(aff["status"], "LOW_SHARE_COUNT_NOT_WORTH_IT")

    def test_rank_sub5_first_unaffordable_last(self):
        rows = [
            {"ticker": "MLYS", "price": 13.75, "state": "WATCH",
             "score": 50, "minute_volume_usd": 9_000_000,
             "affordability": d.affordability(13.75)},
            {"ticker": "CHEAP", "price": 1.20, "state": "WATCH",
             "score": 10, "minute_volume_usd": 300_000,
             "affordability": d.affordability(1.20)},
            {"ticker": "BIG", "price": 300.0, "state": "WATCH",
             "score": 99, "minute_volume_usd": 9_000_000,
             "affordability": d.affordability(300.0)},
        ]
        ranked = d.rank_rows(rows, 0, {"PRECURSOR"})
        self.assertEqual([r["ticker"] for r in ranked],
                         ["CHEAP", "MLYS", "BIG"])


class FreshnessTests(unittest.TestCase):
    def test_stale_quote_never_qualified(self):
        stamp = "2026-12-21T07:24:00-06:00"
        now = datetime.fromisoformat(stamp).timestamp()
        rows = run(Provider([snap(
            "STALE", 1.30, 1.00, 2_000_000, 20_000_000, now,
            quote_age=231_881)]), stamp)
        row = rows["STALE"]
        self.assertNotIn(row["state"], d.ALERT_STATES)
        self.assertEqual(row["spread_status"], "unavailable_stale_quote")
        self.assertIsNone(row["spread_pct"])

    def test_degraded_news_labeled_not_none_verified(self):
        stamp = "2026-12-21T07:24:00-06:00"
        now = datetime.fromisoformat(stamp).timestamp()
        cand = d.candidate(snap("XYZ", 1.20, 1.00, 2_000_000,
                                20_000_000, now), now)
        row = d.classify(cand, [], now, news_status="degraded")
        self.assertEqual(row["catalyst"]["status"], "news_degraded")
        self.assertIn("news_degraded", row["alert_text"])


class EdgarTests(unittest.TestCase):
    def test_parse_and_enumerate_window(self):
        xml = """<feed>
        <entry><title>6-K - KNOP EXAMPLE (0001234567) (Filer)</title>
        <updated>2026-12-21T07:40:00-05:00</updated>
        <link href="https://www.sec.gov/example"/></entry>
        <entry><title>8-K - OLD CO (0007654321) (Filer)</title>
        <updated>2026-12-21T06:00:00-05:00</updated>
        <link href="https://www.sec.gov/old"/></entry></feed>"""
        filings = edgar.parse_feed(xml)
        self.assertEqual(len(filings), 2)
        self.assertEqual(filings[0]["form"], "6-K")

        class Client:
            async def get(self, url, params=None, headers=None):
                form = (params or {}).get("type", "")
                class Resp:
                    text = xml if form == "6-K" else "<feed></feed>"
                    def raise_for_status(self):
                        pass
                return Resp()

        start = datetime.fromisoformat(
            "2026-12-21T06:33:00-06:00").timestamp()
        end = datetime.fromisoformat(
            "2026-12-21T06:48:00-06:00").timestamp()
        out = asyncio.run(edgar.enumerate_filings(Client(), start, end))
        self.assertEqual(out["count_by_form"]["6-K"], 1)
        self.assertTrue(out["complete"])


class ReplayLabelTests(unittest.TestCase):
    def test_amod_replay_extended_not_entry(self):
        # Replay: AMOD 8-K 5:01 AM CT, first seen 5:48 +90% $0.11.
        # At +90% it is EXTENDED/do-not-chase territory, not an entry;
        # past +100% (6:03, $0.13) hard DO NOT CHASE.
        stamp = "2026-12-21T05:48:00-06:00"
        now = datetime.fromisoformat(stamp).timestamp()
        rows = run(Provider([snap(
            "AMOD", 0.11, 0.0577, 10_000_000, 103_753_011, now)]), stamp)
        self.assertEqual(rows["AMOD"]["alert_state"], "EXTENDED")
        stamp2 = "2026-12-21T06:03:00-06:00"
        now2 = datetime.fromisoformat(stamp2).timestamp()
        rows2 = run(Provider([snap(
            "AMOD", 0.13, 0.0577, 10_000_000, 194_992_816, now2)]), stamp2)
        self.assertTrue(rows2["AMOD"]["do_not_chase"])


if __name__ == "__main__":
    unittest.main()
