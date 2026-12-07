"""The scheduler. One background thread ticks every minute:
  1. poll runs this app launched; close them out (slice done/split, account health)
  2. unless paused / dry run / breaker tripped: launch the next slice for any account that is due
"""
import datetime as dt
import json
import random
import threading
import time
import traceback
from zoneinfo import ZoneInfo

from . import alerts, clay, config, geo, pb, searchurl, slicer, store

TICK_S = 60
MAX_SLICE_ATTEMPTS = 3
STALL_HOURS = 3             # real runs take 30-60 minutes; one still "running" after this long is stuck on PhantomBuster's side
BREAKER_ACCOUNTS = 3        # this many accounts needing attention at once = stop everything


def local_now():
    return dt.datetime.now(ZoneInfo(config.TZ))


def _hm(s):
    h, m = s.split(":")
    return int(h), int(m)


def _window(s, key):
    try:
        return _hm(s[key])
    except (ValueError, AttributeError):             # a blank or mangled saved time must not stop the scheduler
        return _hm(store.DEFAULT_SETTINGS[key])


def in_window(t=None):
    s = store.settings()
    t = t or local_now()
    if s["weekdays_only"] and t.weekday() >= 5:
        return False
    return _window(s, "window_start") <= (t.hour, t.minute) < _window(s, "window_end")


def today_start_utc():
    t = local_now().replace(hour=0, minute=0, second=0, microsecond=0)
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def account_today(key):
    """(runs today, profiles today), counting every run on this account including hand-launched ones, for both the
    run limit and the profile budget: LinkedIn sees one account, whoever pressed the button."""
    r = store.q1("SELECT COUNT(*) n, COALESCE(SUM(got),0) got FROM runs WHERE account_key=? AND launched_at>=?",
                 (key, today_start_utc()))
    return r["n"], r["got"]


def sync_hand_runs():
    """Every 15 minutes, record runs someone launched by hand in PhantomBuster (chart, budget, coverage)."""
    last = store.kv_get("hand_sync_at")
    if last and store.now() - dt.datetime.fromisoformat(last) < dt.timedelta(minutes=15):
        return
    store.kv_set("hand_sync_at", store.iso())
    # First pass on a fresh database: whatever PhantomBuster already holds is history, not "new hand launches".
    backfill = not store.kv_get("runs_backfilled")
    added, failed = 0, False
    for a in store.q("SELECT * FROM accounts WHERE agent_id IS NOT NULL"):
        try:                                         # one unreadable account must not hide the others' runs
            n, unread_today = sync_account(a, backfill)
            added += n
            failed = failed or unread_today
        except Exception as e:
            failed = True
            store.log(f"{a['name']}: could not read hand-launched runs: {str(e)[:150]}", "warn")
    if backfill and not failed:
        store.kv_set("runs_backfilled", store.iso())
        store.log(f"first sync: {added} past PhantomBuster runs loaded as history")


def sync_account(a, backfill=False):
    """Record this account's finished PhantomBuster runs that the desk doesn't know about yet.
    Returns (how many were recorded, whether one of today's runs could not be read). An older run that can't be read is
    passed over, so it can never hold the account up."""
    added, unread_today = 0, False
    by_geo = None
    for c in pb.containers(a["agent_id"], limit=50 if backfill else 10):
        cid = str(c.get("id"))
        if c.get("status") != "finished" or store.q1("SELECT 1 FROM runs WHERE container_id=?", (cid,)):
            continue
        launched = dt.datetime.fromtimestamp((c.get("createdAt") or 0) / 1000, dt.timezone.utc)
        try:
            p = pb.parse_output(pb.output(cid))
        except pb.PBError as e:
            store.log(f"{a['name']}: could not read run {cid}: {str(e)[:150]}", "warn")
            unread_today = unread_today or store.iso(launched) >= today_start_utc()
            continue
        store.x("INSERT OR IGNORE INTO runs(account_key,container_id,url,launched_at,finished_at,status,exit_code,"
                "total,got,errors,source) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (a["key"], cid, p["url"], store.iso(launched), store.iso(), "finished" if c.get("exitCode") == 0 else "failed",
                 c.get("exitCode"), p["total"], p["got"], json.dumps(p["errors"]), "history" if backfill else "hand"))
        if p["url"] and p["got"] and p["saved"]:   # a run killed before saving didn't cover its counties
            if by_geo is None:
                by_geo = {r["geo_id"]: r["fips"] for r in
                          store.q("SELECT geo_id, fips FROM counties WHERE geo_id NOT IN ('', 'NONE')")}
            fips = [by_geo[g] for g, _ in searchurl.parse(p["url"])["regions"] if g in by_geo]
            if fips:
                store.x("UPDATE counties SET last_scraped=MAX(COALESCE(last_scraped,''), ?) WHERE fips IN (%s)"
                        % ",".join("?" * len(fips)), [store.iso(launched)] + fips)
        added += 1
        if not backfill:
            store.log(f"{a['name']}: hand-launched run recorded ({p['got']:,} profiles)")
    return added, unread_today


