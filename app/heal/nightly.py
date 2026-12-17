"""The automatic side (phase 6): once a night the desk finishes unfinished parks, on park day parks the weakest domains
and swaps bench domains in, and cancels domains whose rest is over into the Backup Pool.

OFF until a person turns it on. Even then, nothing is bought, a park is never done without a ready bench domain, and no
domain is cancelled until a person has approved the first cancel by hand."""
import datetime as dt
from zoneinfo import ZoneInfo

from .. import alerts, store
from . import cycle, park, provider, rank, state, swap

SWITCH, CANCEL_OK, RAN, ALERT = "heal_auto", "heal_cancel_ok", "heal_nightly_ran", "heal:nightly"
# A failed run's alert (ALERT) stays until a person resolves it. WAITING is re-checked every night.
WAITING = "heal:cancel-approval"


def switched_on():
    return bool((store.kv_get(SWITCH) or {}).get("on"))


def set_switch(on, by):
    store.kv_set(SWITCH, {"on": bool(on), "by": by, "at": store.iso()})
    if not on:
        resolve()
        alerts.clear(WAITING, quiet=True)


def resolve():
    """A person has dealt with the failed run."""
    alerts.clear(ALERT, quiet=True)


def resting(cfg, today=None):
    """Parked domains and when each rest ends. Reads only our ledger."""
    today = today or state.today()
    out = []
    for e in state.read("ledger.json", []):
        if e.get("status") != "parked" or not e.get("parked_at"):
            continue
        due = dt.date.fromisoformat(e["parked_at"][:10]) + dt.timedelta(days=cfg["rest_days"])
        out.append({"domain": e["domain"], "due": due.isoformat(), "over": today >= due,
                    "cancel": (e.get("cancel") or {}).get("status"), "note": (e.get("cancel") or {}).get("note")})
    return out


def cancel(source, cfg, domain, hyper, http=None):
    """Cancel one rested domain into the Backup Pool. Raises park.Refused when a rail says no (nothing changed)."""
    entry = next((e for e in state.read("ledger.json", []) if e["domain"] == domain and e.get("status") == "parked"), None)
    if not entry:
        raise park.Refused(f"{domain} is not a parked domain.")
    row = next(r for r in resting(cfg) if r["domain"] == domain)
    if not row["over"]:
        raise park.Refused(f"{domain} rests until {row['due']}.")
    if (entry.get("cancel") or {}).get("status") == "requested":
        raise park.Refused(f"A cancel of {domain} was sent and its answer never arrived. Check Hypertide before trying again.")
    ids = set(entry.get("all_sender_ids") or entry.get("sender_ids") or [])
    for c in source.campaigns():
        if str(c.get("status")).lower() in cycle.OPEN and ids & source.campaign_sender_ids(c["id"]):
            raise park.Refused(f"Some of {domain}'s inboxes are still in campaign {c.get('name') or c['id']}.")
    order_id, sub_id = hyper.order_of(domain)
    if not order_id or not sub_id:
        raise park.Refused(f"Hypertide shows no active order for {domain}. Cancel it by hand if it is billed elsewhere.")
    entry["cancel"] = {"status": "requested", "record": order_id, "at": store.iso()}
    park._log(entry, f"cancel requested for {domain} (Backup Pool)")          # written before the call
    ok, note = provider.cancel_domain(order_id, sub_id, **({"http": http} if http else {}))
    entry["cancel"].update(status="cancelled" if ok else "failed", note=note)
    if ok:
        entry["status"] = "cancelled"
        alerts.clear(WAITING, quiet=True)
        life = store.kv_get("domain_lifecycle") or {}
        life[domain] = {"state": "resting", "since": store.iso()}            # the bench offers it again once the pool says ready
        store.kv_set("domain_lifecycle", life)
    park._log(entry, f"cancel {'done' if ok else 'FAILED'}: {note}")
    return ok, note


