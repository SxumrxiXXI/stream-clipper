"""Offline delivery regression cases. No client or application config is loaded."""
import unittest
from copy import deepcopy

from deploy.merge_queue import merge
from src.publish import delivery


def scheduled():
    return dict(id="c0100", status="scheduled", request_id="stub",
                scheduled_for="2026-01-01T01:00:00+00:00", platforms=["facebook", "youtube"])


def report(*rows, status="completed", **fields):
    return dict(status=status, results=list(rows), **fields)


FB = dict(platform="facebook", success=True, post_url="https://example.org/face")
YT = dict(platform="youtube", success=True, url="https://example.org/yt")
QUOTA = dict(platform="youtube", success=False, error_code="quota", error_message="At quota")


class TestDelivery(unittest.TestCase):
    def test_tiktok_inbox_and_skips_never_count_as_delivery(self):
        for fields in (dict(fallback_to_inbox=True), dict(status="draft"),
                       dict(platform_post_id="v_inbox_file_100"),
                       dict(post_url="Video sent to Inbox (No Public URL)"),
                       dict(skipped=True), dict(status="skipped")):
            job = dict(scheduled(), platforms=["facebook", "tiktok"])
            state, rows = delivery.reconcile(
                job, report(FB, dict(platform="tiktok", success=True, **fields)), 7)
            self.assertEqual(state, "partial")
            self.assertFalse(rows["tiktok"]["ok"])
            self.assertTrue(delivery.is_non_public(rows["tiktok"]))
            self.assertEqual(job["urls"], {"facebook": FB["post_url"]})
            self.assertFalse(delivery.needs_check(job))
        job = dict(scheduled(), platforms=["tiktok"])
        state, rows = delivery.reconcile(job, report(
            dict(platform="tiktok", success=True), fallback_to_inbox=True), 7)
        self.assertEqual(state, "failed")
        self.assertEqual(rows["tiktok"]["state"], "inbox")
        self.assertFalse(delivery.has_success(job))

    def test_queued_acceptance_is_not_a_success_that_masks_failure(self):
        for fields in (dict(message="Queued"), dict(status="processing"), dict(status="retryable")):
            job = scheduled()
            state, rows = delivery.reconcile(job, report(FB, dict(YT, **fields)), 7)
            self.assertEqual(state, "wait")
            self.assertFalse(rows["youtube"]["ok"])
            self.assertNotIn("youtube", job["urls"])
            self.assertTrue(delivery.needs_check(job))
            state, rows = delivery.reconcile(job, report(QUOTA), 12)
            self.assertEqual(state, "partial")
            self.assertTrue(rows["facebook"]["ok"])

    def test_tiktok_waits_for_moderation_without_reposting(self):
        job = dict(scheduled(), platforms=["facebook", "tiktok"])
        video = dict(platform="tiktok", success=True, platform_post_id="v_pub_file_42", post_url=None)
        state, rows = delivery.reconcile(job, report(FB, video), 100)
        self.assertEqual(state, "late")
        self.assertEqual(rows["tiktok"]["state"], "pending")
        self.assertTrue(delivery.needs_check(job))
        self.assertTrue(delivery.has_success(job))
        state, rows = delivery.reconcile(job, report(dict(video, platform_post_id="1234567890")), 162)
        self.assertEqual(state, "ok")
        self.assertFalse(delivery.needs_check(job))

    def test_only_a_public_same_platform_retry_can_restore_a_failure(self):
        retry = dict(success=True, request_id="retry-18", post_url="https://example.org/recovered")
        for replacement, outcome in ((retry, "ok"), (dict(retry, platform="x"), "partial"),
                                     (dict(retry, skipped=True), "partial"),
                                     (dict(retry, post_url="draft"), "partial")):
            job = scheduled()
            state, rows = delivery.reconcile(job, report(FB, dict(QUOTA, retried_in=replacement)), 30)
            self.assertEqual(state, outcome)
            self.assertEqual("youtube" in job["urls"], outcome == "ok")

    def test_scheduled_job_and_receipt_are_distinct_from_render_id(self):
        job = dict(scheduled(), response={"job_id": "stub"}, job_id="renderer")
        for receipt in (dict(job_id="renderer"), dict(request_id="foreign"),
                        dict(job_id="stub", request_id="../unsafe")):
            state, _ = delivery.reconcile(job, report(FB, YT, **receipt), 8)
            self.assertEqual(state, "wait")
            self.assertNotIn("analytics_request_id", job)
            self.assertFalse(delivery.has_success(job))
        state, _ = delivery.reconcile(job, report(FB, YT, job_id="stub", request_id="actual-id"), 10)
        self.assertEqual(state, "ok")
        self.assertEqual(job["request_id"], "stub")
        self.assertEqual(job["analytics_request_id"], "actual-id")

    def test_incomplete_then_retryable_then_success(self):
        job = scheduled()
        self.assertTrue(delivery.needs_check(job))
        state, rows = delivery.reconcile(job, report(FB, status="processing"), 8)
        self.assertEqual((state, job["status"]), ("wait", "posted"))
        self.assertTrue(delivery.has_success(job))
        self.assertEqual(job["urls"]["facebook"], FB["post_url"])
        self.assertEqual(rows["facebook"]["state"], "posted")
        self.assertEqual(rows["youtube"]["state"], "pending")
        self.assertTrue(delivery.needs_check(job))
        # A retryable job can report every attempt complete. The pending
        # destination must not be considered a permanent failure or reuploaded.
        state, rows = delivery.reconcile(
            job, report(QUOTA, status="retryable", total=2, completed=2), 95)
        self.assertEqual((state, job["status"]), ("late", "posted"))
        self.assertTrue(delivery.needs_check(job))
        self.assertEqual(rows["youtube"]["error_code"], "quota")
        self.assertEqual(rows["youtube"]["state"], "retryable")
        self.assertEqual(rows["youtube"]["error"], "At quota")
        self.assertTrue(rows["facebook"]["ok"])
        state, rows = delivery.reconcile(job, report(YT), 240)
        self.assertEqual((state, job["status"]), ("ok", "posted"))
        self.assertEqual(rows["youtube"]["error"], "")
        self.assertEqual(rows["youtube"]["last_error_code"], "quota")
        self.assertEqual(rows["facebook"]["confirmed_at"], "2026-01-01T01:08:00+00:00")
        self.assertFalse(delivery.needs_check(job))
        self.assertEqual(job["urls"], {"facebook": FB["post_url"], "youtube": YT["url"]})

    def test_legacy_result_protected_even_if_missing_next_time(self):
        job = scheduled()
        job.pop("platforms")
        job.update(checked="late", results={"facebook": dict(ok=True, url=FB["post_url"], error="")})
        self.assertTrue(delivery.has_success(job))
        state, rows = delivery.reconcile(job, report(QUOTA), 130)
        self.assertEqual(state, "partial")
        self.assertFalse(delivery.needs_check(job))
        self.assertEqual(job["status"], "posted")
        self.assertEqual(rows["facebook"]["url"], FB["post_url"])

    def test_duplicate_or_stale_failure_never_downgrades_success(self):
        for ordered in [(FB, dict(platform="facebook", success=False)),
                        (dict(platform="facebook", success=False), FB)]:
            job = scheduled()
            state, rows = delivery.reconcile(job, report(*ordered, QUOTA), 20)
            self.assertEqual(state, "partial")
            self.assertTrue(rows["facebook"]["ok"])
            self.assertFalse(rows["youtube"]["ok"])
            self.assertFalse(delivery.needs_check(job))

    def test_omitted_destinations_and_malformed_payloads(self):
        for res in [None, [], {}, {"results": "bad"}, report(FB), report(FB, FB),
                    report(FB, YT, request_id="different"), report(FB, dict(YT,success="false")),
                    report(None, FB, dict(YT,platform="other"), total="bad"),
                    report(FB, YT, total=3), report(FB, YT, status="processing")]:
            with self.subTest(res=res):
                job = scheduled()
                state, _ = delivery.reconcile(job, res, 96)
                self.assertEqual(state, "late")
                self.assertTrue(delivery.needs_check(job))
                self.assertNotEqual(job["status"], "failed")
                self.assertNotIn("other", job.get("results", {}))

    def test_total_failure_and_counter_fallback(self):
        job = scheduled()
        failure = report(dict(platform="facebook",success=False,error="Denied"), QUOTA,
                         status="", completed="2", total="2")
        state, rows = delivery.reconcile(job, failure, 7)
        self.assertEqual((state, job["status"]), ("failed", "failed"))
        self.assertIn("At quota", job["error"])
        self.assertFalse(delivery.needs_check(job))
        self.assertFalse(delivery.has_success(job))

    def test_no_duplicate_poll_on_settled_or_non_queued_rows(self):
        for values in [dict(status="posted", checked="partial"), dict(status="posted", checked="ok"),
                       dict(status="failed"), dict(status="skipped"), dict(status="ready"),
                       dict(request_id=None), dict(scheduled_for=None)]:
            self.assertFalse(delivery.needs_check({**scheduled(), **values}))

    def test_unknown_destination_count_survives_sparse_polls(self):
        job = scheduled()
        job.pop("platforms")
        delivery.reconcile(job, report(FB, status="processing", total=3), 6)
        state, _ = delivery.reconcile(job, report(YT), 101)
        self.assertEqual(state, "late")
        self.assertTrue(delivery.needs_check(job))

    def test_missing_url_can_be_filled(self):
        job = scheduled()
        delivery.reconcile(job, report(dict(platform="facebook",success=True),status="processing"), 8)
        delivery.reconcile(job, report(FB, YT), 12)
        self.assertEqual(job["urls"]["facebook"], FB["post_url"])

    def test_matching_named_results_and_provider_time(self):
        job = scheduled()
        published = "2026-01-01T01:01:00Z"
        state, rows = delivery.reconcile(job, dict(request_id="stub", status="completed", results={
            "facebook": dict(FB, published_at=published), "youtube": QUOTA}), 8)
        self.assertEqual(state, "partial")
        self.assertEqual(rows["facebook"]["published_at"], published)
        self.assertEqual(rows["youtube"]["state"], "failed")

    def test_replacement_response_cannot_claim_job(self):
        job = scheduled()
        delivery.reconcile(job, report(FB, YT, request_id="other"), 8)
        self.assertEqual(job["status"], "scheduled")
        self.assertFalse(delivery.has_success(job))
        delivery.reconcile(job, report(dict(FB, request_id="other"), dict(YT, job_id="other")), 9)
        self.assertFalse(delivery.has_success(job))

    def test_retryable_row_beats_misleading_completed_count(self):
        job = scheduled()
        state, rows = delivery.reconcile(
            job, report(FB, dict(QUOTA, status="retryable"), total=2, completed=2), 120)
        self.assertEqual(state, "late")
        self.assertEqual(rows["youtube"]["state"], "retryable")
        self.assertTrue(delivery.needs_check(job))


