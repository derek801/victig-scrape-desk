"""Self-healing checks against a fake Bison. Run: python scripts/heal_test.py"""
import datetime as dt
import os
import sys
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["BISON_KEY_VICTIG"] = "test"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import store                                  # noqa: E402
from app.heal import bison, rank, rules, state         # noqa: E402

store.init()


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        sys.exit(1)


today = state.today()
old = (today - dt.timedelta(days=200)).isoformat()


def domain(name, start, replies, sent=100, n=10, status="Connected", created=old, tags=()):
    return [{"id": start + i, "email": f"u{i}@{name}", "status": status, "emails_sent_count": sent,
             "unique_replied_count": replies, "created_at": created, "tags": [{"name": t} for t in tags]} for i in range(n)]


senders = (domain("a.com", 100, 2) + domain("b.com", 200, 2) + domain("c.com", 300, 2) + domain("d.com", 400, 2)
           + domain("weak.com", 500, 0) + domain("young.com", 600, 0, created=today.isoformat())
           + domain("quiet.com", 700, 0, sent=1) + domain("broken.com", 800, 0, status="Not connected")
           + domain("repl.com", 900, 0, tags=["SelfHeal VICTIG 2026-12"]) + domain("other.com", 1000, 0)
           + domain("idle.com", 1100, 0))


class Fake:
    ACTIVE = bison.ACTIVE

    def senders(self):
        return senders

    def campaigns(self):
        return [{"id": 1, "status": "Active", "name": "HR"}, {"id": 2, "status": "active", "name": "Other"},
                {"id": 3, "status": "paused", "name": "Old"}]

    def campaign_sender_ids(self, cid):
        if cid == 2:
            return {s["id"] for s in senders if s["email"].endswith("other.com")}
        return {s["id"] for s in senders if not s["email"].endswith(("other.com", "idle.com"))}

    def first_send(self, ids, start, end):
        return old


cfg = rules.effective()
r = rank.run(Fake(), cfg)
by = {d["domain"]: d for d in r["domains"]}
check(r["domains"][0]["domain"] == "weak.com" and by["weak.com"]["z"] < 0, "the domain furthest below its peers ranks first")
w = by["weak.com"]
p = 80 / 4000
check(abs(w["z"] - (0 - 1000 * p) / ((1000 * p * (1 - p)) ** 0.5)) < 1e-9, "the score is the brief's z formula")
check("younger" in by["young.com"]["excluded"], "a young domain is excluded, with the reason")
check("fewer than 300 sends" in by["quiet.com"]["excluded"], "too few sends is excluded")
check("rotation" in by["repl.com"]["excluded"], "a replacement is never parked")
check("comparable" in by["other.com"]["excluded"], "a domain with no peers is not scored")
check("idle.com" not in by and "broken.com" not in by, "inboxes not in an active campaign, or not connected, are not ranked")
check(r["not_connected"] == {"broken.com": 10}, "attached but disconnected inboxes are listed for clean-up")
check(r["next_park"] == ["weak.com"], "a second domain waits when it would park over 15% of inboxes")
check([d["domain"] for d in rank.pick(r["domains"], {**cfg, "max_park_share": 0.35})[0]] == ["weak.com", "a.com"],
      "with room, the two weakest are next")
check("lifetime" in r["basis"], "with no 14-day snapshot the ranking says it is lifetime")
picked, skipped = rank.pick(r["domains"], {**cfg, "max_park_share": 0.01})
check(not picked and "weak.com" in skipped, "the park-share cap is respected and named")

state.save_snapshot([{**s, "emails_sent_count": 40, "unique_replied_count": 0} for s in senders],
                    today - dt.timedelta(days=20))
state.save_snapshot(senders, today - dt.timedelta(days=5))
r = rank.run(Fake(), {**cfg, "min_sends": 100})
check(r["window_from"] == (today - dt.timedelta(days=20)).isoformat()
      and {d["domain"]: d for d in r["domains"]}["a.com"]["sent"] == 600, "the window is today minus a 14-30 day old snapshot")

store.kv_set("heal_rules", {"domains_per_cycle": 50, "max_park_share": 0.9, "min_sends": "x", "auto_order": "yes"})
c = rules.effective()
check((c["domains_per_cycle"], c["max_park_share"], c["min_sends"], c["auto_order"]) == (5, 0.35, 300, False),
      "saved rules are clamped and bad types ignored")

pages = {1: [{"id": 1}], 2: [{"id": 2}]}
bison.get = lambda path, params=None: {"data": pages[params["page"]], "meta": {"last_page": 2, "total": 3}}
try:
    bison.paged("/sender-emails")
    check(False, "a short read fails loudly")
except RuntimeError as e:
    check("says there are 3" in str(e), "a short read fails loudly")

# ---- export, and the browser copy of the ranking ----
import importlib                                      # noqa: E402
import json                                           # noqa: E402
import shutil                                         # noqa: E402
import subprocess                                     # noqa: E402

from app.heal import export                           # noqa: E402
from scripts.heal_fake import Fake as Fleet           # noqa: E402

importlib.reload(bison)
for p in list((state.root() / "snapshots").glob("*.json")) + list(state.root().glob("*.json")):
    p.unlink()
