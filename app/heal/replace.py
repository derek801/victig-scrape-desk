"""Replacements after a park (phase 5, DRY RUN ONLY): find the arriving inboxes, say when they can swap in, and what the
rest-then-cancel step would do. Reads Bison and our own files; writes only the ledger, and only with apply=True."""
import datetime as dt

from . import cycle, state

LIVE_OK = ("active", "launching", "queued", "paused")       # brief 6.4: campaigns still active or paused
WAITING = ("awaiting_order", "ordered", "warming")


def _date(s):
    return dt.date.fromisoformat(str(s)[:10])


def check(source, cfg, senders=None, apply=False):
    """-> [{domain, lines[], ready, ...}] for each parked domain still waiting on a replacement."""
    today = state.today()
    senders = senders if senders is not None else source.senders()
    camps = {c["id"]: c for c in source.campaigns()}
    ledger, results = state.read("ledger.json", []), []
    for e in ledger:
        r = e.get("replacement") or {}
        if e.get("status") != "parked" or r.get("status") not in WAITING:
            continue
        mine = {s["id"] for s in senders if s["id"] in set(e.get("all_sender_ids") or e.get("sender_ids") or [])}
        found = [s for s in senders if s["id"] not in mine and any((t.get("name") == r["tag"]) for t in s.get("tags") or [])]
        res = {"domain": e["domain"], "lines": [], "ready": False}
        if not found:
            res["lines"].append(f"{e['domain']}: no inboxes tagged \"{r['tag']}\" in Bison yet ({r['status'].replace('_', ' ')}).")
            results.append(res)
            continue
        domains = {s["email"].split("@")[-1].lower() for s in found}
        created = sorted(_date(s["created_at"]) for s in found)
        connected = sum(1 for s in found if str(s.get("status")) == "Connected")
        due = created[-1] + dt.timedelta(days=cfg["warm_days"])
        want = e["inboxes"]
        res.update(replacement_domain=sorted(domains)[0], arrived=created[0].isoformat(), inboxes_in_bison=len(found),
                   connected=connected, swap_due=due.isoformat(), status="warming")
        res["lines"].append(f"{e['domain']}: {len(found)} of {want} replacement inboxes found ({', '.join(sorted(domains))}), "
                            f"{connected} connected, newest created {created[-1]}; swap due {due}.")
        hold = []
        if len(domains) > 1:
            hold.append("the tag is on more than one domain, check which is the replacement")
        if len(found) < want:
            hold.append(f"only {len(found)} of {want} inboxes have arrived")
        if connected < len(found):
            hold.append(f"{len(found) - connected} are not Connected")
        if today < due:
            hold.append(f"warm-up runs until {due} ({(due - today).days} more days)")
        if hold:
            res["lines"].append("  Holding the swap: " + "; ".join(hold) + ".")
        else:
            targets = [int(c) for c in e.get("campaigns", {}) if int(c) in camps and str(camps[int(c)].get("status")).lower() in LIVE_OK]
            res["ready"] = True
            res["lines"].append("  Ready to swap in: would attach to " + (", ".join(str(camps[c].get("name") or c) for c in targets)
                                if targets else "no campaign. All of the parked domain's campaigns have ended: attach by hand."))
            res["targets"] = targets
        results.append(res)
        if apply:
            r.update(domain=res["replacement_domain"], arrived=res["arrived"], inboxes_in_bison=len(found), connected=connected,
                     swap_due=res["swap_due"], status="warming")
    if apply:
        state.write("ledger.json", ledger)
    return results


def rest_plan(source, cfg, senders=None):
    """What the end of each park's rest would do (cancel to the Backup Pool). Reads only; cancels nothing."""
    today = state.today()
    senders = senders if senders is not None else source.senders()
    open_camps = {c["id"] for c in source.campaigns() if str(c.get("status")).lower() in cycle.OPEN}
    out = []
    for e in state.read("ledger.json", []):
        if e.get("status") != "parked" or not e.get("parked_at"):
            continue
        due = _date(e["parked_at"]) + dt.timedelta(days=cfg["rest_days"])
        line = {"domain": e["domain"], "due": due.isoformat(), "action": None}
        if today < due:
            line["action"] = f"resting until {due} ({(due - today).days} more days)"
        elif not cfg["cancel_after_rest"]:
            line["action"] = "rest is over; cancelling is switched off, so nothing happens"
        else:
            ids = set(e.get("all_sender_ids") or [])
            still = [i for i in ids if any(i in source.campaign_sender_ids(c) for c in open_camps)] if ids else []
            line["action"] = (f"BLOCKED: {len(still)} of its inboxes are still in an open campaign" if still else
                              "would cancel it with the Backup Pool request (recoveryPoolRequested: true)")
        out.append(line)
    return out
