"""Self-healing domains, command line. Phase 1 (read-only): `python heal.py snapshot` and `python heal.py rank`.
Needs BISON_KEY_VICTIG in the environment or .env.local."""
import sys

from app import config, store
from app.heal import bison, rank, rules, state


def main():
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8")
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd not in ("snapshot", "rank"):
        sys.exit("usage: python heal.py snapshot | rank")
    if not config.BISON_KEY_VICTIG:
        sys.exit("BISON_KEY_VICTIG is not set")
    store.init()
    senders = bison.senders()
    state.save_snapshot(senders)
    print(f"snapshot saved: {len(senders)} senders (matches Bison's total)")
    if cmd == "snapshot":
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