store.kv_set("heal_rules", {})
cfg = rules.effective()
fleet = Fleet()
gone = sorted({s["email"].split("@")[1] for s in fleet.senders_})[2]
store.kv_set("domain_lifecycle", {gone: {"state": "resting"}})
data = export.run(fleet, cfg, fleet.senders())
check(not data["errors"] and data["rows"] and data["history"], "the export builds rows and the trend with no errors")
check(all(len(r["d10"][0]) == 10 for r in data["rows"]), "every row has ten weekdays of history")
check(next(r for r in data["rows"] if r["domain"] == gone)["held"] == rank.RETIRED,
      "a domain the old rotation retired is never picked")
t = state.read("timelines.json")[data["rows"][0]["domain"]]
check(len(t["sent"]) == len(t["wscore"]) > 5 and t["totals"]["sent"] > 0, "each domain has weekly history and totals")
check(all(h["sends"] >= export.MIN_WEEK_SENDS for h in data["history"]), "tiny 7-day windows are left off the trend")
check(data["history"][-1]["date"] <= data["date"] and all(dt.date.fromisoformat(h["date"]).weekday() < 5
                                                           for h in data["history"]), "the trend is weekdays only")
saved = rules.save({"min_sends": 10 ** 9, "auto_order": True, "max_orders_per_month": 12})
check(saved["min_sends"] == 20000 and saved["auto_order"] is False and saved["max_orders_per_month"] == 3,
      "the page cannot turn ordering on, and what it saves is clamped")

if shutil.which("node"):
    js = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "static", "heal_rank.js")
    for override in ({}, {"compare": "client", "min_days_sending": 0, "max_park_share": 0.02, "domains_per_cycle": 5},
                     {"peer_overlap": 1.0, "min_peers": 20, "min_expected_replies": 50}):
        c = {**cfg, **override}
        py = rank.run(fleet, c, fleet.senders())
        out = subprocess.run(["node", "-e", "const h=require(process.argv[1]);const i=JSON.parse(require('fs').readFileSync(0));"
                              "const r=h.score(i.rows,i.cfg,i.today);console.log(JSON.stringify({r,p:h.pick(r,i.cfg,0)}))", js],
                             input=json.dumps({"rows": data["rows"], "cfg": c, "today": data["date"]}),
                             capture_output=True, text=True, check=True).stdout
        got = json.loads(out)
        same = [(d["domain"], d["excluded"], None if d["z"] is None else round(d["z"], 9)) for d in py["domains"]]
        check(same == [(d["domain"], d["excluded"], None if d["z"] is None else round(d["z"], 9)) for d in got["r"]]
              and py["next_park"] == [d["domain"] for d in got["p"]["picked"]],
              f"the page's ranking matches rank.py ({override or 'default rules'})")
else:
    print("SKIP the page's ranking check (node is not installed)")

# ---- the dry-run cycle ----
from app.heal import cycle                            # noqa: E402

for p in list(state.root().glob("*.json")):
    if p.name != "warmup.json":
        p.unlink()
store.kv_set("heal_rules", {})
store.kv_set("domain_lifecycle", {})
state.save_snapshot(fleet.senders())
cfg = {**rules.effective(), "min_days_sending": 0, "max_park_share": 0.35}
real = {"domain": "kept.com", "status": "parked", "cycle": "2020-01", "sender_ids": []}
state.write("ledger.json", [real, {"domain": "old.com", "status": "dry-run", "cycle": cycle.cycle_name(state.today())}])
p1 = cycle.plan(fleet, cfg, fleet.senders())
ranked = rank.run(fleet, cfg, fleet.senders())
check([e["domain"] for e in p1["entries"]] == ranked["next_park"] and len(p1["entries"]) == cfg["domains_per_cycle"],
      "the dry run picks exactly what the ranking says is next")
e0 = p1["entries"][0]
check(e0["inboxes"] == len(e0["sender_ids"]) == e0["replacement"]["inboxes"], "the replacement has as many inboxes as the parked domain")
check({n["first_name"] for n in e0["sender_names"]} == {"Dana", "Sam"} and e0["daily_limit"] in (8, 9, 10),
      "owner names and the median daily limit are copied")
check(e0["replacement"]["tag"] == "SelfHeal VICTIG " + cycle.cycle_name(state.today()), "the replacement tag is named for the cycle")
check(all(c["status"] != "completed" for e in p1["entries"] for c in e["leaves"]), "completed campaigns are not listed")
weak = next(e for e in p1["entries"] if e["domain"] == fleet.weakest)
check(any(c["id"] == 4 and c["senders_left"] == 0 for c in weak["leaves"]) and any("no inboxes" in w for w in p1["warnings"]),
      "a campaign that parking would empty is flagged")
check(any(c["pauses"] for c in weak["leaves"]) and any(not c["pauses"] for c in weak["leaves"]),
      "running campaigns are paused and paused ones are not")
