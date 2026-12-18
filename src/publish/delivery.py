"""Reconcile Upload-Post status observations. This module never sends a request."""
from __future__ import annotations

import datetime as dt

PLATFORMS = ("tiktok", "instagram", "youtube", "x", "facebook")
SETTLED = ("ok", "partial", "failed")
FINISHED = ("completed", "finished", "failed", "error")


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


def _combine(old: dict, new: dict) -> dict:
    """A later failure, missing link or duplicate row cannot undo a success."""
    if old.get("ok") and not new.get("ok"):
        return old
    if (not new.get("ok") and new.get("state") == "pending"
            and (old.get("state") in ("failed", "retryable") or (old.get("error") and not new.get("error")))):
        return old
    row = {**old, **new}
    row["url"] = (old.get("url") if old.get("ok") else None) or new.get("url") or ""
    if row["ok"]:
        row["state"] = "posted"
        row["error"] = ""
        if row.get("error_code"):
            row["last_error_code"] = row.pop("error_code")
        if old.get("confirmed_at"):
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
    if (item.get("request_id") and res.get("request_id")
            and res["request_id"] not in (item["request_id"], (item.get("response") or {}).get("request_id"))):
        res = {}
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
        if p not in PLATFORMS or (expected and p not in expected):
            continue
        observed.add(p)
        ok = raw["success"]
        url = _text(raw.get("post_url") or raw.get("url"), 2048)
        retryable = status == "retryable" or _text(raw.get("status")).lower() == "retryable"
        row = {"ok": ok, "url": url if ok and url.startswith(("https://", "http://")) else "",
               "state": "retryable" if retryable else "failed" if finished else "pending",
               "error": _text(raw.get("error_message") or raw.get("error") or raw.get("message"))}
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
        elif row.get("ok") and item.get("urls", {}).get(p):
            rows[p] = {**row, "url": item["urls"][p]}

    # Never infer that an omitted destination failed or succeeded. A successful
    # destination may be absent from the last poll if it finished earlier.
    good = {p for p, row in rows.items() if row.get("ok")}
    known = good | observed
    complete = (finished and known and expected.union(rows) <= known and len(known) >= total
                and not any(r.get("state") == "retryable" for r in rows.values()))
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
                and not any(r.get("state") in ("pending", "retryable") for r in rows.values())
                and any(q.get("checked") in SETTLED for q in (earlier, preferred)))
    if complete:
        item["checked"] = "ok" if len(good) == len(rows) else "partial"
    else:
        item["checked"] = "late" if any(q.get("checked") == "late" for q in (earlier, preferred)) else "wait"