def monthly(source, cfg, bench_rows, sleep=None):
    """Park up to domains_per_cycle of the weakest and swap a bench domain in for each. Stops at the first problem.
    -> list of plain result lines, and whether something needs a person."""
    lines, bad = [], False
    picks = rank.run(source, cfg, source.senders())["next_park"]
    for domain in picks[:cfg["domains_per_cycle"]]:
        rows = bench_rows() if callable(bench_rows) else bench_rows
        by_id = {s["id"]: s for s in source.senders()}
        open_members = {c["id"]: source.campaign_sender_ids(c["id"]) for c in source.campaigns()
                        if str(c.get("status")).lower() in cycle.OPEN}
        if not swap.choose({"inboxes": 0}, rows, by_id, open_members):
            return lines + [f"No bench domain is ready, so {domain} was not parked. A new domain needs to be bought."], True
        try:
            e = park.park(source, cfg, domain, limit=cfg["domains_per_cycle"], **({"sleep": sleep} if sleep else {}))
        except park.Refused as r:
            return lines + [f"{domain} was not parked: {r}"], True
        if e["problems"]:
            return lines + [f"{domain}: the park had problems: " + "; ".join(e["problems"])[:300]], True
        try:
            r = swap.swap_in(source, cfg, domain, rows, apply=True)
        except swap.Refused as ex:
            return lines + [f"{domain} was parked, but the swap was refused: {ex}"], True
        if r["problems"]:
            return lines + [f"{domain}: swap problems: " + "; ".join(r["problems"])[:300]], True
        lines.append(f"Parked {domain} and swapped in {r['bench']}.")
    return lines or ["Nothing is weak enough to park this month."], bad


def due_slot(cfg, now):
    """The nightly time this run belongs to, or None when it is not time (more than the catch-up window after it)."""
    tz = ZoneInfo(cfg["timezone"])
    h, m = (int(x) for x in cfg["nightly_time"].split(":"))
    local = now.astimezone(tz)
    slot = local.replace(hour=h, minute=m, second=0, microsecond=0)
    if slot > local:
        slot -= dt.timedelta(days=1)
    return slot if local - slot <= dt.timedelta(hours=cfg["approval_catchup_hours"]) else None


def tick(source, cfg, bench_rows, hyper, now=None, http=None, sleep=None):
    """Called every half minute; does work once a night, and only when switched on. Never raises."""
    now = now or dt.datetime.now(dt.timezone.utc)
    if not switched_on():
        return None
    slot = due_slot(cfg, now)
    if not slot or store.kv_get(RAN) == slot.date().isoformat():
        return None
    store.kv_set(RAN, slot.date().isoformat())                      # marked first: one run a night, never repeated
    lines, bad, waiting = [], False, []
    try:
        if any(e.get("status") == "parked" and e.get("incomplete") for e in state.read("ledger.json", [])):
            for domain, problems in park.repark(source, **({"sleep": sleep} if sleep else {})).items():
                lines.append(f"Repark of {domain}: " + ("clean" if not problems else "; ".join(problems)[:200]))
                bad = bad or bool(problems)
        month = slot.date().strftime("%Y-%m")
        done = [e for e in state.read("ledger.json", []) if e.get("cycle") == month and e.get("status") != "dry-run"]
        if not bad and slot.day == cfg["park_day"] and cfg["domains_per_cycle"] and not done:
            more, b = monthly(source, cfg, bench_rows, sleep)
            lines, bad = lines + more, bad or b
        if cfg["cancel_after_rest"]:
            for r in resting(cfg):
                if not r["over"] or r["cancel"]:                     # a failed or unanswered cancel waits for a person
                    continue
                if not store.kv_get(CANCEL_OK):
                    waiting.append(f"{r['domain']}'s rest is over. The first cancel needs your approval on Inbox Health.")
                    continue
                try:
                    ok, note = cancel(source, cfg, r["domain"], hyper, http)
                    lines.append(f"Cancelled {r['domain']} into the Backup Pool." if ok else f"Cancel of {r['domain']} failed: {note}")
                    bad = bad or not ok
                except park.Refused as ex:
                    lines.append(str(ex))
                    bad = True
    except Exception as e:
        lines.append("The nightly run crashed: " + str(e)[:200])
        bad = True
    if bad:
        alerts.raise_alert(ALERT, "The automatic rotation needs a person: " + " ".join(lines)[:300], grace_min=0)
    if waiting:
        alerts.raise_alert(WAITING, " ".join(waiting)[:300], grace_min=0)
    else:
        alerts.clear(WAITING, quiet=True)
    lines += waiting
    if lines:
        store.log("self-heal nightly: " + " ".join(lines)[:600], "warn" if bad or waiting else "info")
    state.write("nightly.json", {"at": store.iso(), "lines": lines, "problem": bad or bool(waiting)})
    return lines
