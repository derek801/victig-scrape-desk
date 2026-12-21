"""Exercise the scheduler end to end against a fake PhantomBuster (no network, throwaway database).

Covers: launch in window, run polling, done / overflow split / capped slices, a login failure putting an
account in attention, the next-morning retry, the breaker, hand-run import, and region restart.
    python scripts/simulate.py
"""
import datetime as dt
import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["PB_API_KEY"] = "fake"
os.environ["RUN_SCHEDULER"] = "0"
# Never let a test touch real services: config would otherwise pick these up from .env.local and the
# alert tests would post to the real Google Chat space.
for _k in ("GOOGLE_CHAT_WEBHOOK", "SLACK_ALERT_WEBHOOK", "BISON_KEY_VICTIG", "HYPERTIDE_API_KEY", "ALERTS_MUTED"):
    os.environ[_k] = ""
os.environ["PUBLIC_URL"] = "https://desk.example.test"

from app import alerts, clay, config, health, inbox, ordering, pb, rotation, runner, seed, slicer, store  # noqa: E402

import requests  # noqa: E402


def _no_network(*a, **k):
    raise RuntimeError("simulate.py must not call the network")


requests.get = requests.post = requests.put = requests.patch = requests.delete = requests.request = _no_network

STATE = {"next": 1000, "containers": {}, "script": {}}


def fake_launch(agent_id, argument):
    STATE["next"] += 1
    cid = str(STATE["next"])
    STATE["containers"][cid] = {"agent": agent_id, "url": argument["salesNavigatorSearchUrl"], "status": "running"}
    return cid


def fake_container(cid):
    c = STATE["containers"][cid]
    return {"id": cid, "status": c["status"], "exitCode": c.get("exit", 0), "endType": c.get("endType", "finished")}


def fake_output(cid):
    c = STATE["containers"][cid]
    if c.get("login"):
        return "[error]❌ Session cookie not valid anymore. Please log in to LinkedIn to get a new one.\n"
    if c.get("already"):
        return f"{c['url']}\n[info_]ℹ️ This search has already been processed.\n"
    total = c.get("total", 1500)
    got = min(total, 2500)
    return (f"{c['url']}\n[info_]ℹ️ Total results count: {total}.\n[done_]✅ Got 25 leads from page 1. ({got} this launch)\n"
            "[error]❌ Your organization has reached the limit of 100,000 leads.\n[done_]✅ CSV saved at x\n"
            "[done_]✅ Data successfully saved!\n")


pb.launch = fake_launch
pb.container = fake_container
pb.output = fake_output
pb.containers = lambda agent_id, limit=20: []
pb.agent_argument = lambda agent_id: {"identities": [{"identityId": "x"}], "numberOfProfiles": 2500}
runner.in_window = lambda t=None: True


def finish_all(**kw):
    for c in STATE["containers"].values():
        if c["status"] == "running":
            c.update(status="finished", **kw)


def force_due():
    store.x("UPDATE accounts SET next_launch_at=?", (store.iso(store.now() - dt.timedelta(minutes=1)),))


SN = slicer.SN_CAP


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        sys.exit(1)


seed.seed()
store.save_settings({"dry_run": False})
# today's real hand-launched runs count against the budget (Brent ran 1,791 today); start from a clean day
store.x("DELETE FROM runs WHERE launched_at>=?", (runner.today_start_utc(),))

# 1. due accounts launch once each
force_due()
runner.tick()
running = store.q("SELECT * FROM runs WHERE source='desk' AND status='launched'")
check(len(running) == 5, f"5 enabled accounts launched ({len(running)})")
runner.tick()
check(len(store.q("SELECT * FROM runs WHERE source='desk'")) == 5, "no second launch while a run is going")

# 2. normal finish -> slice done, profiles counted
finish_all(total=1500)
runner.tick()
done = store.q("SELECT * FROM slices WHERE status='done'")
check(len(done) == 5, f"5 slices done ({len(done)})")
n, got = runner.account_today("max")
check(got >= 1500 and n == 1, f"max today: {n} launch, {got} profiles")

# 2b. one run a day by default: even with budget left, there is no second run
check(store.settings()["max_launches_per_day"] == 1, "default is one launch per account per day")
store.x("UPDATE accounts SET daily_budget=6000")
force_due()
runner.tick()
check(len(store.q("SELECT * FROM runs WHERE source='desk' AND status='launched'")) == 0, "no second run the same day with the default limit")

# 3. overflow -> split into two pending children right behind it (limit raised and budget raised so a 2nd run fits)
store.save_settings({"max_launches_per_day": 3})
force_due()
runner.tick()
finish_all(total=4000)
runner.tick()
split = store.q("SELECT * FROM slices WHERE status IN ('split','capped')")
kids = store.q("SELECT * FROM slices WHERE parent_id IS NOT NULL")
check(len(split) == 5, f"overflowing slices split or capped ({len(split)})")
for a in store.q("SELECT * FROM accounts WHERE enabled=1"):
    nxt = slicer.next_slice(a["region_id"])
    parent = [s for s in split if s["region_id"] == a["region_id"]][0]
    if parent["status"] == "split":
        check(nxt["parent_id"] == parent["id"], f"{a['key']}: next slice is a child of the split one")

for parent in [s for s in split if s["status"] == "split"]:
    ch = [k for k in kids if k["parent_id"] == parent["id"]]
    pc, pb_ = json.loads(parent["counties"]), json.loads(parent["bands"])
    cc = [json.loads(k["counties"]) for k in ch]
    cb = [json.loads(k["bands"]) for k in ch]
    check(len(ch) == 2, f"slice {parent['id']} split into two children")
    if len(pc) > 1:
        check(all(b == pb_ for b in cb) and sorted(sum(cc, [])) == sorted(pc) and all(cc),
              f"slice {parent['id']}: multi-county overflow splits counties, keeps bands")
    elif len(pb_) > 1:
        check(all(c == pc for c in cc) and sum(cb, []) == pb_ and all(cb),
              f"slice {parent['id']}: single-county overflow splits headcount bands")
    else:
        ct = [json.loads(k["titles"]) for k in ch]
        check(all(c == pc for c in cc) and all(b == pb_ for b in cb) and all(ct)
              and sorted(sum(ct, [])) == sorted(store.settings()["titles"]),
              f"slice {parent['id']}: one county+band overflow splits title groups")

# 4. daily budget: with 2,000/day and ~4,000 already scraped, nothing more launches
store.x("UPDATE accounts SET daily_budget=2000")
force_due()
runner.tick()
check(not store.q("SELECT 1 FROM runs WHERE status='launched'"), "budget reached: nothing launched")

# 5. login failure -> attention; slice back in line
store.x("DELETE FROM runs WHERE source='desk'")   # pretend it's a new day
force_due()
runner.tick()
launched = store.q("SELECT * FROM runs WHERE status='launched'")
bad = launched[0]
STATE["containers"][bad["container_id"]]["login"] = True
STATE["containers"][bad["container_id"]]["exit"] = 1
finish_all()
runner.tick()
a = store.q1("SELECT * FROM accounts WHERE key=?", (bad["account_key"],))
check(a["status"] == "attention" and "LinkedIn" in a["status_note"], f"{a['key']} needs attention: {a['status_note'][:60]}")
sl = store.q1("SELECT * FROM slices WHERE id=?", (bad["slice_id"],))
check(sl["status"] == "pending" and sl["attempts"] == 1, "failed slice back to pending")

# 6. three accounts failing -> breaker
for key in [k["key"] for k in store.q("SELECT key FROM accounts WHERE enabled=1 AND status='ok'")][:2]:
    runner.set_attention(store.q1("SELECT * FROM accounts WHERE key=?", (key,)), "test")
runner.tick()
check(bool(runner.breaker()), "breaker tripped with 3 accounts down")
store.x("DELETE FROM runs WHERE source='desk' AND status='launched'")
force_due()
before = len(store.q("SELECT * FROM runs"))
runner.tick()
check(len(store.q("SELECT * FROM runs")) == before, "no launches while breaker is tripped")
runner.reset_breaker()

# 7. next-morning retry heals an attention account
store.x("UPDATE accounts SET status_since=? WHERE status='attention'", (store.iso(store.now() - dt.timedelta(days=1)),))
runner.retry_attention()
check(not store.q("SELECT 1 FROM accounts WHERE status='attention'"), "attention accounts retried next morning")

# 8. region restart when the queue is empty and the gap has passed
rid = 2
store.x("UPDATE slices SET status='done', started_at=? WHERE region_id=? AND status='pending'",
        (store.iso(store.now() - dt.timedelta(days=40)), rid))
check(slicer.maybe_restart(rid), "empty region restarts after the re-scrape gap")
check(store.q1("SELECT cycle FROM regions WHERE id=?", (rid,))["cycle"] == 2 and slicer.next_slice(rid), "cycle 2 queued")

# 9. dry run launches nothing
store.save_settings({"dry_run": True})
store.x("DELETE FROM runs WHERE status='launched'")
force_due()
before = len(store.q("SELECT * FROM runs"))
runner.tick()
check(len(store.q("SELECT * FROM runs")) == before, "dry run: nothing launched")

# 10. learning + launch guard: a county measured big is re-estimated big; an over-cap slice is split before launch
slicer.build_cycle(rid, 2)
sl = slicer.next_slice(rid)
fips0 = json.loads(sl["counties"])
pops = {c["fips"]: c["population"] for c in slicer.counties_for(sl)}
slicer._learn_counties(slicer.counties_for(sl), json.loads(sl["bands"]), 40 * SN)
check(slicer.current_est(sl) > SN * 2, "measured county ratio raises the slice estimate")
ready = slicer.next_ready(rid)
if len(fips0) > 1 or len(json.loads(sl["bands"])) > 1:
    check(ready["id"] != sl["id"] and store.q1("SELECT status FROM slices WHERE id=?", (sl["id"],))["status"] == "split",
          "over-cap slice split before launch")
    check(ready["parent_id"] is not None and (ready["est"] <= SN or (len(json.loads(ready["counties"])) == 1
          and len(json.loads(ready["bands"])) == 1)), "what launches next is a descendant, under the cap")