led = state.read("ledger.json")
check(real in led and not any(e["domain"] == "old.com" for e in led), "a rerun replaces old dry-run entries and leaves real ones alone")
p2 = cycle.plan(fleet, cfg, fleet.senders())
check(len([e for e in state.read("ledger.json") if e["status"] == "dry-run"]) == len(p2["entries"]), "running it twice does not duplicate entries")
check("Nothing was changed" in cycle.report_text(p2) and (state.root() / "reports").glob("cycle-*.md"), "a report is written")
check(any("already ran" in w for w in cycle.plan(fleet, cfg, fleet.senders())["warnings"]) is False, "an old real cycle does not block this month's dry run")
state.write("ledger.json", [{**real, "cycle": cycle.cycle_name(state.today())}])
check(any("already ran" in w for w in cycle.plan(fleet, cfg, fleet.senders())["warnings"]), "a real cycle this month is mentioned")

# ---- parking one domain (phase 4) ----
from app.heal import park                              # noqa: E402
from scripts.heal_fake import Writable                         # noqa: E402

nop = lambda s: None                                   # the tests do not wait


def fresh(**k):
    state.write("ledger.json", [])
    return Writable(**k)


bf = fresh()
state.save_snapshot(bf.senders())
picks = rank.run(bf, cfg, bf.senders())["next_park"]
other = next(d for d in picks if d != bf.weakest)
try:
    park.park(bf, cfg, "not-a-pick.com", sleep=nop)
    check(False, "an unknown domain is refused")
except park.Refused:
    check(bf.calls == [], "a domain that is not a pick is refused and nothing is written to Bison")
if bf.weakest in picks:
    try:
        park.park(bf, cfg, bf.weakest, sleep=nop)
        check(False, "parking that would empty a campaign is refused")
    except park.Refused as e:
        check("no inboxes" in str(e) and bf.calls == [], "parking that would empty a campaign is refused before any write")

seen = {}
orig_pause = bf.pause
def spy_pause(cid):
    seen.setdefault("ledger_first", [e for e in state.read("ledger.json") if e["domain"] == other and e["status"] == "parked"])
    orig_pause(cid)
bf.pause = spy_pause
mine = {s["id"] for s in bf.senders() if s["email"].endswith("@" + other)}
before = {c: set(m) for c, m in bf.members.items()}
e = park.park(bf, cfg, other, sleep=nop)
check(seen.get("ledger_first"), "the ledger entry is written before the first change in Bison")
check(not e["problems"] and not e["incomplete"], "a clean park reports no problems")
check(all(not (bf.sender_open_campaigns(i)) for i in mine), "no inbox of the parked domain is left in an open campaign")
check(bf.status[1] == "active" and bf.status[2] == "active", "running campaigns are resumed afterwards")
others_ok = all(bf.members[c] - mine == before[c] - mine for c in bf.members)
check(others_ok, "only the parked domain's inboxes came out")
kinds = [c[0] for c in bf.calls]
check(kinds.index("pause") < kinds.index("remove") < kinds.index("resume") and "attach" not in kinds,
      "it pauses, removes, then resumes, and attaches nothing")
check(tuple(sorted(mine)) in [tuple(sorted(c[2])) for c in bf.calls if c[0] == "remove"], "all of the domain's inboxes go in one removal call")
check(any(c[0] == "tag" and c[1].startswith("SelfHeal parked ") for c in bf.calls) and bf.tagged_ids(1) == mine, "the parked tag is applied to every inbox")
check(not any("warm" in str(c) for c in bf.calls), "warm-up is not touched")
led = [x for x in state.read("ledger.json") if x["domain"] == other]
check(len(led) == 1 and led[0]["status"] == "parked" and led[0]["parked_at"] and led[0]["actions"], "the ledger holds one parked entry with its action log")
try:
    park.park(bf, cfg, picks[-1], sleep=nop)
    check(False, "a second park in the same month is refused")
except park.Refused as r:
    check("already ran" in str(r), "a second park in the same month is refused")

# slow Bison: the removal does not land in time -> reported, campaign still resumed, repark finishes it
slow = fresh(lag=10 ** 9)
state.save_snapshot(slow.senders())
sp = next(d for d in rank.run(slow, cfg, slow.senders())["next_park"] if d != slow.weakest)
e = park.park(slow, cfg, sp, sleep=nop)
check(e["incomplete"] and any("repark" in p for p in e["problems"]), "a removal that never lands is reported as a problem")
check(slow.status[1] == "active" and slow.status[2] == "active", "campaigns are resumed even when the removal did not land")
slow.lag = 0
slow.pending = [[0, c, i] for _, c, i in slow.pending]
res = park.repark(slow, sleep=nop)
check(res.get(sp) == [] and not state.read("ledger.json")[0]["incomplete"], "repark finishes the job")

# a resume that fails is called out in capitals
bad = fresh(fail_resume=(1,))
state.save_snapshot(bad.senders())
bp = next(d for d in rank.run(bad, cfg, bad.senders())["next_park"] if d != bad.weakest)
e = park.park(bad, cfg, bp, sleep=nop)
check(any("RESUME CAMPAIGN" in p and "BY HAND" in p for p in e["problems"]), "a failed resume says to resume it by hand")

