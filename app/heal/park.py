"""Parking one domain (phase 4): take every inbox of the domain out of every open campaign, tag them, and check the
result. Warm-up stays on. Nothing here buys, cancels or orders; the replacement is a separate, later step.

Order matters (brief 6.2): Bison removes inboxes only from a paused campaign and does it LATER, so each running
campaign is paused, emptied of this domain's inboxes, waited on until they are really gone, and only then resumed.
The ledger entry is written before the first change, and campaigns are resumed even when a step fails."""
import time

from .. import store
from . import cycle, rank, state

PAUSE_WAIT_S, GONE_WAIT_S = 60, 300


class Refused(Exception):
    """A rail said no. Nothing was changed."""


def _log(entry, text):
    entry["actions"].append(f"{store.iso()} {text}")
    save(entry)


def save(entry):
    """Replace this entry in the ledger (matched on cycle + domain), atomically."""
    ledger = [e for e in state.read("ledger.json", []) if not (e.get("cycle") == entry["cycle"] and e["domain"] == entry["domain"])]
    state.write("ledger.json", ledger + [entry])


def _wait(check, seconds, sleep, every):
    waited = 0
    while True:
        if check():
            return True
        if waited >= seconds:
            return False
        sleep(every)
        waited += every


def leave(source, entry, sleep=time.sleep):
    """Take the domain's inboxes out of every open campaign it is still in. Safe to run again: it looks first.
    -> list of problems (empty when every campaign was done)."""
    ids = entry["all_sender_ids"]
    problems = []
    camps = {c["id"]: c for c in source.campaigns() if str(c.get("status")).lower() in cycle.OPEN}
    for cid_s in sorted(entry["campaigns"], key=int):
        cid, name = int(cid_s), (camps.get(int(cid_s)) or {}).get("name") or cid_s
        if cid not in camps:
            _log(entry, f"campaign {name} is no longer open; nothing to do")
            continue
        inside = source.campaign_sender_ids(cid)
        here = sorted(i for i in entry["campaigns"][cid_s] if i in inside)
        if not here:
            _log(entry, f"campaign {name}: already clear")
            continue
        status = source.campaign_status(cid)
        paused_by_us = False
        try:
            if status in cycle.RUNNING:
                source.pause(cid)
                paused_by_us = True
                _log(entry, f"campaign {name}: pause requested")
                if not _wait(lambda: source.campaign_status(cid) == "paused", PAUSE_WAIT_S, sleep, 3):
                    raise RuntimeError("it did not reach 'paused' in time")
            source.remove_senders(cid, here)
            _log(entry, f"campaign {name}: removal of {len(here)} inboxes requested")
            sample = here[:4]
            if not _wait(lambda: all(cid not in source.sender_open_campaigns(i) for i in sample), GONE_WAIT_S, sleep, 10):
                raise RuntimeError("Bison queued the removal but it had not finished after 5 minutes; run repark")
            _log(entry, f"campaign {name}: inboxes are out")
        except Exception as e:
            problems.append(f"{name}: {str(e)[:200]}")
            _log(entry, f"campaign {name}: PROBLEM {str(e)[:200]}")
        finally:
            if paused_by_us:
                try:
                    source.resume(cid)
                    _log(entry, f"campaign {name}: resumed")
                except Exception as e:
                    problems.append(f"RESUME CAMPAIGN {name} BY HAND (id {cid}): {str(e)[:150]}")
                    _log(entry, f"campaign {name}: RESUME IT BY HAND. {str(e)[:150]}")
    return problems


def verify(source, entry):
    """Query Bison again: no inbox of the domain is in an open campaign, campaigns we paused are running, tag present."""
    bad = []
    still = {}
    for i in entry["all_sender_ids"]:
        for cid in source.sender_open_campaigns(i) & {int(c) for c in entry["campaigns"]}:
            still.setdefault(cid, []).append(i)
    for cid, ids in still.items():
        bad.append(f"campaign {cid} still has {len(ids)} of the domain's inboxes")
    now = {x["id"]: x for x in source.campaigns()}
    for left in entry["leaves"]:
        c = now.get(left["id"])
        if left["pauses"] and c and str(c.get("status")).lower() == "paused":
            bad.append(f"campaign {c.get('name') or left['id']} is still paused")
    return bad