class TestDeliveryMerge(unittest.TestCase):
    def test_terminal_success_beats_stale_partial_result(self):
        base = scheduled()
        old, new = deepcopy(base), deepcopy(base)
        delivery.reconcile(old, report(FB, QUOTA, status="processing"), 91)
        delivery.reconcile(new, report(FB, YT), 140)
        old["views"] = {"facebook": 22}
        for a, b in [(new, old), (old, new)]:
            item, = merge([base], [a], [b])
            self.assertEqual((item["status"], item["checked"]), ("posted", "ok"))
            self.assertEqual(item["views"]["facebook"], 22)
            self.assertEqual(item["urls"]["youtube"], YT["url"])
            self.assertTrue(all(row["ok"] for row in item["results"].values()))

    def test_complementary_results_do_not_get_lost(self):
        base = scheduled()
        a, b = deepcopy(base), deepcopy(base)
        delivery.reconcile(a, report(FB, status="processing"), 8)
        delivery.reconcile(b, report(YT, status="processing"), 9)
        item, = merge([base], [a], [b])
        self.assertEqual(set(item["urls"]), {"facebook", "youtube"})
        self.assertEqual(item["status"], "posted")
        self.assertTrue(delivery.needs_check(item))

    def test_no_cross_job_union(self):
        base = scheduled()
        a, b = deepcopy(base), deepcopy(base)
        b["request_id"] = "replacement"
        delivery.reconcile(a, report(FB, status="processing"), 8)
        delivery.reconcile(b, report(YT, status="processing"), 9)
        item, = merge([base], [a], [b])
        self.assertEqual(item["request_id"], "replacement")
        self.assertEqual(set(item["urls"]), {"youtube"})

    def test_changed_request_wins_when_both_sides_still_scheduled(self):
        base = scheduled()
        a, b = deepcopy(base), deepcopy(base)
        a.update(request_id="updated", scheduled_for="2026-01-02T01:00:00+00:00")
        b["checked"] = "wait"
        b["note"] = "unrelated edit"
        for one, two in [(a, b), (b, a)]:
            item, = merge([base], [one], [two])
            self.assertEqual(item["request_id"], "updated")
            self.assertNotIn("checked", item)
            self.assertEqual(item["note"], b["note"])

    def test_stale_pending_row_does_not_mask_quota_details(self):
        base = scheduled()
        a, b = deepcopy(base), deepcopy(base)
        delivery.reconcile(a, report(FB, QUOTA, status="retryable"), 180)
        delivery.reconcile(b, report(FB, status="processing"), 8)
        for one, two in [(a, b), (b, a)]:
            item, = merge([base], [one], [two])
            self.assertEqual(item["checked"], "late")
            self.assertEqual(item["results"]["youtube"]["error"], "At quota")
            self.assertEqual(item["results"]["youtube"]["state"], "retryable")
            self.assertEqual(item["results"]["facebook"]["confirmed_at"], "2026-01-01T01:08:00+00:00")

    def test_analytics_keeps_first_reading_in_each_window_and_freshest_latest(self):
        base = scheduled()
        def snapshot(age, value):
            return {"age_hours": age, "count": value, "metric": "views",
                    "as_of": "2026-01-01T01:00:00+00:00" if age == 0 else None}
        a, b = deepcopy(base), deepcopy(base)
        a.update(status="posted", views={"facebook": 8}, metrics={"facebook": {"likes": 1}},
                 insights={"facebook": {"24h": snapshot(25, 5), "latest": snapshot(60, 8)}})
        b.update(status="posted", views={"facebook": 15, "youtube": 9},
                 metrics={"facebook": {"likes": 2}, "youtube": {"likes": 4}},
                 insights={"facebook": {"24h": snapshot(28, 7), "72h": snapshot(75, 14),
                                         "latest": snapshot(80, 15)},
                           "youtube": {"latest": snapshot(76, 9)}})
        for one, two in [(a, b), (b, a)]:
            item, = merge([base], [one], [two])
            self.assertEqual(item["insights"]["facebook"]["24h"]["count"], 5)
            self.assertEqual(item["insights"]["facebook"]["72h"]["count"], 14)
            self.assertEqual(item["insights"]["facebook"]["latest"]["count"], 15)
            self.assertEqual(item["insights"]["youtube"]["latest"]["count"], 9)
            self.assertEqual(item["views"], {"facebook": 15, "youtube": 9})
            self.assertEqual(item["metrics"]["facebook"]["likes"], 2)

    def test_analytics_timestamp_when_available(self):
        base = scheduled()
        a, b = deepcopy(base), deepcopy(base)
        older, newer = {"as_of": "2026-01-01T11:01:00+00:00"}, {"as_of": "2026-01-01T12:01:00+00:00"}
        a.update(insights={"facebook": {"latest": older, "24h": older}})
        b.update(insights={"facebook": {"latest": newer, "24h": newer}})
        for one, two in [(a,b), (b,a)]:
            item, = merge([base], [one], [two])
            self.assertEqual(item["insights"]["facebook"], {"latest": newer, "24h": older})
