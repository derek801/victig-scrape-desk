"""An approved park: a person approves ONE domain on the page, and the desk itself runs the park and the bench swap at
the nightly time, with no browser, laptop or other program involved.

One approval, one run. It is checked again at run time (the ranking, the campaigns, a ready bench domain) and it does
nothing if anything has changed. It is never retried: a crash or a failure stops it and says so on the page."""
import datetime as dt
from zoneinfo import ZoneInfo

from .. import alerts, store
from . import cycle, park, state, swap

KEY = "heal:approval"
FINAL = ("done", "stopped", "failed", "expired", "cancelled", "interrupted")


def read():
    return state.read("approval.json", None)


def _write(a):
    state.write("approval.json", a)
    return a


def run_after(now, cfg):
    """The next nightly time strictly after `now` (UTC-aware datetime), in the desk's timezone."""
    tz = ZoneInfo(cfg["timezone"])
    h, m = (int(x) for x in cfg["nightly_time"].split(":"))
    local = now.astimezone(tz)
    t = local.replace(hour=h, minute=m, second=0, microsecond=0)
    if t <= local:
        t += dt.timedelta(days=1)
    return t


def approve(domain, by, cfg, now=None):
    """Record a person's approval. Raises park.Refused when it must not be accepted."""
    now = now or dt.datetime.now(dt.timezone.utc)
    cur = read()
    if cur and cur["status"] in ("pending", "running"):
        raise park.Refused(f"{cur['domain']} is already approved ({cur['status']}). Cancel that first.")
    plan = state.read("plan.json") or {}
    if domain not in {e["domain"] for e in plan.get("entries", [])}:
        raise park.Refused(f"{domain} is not in the latest dry run. Run 'Check what a park would do' first.")
    if plan.get("cycle") != cycle.cycle_name(state.today()):
        raise park.Refused("The dry run is from another month. Run it again first.")
    real = [e for e in state.read("ledger.json", []) if e.get("cycle") == plan["cycle"] and e.get("status") != "dry-run"]
    if real:
        raise park.Refused(f"A park already ran for {plan['cycle']} ({', '.join(e['domain'] for e in real)}).")
    when = run_after(now, cfg)
    alerts.clear(KEY, quiet=True)
    return _write({"domain": domain, "approved_by": by, "approved_at": store.iso(), "status": "pending",
                   "run_at": when.isoformat(), "expires_at": (when + dt.timedelta(hours=cfg["approval_catchup_hours"])).isoformat(),
                   "result": None})


def cancel(by):
    a = read()
    if not a or a["status"] != "pending":
        raise park.Refused("Nothing pending to cancel.")
    a.update(status="cancelled", result=f"Cancelled by {by}.")
    return _write(a)


def _stop(a, status, text, alert=True):
    a.update(status=status, result=text, finished_at=store.iso())
    _write(a)
    if alert:
        alerts.raise_alert(KEY, f"The approved park of {a['domain']} did not finish: {text}", grace_min=0)
    return a


def tick(source, cfg, bench_rows, now=None, sleep=None):
    """Called every half minute. Does nothing unless a pending approval is due. Never raises. -> the approval or None."""
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        a = read()
        if not a:
            return None
        if a["status"] == "running":
            started = dt.datetime.fromisoformat(a["started_at"])
            if (now - started).total_seconds() > 3600:          # the desk restarted mid-run: never rerun it by itself
                return _stop(a, "interrupted", "the desk stopped while it was running. Check the log, then run repark or the swap by hand.")
            return a
        if a["status"] != "pending" or now < dt.datetime.fromisoformat(a["run_at"]):
            return a if a["status"] == "pending" else None
        if now > dt.datetime.fromisoformat(a["expires_at"]):
            return _stop(a, "expired", "the desk was not running at the scheduled time, so nothing was done.", alert=False)
        return _run(a, source, cfg, bench_rows, sleep)
    except Exception as e:
        store.log(f"self-heal: approved park crashed: {str(e)[:300]}", "error")
        a = read()
        if a and a["status"] in ("pending", "running"):
            return _stop(a, "failed", "it crashed: " + str(e)[:160])
        return None


def _run(a, source, cfg, bench_rows, sleep):
    domain = a["domain"]
    a.update(status="running", started_at=store.iso())
    _write(a)                                                   # marked before anything changes: it can never run twice
    rows = bench_rows() if callable(bench_rows) else bench_rows
    by_id = {s["id"]: s for s in source.senders()}
    open_members = {c["id"]: source.campaign_sender_ids(c["id"]) for c in source.campaigns()
                    if str(c.get("status")).lower() in cycle.OPEN}
    if not swap.choose({"inboxes": 0}, rows, by_id, open_members):
        return _stop(a, "stopped", "no bench domain is ready, so nothing was parked. A park is never done without a replacement.")
    try:
        entry = park.park(source, cfg, domain, **({"sleep": sleep} if sleep else {}))
    except park.Refused as e:
        return _stop(a, "stopped", f"refused, nothing was changed: {e}")
    if entry["problems"]:
        return _stop(a, "stopped", "the park had problems, so no swap was made: " + "; ".join(entry["problems"])[:300])
    try:
        r = swap.swap_in(source, cfg, domain, rows, apply=True)
    except swap.Refused as e:
        return _stop(a, "stopped", f"parked cleanly, but the swap was refused: {e}. Attach a replacement by hand.")
    if r["problems"]:
        return _stop(a, "stopped", "parked, but the swap had problems: " + "; ".join(r["problems"])[:300])
    a.update(status="done", finished_at=store.iso(),
             result=f"Parked {domain} and swapped in {r['bench']} ({r['inboxes']} inboxes) to {len(r['attach'])} campaigns.")
    alerts.clear(KEY, quiet=True)
    return _write(a)