# 10b. one run a day: a small slice takes in later queued slices (same county other bands, or same bands other
# counties) up to ~85% of target, and leaves alone ones that would push it over
cyc = store.q1("SELECT cycle FROM regions WHERE id=?", (rid,))["cycle"]
store.x("DELETE FROM slices WHERE region_id=? AND cycle=? AND status='pending'", (rid, cyc))
small = [r["fips"] for r in store.q("SELECT fips FROM counties WHERE region_id=? AND geo_id NOT IN ('','ERR','NONE') "
                                     "ORDER BY population LIMIT 3", (rid,))]
bigc = store.q1("SELECT fips FROM counties WHERE region_id=? AND geo_id NOT IN ('','ERR','NONE') ORDER BY population DESC "
                "LIMIT 1", (rid,))["fips"]
store.x("DELETE FROM county_ratio WHERE fips IN (%s)" % ",".join("?" * 4), small + [bigc])
mkq = [([small[0]], ["E"]), ([bigc], ["D", "E", "F", "G", "H", "I"]), ([small[0]], ["F"]), ([small[1]], ["E"]),
       ([small[2]], ["D"])]
store.xmany("INSERT INTO slices(region_id,cycle,seq,counties,bands,est,status) VALUES(?,?,?,?,?,?,'pending')",
            [(rid, cyc, 1000 + i, json.dumps(c), json.dumps(b), 1, ) for i, (c, b) in enumerate(mkq)])
first = slicer.next_slice(rid)
ready = slicer.next_ready(rid)
check(ready["id"] == first["id"] and json.loads(ready["bands"]) == ["E", "F"] and json.loads(ready["counties"]) == [small[0]],
      f"small slice took in the same county's other band ({ready['counties']} {ready['bands']})")
st = {json.dumps([json.loads(r["counties"]), json.loads(r["bands"])]): r["status"]
      for r in store.q("SELECT counties,bands,status FROM slices WHERE region_id=? AND cycle=? AND seq>=1000", (rid, cyc))}
check(st[json.dumps([[small[0]], ["F"]])] == "merged", "the folded slice is closed as merged")
check(st[json.dumps([[small[2]], ["D"]])] == "pending", "a slice with different bands is left in line")
check(st[json.dumps([[bigc], ["D", "E", "F", "G", "H", "I"]])] == "pending",
      "a slice too big to fit is left in line")
check(ready["est"] <= store.settings()["target_results"] * slicer.FILL_TO, f"merged estimate stays under the fill goal ({ready['est']})")
store.x("DELETE FROM slices WHERE region_id=? AND cycle=? AND seq>=1000", (rid, cyc))

# 11. PhantomBuster refuses an already-processed search: slice done, account stays healthy
runner.reset_breaker()
store.save_settings({"dry_run": False})
store.x("UPDATE accounts SET status='ok', fail_streak=0")
store.x("DELETE FROM runs WHERE source='desk'")
force_due()
runner.tick()
r = store.q1("SELECT * FROM runs WHERE status='launched' ORDER BY id LIMIT 1")
STATE["containers"][r["container_id"]]["already"] = True
finish_all()
runner.tick()
a = store.q1("SELECT * FROM accounts WHERE key=?", (r["account_key"],))
check(a["status"] == "ok" and a["fail_streak"] == 0, "already-processed run does not fail the account")
check(store.q1("SELECT status FROM slices WHERE id=?", (r["slice_id"],))["status"] == "done", "already-processed slice closed as done")

# 12. first sync on a fresh database loads PhantomBuster's old runs as history, not "hand-launched"
def fake_hand(cid):
    STATE["containers"][cid] = {"agent": "x", "url": "https://www.linkedin.com/sales/search/people?query=x", "status": "finished"}
    return {"id": cid, "status": "finished", "exitCode": 0, "createdAt": int(dt.datetime.now().timestamp() * 1000) - 86400000 * 3}


pb.containers = lambda agent_id, limit=20: [fake_hand("9001")] if agent_id == "6910468073602201" else []
store.kv_set("runs_backfilled", None)
store.kv_set("hand_sync_at", None)
runner.sync_hand_runs()
r = store.q1("SELECT * FROM runs WHERE container_id='9001'")
check(r and r["source"] == "history", "first sync stores old PhantomBuster runs as history")
check(not store.q("SELECT 1 FROM events WHERE text LIKE '%hand-launched%' AND ts>=?", (store.iso(store.now() - dt.timedelta(minutes=1)),)),
      "first sync logs no hand-launched runs")
pb.containers = lambda agent_id, limit=20: [fake_hand("9002")] if agent_id == "6910468073602201" else []
store.kv_set("hand_sync_at", None)
runner.sync_hand_runs()
check(store.q1("SELECT source FROM runs WHERE container_id='9002'")["source"] == "hand", "later runs still count as hand-launched")

# 13. title-group splitting ends in a cap; big counties get the estimate uplift until measured
solo = store.q1("SELECT * FROM slices WHERE status='pending' AND counties NOT LIKE '%,%' AND bands NOT LIKE '%,%' LIMIT 1")
if solo:
    t = ["Recruiter"]
    store.x("UPDATE slices SET titles=? WHERE id=?", (json.dumps(t), solo["id"]))
    solo = store.q1("SELECT * FROM slices WHERE id=?", (solo["id"],))
    check(slicer.record_result(solo, 9000, 2500) == "capped", "one county, band and title left: capped")
big, small = slicer.county_est("x", 1_000_000, ["D"], 1.0, {}), slicer.county_est("y", 400_000, ["D"], 1.0, {})
check(abs(big - small * 2.5 * 1.5) <= 3, "counties of 500k+ get the 1.5x estimate uplift until measured")

# 14. Clay table tracking: starting count + scraped since, alerts by level, replace restarts at zero
clay.ensure()
tabs = {t["account_key"]: t for t in clay.overview()}
check(len(tabs) == 5 and tabs["blake"]["url"] and tabs["blake"]["rows"] is None, "five Clay tables, Blake's linked, counts unset")
tid = tabs["max"]["id"]
clay.update(tid, {"rows": 40000})
store.x("INSERT INTO runs(account_key,container_id,launched_at,status,got,source) VALUES('max','clay-t1',?, 'finished', 2000, 'desk')",
        (store.iso(store.now() + dt.timedelta(minutes=1)),))
t = [x for x in clay.overview() if x["id"] == tid][0]
check(t["rows"] == 42000 and t["level"] == 80, "count = starting count + profiles scraped since (84% -> level 80)")
clay.check()
check(f"clay:{tid}:80" in alerts.open_alerts(), "80% alert raised")
clay.update(tid, {"rows": 44000})
clay.check()
open_ = alerts.open_alerts()
check(f"clay:{tid}:90" in open_ and f"clay:{tid}:80" not in open_, "crossing 90% replaces the 80% alert")
store.x("DELETE FROM runs WHERE container_id='clay-t1'")   # test run was stamped in the future
clay.replace(tid, "https://app.clay.com/workspaces/1/tables/t_new")
t2 = [x for x in clay.overview() if x["account_key"] == "max"][0]
check(t2["id"] != tid and t2["rows"] == 0 and not [k for k in alerts.open_alerts() if k.startswith(f"clay:{tid}:")],
      "duplicate: new table tracked from 0, old alerts cleared")
try:
    clay.update(t2["id"], {"url": "https://evil.example/x"})
    check(False, "non-Clay link rejected")
except ValueError:
    check(True, "non-Clay link rejected")
clay.update(t2["id"], {"rows": 49500})
check(clay.held("max") and not clay.held("blake"), "table at 99%: that account's launches are held")
runner.in_window = lambda t=None: True
store.x("UPDATE accounts SET status='ok', enabled=1, next_launch_at=?, daily_budget=2000 WHERE key='max'", (store.iso(store.now() - dt.timedelta(minutes=5)),))
store.x("DELETE FROM runs WHERE account_key='max' AND source='desk'")
check(not runner.due(store.q1("SELECT * FROM accounts WHERE key='max'")), "held account is not due")
clay.update(t2["id"], {"rows": 100})
check(not clay.held("max") and runner.due(store.q1("SELECT * FROM accounts WHERE key='max'")), "hold lifts once the count is back down")
store.x("UPDATE accounts SET enabled=0 WHERE key='blake'")
check("blake" not in {x["account_key"] for x in clay.overview()} and "max" in {x["account_key"] for x in clay.overview()},
      "a paused account's Clay table is hidden; the others stay")
store.x("UPDATE accounts SET enabled=1 WHERE key='blake'")
check("blake" in {x["account_key"] for x in clay.overview()}, "switching the account back on shows its table again")

# 14b. a run PhantomBuster never ends (it showed "running" for five days) is cleared by the watchdog, not waited on forever
finish_all(total=1500)
runner.tick()
store.x("DELETE FROM runs WHERE account_key='max' AND source='desk'")
store.x("UPDATE accounts SET status='ok', enabled=1, daily_budget=100000 WHERE key='max'")
store.save_settings({"max_launches_per_day": 50})
store.kv_set("alerts_open", {})
stops = []
pb.stop = lambda agent_id: stops.append(agent_id) or {"alreadyStopped": True}
force_due()
runner.tick()
zr = store.q1("SELECT * FROM runs WHERE account_key='max' AND source='desk' AND status IN ('launched','running')")
check(zr is not None, "max launched a run that will never finish")
runner.tick()
check(store.q1("SELECT status FROM runs WHERE id=?", (zr["id"],))["status"] == "running" and not stops, "a run that is only minutes old is left alone")
store.x("UPDATE runs SET launched_at=? WHERE id=?", (store.iso(store.now() - dt.timedelta(hours=4)), zr["id"]))
runner.tick()
zz = store.q1("SELECT * FROM runs WHERE id=?", (zr["id"],))
check(zz["status"] == "failed" and "stalled" in zz["errors"] and stops, "after 3 hours: stop requested, run failed as stalled")
check(store.q1("SELECT status FROM slices WHERE id=?", (zr["slice_id"],))["status"] == "pending", "its slice goes back in line")
check("max" in " ".join(a["text"].lower() for a in alerts.due_alerts().values()) or any("stuck" in a["text"] for a in alerts.due_alerts().values()),
      "an alert tells the daily check the automation was stuck")
