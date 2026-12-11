"""Which domain is weakest. Reply rate follows the list a domain mails more than its reputation, so each domain is
judged against its peers (domains on mostly the same active campaigns), as a z-score of replies against expectation."""
import datetime as dt
from math import sqrt

from . import state


ROTATING = "already part of the rotation (parked, resting or a replacement)"
RETIRED = "retired by the old rotation"
CANCELLED = "cancelled at Hypertide"


def held_domains(ledger):
    """{domain: why} for domains that must never be picked again: cancelled ones, those the old rotation retired
    (their inboxes can still be sitting in a campaign), and anything open in the new ledger."""
    from .. import inbox, store
    out = {d: CANCELLED for d in inbox.canceled()}
    out.update({d: RETIRED for d, v in (store.kv_get("domain_lifecycle") or {}).items()
                if v.get("state") in ("resting", "decommissioned")})
    out.update({e["domain"]: ROTATING for e in ledger if e.get("status") in ("parked", "rested")})
    return out


def domain_of(sender):
    return sender["email"].split("@")[-1].lower()


def _date(s):
    return dt.date.fromisoformat(str(s)[:10])


def counts(sender, base_day, base):
    """(sent, unique replies) in the window. With no baseline: lifetime. A sender missing from the baseline counts in
    full only if it was created after it; otherwise its window is unknown and it counts nothing."""
    sent, rep = sender.get("emails_sent_count") or 0, sender.get("unique_replied_count") or 0
    if base is None:
        return sent, rep
    old = base.get(str(sender["id"]))
    if old is None:
        return (sent, rep) if str(sender.get("created_at"))[:10] > base_day else (0, 0)
    return max(0, sent - old[0]), max(0, rep - old[1])


def build(senders, camp_senders, base_day=None, base=None):
    """One row per domain from its Connected senders in an active campaign, plus the attached-but-not-connected list."""
    camps_of = {}
    for cid, ids in camp_senders.items():
        for i in ids:
            camps_of.setdefault(i, set()).add(cid)
    rows, broken = {}, {}
    for s in senders:
        d, attached = domain_of(s), camps_of.get(s["id"])
        tags = [t.get("name") or "" for t in s.get("tags") or []]
        if attached and s.get("status") != "Connected":
            broken[d] = broken.get(d, 0) + 1
        r = rows.setdefault(d, {"domain": d, "sent": 0, "rep": 0, "inboxes": 0, "ids": [], "camps": set(),
                                "created": None, "tags": set()})
        r["tags"] |= {t for t in tags if t.startswith("SelfHeal ")}
        made = str(s.get("created_at") or "")[:10]
        if made and (r["created"] is None or made < r["created"]):
            r["created"] = made
        if attached and s.get("status") == "Connected":
            sent, rep = counts(s, base_day, base)
            r["sent"] += sent
            r["rep"] += rep
            r["inboxes"] += 1
            r["ids"].append(s["id"])
            r["camps"] |= attached
    return list(rows.values()), broken


