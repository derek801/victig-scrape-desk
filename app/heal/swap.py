"""Swap-in from the bench (phase 5): a ready bench domain goes into the campaigns a parked domain left, so there is no gap
and nothing is bought. Buying is only for when the bench has nothing ready.

A bench domain is one whose inboxes already sit in Bison, warm and Connected, in no campaign. Attaching needs no pause.
The ledger is written before the first attach, and running it again only attaches what is still missing."""
from .. import store
from . import cycle, park, replace, state

Refused = park.Refused


def _used():
    """Domains the bench must not offer: the ones resting now. A cancelled domain that has recovered in the Backup Pool
    may come back; one that is already sending is skipped because its inboxes are in a campaign."""
    return {e["domain"] for e in state.read("ledger.json", []) if e.get("status") in ("parked", "rested")}


def choose(entry, rows, by_id, open_members):
    """The ready bench domain whose live inbox count is closest to the parked one's. -> (domain, [sender ids]) or None."""
    used, best = _used(), []
    for r in rows:
        d = r["domain"]
        if not r.get("ready") or d in used:
            continue
        live = [i for i in r.get("sender_ids") or [] if i in by_id and str(by_id[i].get("status")) == "Connected"]
        if not live or any(i in m for m in open_members.values() for i in live):
            continue                                           # nothing connected, or it is already sending somewhere
        best.append((abs(len(live) - entry["inboxes"]), -(r.get("warmup") or 0), d, sorted(live)))
    if not best:
        return None
    best.sort()
    return best[0][2], best[0][3]


def plan(source, domain, bench_rows):
    """Everything the swap would do, after the rails. Reads only. Raises Refused when it must not run."""
    entry = next((e for e in state.read("ledger.json", []) if e["domain"] == domain and e.get("status") == "parked"), None)
    if not entry:
        raise Refused(f"{domain} is not a parked domain in the ledger.")
    if entry.get("incomplete"):
        raise Refused(f"{domain} was not parked cleanly yet: run repark first.")
    if (entry.get("replacement") or {}).get("status") == "swapped":
        raise Refused(f"{domain} already has its replacement swapped in.")
    camps = {c["id"]: c for c in source.campaigns()}
    targets = [int(c) for c in entry["campaigns"] if int(c) in camps and str(camps[int(c)].get("status")).lower() in replace.LIVE_OK]
    if not targets:
        raise Refused("All of the parked domain's campaigns have ended or are drafts: attach by hand.")
    by_id = {s["id"]: s for s in source.senders()}
    open_members = {c["id"]: source.campaign_sender_ids(c["id"]) for c in camps.values()
                    if str(c.get("status")).lower() in cycle.OPEN}
    pick = choose(entry, bench_rows, by_id, open_members)
    if not pick:
        raise Refused("No bench domain is ready (warm, connected and in no campaign). A new domain would have to be ordered.")
    bench, ids = pick
    attach = {}
    for cid in targets:
        want = ids[:max(1, len(entry["campaigns"][str(cid)]))]          # no more than the parked domain had there
        attach[cid] = [i for i in want if i not in open_members.get(cid, set())]
    return {"parked": domain, "bench": bench, "inboxes": len(ids), "parked_inboxes": entry["inboxes"], "targets": targets,
            "names": {c: camps[c].get("name") for c in targets}, "attach": attach, "entry": entry, "all_ids": ids}


def swap_in(source, cfg, domain, bench_rows, apply=False, tag_name=None):
    """Dry unless apply=True. -> the plan (without the entry); with apply, also `problems`."""
    p = plan(source, domain, bench_rows)
    entry, out = p.pop("entry"), p
    if not apply:
        return out
    r = entry["replacement"]
    tag = tag_name or r["tag"]
    r.update(status="swapping", domain=p["bench"], source="bench", sender_ids=p["all_ids"], inboxes_in_bison=len(p["all_ids"]),
             connected=len(p["all_ids"]), targets=p["targets"])
    park.save(entry)                                           # ledger first
    park._log(entry, f"swap-in started: bench domain {p['bench']} ({len(p['all_ids'])} inboxes) for {domain}")
    problems = []
    for cid, ids in p["attach"].items():
        name = p["names"][cid] or cid
        try:
            if ids:
                source.attach_senders(cid, ids)
            missing = set(p["attach"][cid]) - source.campaign_sender_ids(cid)
            if missing:
                raise RuntimeError(f"{len(missing)} inboxes did not show in the campaign")
            park._log(entry, f"campaign {name}: {len(ids)} inboxes attached")
        except Exception as e:
            problems.append(f"{name}: {str(e)[:160]}")
            park._log(entry, f"campaign {name}: PROBLEM {str(e)[:160]}")
    try:
        tid = source.tag_id(tag)
        source.attach_tag(tid, p["all_ids"])
        park._log(entry, f"tag '{tag}' applied to the bench inboxes")
    except Exception as e:
        problems.append(f"tagging failed: {str(e)[:160]}")
    if not problems:
        r.update(status="swapped", swapped_at=store.iso())
        life = store.kv_get("domain_lifecycle") or {}
        life[p["bench"]] = {"state": "active", "since": store.iso()}      # so the old bench list never offers it again
        store.kv_set("domain_lifecycle", life)
    entry["problems"] = entry.get("problems", []) + problems if problems else entry.get("problems", [])
    park._log(entry, "swap-in finished cleanly" if not problems else "swap-in finished WITH PROBLEMS: run it again")
    out["problems"] = problems
    return out