check(store.q1("SELECT status FROM accounts WHERE key='max'")["status"] == "ok", "the account is not blocked or sent to 'needs attention'")
now_ms = store.now().timestamp() * 1000
pb.containers = lambda agent_id, limit=20: [{"id": "old", "status": "running", "createdAt": now_ms - 100 * 3.6e6}]
force_due()
runner.tick()
check(store.q1("SELECT 1 FROM runs WHERE account_key='max' AND source='desk' AND status IN ('launched','running')") is not None,
      "a phantom whose latest run has said 'running' for 100 hours no longer blocks new launches")
pb.containers = lambda agent_id, limit=20: [{"id": "fresh", "status": "running", "createdAt": now_ms - 1 * 3.6e6}]
finish_all(total=1500)
runner.tick()
force_due()
n_before = len(store.q("SELECT 1 FROM runs WHERE account_key='max' AND source='desk'"))
runner.tick()
check(len(store.q("SELECT 1 FROM runs WHERE account_key='max' AND source='desk'")) == n_before, "a recent 'running' run (a rep launched by hand) still makes the desk wait")
pb.containers = lambda agent_id, limit=20: []
check(not any("stuck" in a["text"] for a in alerts.due_alerts().values()), "the stall alert clears once a run finishes properly")

# 15. Inbox Health: lifetime bounce per domain, bands, grouped alerts, Google Chat card
def mk(i, dom, sent, bounced, status="Connected", replied=0):
    return {"id": i, "email": f"u{i}@{dom}", "status": status, "warmup_enabled": True, "daily_limit": 5,
            "emails_sent_count": sent, "bounced_count": bounced, "total_replied_count": replied}


fake = ([mk(i, "good.com", 200, 2, replied=4) for i in range(10)] + [mk(100 + i, "warn.com", 200, 5, replied=2 if i < 6 else 1) for i in range(10)]
        + [mk(200 + i, "bad.com", 200, 8) for i in range(10)] + [mk(300 + i, "tiny.com", 10, 5) for i in range(3)]
        + [mk(400, "good.com", 200, 2, "Not connected")])
config.BISON_KEY_VICTIG = "x"
inbox.fetch_senders = lambda: fake
inbox.fetch_hypertide = lambda: {"bad.com": {"status": "NPC", "created": "2025-06-01", "tool": "Email Bison"}}
config.HYPERTIDE_API_KEY = "y"
inbox.fetch_warmup = lambda: {x["id"]: (92 if x["email"].endswith("good.com") else 70 if x["email"].endswith("warn.com") else 55) for x in fake}
inbox.fetch_dns = lambda d: {"spf": True, "dmarc": True, "mx": True, "dkim": True}
check(inbox.sync(), "inbox sync runs")
o = inbox.overview()
by = {d["domain"]: d for d in o["domains"]}
check(by["good.com"]["band"] == "ok" and by["warn.com"]["band"] == "warn" and by["bad.com"]["band"] == "critical"
      and by["tiny.com"]["band"] == "new", "lifetime bands: ok <2%, warning 2-3%, critical 3%+, too few sends ignored")
check(by["good.com"]["reply_band"] == "ok" and by["warn.com"]["reply_band"] == "warn" and by["bad.com"]["reply_band"] == "critical"
      and by["tiny.com"]["reply_band"] == "new", "reply bands: lower is worse (ok >=1.0%, warning 0.6-1.0%, critical <0.6%, too few sends ignored)")
check(by["good.com"]["reply_rate"] == 1.82 and by["warn.com"]["reply_rate"] == 0.8 and by["bad.com"]["reply_rate"] == 0.0,
      "reply rate = replies / sends for the whole domain")
check([d["domain"] for d in o["domains"]] == ["bad.com", "warn.com", "good.com", "tiny.com"],
      "domains sort by worst health score first, too-few-sends last")
hs = {d["domain"]: d["health"] for d in o["domains"]}
check(hs["good.com"]["zone"] == "healthy" and hs["bad.com"]["score"] < hs["warn.com"]["score"] < hs["good.com"]["score"]
      and hs["tiny.com"]["zone"] == "new" and hs["bad.com"]["drag"]["key"] == "reply" and hs["good.com"]["basis"] == "lifetime",
      "health score orders good > warn > bad; bad's biggest drag is reply rate; too few sends = new")
check(hs["good.com"]["coverage"] == 68 and o["zones"]["new"] == 1, "complaints and blacklists are unreadable and volume needs a window: coverage 68% of the scored weight; zone counts")
check(o["reply_rate"] is not None and o["reply_counts"] == {"critical": 1, "warn": 1, "ok": 1, "new": 1}, "overall reply rate and band counts")
check(by["bad.com"]["ht_status"] == "NPC" and o["disconnected"] == 1, "Hypertide status joined; disconnected counted")
check(alerts.due_alerts() == {}, "domain trouble raises no alerts: only the automation breaking does")

# 15b. canceled domains (Hypertide's list) stay in Bison but are left out of every number
check(len(inbox.canceled()) >= 43 and "victigweb.com" in inbox.canceled(), "Hypertide's list of 43 canceled domains is loaded")
before = inbox.overview()
store.kv_set("canceled_domains", ["bad.com"])
o2 = inbox.overview()
check("bad.com" not in {d["domain"] for d in o2["domains"]} and o2["mailboxes"] == before["mailboxes"] - 10 and o2["canceled"]["mailboxes"] == 10
      and o2["canceled"]["domains"] == 1, "a canceled domain drops out of the table, the mailbox totals and the retire list")
check(o2["reply_rate"] != before["reply_rate"] and o2["sent"] == before["sent"] - 2000, "and out of the fleet reply rate and send totals")
store.kv_set("canceled_domains", [])

# 16. daily snapshots give a trend: older day with a lower rate -> positive points, recent-sends rate
old_day = (dt.date.fromisoformat(inbox.today()) - dt.timedelta(days=7)).isoformat()
store.x("DELETE FROM inbox_history")
store.xmany("INSERT INTO inbox_history(day,domain,sent,bounced,mailboxes,connected,replied,interested,score) VALUES(?,?,?,?,?,?,?,?,?)",
            [(old_day, "bad.com", 1000, 20, 10, 10, 0, 0, 60.0), (old_day, "good.com", 2200, 22, 11, 10, 44, 0, 90.0)])
inbox.sync()
by = {d["domain"]: d for d in inbox.overview()["domains"]}
check(by["bad.com"]["health"]["recent"]["basis"] == "7d" and by["bad.com"]["health"]["zone"] == "retire"
      and any("bounce rate" in r for r in by["bad.com"]["health"]["hard_fail"]), "7-day window: 6% bounce over 1,000 sends is a hard-fail to Retire")
check(by["good.com"]["health"]["basis"] == "lifetime" and by["bad.com"]["health"]["trend"] is not None
      and by["bad.com"]["health"]["trend"] < 0, "too few sends in the window falls back to lifetime; score trend vs a week ago")
check(by["bad.com"]["trend"] and by["bad.com"]["trend"]["pp"] > 1.5 and by["bad.com"]["trend"]["days"] == 7
      and by["bad.com"]["recent_rate"] is not None, "trend: a worsening domain shows positive points and its recent-sends rate")
check(by["good.com"]["trend"] and abs(by["good.com"]["trend"]["pp"]) < 0.5, "trend: a steady domain stays flat")
check(len(store.q("SELECT 1 FROM inbox_history WHERE day=?", (inbox.today(),))) == 4, "one snapshot row per domain per day")
inbox.sync()
check(len(store.q("SELECT 1 FROM inbox_history WHERE day=?", (inbox.today(),))) == 4, "a second sync the same day replaces, not duplicates")

# 16b. scoring rules on plain numbers
FL = {"reply_rate": 1.0, "positive_rate": 0.2}
base = {"sent": 1000, "bounced": 5, "replied": 12, "interested": 3, "basis": "7d", "mailboxes": 10, "warmup": 95,
        "dns": {"spf": True, "dmarc": True, "mx": True, "dkim": True}, "util": 0.5}
r0 = health.score_domain(base, FL)
check(r0["zone"] == "healthy" and r0["score"] >= 90, "a clean domain at fleet reply rate scores Healthy")
r1 = health.score_domain({**base, "replied": 2, "interested": 0}, FL)
check(r1["score"] < r0["score"] and r1["drag"]["key"] == "reply", "low reply rate is the biggest drag and lowers the score")
rf = health.score_domain({**base, "replied": 10}, {**FL, "reply_good_pct": 1.0})
rf2 = health.score_domain({**base, "replied": 5}, {**FL, "reply_good_pct": 1.0})
check(rf["factors"]["reply"]["score"] == 100 and rf2["factors"]["reply"]["score"] < 60, "reply rate: 1% or more scores 100, half of that scores well below")
check(health.score_domain({**base, "complaint_pct": 0.35}, FL)["zone"] == "retire", "spam complaints at 0.3% hard-fail to Retire")
cap = health.score_domain({**base, "bounced": 25}, FL)
check(cap["zone"] == "danger" and cap["capped"], "2.5% bounce over a 7-day window caps the domain at Danger")
check(health.score_domain({**base, "bounced": 60}, FL)["zone"] == "retire", "6% bounce over a 7-day window hard-fails to Retire")
check(health.score_domain({**base, "dns": {"spf": False, "dmarc": False, "mx": True, "dkim": False}}, FL)["zone"] == "retire",
      "no SPF and no DMARC hard-fails")
check(health.score_domain({**base, "dns": {"error": "timeout"}}, FL)["zone"] == "healthy", "unreadable DNS is left out, not counted as a fail")
check(health.score_domain({**base, "basis": "lifetime", "bounced": 60}, FL)["zone"] != "retire", "lifetime numbers never hard-fail on bounce alone")
check(health.score_domain({**base, "blacklisted": True}, FL)["zone"] == "retire", "a major blacklist listing hard-fails")
check(health.score_domain({"sent": 0}, FL)["zone"] == "new", "no data = new")

# 18. rotation: a domain degrades -> Retire -> bench domain swapped in (dry, then live) -> refill flagged -> audit log
class FakeBison:
    def __init__(self):
        self.camps = {}      # sender id -> [campaign ids]
        self.calls = []

    def campaigns_of(self, sid):
        return list(self.camps.get(sid, []))

    def attach(self, cid, ids):
        self.calls.append(("attach", cid, list(ids)))

    def remove(self, cid, ids):
        self.calls.append(("remove", cid, list(ids)))
        return "removed"


