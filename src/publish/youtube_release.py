"""Stage the daily Short privately, independently of the other scheduled posts."""
from __future__ import annotations

import datetime as dt
import os
import time
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

if __package__:
    from . import delivery
else:
    import delivery

API = "https://api.upload-post.com/api"
VIDEO = re.compile(r"[a-zA-Z0-9_-]{11}")
# The provider keeps this sentence in post_url, even after the Short is public.
SCHEDULED_URL = re.compile(r"Scheduled on YouTube for [0-9TZ:.+-]+ \(private until then\): (https://\S+)")
UNKNOWN = "Upload-Post has no record of this upload"
NO_RECORD = "No upload request found with this ID"  # Its exact answer.
RETRY_WAIT = 30  # Seconds before each of the two receipt checks that allow a retry.


def prepare(cfg: dict, item: dict, args: dict) -> dict | None:
    """Opt in only for the regular, once-daily slot, after normal content checks."""
    settings = cfg.get("youtube_early")
    if not settings or item.get("live") or "youtube" not in args["platforms"]:
        return None
    slot = dt.datetime.fromisoformat(item["scheduled_for"])
    local = slot.astimezone(ZoneInfo("Africa/Cairo"))
    profile = args["user"]
    if (slot.tzinfo is None or cfg["timezone"] != "Africa/Cairo"
            or cfg.get("once_a_day", {}).get("youtube") != "03:00"
            or local.time() != dt.time(3) or len(set(args["platforms"])) < 2
            or not isinstance(settings, dict) or profile != settings.get("profile")
            or not re.fullmatch(r"[a-zA-Z0-9_-]+", profile)
            or not re.fullmatch(r"UC[a-zA-Z0-9_-]{22}", str(settings.get("channel_id", "")))
            or not re.fullmatch(r"[a-zA-Z0-9_.-]+", str(settings.get("handle") or ""))):
        # Bad YouTube settings must not redirect the Short or block the other destinations.
        return dict(profile=profile, publish_at=args["scheduled_date"], submission="invalid_settings")
    return dict(profile=profile, channel_id=settings["channel_id"], handle=settings["handle"],
                request_id=f"{profile}-{local.date()}-youtube", publish_at=args["scheduled_date"],
                submission="unconfirmed")


def _verify(api, release: dict) -> str:
    """Only retry transient read errors. Never retry an upload or a rate limit."""
    profile = release["profile"]
    for attempt in range(2):
        try:
            info = api.session.get(f"{API}/uploadposts/users/{profile}", timeout=12, allow_redirects=False)
            if info.status_code == 200:
                data = info.json()
                account = data["profile"]["social_accounts"]["youtube"]
                if (data.get("success") is not True or data["profile"]["username"] != profile
                        or account.get("username") != release["channel_id"]
                        or any(account.get(k) for k in ("expired", "reauth_required", "is_disconnected"))
                        or (account.get("handle") and account["handle"].lstrip("@").lower() != release["handle"].lower())):
                    return "channel_unverified"
                return "verified"
            if info.status_code not in (500, 502, 503, 504):
                break
        except OSError:
            pass
        except (KeyError, TypeError, AttributeError, ValueError):
            return "channel_unverified"
        if not attempt:
            time.sleep(2)
    return "preflight_unavailable"


def stage(api, release: dict, args: dict, video: str) -> str:
    """One authenticated upload, with a stable per-profile, per-day idempotency key.

    One retry with the same key, only if the provider says it never had the first.

    The SDK does not forward client request IDs. Use its authenticated session
    on the same official endpoint, without changing the session's headers.
    """
    if os.environ.get("CLIP_DRY_RUN"):
        raise ValueError("cannot stage a Short during rehearsal")
    if release["submission"] == "invalid_settings":
        return "invalid_settings"
    profile, ref = release["profile"], release["request_id"]
    state = _verify(api, release)
    if state != "verified":
        return state
    if dt.datetime.fromisoformat(release["publish_at"]) <= dt.datetime.now(dt.timezone.utc):
        return "elapsed"
    fields = {"user": profile, "platform[]": "youtube", "title": args["youtube_title"],
              "youtube_title": args["youtube_title"], "youtube_description": args["youtube_description"],
              "tags[]": args["tags"], "selfDeclaredMadeForKids": "false", "privacyStatus": "private",
              "youtube_publish_at": release["publish_at"], "request_id": ref, "external_id": ref,
              "async_upload": "true"}
    state, status = _upload(api, release, fields, video)
    # Any answered request may have been accepted, so only a lost connection or
    # a gateway error qualifies. Never retry a refusal or a rate limit.
    if state == "submitted" or status not in (None, 500, 502, 503, 504) or not _never_received(api, release):
        return state
    if dt.datetime.fromisoformat(release["publish_at"]) <= dt.datetime.now(dt.timezone.utc):
        return state
    release["first_error"] = release.pop("submission_error")
    return _upload(api, release, fields, video)[0]