# ---- breaker -----------------------------------------------------------------------------------

def breaker():
    return store.kv_get("breaker")


def trip(reason):
    if not breaker():
        store.kv_set("breaker", {"reason": reason, "since": store.iso()})
        store.log(f"BREAKER TRIPPED: {reason}", "alert")
    alerts.raise_alert("breaker", f"all launches stopped: {reason}. Fix it, then press Reset on the page.",
                       grace_min=0, remind_h=12)


def reset_breaker():
    store.kv_set("breaker", None)
    store.kv_set("pb_api_fail", None)
    alerts.clear("breaker", "launches resumed")
    store.log("breaker reset")


# ---- account health ----------------------------------------------------------------------------

def set_attention(acct, note):
    store.x("UPDATE accounts SET status='attention', status_note=?, status_since=? WHERE key=?",
            (note, store.iso(), acct["key"]))
    store.log(f"{acct['name']}: needs attention: {note}", "warn")


def set_ok(acct):
    if acct["status"] == "attention":
        store.log(f"{acct['name']}: healthy again")
    store.x("UPDATE accounts SET status='ok', status_note=NULL, status_since=NULL, fail_streak=0 WHERE key=?",
            (acct["key"],))
    alerts.clear(f"acct:{acct['key']}")
    alerts.clear(f"memory:{acct['key']}", quiet=True)
    alerts.clear(f"stall:{acct['key']}", quiet=True)


def retry_attention():
    """An account in attention gets one fresh try each morning: if the rep fixed the login, it heals."""
    for a in store.q("SELECT * FROM accounts WHERE enabled=1 AND status='attention'"):
        if a["status_since"] and a["status_since"] < today_start_utc() and in_window():
            store.x("UPDATE accounts SET status='ok', fail_streak=1 WHERE key=?", (a["key"],))
            store.log(f"{a['name']}: retrying after yesterday's problem")


def health_checks():
    accts = store.q("SELECT * FROM accounts WHERE enabled=1")
    bad = [a for a in accts if a["status"] == "attention"]
    for a in bad:
        alerts.raise_alert(f"acct:{a['key']}", f"{a['name']}'s phantom is stuck: {a['status_note']}", grace_min=60)
    # The alert stays until a run actually succeeds (set_ok). The morning retry alone does not clear it: it marks the
    # account ok with a fail streak, so the 10am check still hears about it. A switched-off account stops alerting.
    for a in store.q("SELECT * FROM accounts"):
        if not a["enabled"] or (a["status"] != "attention" and not a["fail_streak"]):
            alerts.clear(f"acct:{a['key']}")
    if len(bad) >= BREAKER_ACCOUNTS:
        trip(f"{len(bad)} accounts failing at once ({', '.join(a['name'] for a in bad)})")


# ---- polling -----------------------------------------------------------------------------------

def poll():
    for run in store.q("SELECT * FROM runs WHERE status IN ('launched','running') AND source='desk'"):
        try:                                         # one unreadable run must not stop the others, or all launches
            _poll_one(run)
        except Exception as e:
            store.log(f"poll {run['container_id']}: {str(e)[:200]}", "warn")
            if _hours_since(run["launched_at"]) >= STALL_HOURS:
                stalled(run, "could not be read from PhantomBuster", stop=False)


def _poll_one(run):
    c = pb.container(run["container_id"])
    if c.get("status") in ("running", "starting", "queued"):
        if _hours_since(run["launched_at"]) >= STALL_HOURS:
            stalled(run)
        elif run["status"] != "running":
            store.x("UPDATE runs SET status='running' WHERE id=?", (run["id"],))
        return
    finish(run, c)


