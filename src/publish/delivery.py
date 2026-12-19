"""Reconcile Upload-Post status observations. This module never sends a request."""
from __future__ import annotations

import datetime as dt
import re
from urllib.parse import urlsplit

PLATFORMS = ("tiktok", "instagram", "youtube", "x", "facebook")
SETTLED = ("ok", "partial", "failed")
FINISHED = ("completed", "finished", "failed", "error")
IN_FLIGHT = ("pending", "queued", "processing", "in_progress", "pending_approval", "approving")
UNFINISHED = ("pending", "retryable")


def has_success(item: dict) -> bool:
    """Also protect legacy scheduled jobs with a successful destination."""
    return (item.get("status") == "posted" or any((item.get("urls") or {}).values())
            or any(r.get("ok") for r in (item.get("results") or {}).values()))


def needs_check(item: dict) -> bool:
    return (item.get("status") in ("scheduled", "posted") and bool(item.get("request_id"))
            and bool(item.get("scheduled_for")) and item.get("checked") not in SETTLED)


def _count(n) -> int:
    try:
        return max(0, int(n))
    except (ValueError, TypeError, OverflowError):
        return 0


def _text(value, limit=200) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def public_url(value) -> str:
    """Exclude inbox notes and untrusted schemes from delivery evidence."""
    url = _text(value, 2048)
    if not url or any(c.isspace() or ord(c) < 32 for c in url):
        return ""
    try:
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.hostname and parts.username is None:
            return url
    except ValueError:
        pass
    return ""


def _blocked_state(row: dict) -> str:
    status = _text(row.get("status") or row.get("state")).lower()
    if (row.get("fallback_to_inbox") or status in ("draft", "inbox") or
            _text(row.get("post_mode")).upper() == "MEDIA_UPLOAD" or
            _text(row.get("platform_post_id")).startswith("v_inbox_file") or
            "sent to inbox" in _text(row.get("post_url") or row.get("url")).lower()):
        return "inbox"
    if row.get("skipped") or status == "skipped":
        return "skipped"
    if status == "retryable":
        return "retryable"
    if status in ("failed", "error", "withdrawn", "expired", "rejected"):
        return "failed"
    if status in IN_FLIGHT or _text(row.get("message")).lower() in IN_FLIGHT:
        return "pending"
    return ""


def is_non_public(row: dict) -> bool:
    """Upload acceptance alone does not mean publication."""
    return (not isinstance(row, dict) or row.get("ok", True) is not True or
            row.get("success", True) is not True or bool(_blocked_state(row)))


def job_only(item: dict) -> bool:
    receipt = item.get("response") or {}
    return bool(receipt.get("job_id") and not receipt.get("request_id")
                and receipt["job_id"] == item.get("request_id"))


def matches_receipt(item: dict, response: dict) -> bool:
    """OpenShorts' item.job_id is unrelated to the provider's response.job_id."""
    if not item.get("request_id"):
        return True
    receipt = item.get("response") or {}
    job = receipt.get("job_id")
    if response.get("job_id") is not None and response["job_id"] != (job or item["request_id"]):
        return False
    request = response.get("request_id")
    if request is None:
        return True
    if job_only(item) and not item.get("analytics_request_id") and response.get("job_id") == job:
        return isinstance(request, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,160}", request))
    return request == (item.get("analytics_request_id") or item["request_id"])


def _combine(old: dict, new: dict) -> dict:
    """A later failure, missing link or duplicate row cannot undo a success."""
    if old.get("ok") and not new.get("ok"):
        return old
    if (not new.get("ok") and new.get("state") == "pending"
            and (old.get("state") in ("failed", "retryable", "inbox", "skipped")
                 or (old.get("error") and not new.get("error")))):
        return old
    row = {**old, **new}
    row["url"] = (old.get("url") if old.get("ok") else None) or new.get("url") or ""
    if row["ok"]:
        row["state"] = "posted"
        row["error"] = ""
        if row.get("error_code"):
            row["last_error_code"] = row.pop("error_code")
        if old.get("confirmed_at") and row.get("confirmed_at"):
            row["confirmed_at"] = min(old["confirmed_at"], row["confirmed_at"])
    return row


def _expected(item: dict) -> set[str]:
    return set(item.get("expected_platforms") or item.get("platforms") or [])