# undo puts the inboxes back
u = fresh()
state.save_snapshot(u.senders())
up = next(d for d in rank.run(u, cfg, u.senders())["next_park"] if d != u.weakest)
park.park(u, cfg, up, sleep=nop)
umine = {s["id"] for s in u.senders() if s["email"].endswith("@" + up)}
park.undo(u, up)
check(umine <= u.members[1] and state.read("ledger.json")[0]["status"] == "undone", "undo re-attaches the inboxes and marks the entry")

# ---- replacements: provider dry run, check, swap-in plan, rest plan (phase 5) ----
from app import config                                  # noqa: E402
from app.heal import provider, replace                  # noqa: E402

config.BISON_LOGIN_EMAIL, config.BISON_LOGIN_PASSWORD, config.BISON_WORKSPACE = "ops@example.com", "hunter2-secret", "victig"
config.HYPERTIDE_API_KEY, config.BISON_KEY_VICTIG = "ht-key", "bison-key"


class Resp:
    def __init__(self, code=200, body=None):
        self.status_code, self._b, self.content = code, body if body is not None else {}, b"x"
        self.text = str(self._b)

    def json(self):
        return self._b

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class Http:
    """Stands in for Hypertide. Records calls; `leak` makes the dry run create a real pending order."""
    def __init__(self, leak=False, code=200, message="valid"):
        self.calls, self.leak, self.code, self.message, self.pending = [], leak, code, message, []

    def __call__(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if url.endswith("/orders/pending"):
            return Resp(200, {"orders": [{"domain": d} for d in self.pending]})
        if url.endswith("/orders") and method == "POST":
            if self.leak:
                self.pending.append(kw["json"]["domains"][0])
            return Resp(self.code, {"success": self.code < 300, "message": self.message + " hunter2-secret"})
        raise AssertionError("unexpected call " + url)


store.kv_set("heal_rules", {})
base = fresh()
state.save_snapshot(base.senders())
rp = next(d for d in rank.run(base, cfg, base.senders())["next_park"] if d != base.weakest)
entry = park.park(base, cfg, rp, sleep=nop)
free = lambda url, timeout=0: Resp(404)
h = Http()
o = provider.validate_order(entry, http=h, rdap=free)
sent = [c for c in h.calls if c[0] == "POST"]
check(o["ok"] and len(sent) == 1 and sent[0][2]["headers"]["x-dry-run"] == "true", "the order check sends Hypertide's dry-run header")
check(sent[0][2]["json"]["warmup_setup"]["tags"][0] == entry["replacement"]["tag"] and sent[0][2]["json"]["sending_settings"]["daily_limit"] == entry["daily_limit"]
      and {u["first_name"] for u in sent[0][2]["json"]["users"]} == {"Dana", "Sam"}, "the order carries the replacement tag, daily limit and owner names")
check("hunter2-secret" not in json.dumps(o) and "hunter2-secret" not in json.dumps(state.read("order_check.json")), "the Bison password never reaches the result or the saved file")
check(o["inboxes_given"] == 52 and any("would give 52" in w for w in o["warnings"]) is (entry["inboxes"] != 52), "it says how many inboxes the order would give against how many were parked")
check(not any(c[1].endswith("/orders/bulk") or "charge" in c[1] for c in h.calls), "nothing is charged and no real order endpoint is used")
leak = provider.validate_order(entry, http=Http(leak=True), rdap=free)
check(not leak["ok"] and any("REAL UNPAID ORDER" in w for w in leak["warnings"]), "a dry run that creates a real order is flagged loudly")
config.BISON_LOGIN_PASSWORD = ""
h2 = Http()
g = provider.validate_order(entry, http=h2, rdap=free)
check(not g["ok"] and g["gaps"] and h2.calls == [], "a missing Bison login stops it before anything is sent")
config.BISON_LOGIN_PASSWORD = "hunter2-secret"
check(provider.pick_name(used=set(), rdap=lambda u, timeout=0: Resp(200)) is None, "a name the registry shows as taken is never offered")
check(provider.pick_name(used=set(), rdap=lambda u, timeout=0: (_ for _ in ()).throw(TimeoutError())) is None, "a registry timeout is not read as available")
for fn in (provider.place_order,):
    try:
        fn(entry)
        check(False, "real orders are refused")
    except provider.NotYet:
        pass
check(True, "real orders are refused")

tag = entry["replacement"]["tag"]
ledger_now = state.read("ledger.json")
check(replace.check(base, cfg, base.senders())[0]["lines"][0].count("no inboxes tagged") == 1, "check reports when nothing has arrived")


def arrive(n, days_old, bad=0, domain="getvictigarrived.com"):
    for k in range(n):
        base.senders_.append({"id": 90000 + k, "email": f"a{k}@{domain}", "name": "Dana Lee", "daily_limit": 5, "tags": [{"name": tag}],
                              "status": "Not connected" if k < bad else "Connected",
                              "created_at": (state.today() - dt.timedelta(days=days_old)).isoformat() + "T10:00:00Z",
                              "emails_sent_count": 0, "unique_replied_count": 0, "interested_leads_count": 0, "bounced_count": 0})


want = entry["inboxes"]
arrive(want, 3)
r = replace.check(base, cfg, base.senders())[0]
check("warm-up runs until" in " ".join(r["lines"]) and not r["ready"], "a new replacement is held until 21 days of warm-up")
base.senders_[:] = [s for s in base.senders_ if s["id"] < 90000]
arrive(want, 30, bad=2)
r = replace.check(base, cfg, base.senders())[0]
check(not r["ready"] and "2 are not Connected" in " ".join(r["lines"]), "a swap is held while any replacement inbox is not Connected")
base.senders_[:] = [s for s in base.senders_ if s["id"] < 90000]
arrive(want - 5, 30)
check("only %d of %d" % (want - 5, want) in " ".join(replace.check(base, cfg, base.senders())[0]["lines"]), "a swap is held while inboxes are still arriving")
base.senders_[:] = [s for s in base.senders_ if s["id"] < 90000]
arrive(want, 30)
r = replace.check(base, cfg, base.senders())[0]
check(r["ready"] and r["targets"] and all(base.status[c] in ("active", "paused") for c in r["targets"]), "ready replacements target the parked domain's active or paused campaigns")
before_calls = len(base.calls)
check(state.read("ledger.json") == ledger_now, "check without apply does not touch the ledger")
replace.check(base, cfg, base.senders(), apply=True)
led = next(e for e in state.read("ledger.json") if e["domain"] == rp)
check(led["replacement"]["status"] == "warming" and led["replacement"]["domain"] == "getvictigarrived.com" and led["replacement"]["inboxes_in_bison"] == want,
      "check --apply records the arrival in the ledger")
check(len(base.calls) == before_calls, "check never writes to Bison")
for cid in list(base.status):
    if base.status[cid] != "completed":
        base.status[cid] = "completed"
r = replace.check(base, cfg, base.senders())
check(not r or "attach by hand" in " ".join(r[0]["lines"]), "when the parked domain's campaigns have all ended it says to attach by hand")
base.status.update({1: "active", 2: "active", 3: "queued", 4: "paused"})

led = state.read("ledger.json")
for e in led:
    if e["domain"] == rp:
        e["parked_at"] = (state.today() - dt.timedelta(days=5)).isoformat() + "T01:00:00+00:00"
state.write("ledger.json", led)
check("resting until" in replace.rest_plan(base, cfg, base.senders())[0]["action"], "a domain inside its 30-day rest is left alone")
for e in led:
    if e["domain"] == rp:
        e["parked_at"] = (state.today() - dt.timedelta(days=40)).isoformat() + "T01:00:00+00:00"
state.write("ledger.json", led)
base.members[1] |= {entry["all_sender_ids"][0]}
check("BLOCKED" in replace.rest_plan(base, cfg, base.senders())[0]["action"], "it will not cancel while an inbox is still in an open campaign")
base.members[1] -= {entry["all_sender_ids"][0]}
check("recoveryPoolRequested" in replace.rest_plan(base, cfg, base.senders())[0]["action"], "after the rest it plans a cancel that asks for the Backup Pool")

# ---- swap-in from the bench ----
from app.heal import swap                               # noqa: E402

sb = fresh()
state.save_snapshot(sb.senders())
sp = next(d for d in rank.run(sb, cfg, sb.senders())["next_park"] if d != sb.weakest)
pe = park.park(sb, cfg, sp, sleep=nop)


def bench_domain(name, n, status="Connected", base_id=95000):
    ids = []
    for k in range(n):
        sid = base_id + len(sb.senders_)
        sb.senders_.append({"id": sid, "email": f"b{k}@{name}", "name": "Dana Lee", "daily_limit": 5, "tags": [], "status": status,
                            "created_at": "2026-08-01T10:00:00Z", "emails_sent_count": 0, "unique_replied_count": 0,
                            "interested_leads_count": 0, "bounced_count": 0})
        ids.append(sid)
    return ids


ready_ids = bench_domain("getvictigbenchone.com", pe["inboxes"] - 4)       # fewer inboxes than parked: still fine
bench_domain("getvictigbenchoff.com", 10, status="Not connected")
busy_ids = bench_domain("getvictigbenchbusy.com", pe["inboxes"])
sb.members[1] |= set(busy_ids)                                               # already sending somewhere: never offered
rows = [{"domain": "getvictigbenchone.com", "ready": True, "sender_ids": ready_ids, "warmup": 96},
        {"domain": "getvictigbenchoff.com", "ready": True, "sender_ids": [s["id"] for s in sb.senders_ if s["email"].endswith("benchoff.com")], "warmup": 99},
        {"domain": "getvictigbenchbusy.com", "ready": True, "sender_ids": busy_ids, "warmup": 99},
        {"domain": "getvictignotready.com", "ready": False, "sender_ids": ready_ids, "warmup": 99}]
calls0 = len(sb.calls)
dry = swap.swap_in(sb, cfg, sp, rows)
check(dry["bench"] == "getvictigbenchone.com" and len(sb.calls) == calls0, "a dry run names the ready bench domain and writes nothing")
check(all(c in dry["targets"] for c in dry["targets"]) and all(sb.status[c] in ("active", "paused", "queued") for c in dry["targets"]),
      "it targets only the parked domain's active or paused campaigns")
for bad_rows, why in (([], "no ready bench domain"), (rows[1:3] + rows[3:], "nothing connected or already sending")):
    try:
        swap.swap_in(sb, cfg, sp, bad_rows)
        check(False, "refused: " + why)
    except swap.Refused as e:
        check("No bench domain is ready" in str(e), "refused when there is " + why)
seen = {}
orig_attach = sb.attach_senders
def spy_attach(cid, ids):
    seen.setdefault("ledger_first", [e for e in state.read("ledger.json") if e["domain"] == sp and (e.get("replacement") or {}).get("status") == "swapping"])
    orig_attach(cid, ids)
sb.attach_senders = spy_attach
res = swap.swap_in(sb, cfg, sp, rows, apply=True)
check(seen.get("ledger_first"), "the ledger is written before the first attach")
check(not res["problems"] and all(set(ids) <= sb.members[cid] for cid, ids in res["attach"].items()), "the bench inboxes are in every target campaign")
check(any(c[0] == "attach_tag" for c in sb.calls) and sb.tagged_ids(sb.tags[pe["replacement"]["tag"]]) == set(ready_ids), "the bench inboxes carry the replacement tag")
check(not any(c[0] in ("pause", "resume", "remove") for c in sb.calls[calls0:]), "swapping in pauses and removes nothing")
led = next(e for e in state.read("ledger.json") if e["domain"] == sp)
check(led["replacement"]["status"] == "swapped" and led["replacement"]["source"] == "bench" and led["replacement"]["domain"] == "getvictigbenchone.com",
      "the ledger records the swap and that it came from the bench")
check((store.kv_get("domain_lifecycle") or {}).get("getvictigbenchone.com", {}).get("state") == "active", "the old bench list stops offering a swapped-in domain")
try:
    swap.swap_in(sb, cfg, sp, rows, apply=True)
    check(False, "a second swap for the same domain is refused")
except swap.Refused as e:
    check("already has its replacement" in str(e), "a second swap for the same domain is refused")
ended = fresh()
state.save_snapshot(ended.senders())
ep = next(d for d in rank.run(ended, cfg, ended.senders())["next_park"] if d != ended.weakest)
park.park(ended, cfg, ep, sleep=nop)
ended.status.update({1: "completed", 2: "completed", 3: "completed"})
try:
    swap.swap_in(ended, cfg, ep, rows)
    check(False, "refused when the parked domain's campaigns have ended")
except swap.Refused as e:
    check("attach by hand" in str(e), "refused with 'attach by hand' when the parked domain's campaigns have ended")

# ---- an approved park, run by the desk itself ----
from zoneinfo import ZoneInfo                           # noqa: E402
from app import alerts                                  # noqa: E402
from app.heal import approval                           # noqa: E402

UTC = dt.timezone.utc


def scene(fail_resume=(), bench_ready=True):
    store.kv_set("alerts_open", {})
    store.kv_set("domain_lifecycle", {})
    for n in ("approval.json", "plan.json"):
        (state.root() / n).unlink(missing_ok=True)
    w = fresh(fail_resume=fail_resume)
    state.save_snapshot(w.senders())
    p = cycle.plan(w, cfg, w.senders())
    d = next(e["domain"] for e in p["entries"] if e["domain"] != w.weakest)
    ids = []
    for k in range(40):
        sid = 97000 + k
        w.senders_.append({"id": sid, "email": f"b{k}@getvictigspare.com", "name": "Dana Lee", "daily_limit": 5, "tags": [],
                           "status": "Connected", "created_at": "2026-08-01T10:00:00Z", "emails_sent_count": 0,
                           "unique_replied_count": 0, "interested_leads_count": 0, "bounced_count": 0})
        ids.append(sid)
    rows = [{"domain": "getvictigspare.com", "ready": bench_ready, "sender_ids": ids, "warmup": 95}]
    w.calls.clear()
    return w, d, rows


NOW = dt.datetime(2026, 12, 15, 22, 0, tzinfo=UTC)                  # 3 pm in Denver
w, d, rows = scene()
try:
    approval.approve("not-in-the-plan.com", "max@example.com", cfg, now=NOW)
    check(False, "an approval for a domain that is not in the dry run is refused")
except park.Refused:
    check(True, "an approval for a domain that is not in the dry run is refused")
a = approval.approve(d, "max@example.com", cfg, now=NOW)
local = dt.datetime.fromisoformat(a["run_at"]).astimezone(ZoneInfo(cfg["timezone"]))
check(a["status"] == "pending" and local.strftime("%H:%M") == "23:45" and local.day == 15 and a["approved_by"] == "max@example.com",
      "an approval is recorded with who approved it and runs at the nightly time that evening")
try:
    approval.approve(d, "max@example.com", cfg, now=NOW)
    check(False, "a second approval while one is pending is refused")
except park.Refused:
    check(True, "a second approval while one is pending is refused")
run_at = dt.datetime.fromisoformat(a["run_at"])
approval.tick(w, cfg, rows, now=run_at - dt.timedelta(minutes=1), sleep=nop)
check(w.calls == [] and approval.read()["status"] == "pending", "nothing happens before the scheduled time")
approval.tick(w, cfg, rows, now=run_at + dt.timedelta(minutes=1), sleep=nop)
done = approval.read()
led = next(e for e in state.read("ledger.json") if e["domain"] == d)
check(done["status"] == "done" and "getvictigspare.com" in done["result"], "at the scheduled time the desk parks and swaps in the bench domain by itself")
check(led["status"] == "parked" and led["replacement"]["status"] == "swapped" and led["replacement"]["source"] == "bench", "the ledger shows the park and the bench swap")
check(w.status[1] == "active" and w.status[2] == "active", "campaigns are running again afterwards")
n = len(w.calls)
approval.tick(w, cfg, rows, now=run_at + dt.timedelta(minutes=10), sleep=nop)
check(len(w.calls) == n, "an approval runs once and never again")
try:
    approval.approve(d, "max@example.com", cfg, now=run_at + dt.timedelta(hours=1))
    check(False, "a second park in the same month is refused")
except park.Refused as e:
    check("already ran" in str(e) or "not in the latest" in str(e), "a second park in the same month is refused")

w, d, rows = scene(bench_ready=False)
a = approval.approve(d, "max@example.com", cfg, now=NOW)
approval.tick(w, cfg, rows, now=dt.datetime.fromisoformat(a["run_at"]) + dt.timedelta(minutes=1), sleep=nop)
check(approval.read()["status"] == "stopped" and w.calls == [] and "no bench domain" in approval.read()["result"], "with no ready bench domain nothing is parked")
check(approval.KEY in alerts.due_alerts(), "a stopped run raises an alert so a person hears about it")

w, d, rows = scene(fail_resume=(1,))
a = approval.approve(d, "max@example.com", cfg, now=NOW)
approval.tick(w, cfg, rows, now=dt.datetime.fromisoformat(a["run_at"]) + dt.timedelta(minutes=1), sleep=nop)
check(approval.read()["status"] == "stopped" and not any(c[0] == "attach" for c in w.calls) and "RESUME" in approval.read()["result"],
      "a park with problems is not followed by a swap and says what to do")

w, d, rows = scene()
a = approval.approve(d, "max@example.com", cfg, now=NOW)
approval.tick(w, cfg, rows, now=dt.datetime.fromisoformat(a["run_at"]) + dt.timedelta(minutes=45), sleep=nop)
check(approval.read()["status"] == "done", "a desk that was down at the scheduled time still runs it within the hour")
w, d, rows = scene()
a = approval.approve(d, "max@example.com", cfg, now=NOW)
approval.tick(w, cfg, rows, now=dt.datetime.fromisoformat(a["run_at"]) + dt.timedelta(hours=2), sleep=nop)
check(approval.read()["status"] == "expired" and w.calls == [], "an approval that missed its window expires and does nothing")

w, d, rows = scene()
a = approval.approve(d, "max@example.com", cfg, now=NOW)
a["status"], a["started_at"] = "running", (dt.datetime.fromisoformat(a["run_at"])).isoformat()
state.write("approval.json", a)
approval.tick(w, cfg, rows, now=dt.datetime.fromisoformat(a["run_at"]) + dt.timedelta(hours=2), sleep=nop)
check(approval.read()["status"] == "interrupted" and w.calls == [], "a run cut off by a restart is marked and never repeated by itself")

w, d, rows = scene()
a = approval.approve(d, "max@example.com", cfg, now=NOW)
approval.cancel("max@example.com")
approval.tick(w, cfg, rows, now=dt.datetime.fromisoformat(a["run_at"]) + dt.timedelta(minutes=1), sleep=nop)
check(approval.read()["status"] == "cancelled" and w.calls == [], "a cancelled approval never runs")

# ---- the automatic monthly rotation and the cancel step ----
from app.heal import nightly                            # noqa: E402


class Hyper:
    def __init__(self, order=("ord-1", "sub-1")):
        self.order = order

    def order_of(self, domain):
        return self.order


class Cancel:
    """Hypertide's cancel call. `fail` refuses the dry run or the real call."""
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def __call__(self, method, url, **kw):
        dry = kw["headers"].get("x-dry-run") == "true"
        self.calls.append((dry, kw["json"]))
        bad = self.fail == ("dry" if dry else "real")
        return Resp(400 if bad else 200, {"success": not bad, "message": "no" if bad else "ok"})


def bench_rows(w, n=2):
    out = []
    for b in range(n):
        ids = []
        for k in range(40):
            sid = 98000 + b * 100 + k
            w.senders_.append({"id": sid, "email": f"b{k}@getvictigauto{b}.com", "name": "Dana Lee", "daily_limit": 5, "tags": [],
                               "status": "Connected", "created_at": "2026-08-01T10:00:00Z", "emails_sent_count": 0,
                               "unique_replied_count": 0, "interested_leads_count": 0, "bounced_count": 0})
            ids.append(sid)
        out.append({"domain": f"getvictigauto{b}.com", "ready": True, "sender_ids": ids, "warmup": 95 - b})
    return out


def auto_scene(bench=2):
    for k in (nightly.SWITCH, nightly.CANCEL_OK, nightly.RAN):
        store.kv_set(k, None)
    store.kv_set("alerts_open", {})
    store.kv_set("domain_lifecycle", {})
    for n in ("approval.json", "nightly.json"):
        (state.root() / n).unlink(missing_ok=True)
    w = fresh()
    state.save_snapshot(w.senders())
    rows = bench_rows(w, bench)
    w.calls.clear()
    return w, rows


acfg = {**cfg, "park_day": 10, "domains_per_cycle": 2, "min_days_sending": 0}
tz = ZoneInfo(acfg["timezone"])
park_night = dt.datetime(2027, 1, 10, 23, 46, tzinfo=tz)
w, rows = auto_scene()
check(nightly.tick(w, acfg, rows, Hyper(), now=park_night, sleep=nop) is None and w.calls == [], "switched off, the nightly run does nothing")
nightly.set_switch(True, "max@example.com")
check(nightly.tick(w, acfg, rows, Hyper(), now=park_night - dt.timedelta(minutes=5), sleep=nop) is None, "nothing before the nightly time")
w.members[4] = set()          # no campaign that parking would empty
picks = rank.run(w, acfg, w.senders())["next_park"]
lines = nightly.tick(w, acfg, rows, Hyper(), now=park_night, sleep=nop)
led = state.read("ledger.json", [])
good = [e for e in led if e["status"] == "parked" and e["replacement"]["status"] == "swapped"]
check(1 <= len(good) <= 2 and {e["domain"] for e in good} <= set(picks) and len({e["replacement"]["domain"] for e in good}) == len(good),
      "on park day it parks the weakest and swaps a different bench domain in for each")
n = len(w.calls)
check(nightly.tick(w, acfg, rows, Hyper(), now=park_night + dt.timedelta(minutes=5), sleep=nop) is None and len(w.calls) == n, "it runs once a night")

w, rows = auto_scene(bench=0)
nightly.set_switch(True, "max@example.com")
lines = nightly.tick(w, acfg, rows, Hyper(), now=park_night, sleep=nop)
check(w.calls == [] and "needs to be bought" in " ".join(lines) and nightly.ALERT in alerts.due_alerts(), "an empty bench parks nothing and says a domain needs buying")
nightly.tick(w, acfg, rows, Hyper(), now=park_night + dt.timedelta(days=1), sleep=nop)
nightly.tick(w, acfg, rows, Hyper(), now=park_night + dt.timedelta(days=2), sleep=nop)
check(nightly.ALERT in alerts.due_alerts(), "a failed run's alert survives later quiet nights")
nightly.resolve()
check(nightly.ALERT not in alerts.due_alerts(), "a person can mark it resolved")
w, rows = auto_scene()
nightly.set_switch(True, "max@example.com")
nightly.tick(w, acfg, rows, Hyper(), now=park_night + dt.timedelta(days=1), sleep=nop)
check(not any(c[0] == "remove" for c in w.calls), "it only parks on the park day")

# cancelling after the rest
w, rows = auto_scene()
p1 = next(d for d in rank.run(w, acfg, w.senders())["next_park"])
e1 = park.park(w, {**acfg, "max_park_share": 0.35}, p1, force=True, sleep=nop)
try:
    nightly.cancel(w, acfg, p1, Hyper(), Cancel())
    check(False, "a resting domain is not cancelled")
except park.Refused as r:
    check("rests until" in str(r), "a domain still resting is not cancelled")
led = state.read("ledger.json")
led[0]["parked_at"] = "2026-11-01T06:00:00+00:00"
state.write("ledger.json", led)
h = Cancel()
nightly.set_switch(True, "max@example.com")
lines = nightly.tick(w, acfg, rows, Hyper(), now=dt.datetime(2027, 1, 20, 23, 46, tzinfo=tz), http=h, sleep=nop)
check(h.calls == [] and "needs your approval" in " ".join(lines), "the first cancel waits for a person")
check(nightly.WAITING in alerts.due_alerts() and nightly.ALERT not in alerts.due_alerts(), "a waiting cancel is its own alert, not a failed run")
w.members[1] |= {e1["all_sender_ids"][0]}
try:
    nightly.cancel(w, acfg, p1, Hyper(), Cancel())
    check(False, "not cancelled while attached")
except park.Refused:
    check(True, "nothing is cancelled while an inbox is still in an open campaign")
w.members[1] -= {e1["all_sender_ids"][0]}
try:
    nightly.cancel(w, acfg, p1, Hyper((None, None)), Cancel())
    check(False, "no order")
except park.Refused:
    check(True, "nothing is cancelled when Hypertide shows no order for it")
bad = Cancel(fail="dry")
ok, note = nightly.cancel(w, acfg, p1, Hyper(), bad)
check(not ok and [c[0] for c in bad.calls] == [True], "a refused dry run means no real cancel is sent")
h = Cancel()
ok, note = nightly.cancel(w, acfg, p1, Hyper(), h)
body = h.calls[-1][1]
check(ok and [c[0] for c in h.calls] == [True, False] and body["recoveryPoolRequested"] is True and body["domainRecordIds"] == ["ord-1"]
      and body["isPartialProductCancellation"] is True and "productIds" not in body,
      "the cancel dry-runs first, names one domain's record and asks for the Backup Pool")
led = state.read("ledger.json")
check(led[0]["status"] == "cancelled" and (store.kv_get("domain_lifecycle") or {})[p1]["state"] == "resting" and p1 not in swap._used(),
      "a cancelled domain can come back onto the bench")
print("all checks passed")