class FakeHyper:
    def __init__(self, rows):
        self.rows = rows

    def pool(self):
        return self.rows

    # Backup Pool retire flow: scripted so tests can make Hypertide accept, wait or refuse
    state = "active_order"
    add_answers = None
    cancels = 0

    def classify(self, domain):
        return {"state": self.state, "order_id": "rec" + domain, "raw": {}}

    def order_of(self, domain):
        return "rec" + domain, "sub_1"

    def cancel(self, oid, sid):
        self.cancels += 1
        self.state = "cancelled_order"
        return True, "200 ok"

    def add_to_pool(self, oid):
        a = (self.add_answers or [(True, "201 added")]).pop(0)
        if a[0]:
            self.state = "in_pool"
        return a


store.x("DELETE FROM inbox_history")
store.kv_set("alerts_open", {})
store.kv_set("domain_lifecycle", {})
store.x("DELETE FROM rotation_log")
inbox.fetch_hypertide = lambda: {}
# fleet: 3 healthy domains, then one that degrades (bounces + zero replies), and a bench domain already in Bison
fleet = [mk(i, "a.com", 400, 4, replied=8) for i in range(10)] + [mk(100 + i, "b.com", 400, 4, replied=8) for i in range(10)] \
    + [mk(200 + i, "c.com", 400, 4, replied=8) for i in range(10)] + [mk(300 + i, "burnt.com", 400, 4, replied=8) for i in range(10)] \
    + [mk(500 + i, "bench1.com", 0, 0) for i in range(4)] + [mk(600 + i, "bench2.com", 0, 0) for i in range(4)]
inbox.fetch_senders = lambda: fleet
inbox.fetch_warmup = lambda: {x["id"]: 96 if x["email"].split("@")[1].startswith("bench1") else 60 if x["email"].split("@")[1].startswith("bench2") else 90 for x in fleet}
dns_ok = {"spf": True, "dmarc": True, "mx": True, "dkim": True}
inbox.fetch_dns = lambda d: dict(dns_ok)
store.save_settings({"rotation_mode": "dry", "rotation_daily_cap": 1, "bench_target": 3, "bench_min_score": 70, "rotation_mass_limit": 3})
bison = FakeBison()
for i in range(300, 310):
    bison.camps[i] = [7001, 7002]
hyper = FakeHyper([{"domain": "bench1.com", "status": "ready", "score": 88, "eligible_at": None},
                   {"domain": "bench2.com", "status": "ready", "score": 90, "eligible_at": None},       # ready but mailboxes not warm
                   {"domain": "bench3.com", "status": "warming_up", "score": None, "eligible_at": "2026-12-01"}])
old_day = (dt.date.fromisoformat(inbox.today()) - dt.timedelta(days=7)).isoformat()
inbox.sync()
def hist(rows):
    store.x("DELETE FROM inbox_history WHERE day=?", (old_day,))
    store.xmany("INSERT INTO inbox_history(day,domain,sent,bounced,mailboxes,connected,replied,interested,score) VALUES(?,?,?,?,?,?,?,?,?)", rows)
hist([(old_day, "burnt.com", 2000, 20, 10, 10, 40, 0, 80.0)] + [(old_day, d, 2000, 20, 10, 10, 40, 0, 80.0) for d in ("a.com", "b.com", "c.com")])
b = rotation.bench_status(hyper)
by_dom = {c["domain"]: c for c in b["candidates"]}
check(b["ready"] == 1 and by_dom["bench1.com"]["ready"] and "warm-up" in by_dom["bench2.com"]["reason"]
      and "warming" in by_dom["bench3.com"]["reason"] and b["short_by"] == 2, "bench: only a warm, DNS-verified ready domain counts; others say why not")
r = rotation.run_cycle(bison, hyper)
check(r["swaps"] == [] and r["skipped"] is None, "healthy fleet: rotation does nothing")
# burnt.com now sends 1,000 more with 12% bouncing and no replies in the last 7 days
fleet[:] = [x for x in fleet if not x["email"].endswith("burnt.com")] + [mk(300 + i, "burnt.com", 500, 60, replied=0) for i in range(10)]
for x in fleet:
    if x["email"].endswith("burnt.com"):
        x["emails_sent_count"] = 500 + 400
        x["bounced_count"] = 60 + 4
        x["total_replied_count"] = 8
inbox.sync()
o = inbox.overview()
bz = {d["domain"]: d["health"] for d in o["domains"]}
check(bz["burnt.com"]["zone"] == "retire" and bz["a.com"]["zone"] != "retire", "burnt.com degrades into the Retire zone; the others stay out")
r = rotation.run_cycle(bison, hyper)
check(len(r["swaps"]) == 1 and r["swaps"][0]["out"] == "burnt.com" and r["swaps"][0]["in"] == "bench1.com" and r["swaps"][0]["mode"] == "dry"
      and bison.calls == [] and rotation.lifecycle() == {}, "dry run: plans burnt.com -> bench1.com, makes no Bison call and changes no state")
steps = [x["step"] for x in rotation.recent_log()]
check("plan" in steps and "swap" in steps and "refill_needed" in steps, "dry run is logged, including that the bench needs refilling")
store.save_settings({"rotation_mode": "live"})
r = rotation.run_cycle(bison, hyper)
att = [c for c in bison.calls if c[0] == "attach"]
rem = [c for c in bison.calls if c[0] == "remove"]
check(len(att) == 2 and len(rem) == 2 and bison.calls.index(att[-1]) < bison.calls.index(rem[0]), "live: attach on every campaign first, then remove")
check(set(att[0][2]) <= {500, 501, 502, 503} and len(rem[0][2]) == 10, "live: replacement mailboxes attached, old mailboxes removed")
check(rotation.lifecycle()["burnt.com"]["state"] == "resting" and rotation.lifecycle()["bench1.com"]["state"] == "active", "retired domain marked resting, bench domain active")
n_calls = len(bison.calls)
r = rotation.run_cycle(bison, hyper)
check(len(bison.calls) == n_calls and r["swaps"] == [], "the same domain is not swapped twice")
check(rotation.swaps_today() == 1, "daily swap count")
# weekly spacing: a domain that retires right after a swap pass waits for the next swap day
life = rotation.lifecycle()
life.pop("burnt.com")
store.kv_set("domain_lifecycle", life)
r = rotation.run_cycle(bison, hyper)
check(store.settings()["rotation_every_days"] == 7 and r["skipped"] == "waiting" and len(bison.calls) == n_calls
      and "next swap day" in " ".join(rotation.bench_status(hyper)["notices"]), "live swaps happen at most once a week; the rest wait with a page notice")
_ts = store.q1("SELECT MAX(ts) t FROM rotation_log WHERE step='swap' AND mode='live'")["t"]
store.x("UPDATE rotation_log SET ts=? WHERE ts=? AND step='swap'", ((store.now() - dt.timedelta(days=8)).isoformat(timespec="seconds"), _ts))
check(rotation.next_swap_at() is None, "a week after the last swap the next one is allowed")
store.x("UPDATE rotation_log SET ts=? WHERE step='swap' AND mode='live'", (_ts,))
store.save_settings({"rotation_every_days": 0})
# the cap: a second retire-zone domain waits until tomorrow
life = rotation.lifecycle()
life.pop("burnt.com", None)
store.kv_set("domain_lifecycle", life)
r = rotation.run_cycle(bison, hyper)
check(r["skipped"] == "cap" and len(bison.calls) == n_calls, "daily cap stops a second swap")
store.save_settings({"rotation_every_days": 7})
check("bench1.com" not in [c["domain"] for c in rotation.bench(hyper)] and rotation.bench_status(hyper)["ready"] == 0,
      "a swapped-in domain leaves the bench, so it is never used twice")
store.kv_set("domain_lifecycle", {"bench1.com": {"state": "resting"}})
check("bench1.com" in [c["domain"] for c in rotation.bench(hyper)], "a retired domain can come back through the recovery pool")
store.kv_set("domain_lifecycle", life)
# no ready bench -> alert, nothing swapped
alerts.raise_alert(rotation.MASS_KEY, "45 domains hit Retire at once", grace_min=0)
store.x("DELETE FROM rotation_log")
r = rotation.run_cycle(bison, FakeHyper([]))
check(rotation.MASS_KEY not in alerts.open_alerts(), "an old too-many-in-Retire alert is cleared")
check(r["skipped"] == "bench-empty" and "no ready domain" in " ".join(rotation.bench_status(FakeHyper([]))["notices"]) and alerts.due_alerts() == {},
      "empty bench shows a notice on the page, and is not an alert for the 10am check")
# DNS broken at swap time -> candidate rejected
store.kv_set("domain_lifecycle", {})
inbox.fetch_dns = lambda d: {"spf": False, "dmarc": True, "mx": True, "dkim": True}
check(rotation.bench(hyper, fresh_dns=True)[0]["ready"] is False, "replacement with broken DNS is not used")
inbox.fetch_dns = lambda d: dict(dns_ok)
# many Retire domains -> the worst ones are replaced first, the rest wait, and it is only a page notice
_real_overview, _real_bench = inbox.overview, rotation.bench
def _dom(name, score):
    return {"domain": name, "health": {"zone": "retire", "score": score, "hard_fail": [], "drag": None}}
inbox.overview = lambda: {"domains": [_dom("w1.com", 30), _dom("w2.com", 10), _dom("w3.com", 20), _dom("w4.com", 5)]}
rotation.bench = lambda hyper, fresh_dns=False: [{"domain": f"bench{i}.com", "ready": True, "sender_ids": [900 + i], "source": "ordered"} for i in range(6)]
store.save_settings({"rotation_mass_limit": 2, "rotation_daily_cap": 5})
store.kv_set("domain_lifecycle", {})
r = rotation.run_cycle(bison, hyper, force_dry=True)
check([x["out"] for x in r["swaps"]] == ["w4.com", "w2.com"] and r["skipped"] is None
      and any("worst 2" in t for t in rotation.bench_status(FakeHyper([]))["notices"]) and alerts.due_alerts() == {},
      "4 domains in Retire, limit 2: the worst 2 are replaced, the rest wait, a page notice and no alert")
