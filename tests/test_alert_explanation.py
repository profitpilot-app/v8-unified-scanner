"""Dec 18, 2026 alert-explanation regressions.

GPUS (+18.2% $0.145, unverified) was too vague: every alert must say
why it appeared, what upgrades it, and what invalidates it, with
timestamp/session, split-adjusted prior close, acceleration, volume,
spread/freshness, catalyst source/time, IEX/SIP + news health,
delivery status, and latency stamps. WFF/ZNB cover the unadjusted
prior-close split artifact; JUNS covers retention past +100%.
"""
import asyncio
from datetime import datetime
import tempfile
import unittest

import discovery as d
from alert_journal import AlertJournal


def snap(ticker, price, prev_close, minute_vol, cum_vol, now,
         prev_vol=None, high=None, action=None):
    row = {"ticker": ticker,
           "lastTrade": {"p": price, "t": int(now * 1e9)},
           "lastQuote": {"p": price * .995, "P": price * 1.005,
                         "t": int(now * 1e9)},
           "prevDay": {"c": prev_close, "v": prev_vol},
           "day": {"h": high or price, "l": prev_close, "v": cum_vol,
                   "vw": price},
           "min": {"t": int(now * 1000), "v": minute_vol, "c": price,
                   "vw": price, "av": cum_vol}}
    if action:
        row["corporate_action"] = action
    return row


class Provider:
    def __init__(self, rows, news=None, actions=None, news_error=False):
        self.rows, self._news = rows, news or []
        self._actions, self.news_error = actions, news_error

    async def snapshots(self, client):
        return self.rows

    async def news(self, client, ticker):
        if self.news_error:
            raise RuntimeError("news down")
        return self._news

    async def corporate_actions(self, client, symbols, now):
        if self._actions is None:
            raise RuntimeError("no corporate-action feed")
        return self._actions


def run(provider, stamp, tracker=None, history=None):
    now = datetime.fromisoformat(stamp).timestamp()
    rows, _count, failures = asyncio.run(d.scan(
        None, None, now, provider,
        tracker=tracker or d.SecondChanceTracker(),
        history=history or d.SignalHistory()))
    return rows, failures


class GpusTests(unittest.TestCase):
    def test_gpus_alert_explains_why_upgrade_invalidate(self):
        stamp = "2026-12-18T12:38:00-06:00"
        now = datetime.fromisoformat(stamp).timestamp()
        # $0.1453 vs $0.1229 prior close = +18.2%; heavy minute volume.
        provider = Provider([snap("GPUS", .1453, .1229, 2_000_000,
                                  20_000_000, now, prev_vol=10_000_000)])
        rows, failures = run(provider, stamp)
        gpus = rows["GPUS"]
        self.assertEqual(failures, 0)
        self.assertEqual(gpus["alert_state"], "EARLY MOMENTUM")
        self.assertEqual(gpus["state"], "UNVERIFIED MOMENTUM")
        self.assertEqual(gpus["session"], "regular")
        self.assertAlmostEqual(gpus["day_change_pct"], 18.2, places=1)
        self.assertEqual(gpus["catalyst"]["status"], "none_verified")
        self.assertEqual(gpus["rvol"], 2.0)
        self.assertIn("no catalyst verified", gpus["why_detected"])
        self.assertTrue(any("two consecutive scans" in u
                            for u in gpus["upgrade_conditions"]))
        self.assertEqual(gpus["invalidation_level"], .1229)
        self.assertEqual(gpus["delivery"]["status"], "not_configured")
        self.assertIsNone(gpus["latency"]["phone_received"])
        self.assertIsNotNone(gpus["latency"]["first_qualified"])
        text = gpus["alert_text"]
        for needle in ("Why detected", "Catalyst: None verified",
                       "Upgrades if", "Invalidated below $0.1229",
                       "not consolidated SIP", "Sub-$0.25"):
            self.assertIn(needle, text)

    def test_news_failure_displayed_and_momentum_preserved(self):
        stamp = "2026-12-18T12:38:00-06:00"
        now = datetime.fromisoformat(stamp).timestamp()
        provider = Provider([snap("GPUS", .1453, .1229, 2_000_000,
                                  20_000_000, now)], news_error=True)
        rows, failures = run(provider, stamp)
        gpus = rows["GPUS"]
        self.assertEqual(failures, 1)
        self.assertEqual(gpus["state"], "UNVERIFIED MOMENTUM")
        self.assertEqual(gpus["catalyst"]["status"], "news_unavailable")
        self.assertTrue(gpus["news_health"]["degraded"])
        self.assertIn("not 'no news'", gpus["alert_text"])