def park(source, cfg, domain, client="victig", force=False, sleep=time.sleep, limit=1):
    """Park ONE named domain. Raises Refused (nothing changed) when a rail says no. -> the ledger entry."""
    today = state.today()
    name = cycle.cycle_name(today)
    real = [e for e in state.read("ledger.json", []) if e.get("cycle") == name and e.get("status") != "dry-run"]
    if len(real) >= limit and not force:
        raise Refused(f"A park already ran for {name} ({', '.join(e['domain'] for e in real)}). The limit this month is {limit}.")
    # read everything fresh: the page's numbers may be hours old
    senders = source.senders()
    result = rank.run(source, cfg, senders)
    rows = [r for r in result["next_rows"] if r["domain"] == domain]
    if not rows:
        raise Refused(f"{domain} is not among the domains the ranking would park right now. Run the dry run again.")
    entries, warnings, _tag = cycle.build(source, cfg, senders, result, client, rows=rows)
    entry = entries[0]
    empty = [w for w in warnings if "no inboxes" in w]
    if empty and not force:
        raise Refused(empty[0])
    if not entry["campaigns"]:
        raise Refused(f"{domain} is not in any open campaign, so there is nothing to take it out of.")

    # ledger first, then changes
    entry.update(status="parked", parked_at=store.iso(), actions=[], incomplete=True)
    ledger = [e for e in state.read("ledger.json", []) if not (e.get("status") == "dry-run" and e.get("cycle") == name and e["domain"] == domain)]
    state.write("ledger.json", ledger + [entry])
    _log(entry, f"park started for {domain}: {len(entry['all_sender_ids'])} inboxes, {len(entry['campaigns'])} campaigns")

    problems = leave(source, entry, sleep)
    if not problems:
        try:
            tag = cfg["parked_tag_fmt"].format(cycle=name)
            tid = source.tag_id(tag)
            source.attach_tag(tid, entry["all_sender_ids"])
            if not set(entry["all_sender_ids"]) <= source.tagged_ids(tid):
                problems.append("the parked tag did not show on every inbox")
            _log(entry, f"tag '{tag}' applied")
        except Exception as e:
            problems.append(f"tagging failed: {str(e)[:200]}")
            _log(entry, f"PROBLEM tagging failed: {str(e)[:200]}")
    problems += verify(source, entry)
    entry["incomplete"] = bool(problems)
    entry["problems"] = problems
    _log(entry, "park finished cleanly" if not problems else "park finished WITH PROBLEMS: run repark")
    return entry


def repark(source, sleep=time.sleep):
    """Finish any parked domain whose inboxes are still in a campaign. -> {domain: problems}."""
    out = {}
    for entry in state.read("ledger.json", []):
        if entry.get("status") != "parked" or "all_sender_ids" not in entry:
            continue
        problems = leave(source, entry, sleep) + verify(source, entry)
        entry["incomplete"] = bool(problems)
        entry["problems"] = problems
        _log(entry, "repark: clean" if not problems else "repark: still problems")
        out[entry["domain"]] = problems
    return out


def undo(source, domain):
    """Put a parked domain back into the campaigns it left (attaching needs no pause). The parked tag stays."""
    for entry in state.read("ledger.json", []):
        if entry["domain"] == domain and entry.get("status") == "parked":
            camps = {c["id"] for c in source.campaigns() if str(c.get("status")).lower() in cycle.OPEN}
            for cid_s, ids in entry["campaigns"].items():
                if int(cid_s) in camps:
                    source.attach_senders(int(cid_s), ids)
                    _log(entry, f"undo: re-attached {len(ids)} inboxes to campaign {cid_s}")
            entry["status"] = "undone"
            _log(entry, "undo finished; the parked tag was left on the inboxes")
            return entry
    raise Refused(f"No parked entry for {domain}.")