def _never_received(api, release: dict) -> bool:
    """Two spaced answers must both say there is no such upload. Silence is not a no."""
    for _ in range(2):
        time.sleep(RETRY_WAIT)
        if not _read_youtube(api, release, release["profile"])[1]:
            return False
    return True


def _upload(api, release: dict, fields: dict, video: str) -> tuple[str, int | None]:
    """Send the file once. Return the outcome and the HTTP status, if any arrived."""
    ref, status = release["request_id"], None
    try:
        with Path(video).open("rb") as stream:
            response = api.session.post(f"{API}/upload", data=fields,
                                        files={"video": (ref + ".mp4", stream, "video/mp4")},
                                        headers={"Idempotency-Key": ref}, timeout=(10, 65), allow_redirects=False)
        status = response.status_code
        release["submission_error"] = f"HTTP {status}"
        reply = response.json()
        if reply.get("success") is True:
            status = 200  # Any claim of success rules out a second upload.
        reason = reply.get("message") or reply.get("error")
        if isinstance(reason, str):
            release["submission_error"] += f": {reason[:160]}"
        result = reply.get("results", {})
        rows = list(result.values() if isinstance(result, dict) else result)
        for r in rows:
            detail = r.get("error_message") or r.get("error") or r.get("skip_reason")
            if isinstance(detail, str):
                release["submission_error"] += f", YouTube: {detail[:160]}"
        if reply.get("request_id") != ref:
            release["submission_error"] += ", reply did not match our reference"
        if (response.status_code in (200, 201, 202) and reply.get("success") is True
                and reply.get("request_id") == ref and not reply.get("skipped")
                and reply.get("status") not in ("failed", "retryable", "skipped")
                and all(r.get("success") is not False and not r.get("skipped")
                        and r.get("status") not in ("failed", "retryable", "skipped") for r in rows)):
            release.pop("submission_error")
            return "submitted", status
    except Exception as e:
        status = status or getattr(getattr(e, "response", None), "status_code", None)
        # Keep the class only. A connection error's text can hold request details.
        seen = release.get("submission_error")
        release["submission_error"] = f"{seen}, {type(e).__name__}" if seen else type(e).__name__
        # A lost reply can still mean a successful upload. Poll the original reference.
    return "unconfirmed", status


def video_id(url: str) -> str:
    note = SCHEDULED_URL.fullmatch(url) if isinstance(url, str) else None
    parts = urlsplit(delivery.public_url(note[1] if note else url))
    path = parts.path.strip("/").split("/")
    value = ""
    if parts.hostname == "youtu.be" and len(path) == 1:
        value = path[0]
    elif parts.hostname in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        if path == ["watch"]:
            value = parse_qs(parts.query).get("v", [""])[0]
        elif len(path) == 2 and path[0] == "shorts":
            value = path[1]
    return value if VIDEO.fullmatch(value) else ""


def visible(release: dict, native: str) -> bool:
    """A private upload can have a watch URL for hours. Check anonymously after the slot."""
    import requests  # Keep rehearsal imports completely offline.
    try:
        response = requests.get("https://www.youtube.com/oembed",
                                params={"url": f"https://www.youtube.com/watch?v={native}", "format": "json"},
                                allow_redirects=False, timeout=8)
        if response.status_code != 200:
            return False
        data = response.json()
        author = str(data.get("author_url", "")).rstrip("/")
        return (data.get("type") == "video" and data.get("provider_name") == "YouTube"
                and (author.lower() == f"https://www.youtube.com/@{release['handle']}".lower()
                     or author == f"https://www.youtube.com/channel/{release['channel_id']}"))
    except Exception:
        return False


def _read(api, item, profile):
    try:
        res = (api.get_job_status if delivery.job_only(item) else api.get_status)(item["request_id"])
        if (isinstance(res, dict) and res.get("profile_username", profile) == profile
                and delivery.matches_receipt(item, res)):
            return res
    except Exception:
        pass
    return {}


def _read_youtube(api, job, profile) -> tuple[dict, bool]:
    """Return the receipt, and whether the provider says it never had the upload.

    Every row carries the provider's own job_id, which we never store. Our
    request_id is the identity here, so drop job_id only where that one matches.
    """
    ref = job["request_id"]
    try:
        res = api.get_status(ref)
    except Exception as e:
        return {}, str(e).strip().rstrip(".").endswith(NO_RECORD)

    def own(part):
        if isinstance(part, dict) and part.get("request_id") == ref:
            return {k: v for k, v in part.items() if k != "job_id"}
        return part

    res = own(res)
    if (not isinstance(res, dict) or res.get("profile_username", profile) != profile
            or not delivery.matches_receipt(job, res)):
        return {}, False
    rows = res.get("results")
    if isinstance(rows, list):
        res = {**res, "results": [own(r) for r in rows]}
    elif isinstance(rows, dict):
        res = {**res, "results": {p: own(r) for p, r in rows.items()}}
    return res, False


