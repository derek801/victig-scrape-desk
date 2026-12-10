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
print("all checks passed")