def _hours_since(iso):
    try:
        return (store.now() - dt.datetime.fromisoformat(iso)).total_seconds() / 3600
    except (TypeError, ValueError):
        return 0


def stalled(run, why="was still reported running", stop=True):
    """PhantomBuster still calls this run 'running' long after any real run would be over (it has happened: a run showed
    running for five days with no output while the phantom itself was idle). Free the account: ask PhantomBuster to stop,
    fail the run, put the slice back in line, and raise an alert so the daily check hears about it."""
    acct = store.q1("SELECT * FROM accounts WHERE key=?", (run["account_key"],))
    sl = store.q1("SELECT * FROM slices WHERE id=?", (run["slice_id"],))
    hrs = round(_hours_since(run["launched_at"]))
    if stop:                                         # not for unreadable runs: stopping could hit a newer, good run
        try:
            pb.stop(acct["agent_id"])
        except pb.PBError as e:
            store.log(f"{acct['name']}: stop request failed: {str(e)[:150]}", "warn")
    store.x("UPDATE runs SET status='failed', finished_at=?, errors=? WHERE id=?",
            (store.iso(), json.dumps([f"stalled: the run {why} after {hrs} hours"]), run["id"]))
    if sl:
        store.x("UPDATE slices SET status='pending', attempts=COALESCE(attempts,0)+1, note=? WHERE id=?",
                (f"run stalled on PhantomBuster after {hrs}h", sl["id"]))
    store.log(f"{acct['name']}: run {run['container_id']} {why} after {hrs} hours; cleared it, slice {run['slice_id']} goes back in line", "warn")
    alerts.raise_alert(f"stall:{acct['key']}", f"{acct['name']}'s PhantomBuster run was stuck: it {why} after {hrs} hours. The desk cleared it "
                       "and will try again.", grace_min=0, remind_h=24)
    _schedule_next(acct["key"], (10, 30))


def finish(run, c):
    acct = store.q1("SELECT * FROM accounts WHERE key=?", (run["account_key"],))
    sl = store.q1("SELECT * FROM slices WHERE id=?", (run["slice_id"],))
    p = pb.parse_output(pb.output(run["container_id"]))
    exit_code = c.get("exitCode")
    ok = exit_code == 0 and p["saved"] and not p["login_problem"]
    store.x("UPDATE runs SET status=?, finished_at=?, exit_code=?, total=?, got=?, errors=? WHERE id=?",
            ("finished" if ok else "failed", store.iso(), exit_code, p["total"], p["got"], json.dumps(p["errors"]),
             run["id"]))
    _check_results_name(acct, run, p["csv"])
    if p["storage_full"]:
        store.kv_set("pb_storage_full", store.iso())
    if exit_code == 0 and p["already_processed"] and not p["login_problem"]:
        store.x("UPDATE runs SET status='finished' WHERE id=?", (run["id"],))
        slicer.record_skipped(sl)
        store.log(f"{acct['name']}: slice {sl['id']} was already processed by PhantomBuster, marked done")
        set_ok(acct)
    elif ok:
        res = slicer.record_result(sl, p["total"], p["got"])
        store.log(f"{acct['name']}: slice {sl['id']} {res}, {p['got']:,} profiles of {p['total'] or 0:,}")
        set_ok(acct)
    else:
        attempts = (sl["attempts"] or 0) + 1
        store.x("UPDATE slices SET status=?, attempts=?, note=? WHERE id=?",
                ("failed" if attempts >= MAX_SLICE_ATTEMPTS else "pending", attempts,
                 ("; ".join(p["errors"]) or str(c.get("endType") or ""))[:300], sl["id"]))
        streak = (acct["fail_streak"] or 0) + 1
        if p["out_of_memory"]:
            alerts.raise_alert(f"memory:{acct['key']}", f"{acct['name']}'s phantom ran out of memory before saving, so that "
                               "run's profiles were lost. Check its results file in PhantomBuster.", grace_min=0, remind_h=24)
        store.x("UPDATE accounts SET fail_streak=? WHERE key=?", (streak, acct["key"]))
        if p["login_problem"]:
            set_attention(acct, "LinkedIn login expired or disconnected. "
                                f"{acct['name']} should open LinkedIn in Chrome and re-sync the PhantomBuster extension.")
        elif streak >= 2:
            set_attention(acct, f"{streak} failed runs in a row ({(p['errors'] or [c.get('endType')])[0]})")
        else:
            why = pb.MEMORY_ERROR if p["out_of_memory"] else c.get("endType")
            store.log(f"{acct['name']}: run failed ({why}), slice {sl['id']} goes back in line", "warn")
    _schedule_next(acct["key"], (10, 30))


