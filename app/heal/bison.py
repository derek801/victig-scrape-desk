"""Bison calls for self-healing. Everything above `send` only reads; the writes (pause, resume, remove, attach, tag) are
used only by park.py, which runs after a person has confirmed one named domain."""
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


# ---- writes ----------------------------------------------------------------------------------------------

def send(method, path, body=None, fallbacks=()):
    """A write. Retries 429 and 5xx. Bison's own docs disagree about some methods (DELETE in the text, POST in the
    examples), so `fallbacks` are tried, in order, when a method is answered 404 or 405. Never retries other errors."""
    url = config.BISON_URL.rstrip("/") + "/api" + path
    h = {"Authorization": "Bearer " + config.BISON_KEY_VICTIG, "Accept": "application/json"}
    for m in (method,) + tuple(fallbacks):
        for attempt in range(5):
            r = requests.request(m, url, json=body, headers=h, timeout=60)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(5 * (attempt + 1))
                continue
            break
        if r.status_code not in (404, 405):
            break
    if r.status_code >= 300:
        raise RuntimeError(f"Bison refused {method} {path}: {r.status_code} {r.text[:160]}")
    try:
        return r.json()
    except ValueError:
        return {}


def campaign_status(cid):
    return str((get(f"/campaigns/{cid}").get("data") or {}).get("status") or "").lower()


def pause(cid):
    send("PATCH", f"/campaigns/{cid}/pause", fallbacks=("POST",))


def resume(cid):
    send("PATCH", f"/campaigns/{cid}/resume", fallbacks=("POST",))


def remove_senders(cid, ids):
    send("DELETE", f"/campaigns/{cid}/remove-sender-emails", {"sender_email_ids": list(ids)}, fallbacks=("POST",))


def attach_senders(cid, ids):
    ids = list(ids)
    for i in range(0, len(ids), 100):
        send("POST", f"/campaigns/{cid}/attach-sender-emails", {"sender_email_ids": ids[i:i + 100]})


def sender_open_campaigns(sender_id):
    """Ids of the campaigns this sender is in that are not completed or archived."""
    out, page = set(), 1
    while True:
        j = get(f"/sender-emails/{sender_id}/campaigns", {"page": page})
        out |= {c["id"] for c in j["data"] if str(c.get("status")).lower() not in ("completed", "archived")}
        if page >= (j.get("meta") or {}).get("last_page", 1):
            return out
        page += 1


def tag_id(name):
    """The id of the tag with this name, creating it when it does not exist."""
    for t in paged("/tags", threads=2):
        if t.get("name") == name:
            return t["id"]
    return send("POST", "/tags", {"name": name})["data"]["id"]


def attach_tag(tid, sender_ids):
    ids = list(sender_ids)
    for i in range(0, len(ids), 100):
        send("POST", "/tags/attach-to-sender-emails", {"tag_ids": [tid], "sender_email_ids": ids[i:i + 100],
                                                         "skip_webhooks": True})


def tagged_ids(tid):
    return {r["id"] for r in paged("/sender-emails", {"tag_ids[]": tid})}


def find_tag(name):
    """Id of the tag with this name, or None. Read-only (tag_id creates a missing tag; this never does)."""
    for t in paged("/tags", threads=2):
        if t.get("name") == name:
            return t["id"]
    return None
