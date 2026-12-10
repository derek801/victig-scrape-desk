"""Read-only Bison calls for self-healing. Writes (pause, remove, attach, tag) arrive in later phases."""
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from .. import config

ACTIVE = ("active", "launching", "queued")


def get(path, params=None):
    """GET with up to 5 tries on 429 and 5xx."""
    url = config.BISON_URL.rstrip("/") + "/api" + path
    h = {"Authorization": "Bearer " + config.BISON_KEY_VICTIG, "Accept": "application/json"}
    for attempt in range(5):
        r = requests.get(url, params=params, headers=h, timeout=60)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(5 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"Bison kept answering {r.status_code} for {path}")


def paged(path, params=None, threads=8):
    """Every row of a page-numbered list. Bison serves 15 a page whatever is asked, so the count is checked against
    meta.total: a short loop looks complete and is not."""
    params = dict(params or {})
    first = get(path, {**params, "page": 1})
    meta = first.get("meta") or {}
    rows = list(first["data"])
    with ThreadPoolExecutor(threads) as pool:
        for j in pool.map(lambda p: get(path, {**params, "page": p}), range(2, int(meta.get("last_page") or 1) + 1)):
            rows += j["data"]
    unique = {r["id"]: r for r in rows}
    total = meta.get("total")
    if total is not None and len(unique) != total:
        raise RuntimeError(f"{path}: read {len(unique)} rows but Bison says there are {total}")
    return list(unique.values())


def senders():
    return paged("/sender-emails")


def campaigns():
    return paged("/campaigns", threads=2)


def campaign_sender_ids(cid):
    out, cursor = set(), None
    while True:
        params = {"pagination_type": "cursor", "per_page": 100}
        if cursor:
            params["cursor"] = cursor
        j = get(f"/campaigns/{cid}/sender-emails", params)
        out |= {r["id"] for r in j["data"]}
        cursor = (j.get("meta") or {}).get("next_cursor")
        if not cursor:
            return out


def first_send(sender_ids, start, end):
    """First day with a campaign send for these senders (warmup is not a campaign send), or None."""
    j = get("/campaign-events/stats", {"start_date": start, "end_date": end, "sender_email_ids[]": list(sender_ids)})
    for series in j["data"]:
        if series.get("label") == "Sent":
            days = [d for d, n in series.get("dates") or [] if n]
            return min(days)[:10] if days else None
    raise RuntimeError("campaign-events/stats had no 'Sent' series")


def events(sender_ids, start, end):
    """Daily Sent / Replied / Interested / Bounced for these senders' campaign mail."""
    return get("/campaign-events/stats", {"start_date": start, "end_date": end, "sender_email_ids[]": list(sender_ids)})["data"]


def fleet_stats(start, end):
    return get("/workspaces/v1.1/line-area-chart-stats", {"start_date": start, "end_date": end})["data"]


def warmup(start, end):
    return paged("/warmup/sender-emails", {"start_date": start, "end_date": end}, threads=4)
