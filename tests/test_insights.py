"""Synthetic provider responses only. No config, queue or accounts needed."""
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest

from src.publish import insights


NOW = dt.datetime(2026, 5, 21, 20, tzinfo=dt.timezone.utc)


def post(days=7, source="chat", slot=18, **fields):
    when = (NOW - dt.timedelta(days=days)).replace(hour=slot)
    return dict(id=f"{source}-{slot}-{days}", scheduled_for=when.isoformat(), seconds=16.5,
                found_by=source, campaign="general", status="posted", **fields)


def add(item, hour, platform="tiktok", **metrics):
    when = dt.datetime.fromisoformat(item["scheduled_for"]) + dt.timedelta(hours=hour)
    row = {"as_of": when.isoformat(), "post_metrics": metrics}
    insights.record(item, {platform: row}, now=NOW)


class SnapshotTests(unittest.TestCase):
    def test_earliest_sample_and_latest_counter_are_distinct_even_out_of_order(self):
        row = post()
        for hour in (23.999, 48, 71.9, 96):
            add(row, hour, views=0)
        self.assertEqual(set(row["insights"]["tiktok"]), {"latest"})
        for hour in (80, 72, 73, 25, 24, 40):
            add(row, hour, views=hour)
        tt = row["insights"]["tiktok"]
        self.assertEqual((tt["24h"]["count"], tt["72h"]["count"], tt["latest"]["count"]), (24, 72, 0))
        self.assertEqual(tt["72h"]["age_hours"], 72)

    def test_source_timestamps_independent_and_missing_data_does_not_zero(self):
        row = post()
        row["scheduled_for"] = "2026-05-14T18:00:00+03:00"
        insights.record(row, {
            "x": {"as_of": "2026-05-15T14:59:58Z", "impressions": 20, "views": 1},
            "youtube": {"as_of": "2026-05-15T15:00:00Z", "post_metrics": {"play_count": 0}},
            "facebook": {"as_of": "bad", "views": 12},
            "tiktok": {"as_of": "2026-05-15T15:00:00Z", "success": False, "views": 500},
        }, NOW)
        views = row["insights"]
        self.assertNotIn("24h", views["x"])
        self.assertEqual(views["x"]["latest"]["metric"], "impressions")
        self.assertEqual(views["youtube"]["24h"]["metric"], "play_count")
        self.assertEqual(views["youtube"]["24h"]["count"], 0)
        self.assertNotIn("24h", views["facebook"])
        self.assertNotIn("tiktok", views)
        insights.record(row, {"youtube": {"as_of": None, "views": 999}}, NOW)
        self.assertEqual(views["youtube"]["latest"]["count"], 0)

    def test_fallback_reach_does_not_mask_views_or_enter_view_samples(self):
        row = post()
        add(row, 24, "facebook", reach=24)
        self.assertNotIn("24h", row["insights"]["facebook"])
        add(row, 25, "facebook", video_views=6, reach=180, comments=0)
        snap = row["insights"]["facebook"]["24h"]
        self.assertEqual((snap["metric"], snap["count"], snap["comments"]), ("video_views", 6, 0))
        self.assertNotIn("shares", snap)
        self.assertEqual(insights.counter("x", {"reach": 45}), ("reach", 45))
        for invalid in (None, True, -1, float("nan"), float("inf"), 0.75, "unknown"):
            self.assertIsNone(insights.counter("youtube", {"views": invalid}))

    def test_retention_and_completion_are_percentages(self):
        row = post()
        add(row, 25, views=140, shares=1, retention=[{"second": "3", "percentage": .53}],
            full_video_watched_rate=.16, avg_watch_seconds=4.5)
        snap = row["insights"]["tiktok"]["24h"]
        self.assertEqual((snap["hold_3s_pct"], snap["completion_pct"]), (53, 16))
        self.assertEqual(snap["avg_watch_seconds"], 4.5)
        add(row, 73, views=146, retention=[None, {"second": 3, "percentage": 4}],
            completion_rate=0.75, full_video_watched_rate=.26)
        late = row["insights"]["tiktok"]["72h"]
        self.assertEqual(late["completion_pct"], 0.75)
        self.assertNotIn("hold_3s_pct", late)

    def test_invalid_time_or_counter_cannot_supply_feedback(self):
        row = post()
        add(row, 24, views=0, completion_rate=0, retention=[{"second": 3, "percentage": 0}])
        self.assertNotIn("completion_pct", row["insights"]["tiktok"]["24h"])
        for bad_time in (None, "", "2026-05-15T20:00:00", "2027-05-15T20:00:00Z"):
            insights.record(row, {"tiktok": {"as_of": bad_time, "views": 10}}, NOW)
        self.assertEqual(row["insights"]["tiktok"]["latest"]["count"], 0)


class SeedTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "seed.json"
        self.row = post()
        self.row["id"] = "c1234"
        slot = self.row["scheduled_for"]
        self.after = lambda h: (dt.datetime.fromisoformat(slot) + dt.timedelta(hours=h)).isoformat()
        self.platforms = {
            "tiktok": [{"as_of": self.after(24), "views": 180, "completion_rate": 12.34},
                       {"as_of": self.after(74), "views": 300, "completion_rate": 14.56}],
            "x": [{"as_of": self.after(29), "impressions": 12}],
        }
        self.seed = {"version": 1, "clips": {"c1234": {"scheduled_for": slot, "platforms": self.platforms}}}

    def install(self):
        self.path.write_text(json.dumps(self.seed))
        return insights.apply_seed([self.row], self.path)

    def test_idempotent_backfill_preserves_latest_and_existing_window(self):
        add(self.row, 26, views=202, completion_rate=33)
        self.assertEqual(self.install(), 2)
        self.assertEqual(self.install(), 0)
        tt = self.row["insights"]["tiktok"]
        self.assertEqual(tt["latest"]["count"], 202)
        self.assertEqual(tt["24h"]["count"], 202)
        self.assertEqual(tt["72h"]["completion_pct"], 14.56)
        x = self.row["insights"]["x"]
        self.assertEqual(set(x), {"24h"})
        self.assertEqual(x["24h"]["metric"], "impressions")
        self.assertNotIn("views", self.row)

    def test_rejects_other_id_slot_status_duplicate_or_unreadable_file(self):
        self.assertEqual(insights.apply_seed([self.row], self.path), 0)
        for invalid in ("{", "[]", '{"version": 2, "clips": {}}'):
            self.path.write_text(invalid)
            self.assertEqual(insights.apply_seed([self.row], self.path), 0)
        for mutation in (dict(id="c1235"), dict(scheduled_for=self.after(1)), dict(status="ready")):
            candidate = {**self.row, **mutation}
            self.path.write_text(json.dumps(self.seed))
            self.assertEqual(insights.apply_seed([candidate], self.path), 0)
            self.assertNotIn("insights", candidate)
        self.assertEqual(insights.apply_seed([self.row, self.row.copy()], self.path), 0)
        self.assertNotIn("insights", self.row)

    def test_only_measured_units_and_windows(self):
        self.platforms.update({
            "facebook": [{"as_of": self.after(25), "impressions": 99}],
            "youtube": [{"as_of": self.after(48), "views": 11}, {"as_of": self.after(96), "views": 33}],
            "x": [{"as_of": self.after(29), "views": 999}],
            "instagram": [{"as_of": self.after(25), "views": False}],
            "unknown": [{"as_of": self.after(25), "views": 7}],
        })
        self.assertEqual(self.install(), 2)
        self.assertEqual(set(self.row["insights"]), {"tiktok"})

    def test_seed_only_accepts_measured_engagement_and_exact_second_three(self):
        self.platforms["tiktok"][0].update(
            retention=[{"second": 3, "percentage": .41}], shares=2, new_followers=1)
        self.platforms["tiktok"][1].update(retention=[{"second": 2, "percentage": .51}])
        self.platforms["youtube"] = [
            {"as_of": self.after(30), "views": 125, "engaged_views": 56, "subscribers_gained": 2},
            {"as_of": self.after(75), "views": 0, "success": False}]
        self.platforms["facebook"] = [{"as_of": self.after(28), "views": 3, "unexpected": "name"}]
        self.install()
        tt = self.row["insights"]["tiktok"]
        yt = self.row["insights"]["youtube"]
        self.assertEqual(tt["24h"]["hold_3s_pct"], 41)
        self.assertEqual(tt["24h"]["new_followers"], 1)
        self.assertEqual(tt["24h"]["shares"], 2)
        self.assertNotIn("hold_3s_pct", tt.get("72h", {}))
        self.assertEqual(yt["24h"]["engaged_views"], 56)
        self.assertNotIn("72h", yt)
        self.assertNotIn("facebook", self.row["insights"])


