"""Synthetic evidence for the organic audience and payment checks."""
import csv
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from deploy.merge_queue import merge
from src.publish import commerce, insights
from src.render.editorial import reading_trial

NOW = dt.datetime(2026, 5, 22, 6, tzinfo=dt.timezone.utc)


def sample(day, key, arm="longer", **metrics):
    when = NOW.replace(day=day)
    item = dict(id=key, status="posted", scheduled_for=when.isoformat(), campaign="general",
                payoff_s=5.1, reading_arm=arm, reading_band="41-50")
    evidence = dict(post_metrics=metrics, as_of=(when + dt.timedelta(hours=25)).isoformat())
    insights.record(item, {"tiktok": evidence}, NOW)
    return item


class Reading(unittest.TestCase):
    def test_eligibility_and_balance(self):
        line = "a" * 47
        for length, duration, peak in [(40, 2, 6), (63, 2, 5), (47, 2.5, 6), (47, 2, 2.6)]:
            self.assertEqual(reading_trial("a" * length, duration, peak, []), {})
        first = reading_trial(line, 2, 4, [])
        self.assertEqual(first["hook_seconds"], 2.5)
        self.assertEqual(reading_trial(line, 2, 4, [first])["reading_arm"], "standard")
        self.assertEqual(reading_trial(line, 2, 4, [dict(first, status="skipped")]), first)
        self.assertEqual(reading_trial("x" * 62, 2, 5, [first])["hook_seconds"], 3.25)

    def test_observed_seconds_only(self):
        row = sample(12, "a", views=100, average_time_watched=4.5, retention=[
            {"second": 1, "percentage": .86}, {"second": "2", "percentage": .66},
            {"second": 3, "percentage": .4}, {"second": 5, "percentage": .31},
            {"second": 6, "percentage": .23}, {"second": "10", "percentage": 0},
            {"second": 1, "percentage": .22}, {"second": 3, "percentage": True}])
        s = row["insights"]["tiktok"]["24h"]
        self.assertEqual([s[f"hold_{n}s_pct"] for n in (1, 2, 3, 5, 10)], [86, 66, 40, 31, 0])
        self.assertEqual((s["payoff_second"], s["hold_payoff_pct"], s["avg_watch_seconds"]), (6, 23, 4.5))
        missing = sample(12, "b", views=20, retention=[{"second": 5, "percentage": .3}])
        self.assertNotIn("hold_payoff_pct", missing["insights"]["tiktok"]["24h"])

    def test_only_same_age_and_matched_denominators(self):
        a = sample(18, "a", views=2000, new_followers=2, shares=4)
        b = sample(19, "b", "standard", views=6000)
        c = sample(10, "c", views=10000, new_followers=3)
        zero = sample(15, "d", views=0, new_followers=2)
        immature = sample(21, "e", views=99999)
        live = dict(sample(18, "f", views=19000), live=True)
        rows = [a, a, b, c, zero, immature, live]
        lines = insights.weekly(rows, NOW)
        self.assertIn("2026-05-06 to 2026-05-12 · 1 clip", lines)
        self.assertIn("10,000+ 1/1", lines[3])
        self.assertIn("2,000+ 2/3  2,500+ 1/3  10,000+ 0/3", lines[-1])
        self.assertIn("follows/1k 1.00 (n=1)", lines[-1])
        digest = insights.digest([a, b, zero, immature], NOW)
        self.assertIn("41-50 chars longer 2/2", digest)
        self.assertIn("41-50 chars standard 1/1", digest)
        self.assertNotIn("99999", digest)

    def test_ledger_rejects_drafts_wrong_targets_and_stale_links(self):
        row = sample(10, "a", views=100)
        row["platforms"] = ["tiktok", "youtube", "x"]
        row["urls"] = {"facebook":"https://example.org/f", "tiktok":"https://example.org/old",
                       "x": "Video sent to Inbox", "youtube":"https://example.org/live"}
        row["results"] = {"tiktok": {"ok":False, "state":"inbox"}}
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "settlements.jsonl").write_text(json.dumps(dict(
                clip_id="a", platform="tiktok", state="settled", event_id="x", net_usd="42")))
            summary = commerce.write_ledger([row], folder)
            self.assertIn("USD 0.00", summary)
            with (folder / "clip_earnings.csv").open() as fd:
                self.assertEqual([r["platform"] for r in csv.DictReader(fd)], ["youtube"])

    def test_replacement_cannot_inherit_timing_or_analytics_reference(self):
        base = dict(id="a", status="scheduled", request_id="old")
        timing = dict(stats_checked_at="1", stats_attempted_at="1", stats_blocked_until="2",
                      analytics_request_id="old")
        row = merge([base], [dict(base, **timing)], [dict(base, request_id="new")])[0]
        self.assertEqual(row["request_id"], "new")
        self.assertFalse(set(row) & set(timing))