inbox.overview, rotation.bench = _real_overview, _real_bench
store.save_settings({"rotation_mass_limit": 3, "rotation_daily_cap": 1})
# errors raise an alert, and recovering logs it
class Boom(FakeBison):
    def campaigns_of(self, sid):
        raise RuntimeError("bison down")
r = rotation.run_cycle(Boom(), hyper)
check(r["skipped"] == "error" and any("Domain rotation hit an error" in a["text"] for a in alerts.due_alerts().values()), "a failing step alerts and stops")
store.kv_set("domain_lifecycle", {})
store.save_settings({"rotation_mode": "dry"})
rotation.run_cycle(FakeBison(), hyper)
hb = rotation.heartbeat()
check(hb["errors"] >= 1 and hb["errors_recovered"] >= 1 and "bench_target" in hb, "heartbeat counts errors and recoveries")
class DownHyper:
    def pool(self):
        raise RuntimeError("503 Server Error: Service Unavailable")


store.kv_set("bench_orders", [{"domain": "victigordered.com", "record_id": "r1", "at": store.iso(), "paid": True}])
st = rotation.bench_status(DownHyper())
check(len(st["candidates"]) == 1 and st["candidates"][0]["domain"] == "victigordered.com" and "could not be read" in (st["error"] or ""),
      "Hypertide pool down (503): ordered domains still show, with a plain note instead of a failure")
check(rotation.run_cycle(FakeBison(), DownHyper())["skipped"] != "error", "a pool outage does not make rotation raise an error alert")
store.kv_set("bench_pool_error", None)
store.kv_set("bench_orders", [])
# a charge went through but the desk never heard: Hypertide shows Paid, so the desk believes it and does not charge again
store.kv_set("bench_orders", [{"domain": "victigpaid.com", "record_id": "r9", "at": store.iso(), "paid": False},
                              {"domain": "victigunpaid.com", "record_id": "r10", "at": store.iso(), "paid": False}])
config.HYPERTIDE_API_KEY = "y"
ordering.fetch_payment_status = lambda: {"victigpaid.com": "Paid", "victigunpaid.com": "Unpaid"}
check(ordering.reconcile() == ["victigpaid.com"] and [o["paid"] for o in store.kv_get("bench_orders")] == [True, False],
      "an order Hypertide already shows as Paid is marked paid; an unpaid one stays unpaid")
charged2 = []
config.BISON_LOGIN_EMAIL, config.BISON_LOGIN_PASSWORD, config.BISON_WORKSPACE = "ops@example.test", "pw", "ws"
store.save_settings({"bench_sender_names": ["Jane Smith"]})
ordering.charge = lambda ids: (charged2.append(ids), (True, "200"))[1]
ordering.order_now([])
check(charged2 == [["r10"]], "only the genuinely unpaid order is retried, never the paid one")
store.kv_set("hypertide_orders", {"victigunpaid.com": {"status": "Todo"}})
store.kv_set("bench_orders", [{"domain": "victigunpaid.com", "record_id": "r10", "at": store.iso(), "paid": True}])
c = rotation.bench_status(FakeHyper([]))["candidates"][0]
check("Hypertide is still setting it up (Todo)" in c["reason"], "bench shows Hypertide's own setup status for ordered domains")
store.kv_set("hypertide_orders", {})
store.kv_set("bench_orders", [])
store.save_settings({"bench_sender_names": []})
config.BISON_LOGIN_EMAIL = config.BISON_LOGIN_PASSWORD = config.BISON_WORKSPACE = ""
check("Inbox rotation" in rotation.summary() and "errors" in rotation.summary(), "weekly summary sentence for the daily check")
store.save_settings({"rotation_mode": "off"})
check(rotation.run_cycle(bison, hyper) == {"mode": "off"}, "off means off")

# 19. ordering bench domains: off by default, tops up only to the target, never double-buys
store.kv_set("alerts_open", {})
store.kv_set("domain_lifecycle", {})
store.kv_set("bench_orders", [])
store.x("DELETE FROM rotation_log")
store.save_settings({"rotation_mode": "dry", "bench_target": 2, "bench_autobuy": False, "bench_sender_names": [], "bench_order_max_per_day": 5})
placed = []
ordering.create_bulk = lambda body: (placed.append(body), {"orders": [{"id": f"rec{i}", "domain": d} for i, d in enumerate(body["domains"])],
                                                           "recordIds": [f"rec{i}" for i, _ in enumerate(body["domains"])]})[1]
ordering.charge = lambda ids: (True, 200)
empty = FakeHyper([])
rotation.run_cycle(FakeBison(), empty)
check(placed == [] and any(x["step"] == "order_needed" for x in rotation.recent_log()), "dry run / autobuy off: logs the names it would order, buys nothing")
names = ordering.candidates(2, ordering.taken())
check(len(names) == 2 and all(n.endswith(".com") and "-" not in n and "victig" in n and len(n) <= 35 for n in names), "names follow the fleet pattern: victig in the middle, .com, no hyphens, under 35")
check(not set(ordering.candidates(50, {"victigscreeningteam.com"})) & {"victigscreeningteam.com"}, "names already in use are never suggested")
store.save_settings({"rotation_mode": "live", "bench_autobuy": True})
rotation.run_cycle(FakeBison(), empty)
check(placed == [] and any(m for x in rotation.recent_log() for m in [x["detail"].get("missing")] if m), "autobuy on but no sender names or Bison login: refuses and says what is missing")
store.save_settings({"bench_sender_names": ["Jane Smith", "Alex Doe"]})
config.BISON_LOGIN_EMAIL, config.BISON_LOGIN_PASSWORD, config.BISON_WORKSPACE = "ops@example.test", "pw", "ws"
rotation.run_cycle(FakeBison(), empty)
check(len(placed) == 1 and len(placed[0]["domains"]) == 2 and placed[0]["plan"] == "entra" and placed[0]["selected_tool"] == "bison"
      and placed[0]["forwarding_domain"] == "www.victig.com" and placed[0]["users"][0] == {"first_name": "Jane", "last_name": "Smith"},
      "live + autobuy: one bulk Microsoft order for exactly the shortfall, Bison tool, victig.com forwarding")
check(all(o["paid"] for o in store.kv_get("bench_orders")) and len(store.kv_get("bench_orders")) == 2, "orders are recorded and marked paid")
rotation.run_cycle(FakeBison(), empty)
check(len(placed) == 1, "the next cycle does not order again: ordered domains count towards the target")
st = rotation.bench_status(empty)
check(st["ready"] == 0 and len(st["candidates"]) == 2 and "warming" in st["candidates"][0]["reason"], "ordered domains show on the bench as warming, with days")
store.kv_set("bench_orders", [{**o, "paid": False} for o in store.kv_get("bench_orders")])
charged = []
ordering.charge = lambda ids: (charged.append(ids), (False, 202))[1]
rotation.run_cycle(FakeBison(), empty)
check(len(placed) == 1 and len(charged) == 1, "an unpaid order is retried, never re-created")
store.kv_set("bench_orders", [])
store.save_settings({"bench_order_max_per_day": 1, "bench_target": 5})
store.kv_set("bench_orders", [])
placed.clear()
ordering.charge = lambda ids: (True, 200)
rotation.run_cycle(FakeBison(), empty)
check(len(placed) == 1 and len(placed[0]["domains"]) == 1, "the daily order cap limits how many are bought")
store.save_settings({"rotation_mode": "dry", "bench_autobuy": False, "bench_order_max_per_day": 5, "bench_target": 3, "bench_sender_names": []})
store.kv_set("bench_orders", [])
# the page's Order button: a person's confirmed click buys even with rotation dry and autobuy off, within the daily cap
store.save_settings({"bench_sender_names": ["Jane Smith"], "bench_order_max_per_day": 2})
placed.clear()
pv = ordering.preview(5)
check(len(pv["names"]) == 2 and pv["room_today"] == 2 and pv["missing"] == [] and pv["forwarding"] == "www.victig.com", "order preview: names, plan, daily room, nothing bought")
check(placed == [], "preview buys nothing")
r = ordering.order_now(pv["names"])
check(len(placed) == 1 and r["ordered"] == pv["names"] and r["paid"], "confirmed Order click buys even with autobuy off and rotation in dry mode")
try:
    ordering.order_now(ordering.preview(1)["names"]); blocked = False
except ValueError:
    blocked = True
check(blocked and len(placed) == 1, "daily limit stops a further order click")
config.BISON_LOGIN_PASSWORD = ""
try:
    ordering.order_now(["victigtest.com"]); blocked = False
except ValueError as e:
    blocked = "missing" in str(e)
check(blocked, "Order refuses when the Bison login is missing")
config.BISON_LOGIN_PASSWORD = "pw"
store.save_settings({"bench_sender_names": [], "bench_order_max_per_day": 5})
store.kv_set("bench_orders", [])
store.kv_set("alerts_open", {})

# 17. the desk posts nowhere; /api/check hands problems to the Make daily check behind a token
import types  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from app import main as desk  # noqa: E402

check(not hasattr(alerts, "_post") and not hasattr(config, "GOOGLE_CHAT_WEBHOOK") and not hasattr(config, "SLACK_ALERT_WEBHOOK"),
      "no chat or slack posting code is left in the desk")
req = lambda t: types.SimpleNamespace(headers={"x-check-token": t} if t is not None else {})  # noqa: E731
config.DESK_CHECK_TOKEN = ""
try:
    desk.api_check(req("anything")); denied = False
except HTTPException as e:
    denied = e.status_code == 401
check(denied, "/api/check refuses everyone while no token is configured")
config.DESK_CHECK_TOKEN = "t0ken"
try:
    desk.api_check(req("wrong")); denied = False
except HTTPException as e:
    denied = e.status_code == 401