class FeedbackTests(unittest.TestCase):
    def test_digest_flags_counter_reset_without_inventing_a_count(self):
        row = post()
        add(row, 24, "youtube", views=90)
        add(row, 73, "youtube", views=0)
        self.assertIn("positive to zero 1/1", insights.digest([row], NOW))
        self.assertEqual(row["insights"]["youtube"]["72h"]["count"], 0)

    def test_setup_uses_delivered_opening_and_available_samples(self):
        first = post(days=6, setup_actual="objective")
        second = post(days=7, setup_actual="objective")
        third = post(days=8, setup_actual="quote")
        add(first, 26, views=200, retention=[{"second": 3, "percentage": .57}], completion_rate=14)
        add(second, 72, views=100, completion_rate=11)
        add(third, 24, views=175, completion_rate=0)
        digest = insights.digest([first, second, third, post(days=9)], NOW)
        self.assertIn("objective 1/2  3s 57% (n=1)  finished 14% (n=1)", digest)
        self.assertIn("quote 1/1  finished 0% (n=1)", digest)

    def test_youtube_slot_test_separates_missing_engaged_counts_from_zero(self):
        best = post(days=5, slot_policy="standalone")
        other = post(days=6, slot_policy="standalone")
        alternate = post(days=7, slot_policy="rotation")
        waiting = post(days=1, slot_policy="rotation")
        add(best, 24, "youtube", views=55, engaged_views=19)
        add(other, 26, "youtube", views=25)
        add(alternate, 28, "youtube", views=10, engaged_views=0)
        add(waiting, 25, "youtube", views=1000, engaged_views=500)
        add(other, 74, "youtube", views=101, engaged_views=21)
        digest = insights.digest([best, other, alternate, waiting], NOW)
        self.assertIn("standalone  views 40 (n=2)  engaged 19 (n=1)", digest)
        self.assertIn("rotation  views 10 (n=1)  engaged 0 (n=1)", digest)

    def test_digest_shows_coverage_and_delivered_treatment(self):
        moved = post(opening_test="move", opening_actual="keep")
        add(moved, 25, views=110, completion_rate=15, retention=[{"second": "3", "percentage": .4}])
        add(moved, 73, "x", impressions=24)
        original = post(days=4, opening_test="keep", urls={"tiktok": "example"})
        too_new = post(days=1, opening_test="move", opening_actual="move")
        add(too_new, 24, views=1234)
        digest = insights.digest([moved, original, too_new], NOW)
        self.assertIn("tiktok views 1/2", digest)
        self.assertIn("x impressions 1/1", digest)
        self.assertIn("assigned move 1", digest)
        self.assertIn("actual move 0", digest)
        self.assertIn("40%", digest)
        self.assertNotIn("1234", digest)

    def test_bounded_bonus_needs_repeated_comparable_evidence(self):
        history = []
        for slot in (18, 22):
            for day in range(4, 12):
                source, rate = ("chat", 8) if day % 2 else ("chat + viewer clip", 30)
                row = post(day, source, slot)
                add(row, 28, views=300, completion_rate=rate)
                history.append(row)
        self.assertEqual(insights.source_bonuses(history, NOW), {"chat + viewer clip": .1})
        self.assertEqual(insights.source_bonuses(history[:8], NOW), {})
        for row in history:
            if row["found_by"] == "chat":
                row["seconds"] = 30
        self.assertEqual(insights.source_bonuses(history, NOW), {})

    def test_no_feedback_for_old_or_unsettled_or_duplicate_posts(self):
        history = []
        for day in range(4, 12):
            for slot in (18, 22):
                row = post(day, "chat" if day % 2 else "viewer clip", slot)
                add(row, 28, views=100, completion_rate=18 if day % 2 else 8)
                history.append(row)
        self.assertEqual(insights.source_bonuses(history, NOW + dt.timedelta(days=31)), {})
        self.assertEqual(insights.source_bonuses(history[:4] * 10, NOW), {})
        for row in history:
            row["status"] = "scheduled"
        self.assertEqual(insights.source_bonuses(history, NOW), {})


if __name__ == "__main__":
    unittest.main()