def _youtube(api, release, slot, previous, late):
    """Check the YouTube receipt in isolation. Never resubmit a quota retry."""
    if previous.get("ok"):
        return "ok", previous
    if release["submission"] in ("invalid_settings", "channel_unverified", "preflight_unavailable", "elapsed"):
        return "failed", dict(ok=False, state="failed", url="", error=release["submission"])
    job = dict(request_id=release["request_id"], scheduled_for=slot, platforms=["youtube"],
               results={"youtube": previous} if previous else {})
    reply, unknown = _read_youtube(api, job, release["profile"])
    if unknown and not release.get("candidate_id") and previous.get("state", "pending") == "pending":
        # Allow a day for a slow receipt, then stop asking. Nothing is sent again.
        done = late > 24 * 60
        return ("failed" if done else "wait"), dict(ok=False, state="failed" if done else "pending",
                                                    url="", error=UNKNOWN)
    if reply.get("external_id", release["request_id"]) != release["request_id"]:
        reply = {}
    result = reply.get("results")
    if isinstance(result, dict):
        result = [result["youtube"]] if "youtube" in result else []
    if not isinstance(result, list):
        result = []
    rows = [r for r in result if isinstance(r, dict) and r.get("platform", "youtube") == "youtube"]
    row = rows[0] if len(rows) == 1 else {}
    if (row.get("profile_username", release["profile"]) != release["profile"]
            or row.get("external_id", release["request_id"]) != release["request_id"]):
        row = {}
    state, outcomes = delivery.reconcile(job, {**reply, "results": {"youtube": row}}, late)
    outcome = outcomes["youtube"]
    pending = dict(ok=False, state="pending", url="", error="YouTube visibility not confirmed")
    if outcome["ok"]:
        actual = row if row.get("success") else row.get("retried_in") or {}
        native = actual.get("platform_post_id") or video_id(outcome["url"])
        for part in (reply, row, actual):
            if (part.get("profile_username", release["profile"]) != release["profile"]
                    or any(str(part.get(k, "")).lower() in ("private", "scheduled", "unlisted", "draft")
                           for k in ("status", "privacyStatus", "privacy_status", "visibility"))):
                release.pop("candidate_id", None)
                return "wait", pending
        if (not isinstance(native, str) or not VIDEO.fullmatch(native)
                or (outcome["url"] and video_id(outcome["url"]) != native)
                or release.get("candidate_id", native) != native):
            return "wait", pending
        release["candidate_id"] = native
    elif reply or not release.get("candidate_id"):
        return state, outcome
    # An earlier receipt may have preceded the public release. The provider can
    # be temporarily offline while the previously confirmed video becomes visible.
    native = release["candidate_id"]
    if not visible(release, native):
        return "wait", pending
    release["video_id"] = release.pop("candidate_id")
    at = dt.datetime.fromisoformat(slot).astimezone(dt.timezone.utc) + dt.timedelta(minutes=late)
    outcome.update(ok=True, state="posted", url=f"https://www.youtube.com/watch?v={native}",
                   error="", confirmed_at=at.isoformat(timespec="seconds"))
    outcome.pop("published_at", None)  # May refer to the private transfer.
    return "ok", outcome


def check(api, item: dict, profile: str, late: float) -> tuple[str, dict]:
    """Combine independent results for one queue item and one notification."""
    release = item["youtube_release"]
    if (late < 0 or profile != release["profile"]
            or dt.datetime.fromisoformat(release["publish_at"]) != dt.datetime.fromisoformat(item["scheduled_for"])):
        item["checked"] = "late" if late > 90 else "wait"
        return item["checked"], item.get("results", {})
    others = [p for p in item["platforms"] if p != "youtube"]
    old = item.get("results", {})
    main = {**item, "platforms": others, "expected_platforms": others, "delivery_total": len(others),
            "checked": item.get("social_checked"), "status": "scheduled",
            "results": {p: old[p] for p in others if p in old},
            "urls": {p: url for p, url in item.get("urls", {}).items() if p in others}}
    reply = {} if main["checked"] in delivery.SETTLED else _read(api, main, profile)
    social, rows = delivery.reconcile(main, reply, late)
    if main.get("analytics_request_id"):
        item["analytics_request_id"] = main["analytics_request_id"]
    yt, rows["youtube"] = _youtube(api, release, item["scheduled_for"], old.get("youtube", {}), late)
    good = {p for p, r in rows.items() if r["ok"]}
    if good:
        item["status"] = "posted"
    if social not in delivery.SETTLED or yt not in delivery.SETTLED:
        state = "late" if late > 90 else "wait"
    elif good:
        state = "ok" if good == set(item["platforms"]) else "partial"
    else:
        state = item["status"] = "failed"
    item.update(results=rows, social_checked=social, checked=state, delivery_total=len(item["platforms"]),
                urls={p: rows[p]["url"] for p in good if rows[p].get("url")})
    return state, rows