check(denied, "/api/check refuses a wrong token")
r = desk.api_check(req("t0ken"))
check(r["ok"] and r["problems"] == [], "/api/check does not report individual burnt domains")
store.kv_set("alerts_open", {})
store.kv_set("heartbeat", store.iso())
store.kv_set("inbox_sync", {"at": store.iso()})
alerts.raise_alert("acct:max", "Max's phantom is stuck", grace_min=60)
check(desk.api_check(req("t0ken"))["problems"] == [], "an alert still inside its grace period is not reported")
alerts.raise_alert("acct:max", "Max's phantom is stuck", grace_min=0)
check(desk.api_check(req("t0ken"))["problems"] == ["Max's phantom is stuck"], "an alert past its grace period is reported")
store.kv_set("alerts_open", {})
check(desk.api_check(req("t0ken"))["ok"], "no problems: ok is true and the list is empty")
store.kv_set("heartbeat", (store.now() - dt.timedelta(hours=2)).isoformat(timespec="seconds"))
config.RUN_SCHEDULER = True
check(any("scheduler" in t for t in desk.api_check(req("t0ken"))["problems"]), "a silent scheduler is itself a problem")
store.kv_set("heartbeat", store.iso())
store.kv_set("inbox_sync", {"at": (store.now() - dt.timedelta(hours=20)).isoformat(timespec="seconds")})
check(any("Inbox Health" in t for t in desk.api_check(req("t0ken"))["problems"]), "a stale Bison sync is a problem")

# ---- daily reply/bounce trend and swap tags ----
store.x("DELETE FROM inbox_history"); store.x("DELETE FROM rotation_log")
_d0 = dt.date.fromisoformat(inbox.today())
def _day(n): return (_d0 - dt.timedelta(days=n)).isoformat()
store.xmany("INSERT INTO inbox_history(day,domain,sent,bounced,mailboxes,connected,replied,interested) VALUES(?,?,?,?,?,?,?,?)",
            [(_day(3), "a.com", 1000, 20, 5, 5, 10, 1), (_day(2), "a.com", 1500, 35, 5, 5, 20, 2), (_day(1), "a.com", 1520, 36, 5, 5, 21, 2),
             (_day(3), "b.com", 1000, 10, 5, 5, 5, 0), (_day(2), "b.com", 1500, 30, 5, 5, 10, 0), (_day(0), "b.com", 100, 0, 5, 5, 0, 0)])
tr = inbox.daily_trend(30)
dd = {r["day"]: r for r in tr["days"]}
check(dd[_day(2)]["sent"] == 1000 and dd[_day(2)]["replied"] == 15 and dd[_day(2)]["reply_pct"] == 1.5 and dd[_day(2)]["bounce_pct"] == 3.5,
      "daily trend sums each domain's growth in sends, replies and bounces")
check(dd[_day(1)]["reply_pct"] is None, "a day with under 50 sends is left off the line")
check(_day(3) not in dd and _day(0) not in dd, "a first snapshot and a counter that went backwards add nothing")
check(tr["swaps"] == [], "no live swaps yet, no tags")
rotation.log("r1", "dry", "swap", "a.com", True, {"out": "a.com", "in": "z.com"})
rotation.log("r2", "live", "swap", "a.com", True, {"out": "a.com", "in": "z.com", "campaigns": 2})
sw = inbox.daily_trend(30)["swaps"]
check(len(sw) == 1 and sw[0]["moves"] == [{"out": "a.com", "in": "z.com"}], "only live swaps are tagged, with who went out and who came in")

# ---- Hypertide orders are read page by page ----
_pages = [{"orders": [{"domain": "a.com", "paymentStatus": "Paid", "status": "Done"}], "hasMore": True, "nextCursor": "c1"},
          {"orders": [{"domain": "b.com", "paymentStatus": "Paid", "status": "Error"}], "hasMore": False, "nextCursor": None}]
_seen = []
class _Resp:
    def __init__(self, j, code=200): self._j, self.status_code, self.text = j, code, json.dumps(j)
    def json(self): return self._j
    def raise_for_status(self): pass
def _paged_get(url, params=None, **kw):
    _seen.append((params or {}).get("cursor")); return _Resp(_pages[0] if not (params or {}).get("cursor") else _pages[1])
_old_get = requests.get
requests.get = _paged_get
check([o["domain"] for o in ordering.active_orders()] == ["a.com", "b.com"] and _seen == [None, "c1"],
      "every page of Hypertide's orders is read, passing the cursor back")
requests.get = _old_get
check(store.DEFAULT_SETTINGS["bench_min_score"] == 90, "a pool domain needs recovery score 90 (Hypertide's Ready)")

# ---- Bison refuses removal on an active campaign: pause, remove, resume ----
_calls = []
class _R:
    def __init__(self, code, text="", j=None): self.status_code, self.text, self._j = code, text, j or {}
    def json(self): return self._j
    def raise_for_status(self):
        if self.status_code >= 400: raise RuntimeError(f"HTTP {self.status_code}")
_removals = []
def _fake_request(method, url, **kw):
    _calls.append((method, url.split("/api/")[1]))
    if url.endswith("remove-sender-emails"):
        _removals.append(1)
        return _R(422, "The campaign must be in a draft or paused state to remove sender emails") if len(_removals) == 1 else _R(200)
    if url.endswith("/pause") or url.endswith("/resume"):
        return _R(405) if method == "PATCH" else _R(200)         # PATCH not allowed there: falls back to POST
    return _R(200)
_old = (requests.request, requests.get)
requests.request = _fake_request
requests.get = lambda url, **kw: _R(200, j={"data": {"status": "active"}})
note = rotation.Bison().remove(7, [1, 2])
requests.request, requests.get = _old
check("paused" in note and [c[1] for c in _calls if c[1].endswith(("pause", "resume"))] == ["campaigns/7/pause", "campaigns/7/pause", "campaigns/7/resume", "campaigns/7/resume"]
      and _calls[-1][1] == "campaigns/7/resume", "an active campaign is paused, the mailboxes removed, and the campaign resumed")

# --- retire to the Backup Pool: cancel, add, wait for Hypertide, give up after repeated refusals ---
store.save_settings({"rotation_mode": "live"})
store.kv_set("pool_queue", {}); store.kv_set("alerts_open", {})
store.x("DELETE FROM rotation_log")
rotation.enqueue_pool("gone.com")
h = FakeHyper([]); h.add_answers = [(False, "409 not yet"), (True, "201 added")]
rotation.pool_step("r1", True, h)
q = store.kv_get("pool_queue")["gone.com"]
check(h.cancels == 1 and q["state"] == "cancelling" and "waiting" in q["note"], "cancel goes out once, and a not-yet pool add just waits")
rotation.pool_step("r2", True, h)
check(h.cancels == 1 and store.kv_get("pool_queue")["gone.com"]["state"] == "in_pool", "the next pass adds it to the pool without cancelling again")
rotation.pool_step("r3", True, h)
check(h.cancels == 1 and not [a for a in alerts.open_alerts() if "pool" in a], "a domain already in the pool is left alone and raises nothing")
# refused every time -> one alert after POOL_GIVE_UP tries
rotation.enqueue_pool("stuck.com")
h2 = FakeHyper([]); h2.state = "cancelled_order"; h2.add_answers = [(False, "403 no access")] * 10
for i in range(rotation.POOL_GIVE_UP):
    rotation.pool_step(f"s{i}", True, h2)
check(any("stuck.com" in a for a in alerts.open_alerts()), "repeated refusals raise one alert for a person")
h2.state = "in_pool"
rotation.pool_step("s9", True, h2)
check(not any("stuck.com" in a for a in alerts.open_alerts()), "the alert clears once the domain is in the pool")
# a scheduled cancellation: wait for its date with no failed tries or alert, and never cancel twice
class Scheduled(FakeHyper):
    ends = (store.now() + dt.timedelta(days=9)).isoformat(timespec="seconds")

    def classify(self, domain):
        state = "other" if self.cancels else "active_order"
        return {"state": state, "order_id": "rec" + domain, "raw": {"billingEndDate": self.ends if self.cancels else None}}

    def cancel(self, oid, sid):
        self.cancels += 1
        return True, "200 marked for cancellation"


rotation.enqueue_pool("later.com")
h4 = Scheduled([]); h4.add_answers = [(False, "409 Cancel the active subscription first")]
for i in range(rotation.POOL_GIVE_UP + 3):
    rotation.pool_step(f"w{i}", True, h4, only={"later.com"})
q = store.kv_get("pool_queue")["later.com"]
check(h4.cancels == 1 and q["tries"] == 0 and "takes effect" in q["note"] and not [a for a in alerts.open_alerts() if "later.com" in a],
      "a domain waiting for its cancellation date raises nothing")
h4.ends = (store.now() - dt.timedelta(days=1)).isoformat(timespec="seconds")
for i in range(rotation.POOL_GIVE_UP):
    rotation.pool_step(f"y{i}", True, h4, only={"later.com"})
check(any("later.com" in a for a in alerts.open_alerts()), "still stuck after the cancellation date: a person is told")
# dry mode reads and plans, changes nothing
rotation.enqueue_pool("plan.com")
h3 = FakeHyper([])
rotation.pool_step("d1", False, h3)
check(h3.cancels == 0 and store.kv_get("pool_queue")["plan.com"]["state"] == "queued", "dry run does not cancel anything")

# positive replies are not scored; warm-up only counts while warm-up is on
rp = health.score_domain({**base, "interested": 0}, FL)
check("positive" not in rp["factors"] and rp["score"] == health.score_domain({**base, "interested": 9}, FL)["score"], "positive replies do not affect the score")
rw = health.score_domain({**base, "warmup": None}, FL)
check("warmup" not in rw["factors"] and rw["zone"] == "healthy", "a domain with no warm-up reading is scored on the rest")
store.x("DELETE FROM inbox_senders")
store.x("INSERT INTO inbox_senders(id,email,domain,status,warmup,daily_limit,sent,bounced,replied,interested,warmup_score) VALUES (1,'a@w.com','w.com','Connected',0,5,100,1,2,0,0),(2,'b@w.com','w.com','Connected',0,5,100,1,2,0,0),(3,'c@x.com','x.com','Connected',1,5,100,1,2,0,90)")
_o = {d["domain"]: d for d in inbox.overview()["domains"]}
check(_o["w.com"]["warmup_avg"] is None and _o["x.com"]["warmup_avg"] == 90, "warm-up score is averaged only over mailboxes with warm-up on")

# the hover card's numbers travel with the score
ri = health.score_domain({**base, "replied": 5}, {**FL, "reply_good_pct": 1.0})
check(ri["inputs"]["reply_pct"] == 0.5 and ri["inputs"]["sent"] == 1000 and ri["inputs"]["reply_goal"] == 1.0 and ri["inputs"]["total_weight"] > 0,
      "the score carries the raw numbers it was built from")