def _schedule_next(key, gap_min):
    t = store.now() + dt.timedelta(minutes=random.randint(*gap_min))
    store.x("UPDATE accounts SET next_launch_at=? WHERE key=?", (store.iso(t), key))


# ---- launching ---------------------------------------------------------------------------------

def plan_for(acct, split=True):
    """What this account would launch next: (slice, url, counties) or None. `split=False` only looks: the page uses
    it so that viewing never changes the queue."""
    if not acct["region_id"]:
        return None
    sl = slicer.next_ready(acct["region_id"]) if split else slicer.peek(acct["region_id"])
    if not sl:
        return None
    cs = slicer.counties_for(sl)
    titles = json.loads(sl["titles"]) if sl["titles"] else store.settings()["titles"]
    url = searchurl.build(titles, [(c["geo_id"], c["linkedin_text"]) for c in cs],
                          json.loads(sl["bands"]))
    return sl, url, cs


def due(acct):
    s = store.settings()
    if acct["status"] != "ok" or not acct["enabled"] or not in_window():
        return False
    if clay.held(acct["key"]):          # its Clay table is (nearly) full: more leads would be lost
        return False
    n, got = account_today(acct["key"])
    if n >= s["max_launches_per_day"] or got >= acct["daily_budget"]:
        return False
    # A second run only fits if its expected size keeps today near the budget (a run can't be cut short
    # without leaving its slice half done), so one big slice a day, or several small ones.
    if got:
        sl = slicer.next_slice(acct["region_id"]) if acct["region_id"] else None
        if sl and got + min(slicer.current_est(sl), slicer.SN_CAP) > acct["daily_budget"] * 1.25:
            return False
    if store.q1("SELECT 1 FROM runs WHERE account_key=? AND status IN ('launched','running')", (acct["key"],)):
        return False
    nla = acct["next_launch_at"]
    if not nla or nla < today_start_utc():
        # first look today: spread the morning launches over 90 minutes so accounts don't fire together
        _schedule_next(acct["key"], (0, 90))
        return False
    return store.now() >= dt.datetime.fromisoformat(nla)


_launch_locks = {}


def results_name(acct):
    """A new PhantomBuster results file every month. One file that grows forever gets the phantom killed for memory
    while saving, and that run's profiles are lost (Blake, 2026-12-07)."""
    return f"{acct['key']}-{local_now():%Y-%m}"


def _check_results_name(acct, run, saved_as):
    """The run log names the file it saved. If it isn't the one asked for, the file is still growing: say so."""
    want = store.kv_get(f"csv:{acct['key']}")
    if not (saved_as or "").endswith(".csv") or not want or want["cid"] != str(run["container_id"]):
        return
    key = f"resultsfile:{acct['key']}"
    if want["name"] in saved_as:
        alerts.clear(key, quiet=True)
    else:
        store.log(f"{acct['name']}: PhantomBuster did not use the results file {want['name']}", "warn")
        alerts.raise_alert(key, f"{acct['name']}'s phantom ignored this month's results file name, so its file keeps "
                                "growing and can run out of memory.", grace_min=0, remind_h=24)


def launch_one(acct):
    """Launch this account's next slice. Returns None when a run started, else why it didn't (in plain words).
    One launch per account at a time, so a double click or a click during a scheduler tick can't start two."""
    lock = _launch_locks.setdefault(acct["key"], threading.Lock())
    if not lock.acquire(blocking=False):
        return "A launch is already in progress for this account."
    try:
        return _launch(acct)
    finally:
        lock.release()


