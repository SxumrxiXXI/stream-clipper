"""Synthetic, closed observations only. No credentials, network or real posts."""
from datetime import datetime, timedelta
from unittest import TestCase
from src.publish import insights
from src import scan

NOW = datetime(2026, 5, 17, 14, tzinfo=insights.CAIRO)


def history():
    rows = []
    for n in range(8):
        for brief in (True, False):
            slot = (NOW - timedelta(days=n + 3)).replace(hour=(18, 22)[(n + brief) % 2])
            row = dict(id=str(len(rows)), status="posted", scheduled_for=slot.isoformat(),
                       seconds=15 if brief else 17, streamer=f"player{n % 4}", campaign="general")
            stamp = (slot + timedelta(hours=27)).isoformat()
            insights.record(row, {
                "tiktok": dict(as_of=stamp, views=300, shares=1, new_followers=int(brief),
                               completion_rate=18 if brief else 12, avg_watch_seconds=7 if brief else 6),
                "facebook": dict(as_of=stamp, views=400),
            }, NOW)
            rows.append(row)
    return rows


class Growth(TestCase):
    def test_signal_needs_multiple_days_slots_and_creators_and_expires(self):
        rows = history()
        active = lambda r: insights.length_signal(r, NOW)["active"]
        self.assertTrue(active(rows))
        self.assertFalse(active(rows[:14] * 3))
        self.assertFalse(active([dict(i, streamer="same") for i in rows]))
        self.assertFalse(active([i for i in rows if "T22" in i["scheduled_for"]] * 4))
        self.assertFalse(active([dict(i, live=True) for i in rows]))
        self.assertFalse(active([dict(i, campaign="paid") for i in rows]))
        self.assertFalse(active([dict(i, seconds=23) if i["seconds"] > 16 else i for i in rows]))
        self.assertFalse(insights.length_signal(rows, NOW + timedelta(days=14))["active"])

    def test_no_credit_for_easy_finishes_lower_watch_or_view_loss(self):
        for platform, key, value in (("tiktok", "avg_watch_seconds", 5), ("tiktok", "completion_pct", 13),
                                     ("tiktok", "count", 100), ("facebook", "count", 80),
                                     ("facebook", "metric", "reach"), ("tiktok", "completion_pct", True)):
            rows = history()
            for row in rows[::2]:
                row["insights"][platform]["24h"][key] = value
            self.assertFalse(insights.length_signal(rows, NOW)["active"], key)

    def test_never_cut_or_outrank_the_better_candidate(self):
        def score(length, active=True, rank=8, payoff=6):
            v = dict(start=1, end=1+length, payoff_at=payoff, opening=8, standalone=9, rank=rank)
            return scan.candidate_order(dict(verdict=v, score=1), {}, active)
        self.assertGreater(score(13), score(17))
        self.assertEqual(score(13, False), score(17, False))
        self.assertLess(score(13), score(17, rank=9))
        self.assertEqual(score(13, payoff=17), score(17))
        self.assertEqual(score(15.5), score(17))  # includes the existing reaction allowance

    def test_cues_show_coverage_and_only_attributed_follows(self):
        a, b, c = history()[:3]
        for i in (a,b,c):
            i.update(cue_arm="detail", cue_stratum="featured", hook_rendered="Watch the defender")
        del b["insights"]["tiktok"]["24h"]["new_followers"]
        del c["insights"]["tiktok"]["24h"]
        digest = insights.digest([a,b,c], NOW)
        self.assertIn("featured detail tiktok 2/3", digest)
        self.assertIn("follows/1k 3.33 (n=1)", digest)
        self.assertIn("featured detail facebook 3/3", digest)
        self.assertNotIn("Watch the defender", digest)