# recent days are information: a quiet week cannot move the zone, a bounce spike can
good = {**base, "sent": 4800, "replied": 78, "bounced": 57, "basis": "lifetime"}
quiet = health.score_domain({**good, "recent": {"basis": "7d", "sent": 1700, "replied": 5, "bounced": 20}}, {**FL, "reply_good_pct": 1.0})
check(quiet["zone"] == "healthy" and quiet["recent"]["reply_pct"] == 0.29 and quiet["inputs"]["reply_pct"] == 1.62,
      "a quiet week of replies does not move a domain with a good lifetime reply rate; the week is still reported")
spike = health.score_domain({**good, "recent": {"basis": "7d", "sent": 1700, "replied": 30, "bounced": 40}}, {**FL, "reply_good_pct": 1.0})
check(spike["zone"] == "danger" and spike["capped"], "a bounce spike in the recent window still caps the domain at Danger")

# ---- account safety and reliability ----
REAL_AUTH = (desk.user, desk.need_user, desk.need_write)
desk.need_write = lambda r: None
desk.user = lambda r: "test"


def refused(fn, *a):
    try:
        fn(*a)
        return None
    except HTTPException as e:
        return str(e.detail)


def acct(key="max"):
    return store.q1("SELECT * FROM accounts WHERE key=?", (key,))


def fresh():
    store.x("DELETE FROM runs")
    store.x("UPDATE slices SET status='pending' WHERE status='running'")
    store.x("UPDATE accounts SET status='ok', fail_streak=0, status_since=NULL, enabled=1, daily_budget=2000")
    store.x("DELETE FROM clay_tables")
    store.kv_set("alerts_open", {})
    store.kv_set("hand_sync_at", store.iso())          # the 15-minute sync is not due: the pre-launch check must catch it
    store.kv_set("breaker", None)
    store.kv_set("pb_api_fail", None)


runner.in_window = lambda t=None: True
store.save_settings({"dry_run": False, "paused": False, "max_launches_per_day": 1})
pb.container, pb.output, pb.launch = fake_container, fake_output, fake_launch
pb.containers = lambda agent_id, limit=20: []
STATE["containers"].clear()
fresh()
store.x("UPDATE accounts SET enabled=(key='max')")
max_agent = acct()["agent_id"]


def small_hand_run(agent_id, limit=20):
    if agent_id != max_agent:
        return []
    STATE["containers"]["h1"] = {"agent": agent_id, "url": "https://www.linkedin.com/sales/search/people?query=x", "status": "finished", "total": 300}
    return [{"id": "h1", "status": "finished", "exitCode": 0, "createdAt": store.now().timestamp() * 1000}]


pb.containers = small_hand_run
force_due()
runner.tick()
check(runner.account_today("max") == (1, 300) and not store.q("SELECT 1 FROM runs WHERE source='desk'"),
      "a run finished by hand today counts: no second run from the desk")


def unreadable(agent_id, limit=20):
    raise pb.PBError("500 down")


fresh()
store.x("UPDATE accounts SET enabled=(key='max')")
pb.containers = unreadable
force_due()
runner.tick()
check(not store.q("SELECT 1 FROM runs"), "if today's runs can't be read, nothing is launched blind")

fresh()
store.x("UPDATE accounts SET enabled=(key='max')")
STATE["containers"].clear()
pb.containers = small_hand_run
old_ms = (store.now() - dt.timedelta(days=3)).timestamp() * 1000


def no_output(cid):
    raise pb.PBError("404 gone")


pb.output = no_output
pb.containers = lambda agent_id, limit=20: [{"id": "old1", "status": "finished", "createdAt": old_ms}]
force_due()
runner.tick()
check(len(store.q("SELECT 1 FROM runs WHERE source='desk'")) == 1, "an unreadable run from days ago does not block today's launch")
pb.output = fake_output

# Launch now tells the truth, and can't fire twice
pb.containers = lambda agent_id, limit=20: []


def rejected(agent_id, argument):
    raise pb.PBError("401 bad key")


fresh()
pb.launch = rejected
check("did not confirm" in (refused(desk.launch_now, "max", None) or "") and not store.q("SELECT 1 FROM runs"),
      "Launch now reports a launch PhantomBuster refused")
pb.launch = fake_launch
fresh()
check(refused(desk.launch_now, "max", None) is None and "already going" in runner.launch_one(acct()) and len(store.q("SELECT 1 FROM runs")) == 1,
      "one launch per account at a time")


class _Down:
    status_code, text, ok = 503, "down", False


posts = []
_session_request, _sleep = pb._s.request, pb.time.sleep
pb._s.request = lambda *a, **k: (posts.append(1), _Down())[1]
pb.time.sleep = lambda s: None
try:
    pb._call("POST", "/agents/launch", retry=False, json={})
except pb.PBError:
    pass
check(len(posts) == 1, "a launch that may have gone through is not sent again")
pb._s.request, pb.time.sleep = _session_request, _sleep

# a broken account stays in the daily check until a run really succeeds
fresh()
store.x("UPDATE accounts SET enabled=(key='max')")
store.save_settings({"paused": True})
runner.set_attention(acct(), "login expired")
alerts.raise_alert("acct:max", "Max's phantom is stuck", grace_min=0)
store.x("UPDATE accounts SET status_since=?", (store.iso(store.now() - dt.timedelta(days=1)),))
runner.tick()
check(acct()["status"] == "ok" and "acct:max" in alerts.due_alerts(), "the morning retry alone does not clear the alert")
runner.set_ok(acct())
runner.health_checks()
check("acct:max" not in alerts.open_alerts(), "a successful run clears it")
runner.set_attention(acct(), "login expired")
runner.health_checks()
store.x("UPDATE accounts SET enabled=0 WHERE key='max'")
runner.health_checks()
check("acct:max" not in alerts.open_alerts(), "switching the account off clears it")
store.save_settings({"paused": False})

# one unreadable run neither freezes the desk nor stays forever
fresh()
for key in ("blake", "max"):
    runner.launch_one(acct(key))
first, second = store.q("SELECT * FROM runs ORDER BY id")
finish_all(total=1500)


def half_broken(cid):
    if cid == first["container_id"]:
        raise pb.PBError("500 output unavailable")
    return fake_output(cid)


pb.output = half_broken
runner.poll()
state = {r["id"]: r["status"] for r in store.q("SELECT id,status FROM runs")}
check(state[first["id"]] == "launched" and state[second["id"]] == "finished", "one unreadable run does not stop the others")
store.x("UPDATE runs SET launched_at=? WHERE id=?", (store.iso(store.now() - dt.timedelta(hours=4)), first["id"]))
stops.clear()
runner.poll()
check(store.q1("SELECT status FROM runs WHERE id=?", (first["id"],))["status"] == "failed" and not stops
      and "stall:blake" in alerts.open_alerts(), "unreadable for 3 hours: cleared with an alert, nothing stopped")
pb.output = fake_output

# settings can't be saved in a state that breaks the page
check(refused(desk.set_settings, None, {"window_start": ""}) and refused(desk.set_settings, None, {"window_start": "16:00"})
      and refused(desk.set_settings, None, {"max_launches_per_day": 0}) and store.settings()["window_start"] == "09:00",
      "blank or backwards window times and out-of-range numbers are refused")
store.save_settings({"window_start": ""})
check(runner._window(store.settings(), "window_start") == (9, 0), "an already-saved blank time falls back to the default")
store.save_settings({"window_start": "09:00"})

# moving a state to a region that does not exist changes nothing
snap = lambda: (store.q("SELECT states FROM regions ORDER BY id"), store.q("SELECT fips,region_id FROM counties ORDER BY fips"))  # noqa: E731
before = snap()
check("no region 9" in refused(desk.move_state, None, {"state": "Florida", "region_id": 9}) and snap() == before,
      "a wrong region number is refused before anything is written")

# saving settings leaves the queue alone unless slicing changed; a rebuild keeps skips and title halves
slicer.build_cycle(1, 1)
queue = lambda: store.q("SELECT id FROM slices WHERE region_id=1 AND status='pending' ORDER BY seq")  # noqa: E731
q0, s0 = queue(), store.settings()
desk.set_settings(None, {"bands": s0["bands"], "target_results": s0["target_results"], "window_end": "15:00"})
check(queue() == q0, "saving unchanged slice settings does not rebuild the queue")
skip = slicer.next_slice(1)
store.x("UPDATE slices SET status='skipped' WHERE id=?", (skip["id"],))
base = slicer.next_slice(1)
for status, titles in (("done", ["Recruiter"]), ("pending", ["HR"])):
    store.x("INSERT INTO slices(region_id,cycle,seq,counties,bands,titles,est,status) VALUES(1,?,0.5,?,?,?,100,?)",
            (base["cycle"], base["counties"], base["bands"], json.dumps(titles), status))
desk.set_settings(None, {"target_results": 2000})
pending = store.q("SELECT * FROM slices WHERE region_id=1 AND status='pending'")
requeued = {(f, b) for p in pending if not p["titles"] for f in json.loads(p["counties"]) for b in json.loads(p["bands"])}
check(not requeued & {(f, b) for f in json.loads(skip["counties"]) for b in json.loads(skip["bands"])}, "a rebuild does not bring back skipped searches")
check(any(p["titles"] == json.dumps(["HR"]) for p in pending), "a rebuild keeps the other half of a title split")
desk.set_settings(None, {"target_results": 2200})

# a sync that fails part-way keeps the previous mailbox data
n0 = store.q1("SELECT COUNT(*) n FROM inbox_senders")["n"]
try:
    store.replace_all("inbox_senders", "INSERT INTO inbox_senders(id,email) VALUES(?,?)", [(1, "a@x.com"), (1, "b@x.com")])
except Exception:
    pass
check(n0 > 0 and store.q1("SELECT COUNT(*) n FROM inbox_senders")["n"] == n0, "a failed refill leaves the old rows in place")

# ---- what the page shows ----
fresh()
store.x("DELETE FROM slices WHERE region_id=1 AND titles IS NOT NULL")
slicer.build_cycle(1, 1)
sl = slicer.next_slice(1)
slicer._learn_counties(slicer.counties_for(sl), json.loads(sl["bands"]), 40 * SN)
rows0 = store.q("SELECT id,status,est FROM slices ORDER BY id")
looked = runner.plan_for({"region_id": 1}, split=False)
check(looked[0]["id"] == sl["id"] and looked[0]["will_split"] and store.q("SELECT id,status,est FROM slices ORDER BY id") == rows0,
      "looking at the next slice changes nothing, and says it will be split")
