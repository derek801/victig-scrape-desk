"""Self-healing domains, command line. Read-only so far: `snapshot`, `rank`, `warmup --backfill`, `export` and `cycle` (a dry run).
Needs BISON_KEY_VICTIG in the environment or .env.local."""
import sys

from app import config, store
from app.heal import bison, cycle, export, park, rank, rules, state


def main():
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8")
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd not in ("snapshot", "rank", "warmup", "export", "cycle", "repark", "undo"):
        sys.exit("usage: python heal.py snapshot | rank | warmup --backfill | export | cycle [--apply --domain X [--force]] "
                 "| repark | undo X")
    apply = "--apply" in sys.argv
    domain = sys.argv[sys.argv.index("--domain") + 1] if "--domain" in sys.argv else None
    if apply and not (cmd == "cycle" and domain):
        sys.exit("--apply parks ONE named domain: python heal.py cycle --apply --domain example.com")
    if not config.BISON_KEY_VICTIG:
        sys.exit("BISON_KEY_VICTIG is not set")
    store.init()
    senders = bison.senders()
    state.save_snapshot(senders)
    print(f"snapshot saved: {len(senders)} senders (matches Bison's total)")
    if cmd == "snapshot":
        return
    if cmd == "repark":
        for d, problems in park.repark(bison).items():
            print(d, "clean" if not problems else "STILL: " + "; ".join(problems))
        return
    if cmd == "undo":
        e = park.undo(bison, sys.argv[2])
        print("undone:", e["domain"])
        return
    if cmd == "cycle" and apply:
        try:
            e = park.park(bison, rules.effective(), domain, force="--force" in sys.argv)
        except park.Refused as r:
            sys.exit(f"REFUSED, nothing changed: {r}")
        print("\n".join(e["actions"]))
        print("clean" if not e["problems"] else "PROBLEMS: " + "; ".join(e["problems"]))
        return
    if cmd == "cycle":
        p = cycle.plan(bison, rules.effective(), senders)
        print(cycle.report_text(p))
        return
    if cmd in ("warmup", "export"):
        # export backfills any missing warm-up week on its way, so both do the same work
        d = export.run(bison, rules.effective(), senders)
        print(f"exported {len(d['rows'])} sending domains, {len(d['history'])} trend days, "
              f"{len(state.read('warmup.json', {}))} warm-up weeks")
        for e in d["errors"]:
            print("ERROR " + e)
        return
    r = rank.run(bison, rules.effective(), senders)
    print(f"{r['basis']} · {r['ranked_inboxes']} inboxes connected and in an active campaign")
    print(f"{'domain':40}{'sends':>8}{'reply%':>8}{'peer%':>8}{'z':>7}  note")
    for d in r["domains"]:
        peer = f"{d['peer_rate'] * 100:.2f}" if d["peer_rate"] is not None else "-"
        z = f"{d['z']:.2f}" if d["z"] is not None else "-"
        note = d["excluded"] or ("PARK NEXT" if d["domain"] in r["next_park"] else "")
        print(f"{d['domain']:40}{d['sent']:>8}{d['reply_rate'] * 100:>8.2f}{peer:>8}{z:>7}  {note}")
    for d, n in sorted(r["not_connected"].items()):
        print(f"clean up: {d} has {n} inboxes in active campaigns that are not Connected")
    for e in r["errors"]:
        print("ERROR " + e)


if __name__ == "__main__":
    main()
