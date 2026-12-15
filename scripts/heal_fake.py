"""A made-up Bison fleet for the self-healing tests and the page preview. Nothing here talks to the network."""
import datetime as dt
import random

from app.heal import bison, state

NAMES = ("get go try hello your meet join".split(), "victigteam victighiring victigscreening victighr victigclient "
         "victigtalent victigresource victigbackground".split(), ["", "hq", "hub", "online", "help", "guide"])


class Fake:
    ACTIVE = bison.ACTIVE

    def __init__(self, domains=56, inboxes=50, seed=7):
        rnd = random.Random(seed)
        self.today = state.today()
        self.senders_, self.camps_of, self.rate, self.born, self.weakest = [], {}, {}, {}, None
        names = []
        while len(names) < domains:
            n = "".join(rnd.choice(p) for p in NAMES) + ".com"
            if n not in names:
                names.append(n)
        sid = 1000
        for i, d in enumerate(names):
            age = 20 if i == 3 else rnd.randint(70, 260)
            self.born[d] = self.today - dt.timedelta(days=age)
            self.rate[d] = max(0.001, rnd.gauss(0.013, 0.0022)) * (0.55 if i in (0, 1) else 1)
            if i == 1:                      # i % 9 == 0 domains are tiny and never scored
                self.weakest = d
            for k in range(inboxes if i % 9 else 3):
                sid += 1
                sent = rnd.randint(90, 220) * min(age, 120) // 100
                self.senders_.append({
                    "id": sid, "email": f"user{k}@{d}", "name": ("Dana Lee", "Sam Cho")[k % 2], "daily_limit": 8 + k % 3, "created_at": self.born[d].isoformat() + "T10:00:00Z", "tags": [],
                    "status": "Not connected" if (i, k) in ((4, 0), (4, 1)) else "Connected",
                    "emails_sent_count": sent, "unique_replied_count": int(sent * self.rate[d] + rnd.random()),
                    "interested_leads_count": int(sent * self.rate[d] * 0.2 + rnd.random()), "bounced_count": sent // 90})
                if i % 13 != 12:                      # a few domains are not in any campaign
                    self.camps_of[sid] = {1, 2} if i % 4 else {1, 2, 3}

    def senders(self):
        return self.senders_

    def campaigns(self):
        return [{"id": 1, "status": "active", "name": "HR leaders"}, {"id": 2, "status": "active", "name": "Staffing"},
                {"id": 3, "status": "queued", "name": "Property managers"},
                {"id": 4, "status": "paused", "name": "Old HR test"}, {"id": 5, "status": "completed", "name": "Finished"}]

    def campaign_sender_ids(self, cid):
        if cid in (4, 5):                      # an old paused campaign holding only the weakest domain's inboxes
            return {s["id"] for s in self.senders_ if s["email"].endswith(self.weakest)} if cid == 4 else {self.senders_[0]["id"]}
        return {i for i, c in self.camps_of.items() if cid in c}

    def _domain(self, ids):
        first = next(s for s in self.senders_ if s["id"] == ids[0])
        return first["email"].split("@")[1]

    def first_send(self, ids, start, end):
        return (self.born[self._domain(list(ids))] + dt.timedelta(days=21)).isoformat()

    def _series(self, start, end, per_day, rate, begin, seed):
        rnd = random.Random(seed)
        out = {k: [] for k in ("Sent", "Replied", "Interested", "Bounced")}
        d = dt.date.fromisoformat(start)
        while d <= dt.date.fromisoformat(end):
            n = int(per_day * rnd.uniform(0.7, 1.3)) if d.weekday() < 5 and d >= begin else 0
            r = int(n * rate * rnd.uniform(0.5, 1.5) + rnd.random()) if n else 0
            for key, v in zip(out, (n, r, r // 5, n // 90)):
                out[key].append([d.isoformat(), v])
            d += dt.timedelta(days=1)
        return [{"label": k, "dates": v} for k, v in out.items()]

    def events(self, ids, start, end):
        d = self._domain(ids)
        return self._series(start, end, len(ids) * 3, self.rate[d], self.born[d] + dt.timedelta(days=21), d)

    def fleet_stats(self, start, end):
        return self._series(start, end, 7500, 0.0125, dt.date(2000, 1, 1), "fleet")

    def warmup(self, start, end):
        rnd = random.Random(start)
        return [{"id": s["id"], "warmup_emails_sent": rnd.randint(8, 30), "warmup_score": rnd.choice((99, 98, 100, 96, 88))}
                for s in self.senders_]


class Writable(Fake):
    """The same fleet with campaigns that change. Mimics Bison: a campaign must be paused before senders come out, and
    the removal lands later (`lag` polls). `calls` records every write so tests can see exactly what was touched."""

    def __init__(self, *a, lag=3, fail_resume=(), **k):
        super().__init__(*a, **k)
        self.status = {c["id"]: c["status"] for c in Fake.campaigns(self)}
        self.members = {c: set(Fake.campaign_sender_ids(self, c)) for c in self.status}
        self.lag, self.fail_resume, self.pending, self.calls = lag, set(fail_resume), [], []
        self.tags, self.tagged = {}, {}

    def campaigns(self):
        return [{**c, "status": self.status[c["id"]]} for c in Fake.campaigns(self)]

    def campaign_sender_ids(self, cid):
        return set(self.members[cid])

    def campaign_status(self, cid):
        return self.status[cid]

    def pause(self, cid):
        self.calls.append(("pause", cid))
        self.status[cid] = "paused"

    def resume(self, cid):
        self.calls.append(("resume", cid))
        if cid in self.fail_resume:
            raise RuntimeError("Bison said no")
        self.status[cid] = "active"

    def remove_senders(self, cid, ids):
        self.calls.append(("remove", cid, tuple(ids)))
        if self.status[cid] not in ("paused", "draft"):
            raise RuntimeError("campaign must be paused")
        self.pending.append([self.lag, cid, set(ids)])

    def attach_senders(self, cid, ids):
        self.calls.append(("attach", cid, tuple(ids)))
        self.members[cid] |= set(ids)

    def sender_open_campaigns(self, sid):
        for p in self.pending:                    # every poll moves the queued removal closer
            p[0] -= 1
            if p[0] <= 0:
                self.members[p[1]] -= p[2]
        self.pending = [p for p in self.pending if p[0] > 0]
        return {c for c, m in self.members.items() if sid in m and self.status[c] not in ("completed", "archived")}

    def tag_id(self, name):
        self.calls.append(("tag", name))
        return self.tags.setdefault(name, len(self.tags) + 1)

    def attach_tag(self, tid, ids):
        self.calls.append(("attach_tag", tid))
        self.tagged.setdefault(tid, set()).update(ids)

    def tagged_ids(self, tid):
        return set(self.tagged.get(tid, ()))

    def find_tag(self, name):
        return self.tags.get(name)