check(runner.plan_for({"region_id": 1})[0]["id"] != sl["id"], "launching still splits it")

desk.need_user = lambda r: None
late = (runner.local_now() - dt.timedelta(days=1)).replace(hour=23, minute=59)
store.x("UPDATE counties SET geo_id='NONE', last_scraped=? WHERE fips='09007'", (store.iso(late.astimezone(dt.timezone.utc)),))
cov = desk.coverage(None)
check(cov["09007"][1] == 1 and cov["09007"][2] is False, "scraped late yesterday reads 1 day ago; an unlisted county is not marked searchable")

clay.ensure()
tab = [t for t in clay.overview() if t["account_key"] == "max"][0]
clay.update(tab["id"], {"rows": 1000})
ago_ = lambda h: store.iso(store.now() - dt.timedelta(hours=h))  # noqa: E731
later = store.iso(store.now() + dt.timedelta(minutes=5))
store.x("INSERT INTO runs(account_key,container_id,launched_at,finished_at,status,got,source) VALUES('max','c-mid',?,?,'finished',2500,'desk')", (ago_(1), later))
store.x("INSERT INTO runs(account_key,container_id,launched_at,finished_at,status,got,source) VALUES('max','c-old',?,?,'finished',900,'hand')", (ago_(48), later))
check([t for t in clay.overview() if t["id"] == tab["id"]][0]["rows"] == 3500,
      "a run going when the count was set is added; an old run recorded late is not")
try:
    clay.update(tab["id"], {"rows": None})
    bad = False
except ValueError:
    bad = True
check(bad, "a row count that isn't a number is refused")

store.kv_set("domain_lifecycle", {"x.com": {"state": "resting", "replaced_by": "bench.com"}})
o = inbox.overview()
x = {d["domain"]: d for d in o["domains"]}["x.com"]
check(x["swapped_out"] and x["replaced_by"] == "bench.com" and o["zones"]["swapped"] == 1
      and sum(o["zones"][z] for z in ("healthy", "watch", "danger", "retire", "new")) == len(o["domains"]) - 1,
      "a swapped-out domain is counted as swapped out, not in a health zone")
store.kv_set("domain_lifecycle", {})

# A desk seeded before the county list was corrected: planning regions out, old counties in, Alaska ids filled
store.x("UPDATE counties SET geo_id='NONE' WHERE fips IN ('02020','02110')")
store.x("DELETE FROM counties WHERE state='Connecticut'")
store.x("INSERT INTO counties(fips,state,county,population,geo_id,linkedin_text,region_id) VALUES('09110','Connecticut','Capitol Planning Region',991508,'NONE','x',1)")
store.kv_set("mig_ct_ak_ids", None)
seed.fix_unsearchable()
ct = {r["fips"]: r["geo_id"] for r in store.q("SELECT fips, geo_id FROM counties WHERE state='Connecticut'")}
check(len(ct) == 8 and "09110" not in ct and ct["09001"] == "102064941" and ct["09009"] == "",
      "Connecticut is its eight counties; the planning regions are gone")
check(store.q1("SELECT geo_id FROM counties WHERE fips='02020'")["geo_id"] == "105709386", "Anchorage gets an id")
qd = {f for sl in store.q("SELECT counties FROM slices WHERE status='pending'") for f in json.loads(sl["counties"])}
check("09001" in qd and "09009" not in qd, "listed Connecticut counties are queued; the two awaiting ids wait")
store.x("UPDATE counties SET geo_id='555' WHERE fips='09001'")
store.kv_set("mig_ct_ak_ids", None)
seed.fix_unsearchable()
check(store.q1("SELECT geo_id FROM counties WHERE fips='09001'")["geo_id"] == "555", "running the fix again keeps an id that works")
# DoorDash sync runs on its own thread so a 10+ minute Bison scan never stalls scrape launches; one at a time
import time as _t  # noqa: E402
from app.jobs import doordash as dd  # noqa: E402
config.BISON_KEY_VICTIG = "x"
store.save_settings({"doordash_sync": True})
store.kv_set("doordash_last", None)
calls = []
dd._run = lambda: (calls.append(1), _t.sleep(1.5))
t0 = _t.time()
dd.maybe_run()
check(_t.time() - t0 < 0.5, "DoorDash sync does not block the scheduler loop")
_t.sleep(0.2)
dd.maybe_run()
_t.sleep(1.6)
check(len(calls) == 1, "a second sync does not start while one is running")
store.save_settings({"doordash_sync": False})

# the named checks the Make daily check prints
alerts.raise_alert("acct:max", "Max's phantom is stuck: x", grace_min=0)
alerts.raise_alert("clay:1:80", "Clay table full soon", grace_min=0)
alerts.raise_alert("inbox:sync", "Inbox Health can't read EmailBison", grace_min=0)
alerts.raise_alert("inbox:rotation:error", "Domain rotation hit an error: x", grace_min=0)
ck = {c["name"]: c for c in desk._checks(1)}
check(not ck["Scrape Desk running"]["problems"] or config.RUN_SCHEDULER, "scraping check starts clean")
check(len(ck) == 4 and not ck["LinkedIn scraping accounts connected"]["ok"] and not ck["Clay tables under 80% full"]["ok"]
      and not ck["Domain rotation working"]["ok"], "each problem lands under its own check")
check(all("EmailBison" not in x for c in ck.values() for x in c["problems"]), "the inbox sync alert is not in the daily check")
for k in ("acct:max", "clay:1:80", "inbox:sync", "inbox:rotation:error"):
    alerts.clear(k, quiet=True)

# a new results file each month, checked against what the run log says it saved
fresh()
sent = {}
pb.launch = lambda agent_id, argument: sent.update(argument) or fake_launch(agent_id, argument)
runner.launch_one(acct())
pb.launch = fake_launch
name = f"max-{runner.local_now():%Y-%m}"
run = store.q1("SELECT * FROM runs ORDER BY id DESC LIMIT 1")
check(sent.get("csvName") == name, "each launch writes to this month's results file")
runner._check_results_name(acct(), run, "https://x/result.csv")
check("resultsfile:max" in alerts.open_alerts(), "an ignored file name raises an alert")
runner._check_results_name(acct(), run, f"https://x/{name}.csv")
check(not "resultsfile:max" in alerts.open_alerts(), "the alert clears once the name is used")
check(pb.parse_output("[done_] CSV saved at https://x/a.csv\n")["csv"] == "https://x/a.csv", "the saved file is read from the log")

# a run killed for memory says so; the accounts table shows what was last searched
m = pb.parse_output("Saving data...\nProcess terminated with signal SIGKILL\n")
check(m["out_of_memory"] and m["errors"][0] == pb.MEMORY_ERROR, "a run killed while saving is explained plainly")
check(not pb.parse_output("CSV saved at x\nSIGKILL")["out_of_memory"], "a run that saved is not called lost")
fresh()
runner.launch_one(acct())
run = store.q1("SELECT * FROM runs ORDER BY id DESC LIMIT 1")
check(desk._last_search("max") is None, "a run still going is not shown as last searched")
pb.output = lambda cid: "Process terminated with signal SIGKILL"
runner.finish(run, {"exitCode": 42})
pb.output = fake_output
last = desk._last_search("max")
check(last["failed"] and last["counties"] and last["error"] == pb.MEMORY_ERROR, "last searched shows the counties and why it failed")
check("memory:max" in alerts.open_alerts(), "a memory failure raises an alert")

# the Claude key: reads the desk, changes only Clay tables and the scrape queue, off until it is set
from starlette.requests import Request as WebRequest  # noqa: E402


def web(method, path, key=None, session=None, xdesk=True):
    h = ([(b"authorization", b"Bearer " + key.encode())] if key is not None else []) + ([(b"x-desk", b"1")] if xdesk else [])
    return WebRequest({"type": "http", "method": method, "path": path, "headers": h, "query_string": b"",
                       "scheme": "https", "server": ("desk.example.test", 443), "session": session or {}})


def status(fn, *a, **k):
    try:
        fn(web(*a, **k))
        return 200
    except HTTPException as e:
        return e.status_code


desk.user, desk.need_user, desk.need_write = REAL_AUTH      # earlier tests stub these out
config.DESK_PASSWORD, KEY = "pw", "k" * 40
team = {"user": {"email": "team"}}
config.DESK_CLAUDE_KEY = ""
check(status(desk.need_user, "GET", "/api/state", "") == 401, "no Claude key configured: an empty key is refused")
config.DESK_CLAUDE_KEY = "short"
check(status(desk.need_user, "GET", "/api/state", "short") == 401, "a configured key that is too short never works")
config.DESK_CLAUDE_KEY = KEY
check(status(desk.need_user, "GET", "/api/state", "x" * 40) == 401 and status(desk.need_user, "GET", "/api/state") == 401,
      "a wrong key or no key is refused")
check(status(desk.need_user, "GET", "/api/state", KEY) == 200 and desk.user(web("GET", "/", KEY)) == "Claude",
      "the Claude key can read, and is named Claude in the log")
writes = sorted((m, r.path) for r in desk.app.routes for m in getattr(r, "methods", None) or ()
                if r.path.startswith("/api/") and (m == "POST" or r.path == "/api/bench/order/preview"))
fill = lambda p: re.sub(r"\{(\w+)\}", lambda m: "skip" if m[1] == "action" else "max" if m[1] == "key" else "1", p)  # noqa: E731
opened = {p for m, p in writes if status(desk.need_write, m, fill(p), KEY) == 200}
check(opened == {"/api/clay/{tid}", "/api/clay/{tid}/replace", "/api/slices/{sid}/{action}", "/api/regions/{rid}/restart",
                 "/api/states/move"}, f"of all {len(writes)} write routes the Claude key opens only Clay tables and the queue")
check(status(desk.need_write, "POST", "/api/clay/1", KEY, xdesk=False) == 403, "the Claude key still needs the x-desk header")
check(all(status(desk.need_write, m, fill(p), session=team) == 200 for m, p in writes), "a signed-in person can still do everything")
config.DESK_PASSWORD = config.DESK_CLAUDE_KEY = ""
print("all checks passed")