def reconcile(item: dict, response: dict, minutes_late: float) -> tuple[str, dict]:
    """Update one local item. 'posted' enables analytics, 'checked' controls polling.

    An error or a retryable result during processing is not a terminal verdict.
    If there is no usable answer, retain existing evidence and check again.
    """
    if item.get("checked") in SETTLED:
        return item["checked"], item.get("results", {})

    res = response if isinstance(response, dict) else {}
    if not matches_receipt(item, res):
        res = {}
    elif job_only(item) and res.get("request_id") and res["request_id"] != item["request_id"]:
        item["analytics_request_id"] = res["request_id"]
    rows = dict(item.get("results") or {})
    expected = _expected(item)
    total = max(len(expected), _count(item.get("delivery_total")), _count(res.get("total")))
    if total:
        item["delivery_total"] = total
    status = _text(res.get("status")).lower()
    finished = status in FINISHED or (not status and total > 0 and _count(res.get("completed")) >= total)
    observations = res.get("results")
    if isinstance(observations, dict):
        observations = [dict(row, platform=p) for p, row in observations.items()
                        if isinstance(row, dict) and row.get("platform", p) == p]
    observed = set()
    for p in sorted(expected):
        rows.setdefault(p, dict(ok=False, state="pending", url="", error=""))
    for raw in observations if isinstance(observations, list) else []:
        if not isinstance(raw, dict) or not isinstance(raw.get("success"), bool):
            continue
        p = _text(raw.get("platform")).lower()
        if p not in PLATFORMS or (expected and p not in expected) or not matches_receipt(item, raw):
            continue
        observed.add(p)
        # A provider-owned retry may finish under a separate ID. Accept only
        # explicit public evidence tied to this destination, never send a retry.
        retry = raw.get("retried_in")
        if (not raw["success"] and isinstance(retry, dict) and retry.get("success") is True
                and retry.get("platform", p) == p and _text(retry.get("request_id"))
                and public_url(retry.get("post_url")) and not is_non_public(retry)):
            raw = retry
        url = public_url(raw.get("post_url") or raw.get("url"))
        state = _blocked_state(raw)
        if res.get("skipped"):
            state = "skipped"
        if p == "tiktok" and res.get("fallback_to_inbox"):
            state = "inbox"
        if raw["success"] and not state and not url:
            # TikTok's temporary publish ID can precede moderation by hours.
            # Keep polling the original receipt instead of assuming a live post.
            native = str(raw.get("platform_post_id") or "")
            if p == "tiktok" and not re.fullmatch(r"[0-9]+", native):
                state = "pending"
            elif not finished and not native and not raw.get("published_at") and not raw.get("status"):
                state = "pending"
        if not state and status in ("draft", "pending_approval", "approving", "pending", "queued"):
            state = "inbox" if status == "draft" else "pending"
        ok = raw["success"] and not state
        if not ok and not state:
            state = "retryable" if status == "retryable" else "failed" if finished else "pending"
        reason = _text(raw.get("error_message") or raw.get("error") or raw.get("message"))
        if state == "inbox":
            reason = "inbox or draft, no public post"
        elif state == "skipped":
            reason = _text(raw.get("skip_reason")) or "destination skipped"
        row = {"ok": ok, "url": url if ok else "", "state": state, "error": reason}
        if raw.get("error_code") is not None:
            row["error_code"] = str(raw["error_code"])[:100]
        if ok and item.get("scheduled_for"):
            slot = dt.datetime.fromisoformat(item["scheduled_for"])
            row["confirmed_at"] = (slot + dt.timedelta(minutes=minutes_late)).isoformat(timespec="seconds")
        if ok and _text(raw.get("published_at")):
            row["published_at"] = _text(raw["published_at"])
        rows[p] = _combine(rows.get(p, {}), row)
    for p, row in rows.items():
        if row.get("ok") and row.get("url"):
            item.setdefault("urls", {})[p] = row["url"]
        elif row.get("ok") and public_url(item.get("urls", {}).get(p)):
            rows[p] = {**row, "url": item["urls"][p]}

    # Never infer that an omitted destination failed or succeeded. A successful
    # destination may be absent from the last poll if it finished earlier.
    good = {p for p, row in rows.items() if row.get("ok")}
    known = good | observed
    complete = (finished and known and expected.union(rows) <= known and len(known) >= total
                and not any(r.get("state") in UNFINISHED for r in rows.values()))
    if good:
        item["status"] = "posted"
    if complete and good:
        state = "ok" if good == known else "partial"
    elif complete and not has_success(item):
        state = "failed"
        item["status"] = "failed"
        item["error"] = "; ".join(f"{p}: {r['error'] or 'no reason given'}" for p, r in rows.items())[:300]
    else:
        state = "late" if minutes_late > 90 else "wait"
    item.update(checked=state, results=rows)
    return state, rows


def merge_evidence(item: dict, earlier: dict, preferred: dict) -> None:
    """Union two concurrent observations of the same job during queue rebase."""
    rows = {**(earlier.get("results") or {})}
    for p, row in (preferred.get("results") or {}).items():
        rows[p] = _combine(rows.get(p, {}), row)
    urls = {**(earlier.get("urls") or {}), **(preferred.get("urls") or {})}
    if rows:
        item["results"] = rows
    good = {p for p, row in rows.items() if row.get("ok")}
    for p in good:
        if rows[p].get("url"):
            urls[p] = rows[p]["url"]
    if urls:
        item["urls"] = urls
    if not good:
        return
    item["status"] = "posted"
    total = max(_count(q.get("delivery_total")) for q in (preferred, earlier))
    if total:
        item["delivery_total"] = total
    complete = (_expected(item) <= rows.keys() and len(rows) >= total
                and not any(r.get("state") in UNFINISHED for r in rows.values())
                and any(q.get("checked") in SETTLED for q in (earlier, preferred)))
    if complete:
        item["checked"] = "ok" if len(good) == len(rows) else "partial"
    else:
        item["checked"] = "late" if any(q.get("checked") == "late" for q in (earlier, preferred)) else "wait"