class SplitRegressionTests(unittest.TestCase):
    def test_wff_reverse_split_adjusts_prev_close(self):
        # WFF Dec 18: 1-for-10 consolidation, raw prior close $0.0501,
        # price $0.8228 showed +1,542%; adjusted prior ~$0.501.
        stamp = "2026-12-18T10:05:00-06:00"
        now = datetime.fromisoformat(stamp).timestamp()
        provider = Provider(
            [snap("WFF", .8228, .0501, 1_000_000, 22_800_000, now)],
            actions={"WFF": {"type": "reverse_splits", "old_rate": 10,
                             "new_rate": 1, "ex_date": "2026-12-18"}})
        rows, _ = run(provider, stamp)
        wff = rows["WFF"]
        self.assertAlmostEqual(wff["prev_close"], .501)
        self.assertAlmostEqual(wff["day_change_pct"], 64.2, places=0)
        self.assertEqual(wff["corporate_action"]["status"],
                         "verified_split_adjusted")
        self.assertFalse(wff["do_not_chase"])

    def test_znb_split_artifact_fixture_not_do_not_chase(self):
        # ZNB appeared at extreme % on a delayed list Dec 18 and was
        # treated as a likely split artifact; fixture mirrors that
        # pattern (raw prior close 20x too low after a 1-for-20).
        stamp = "2026-12-18T12:03:00-06:00"
        now = datetime.fromisoformat(stamp).timestamp()
        provider = Provider([snap(
            "ZNB", 1.10, .05, 500_000, 5_000_000, now,
            action={"type": "reverse_split", "old_rate": 20,
                    "new_rate": 1, "ex_date": "2026-12-18"})])
        rows, _ = run(provider, stamp)
        znb = rows["ZNB"]
        self.assertAlmostEqual(znb["prev_close"], 1.00)
        self.assertAlmostEqual(znb["day_change_pct"], 10.0, places=1)
        self.assertFalse(znb["do_not_chase"])

    def test_extreme_gain_without_split_check_is_labeled(self):
        stamp = "2026-12-18T10:05:00-06:00"
        now = datetime.fromisoformat(stamp).timestamp()
        provider = Provider(
            [snap("WFF", .8228, .0501, 1_000_000, 22_800_000, now)],
            actions=None)  # lookup raises
        rows, _ = run(provider, stamp)
        self.assertEqual(rows["WFF"]["corporate_action"]["status"],
                         "lookup_unavailable")
        self.assertFalse(rows["WFF"]["prev_close_verified"])


class JunsAndStateMachineTests(unittest.TestCase):
    def test_juns_retained_do_not_chase_with_verified_catalyst(self):
        stamp = "2026-12-18T09:03:00-06:00"
        now = datetime.fromisoformat(stamp).timestamp()
        news = [{"title": "Company completes acquisition agreement",
                 "article_url": "https://example.test/juns",
                 "source": "GlobeNewswire",
                 "published_utc": "2026-12-18T13:00:00+00:00"}]
        provider = Provider(
            [snap("JUNS", 3.10, 1.001, 900_000, 21_700_000, now,
                  high=4.20)], news=news)
        rows, _ = run(provider, stamp)
        juns = rows["JUNS"]  # retained past +100%, never dropped
        self.assertEqual(juns["alert_state"], "EXTENDED")
        self.assertTrue(juns["do_not_chase"])
        self.assertEqual(juns["catalyst"]["status"], "verified")
        self.assertEqual(juns["catalyst"]["source"], "GlobeNewswire")
        self.assertIn("DO NOT CHASE", juns["alert_text"])

    def test_observe_to_second_chance_to_invalidated(self):
        tracker, history = d.SecondChanceTracker(), d.SignalHistory()
        def at(minute, price, high):
            stamp = f"2026-12-18T{minute}:00-06:00"
            now = datetime.fromisoformat(stamp).timestamp()
            provider = Provider([snap("TEST", price, 1.00, 50_000,
                                      2_000_000, now, high=high)])
            rows, _ = run(provider, stamp, tracker, history)
            return rows["TEST"]
        self.assertEqual(at("08:00", 1.60, 1.60)["alert_state"],
                         "EXTENDED")
        row = at("08:15", 1.28, 1.60)
        self.assertEqual(row["alert_state"], "SECOND CHANCE")
        self.assertEqual(row["invalidation_level"], 1.28)
        at("08:20", 1.34, 1.60)
        self.assertEqual(at("08:25", 1.26, 1.60)["alert_state"],
                         "INVALIDATED")

    def test_session_labels(self):
        cases = {"2026-12-18T05:31:00-06:00": "premarket",
                 "2026-12-18T12:38:00-06:00": "regular",
                 "2026-12-18T16:00:00-06:00": "after_hours",
                 "2026-12-19T12:00:00-06:00": "weekend_closed"}
        for stamp, label in cases.items():
            self.assertEqual(
                d.session_label(datetime.fromisoformat(stamp).timestamp()),
                label)


class LatencyDeliveryTests(unittest.TestCase):
    def test_phone_received_only_on_ack(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = AlertJournal(f"{tmp}/events.db")
            row = {"alert_id": "2026-12-18:GPUS", "ticker": "GPUS",
                   "latency": {"first_seen": 100.0,
                               "first_qualified": 160.0,
                               "alert_created": 160.0}}
            due = journal.due_deliveries([row], 160.0)
            self.assertEqual(len(due), 1)
            journal.mark_delivery(row["alert_id"], 165.0, True, "HTTP 200")
            status = journal.delivery_status(row["alert_id"])
            self.assertTrue(status["delivery_confirmed"])
            self.assertFalse(status["phone_received"])
            self.assertEqual(status["latency"]["first_seen"], 100.0)
            journal.acknowledge(row["alert_id"], 200.0)
            status = journal.delivery_status(row["alert_id"])
            self.assertTrue(status["phone_received"])
            self.assertEqual(status["latency"]["phone_received"], 200.0)


if __name__ == "__main__":
    unittest.main()
