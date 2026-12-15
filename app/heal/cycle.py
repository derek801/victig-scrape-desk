"""The monthly cycle, dry run only (phase 3). Names the domains it would park, the campaigns they would leave and what
the replacements would need. It reads Bison and writes only our own files (ledger.json, plan.json, reports/)."""
import datetime as dt
import statistics

from .. import store
from . import rank, state

OPEN = ("active", "launching", "queued", "paused", "draft")      # campaigns a parked domain must leave (not completed/archived)
RUNNING = ("active", "launching", "queued")


def cycle_name(today):
    return today.strftime("%Y-%m")


def _owners(senders):
    """Distinct (first, last) names of the inboxes, in the order first seen: the replacement copies them."""
    seen, out = set(), []
    for s in senders:
        name = " ".join(str(s.get("name") or "").split())
        if name and name.lower() not in seen:
            seen.add(name.lower())
            first, _, last = name.partition(" ")
            out.append({"first_name": first, "last_name": last})
    return out


def build(source, cfg, senders, result, client="victig", rows=None):
    """Plan entries for `rows` (default: everything the ranking says is next), with the campaigns each must leave.
    -> (entries, warnings, tag). Reads Bison only."""
    today = state.today()
    rows = result["next_rows"] if rows is None else rows
    by_id = {s["id"]: s for s in senders}
    camps = {c["id"]: c for c in source.campaigns() if str(c.get("status")).lower() in OPEN}
    members = {cid: source.campaign_sender_ids(cid) for cid in camps}
    cycle, workspace = cycle_name(today), cfg["clients"][client]
    tag = cfg["replacement_tag_fmt"].format(client=workspace["name"], cycle=cycle)
    parked_ids = {i for s in senders if rank.domain_of(s) in {r["domain"] for r in rows} for i in [s["id"]]}

    entries, warnings = [], []
    for r in rows:
        mine = [by_id[i] for i in r["ids"]]
        # every sender of the domain, connected or not, must leave every open campaign it is in
        all_ids = sorted(s["id"] for s in senders if rank.domain_of(s) == r["domain"])
        leaves = {}
        for cid, ms in members.items():
            gone = sorted(set(all_ids) & ms)
            if gone:
                leaves[cid] = gone
        left = []
        for cid, gone in leaves.items():
            c = camps[cid]
            remaining = len(members[cid] - parked_ids)
            left.append({"id": cid, "name": c.get("name"), "status": str(c.get("status")).lower(), "inboxes": len(gone),
                         "pauses": str(c.get("status")).lower() in RUNNING, "senders_left": remaining})
            if not remaining:
                warnings.append(f"{r['domain']}: parking would leave campaign {c.get('name') or cid} with no inboxes.")
        limits = [s.get("daily_limit") for s in mine if s.get("daily_limit")]
        entries.append({
            "client": client, "cycle": cycle, "domain": r["domain"], "status": "dry-run", "parked_at": None,
            "mode": result["basis"], "reply_rate": r["reply_rate"], "replies": r["rep"], "sends": r["sent"],
            "peer_reply_rate": r["peer_rate"], "peers": r["peers"], "score": r["z"], "inboxes": len(r["ids"]),
            "sender_names": _owners(mine), "daily_limit": int(statistics.median(limits)) if limits else None,
            "sender_ids": r["ids"], "all_sender_ids": all_ids, "campaigns": {str(c): v for c, v in leaves.items()},
            "leaves": left, "actions": [], "cancel": {},
            "replacement": {"tag": tag, "provider": "hypertide", "inboxes": len(r["ids"]), "status": "awaiting_order",
                            "forwarding_domain": workspace["forwarding_domain"], "warmup_limit": workspace["warmup_limit"]}})
    return entries, warnings, tag


def plan(source, cfg, senders=None, client="victig"):
    """-> the plan dict (also written to plan.json), after writing dry-run entries to the ledger."""
    today = state.today()
    senders = senders if senders is not None else source.senders()
    result = rank.run(source, cfg, senders)
    cycle = cycle_name(today)
    entries, warnings, tag = build(source, cfg, senders, result, client)

    already = [e for e in state.read("ledger.json", []) if e.get("cycle") == cycle and e.get("status") != "dry-run"]
    if already:
        warnings.append(f"A real cycle already ran for {cycle} ({', '.join(e['domain'] for e in already)}): "
                        "a real run would stop unless forced.")
    for d in result["skipped_for_cap"]:
        warnings.append(f"{d} was next but parking it would pass the {cfg['max_park_share']:.0%} share of inboxes.")
    if not entries:
        warnings.append("Nothing would be parked: no domain is scored below its group.")
    if "lifetime" in result["basis"]:
        warnings.append("These picks use lifetime counts. The 30-day comparison starts once a snapshot is 14 days old.")
    warnings += result["errors"]

    # a dry run replaces the last dry run for the same cycle; real entries are never touched
    ledger = [e for e in state.read("ledger.json", []) if not (e.get("status") == "dry-run" and e.get("cycle") == cycle)]
    state.write("ledger.json", ledger + entries)
    out = {"at": store.iso(), "date": today.isoformat(), "cycle": cycle, "basis": result["basis"], "entries": entries,
           "warnings": warnings, "dry_run": True,
           "replacements": {"domains": len(entries), "inboxes": sum(e["inboxes"] for e in entries), "tag": tag}}
    state.write("plan.json", out)
    write_report(out)
    return out


def report_text(p):
    out = [f"# Dry run for {p['cycle']} ({p['date']})", "",
           f"Counts: {p['basis']}. **Nothing was changed in Bison or at the provider.**", ""]
    if not p["entries"]:
        out.append("No domain would be parked.")
    for e in p["entries"]:
        out += [f"## Would park {e['domain']}", "",
                f"- Reply rate {e['reply_rate'] * 100:.2f}% against {e['peer_reply_rate'] * 100:.2f}% for {e['peers']} similar "
                f"domains ({e['replies']} replies from {e['sends']} sends), score {e['score']:.2f}",
                f"- {e['inboxes']} inboxes, daily limit {e['daily_limit']}"]
        for c in e["leaves"]:
            note = ("paused for about a minute while its inboxes come out, then resumed" if c["pauses"] else "not running, no pause needed")
            out.append(f"- Leaves campaign {c['name'] or c['id']} ({c['status']}, {c['inboxes']} inboxes; {note}); "
                       f"{c['senders_left']} inboxes remain")
        r = e["replacement"]
        names = ", ".join(f"{n['first_name']} {n['last_name']}".strip() for n in e["sender_names"])
        out += [f"- Replacement to order: 1 domain with {r['inboxes']} inboxes named {names or 'the same names'}, "
                f"warm-up limit {r['warmup_limit']}, forwarding to {r['forwarding_domain']}, daily limit {e['daily_limit']}, "
                f"Bison tag `{r['tag']}`, from {r['provider']} (ordering is off, so a person buys it)", ""]
    if p["warnings"]:
        out += ["## Things to know", ""] + [f"- {w}" for w in p["warnings"]]
    return "\n".join(out) + "\n"


def write_report(p):
    d = state.root() / "reports"
    d.mkdir(exist_ok=True)
    (d / f"cycle-{p['date']}.md").write_text(report_text(p), encoding="utf-8")