def _launch(acct):
    if store.q1("SELECT 1 FROM runs WHERE account_key=? AND status IN ('launched','running')", (acct["key"],)):
        return "A run is already going for this account."
    plan = plan_for(acct)
    if not plan and slicer.maybe_restart(acct["region_id"]):
        plan = plan_for(acct)
    if not plan:
        return "Nothing is queued for this account's region."
    sl, url, cs = plan
    try:
        latest = pb.containers(acct["agent_id"], limit=1)
        if latest and latest[0].get("status") == "running":
            age_h = (time.time() * 1000 - (latest[0].get("createdAt") or time.time() * 1000)) / 3.6e6
            if age_h < STALL_HOURS:                          # a rep launched it by hand; wait
                _schedule_next(acct["key"], (20, 40))
                return "PhantomBuster already has a run going for this account."
            store.log(f"{acct['name']}: ignoring a PhantomBuster run that has said 'running' for {round(age_h)} hours", "warn")
        arg = pb.agent_argument(acct["agent_id"])
        name = results_name(acct)
        arg.update({"inputType": "salesNavigatorSearchUrl", "salesNavigatorSearchUrl": url,
                    "numberOfProfiles": 2500, "numberOfResultsPerSearch": 2500, "csvName": name})
        cid = pb.launch(acct["agent_id"], arg)
    except pb.PBError as e:
        _api_failure(e)
        _schedule_next(acct["key"], (15, 30))
        return f"PhantomBuster did not confirm the launch: {str(e)[:200]}"
    store.kv_set("pb_api_fail", None)
    store.kv_set(f"csv:{acct['key']}", {"cid": cid, "name": name})
    alerts.clear("pb_api")
    store.x("UPDATE slices SET status='running', started_at=COALESCE(started_at, ?) WHERE id=?", (store.iso(), sl["id"]))
    store.x("INSERT INTO runs(account_key,slice_id,container_id,url,launched_at,status) VALUES(?,?,?,?,?,'launched')",
            (acct["key"], sl["id"], cid, url, store.iso()))
    names = ", ".join(c["linkedin_text"].split(",")[0] for c in cs[:3]) + (f" +{len(cs) - 3}" if len(cs) > 3 else "")
    store.log(f"{acct['name']}: launched slice {sl['id']} ({names}; bands {','.join(json.loads(sl['bands']))}; "
              f"est {sl['est']:,}" + (f"; titles {', '.join(json.loads(sl['titles']))}" if sl["titles"] else "") + ")")
    return None


def _api_failure(e):
    f = store.kv_get("pb_api_fail") or {"since": store.iso(), "count": 0}
    f["count"] += 1
    f["last"] = str(e)[:300]
    store.kv_set("pb_api_fail", f)
    store.log(f"PhantomBuster API error: {e}", "warn")
    alerts.raise_alert("pb_api", f"PhantomBuster API keeps failing: {f['last']}", grace_min=60)
    if f["count"] >= 10:
        trip("PhantomBuster API failed 10 times in a row")


def tick():
    s = store.settings()
    if config.PB_API_KEY:
        poll()
        sync_hand_runs()
    retry_attention()
    health_checks()
    clay.check()
    if s["paused"] or s["dry_run"] or breaker() or not config.PB_API_KEY:
        return
    for acct in store.q("SELECT * FROM accounts WHERE enabled=1 ORDER BY key"):
        try:
            if not due(acct):
                continue
            try:
                unread = sync_account(acct)[1]   # a run someone just finished by hand counts toward today's limit
            except pb.PBError as e:          # can't tell what already ran today: don't launch blind
                _api_failure(e)
                _schedule_next(acct["key"], (15, 30))
                continue
            if unread:
                _schedule_next(acct["key"], (15, 30))
                continue
            if due(acct):
                launch_one(acct)
        except Exception:
            store.log(f"{acct['name']}: launch check crashed: " + traceback.format_exc()[-600:], "error")


def loop():
    from .jobs import doordash
    while True:
        try:
            tick()
            store.kv_set("heartbeat", store.iso())
        except Exception:
            store.log("tick crashed: " + traceback.format_exc()[-800:], "error")
        try:
            geo.fill_some()
        except Exception:
            store.log("geo fill crashed: " + traceback.format_exc()[-400:], "error")
        try:
            doordash.maybe_run()
        except Exception:
            store.log("doordash job crashed: " + traceback.format_exc()[-800:], "error")
        time.sleep(TICK_S)


def start():
    threading.Thread(target=loop, daemon=True, name="scheduler").start()