def score(rows, cfg, today, first_send, held=None):
    """Fill reply_rate, peers, peer_rate, exp, z and `excluded` (why a domain can never be parked) on each row.
    `first_send(row)` -> 'YYYY-MM-DD' or None; it is only asked about domains that pass the cheaper rules."""
    held = held or {}
    sending = [r for r in rows if r["inboxes"]]
    cand = []
    for r in sending:
        r.update(excluded=None, reply_rate=r["rep"] / r["sent"] if r["sent"] else 0.0,
                 peers=0, peer_rate=None, exp=None, z=None, first_send=None,
                 held=held.get(r["domain"]) or (ROTATING if r["tags"] else None))
        if r["held"]:
            r["excluded"] = r["held"]
        elif not r["created"] or (today - _date(r["created"])).days < cfg["min_domain_age_days"]:
            r["excluded"] = f"younger than {cfg['min_domain_age_days']} days"
        elif r["sent"] < cfg["min_sends"]:
            r["excluded"] = f"fewer than {cfg['min_sends']} sends counted"
        elif cfg["min_days_sending"]:
            r["first_send"] = first_send(r)
            if not r["first_send"]:
                r["excluded"] = "no campaign email on record"
            elif (today - _date(r["first_send"])).days < cfg["min_days_sending"]:
                r["excluded"] = f"sending campaigns for under {cfg['min_days_sending']} days"
        if not r["excluded"]:
            cand.append(r)
    for r in cand:
        peers = [p for p in cand if p is not r and (cfg["compare"] == "client" or (
                 p["camps"] and len(r["camps"] & p["camps"]) / len(r["camps"] | p["camps"]) >= cfg["peer_overlap"]))]
        r["peers"] = len(peers)
        sends, replies = sum(x["sent"] for x in peers), sum(x["rep"] for x in peers)
        if len(peers) < cfg["min_peers"] or not replies or not sends:
            r["excluded"] = (f"fewer than {cfg['min_peers']} comparable domains" if len(peers) < cfg["min_peers"]
                             else "its comparable domains have no replies")
            continue
        p = replies / sends
        exp = r["sent"] * p
        r.update(peer_rate=p, exp=exp)
        if exp < cfg["min_expected_replies"] or p >= 1:
            r["excluded"] = f"only {exp:.1f} replies expected (needs {cfg['min_expected_replies']})"
            continue
        r["z"] = (r["rep"] - exp) / sqrt(exp * (1 - p))
    return sorted(sending, key=lambda r: (r["z"] is None, r["z"] if r["z"] is not None else 0, r["domain"]))


def pick(ranked, cfg, parked_inboxes=0):
    """The weakest `domains_per_cycle`, never pushing the parked share of inboxes past `max_park_share`.
    -> (picked rows, names skipped for that cap)."""
    total = sum(r["inboxes"] for r in ranked) + parked_inboxes
    taken, picked, skipped = parked_inboxes, [], []
    for r in ranked:
        if r["z"] is None or len(picked) >= cfg["domains_per_cycle"]:
            continue
        if total and (taken + r["inboxes"]) / total > cfg["max_park_share"]:
            skipped.append(r["domain"])
            continue
        picked.append(r)
        taken += r["inboxes"]
    return picked, skipped


def run(source, cfg, senders=None):
    """The whole read-only ranking. `source` is the Bison module (or a fake in tests)."""
    today = state.today()
    senders = senders if senders is not None else source.senders()
    camps = {c["id"]: c for c in source.campaigns() if str(c.get("status")).lower() in source.ACTIVE}
    camp_senders = {cid: source.campaign_sender_ids(cid) for cid in camps}
    base_day, base = state.baseline(cfg, today)
    rows, broken = build(senders, camp_senders, base_day, base)

    ledger = state.read("ledger.json", [])
    live = [e for e in ledger if e.get("status") in ("parked", "rested")]
    known, errors = state.read("first_send.json", {}), []

    def first_send(r):
        if r["domain"] not in known:
            try:
                start = min(r["created"], today.isoformat())     # inboxes made after midnight UTC carry tomorrow
                d = source.first_send(r["ids"], start, today.isoformat())
            except Exception as e:
                errors.append(f"{r['domain']}: could not read its first send: {str(e)[:120]}")
                return None
            if not d:
                return None
            known[r["domain"]] = d
        return known[r["domain"]]

    ranked = score(rows, cfg, today, first_send, held=held_domains(ledger))
    state.write("first_send.json", known)
    picked, skipped = pick(ranked, cfg, sum(len(e.get("sender_ids") or []) for e in live))
    next_rows = [{k: r[k] for k in ("domain", "sent", "rep", "reply_rate", "peers", "peer_rate", "z", "inboxes", "ids")}
                 for r in picked]
    for r in ranked:
        r["camps"] = sorted(r["camps"])
        r.pop("tags", None)
        r.pop("ids", None)
    return {"date": today.isoformat(), "window_from": base_day,
            "basis": f"since {base_day}" if base_day else
                     f"lifetime counts (no snapshot {cfg['min_window_days']}+ days old yet)",
            "senders_total": len(senders), "ranked_inboxes": sum(r["inboxes"] for r in ranked),
            "domains": ranked, "next_park": [r["domain"] for r in picked], "next_rows": next_rows,
            "skipped_for_cap": skipped,
            "not_connected": broken, "campaigns": {str(i): c.get("name") for i, c in camps.items()},
            "errors": errors}
