"""Automatic rotation: when a domain's health lands in the Retire zone, swap a warmed bench domain in, take the
retired one off its campaigns, and note that the bench needs refilling.

Modes (setting `rotation_mode`):  off | dry (default: plans and logs, changes nothing) | live (really calls Bison).
Guardrails: live swaps happen at most once every `rotation_every_days` (7), a daily swap cap and a per-pass limit (when more domains are in Retire than that, the worst ones are replaced
first and the rest wait, with a note on the page), the replacement must be warm AND have healthy DNS
(re-checked at swap time), the new mailboxes go onto each campaign BEFORE the old ones come off (no gap, leads stay
with the campaign), and every step is written to `rotation_log`.

Retired domains go to Hypertide's Backup Pool to recover (`pool_step`): cancel the subscription for that domain, then add
the cancelled order to the pool, retrying each pass until Hypertide accepts it; after POOL_GIVE_UP failed passes it raises
one alert for that domain so a person can step in. Only live mode does this.

What stays with a person (shown on the page and in the weekly heartbeat): buying new bench domains unless bench_autobuy is
on, registrar nameserver changes for domains Hypertide does not manage.

The executors (`Bison`, `Hypertide`) are small classes so tests can swap in fakes; this module never talks to Chat."""
import datetime as dt
import json
import time

import requests

from . import alerts, config, inbox, ordering, store

NEEDS_PERSON = ["Buy new bench domains: the desk can order them, but only when bench_autobuy is switched on and rotation is live "
                "(until then a person orders them in Hypertide)", "Registrar nameserver changes for domains Hypertide does not manage"]
WARM_MIN = 85                      # average Bison warm-up score a replacement's mailboxes need
ERR_KEY = "inbox:rotation:error"
MASS_KEY = "inbox:rotation:mass"
WAIT_KEY = "inbox:rotation:waiting"
EMPTY_KEY = "inbox:rotation:bench-empty"
POOL_KEY = "inbox:rotation:pool:"        # + domain: alert when a domain cannot be put in the Backup Pool
POOL_GIVE_UP = 6                         # failed passes in a row before a person is asked
HAPI = "https://backend.hypertide.io/api/v1"


# ---- executors -----------------------------------------------------------------------------------

class Bison:
    def __init__(self):
        self.base = config.BISON_URL.rstrip("/")
        self.h = {"Authorization": "Bearer " + config.BISON_KEY_VICTIG, "Accept": "application/json"}

    def campaigns_of(self, sender_id):
        out, page = [], 1
        while True:
            r = requests.get(f"{self.base}/api/sender-emails/{sender_id}/campaigns", params={"page": page}, headers=self.h, timeout=40)
            r.raise_for_status()
            j = r.json()
            out += [c["id"] for c in j["data"] if c.get("status") not in ("completed", "archived")]
            if page >= j["meta"]["last_page"]:
                return out
            page += 1

    def _post(self, cid, path, ids):
        r = requests.post(f"{self.base}/api/campaigns/{cid}/{path}", json={"sender_email_ids": ids}, headers=self.h, timeout=40)
        r.raise_for_status()

    def attach(self, cid, ids):
        self._post(cid, "attach-sender-emails", ids)

    def _try(self, methods, path, **kw):
        """Bison's own docs disagree about some methods (DELETE in the text, POST in the examples): try each in turn."""
        r = None
        for m in methods:
            r = requests.request(m, f"{self.base}{path}", headers=self.h, timeout=40, **kw)
            if r.status_code not in (404, 405):
                break
        return r

    def status(self, cid):
        r = requests.get(f"{self.base}/api/campaigns/{cid}", headers=self.h, timeout=40)
        r.raise_for_status()
        return str((r.json().get("data") or {}).get("status") or "").lower()

    def remove(self, cid, ids):
        """Take mailboxes off a campaign. Bison only allows that on a draft or paused campaign, so an active one is paused
        for the moment this takes and put back (the resume runs even if the removal fails). Returns a note for the audit log."""
        body = {"sender_email_ids": ids}
        r = self._try(("DELETE", "POST"), f"/api/campaigns/{cid}/remove-sender-emails", json=body)
        if r.status_code < 300:
            return "removed"
        if r.status_code != 422 or "draft or paused" not in r.text:
            r.raise_for_status()
        was = self.status(cid)
        if was not in ("active", "running", "launching"):
            r.raise_for_status()
        p = self._try(("PATCH", "POST"), f"/api/campaigns/{cid}/pause")
        p.raise_for_status()
        try:
            r = self._try(("DELETE", "POST"), f"/api/campaigns/{cid}/remove-sender-emails", json=body)
            r.raise_for_status()
        finally:
            self._try(("PATCH", "POST"), f"/api/campaigns/{cid}/resume")
        return "campaign was active: paused, removed, resumed"


class Hypertide:
    def pool(self):
        """Recovery ("Backup") pool: [{domain, status, score, eligible_at}]."""
        out, after = [], None
        while True:
            for attempt in range(4):                       # Hypertide answers 503 now and then: wait and retry
                r = requests.get("https://backend.hypertide.io/api/v1/warmup-domain-pool",
                                 params={"limit": 150, **({"afterDomain": after} if after else {})},
                                 headers={"X-API-Key": config.HYPERTIDE_API_KEY}, timeout=60)
                if r.status_code in (429, 502, 503, 504) and attempt < 3:
                    time.sleep(3 * 2 ** attempt)
                    continue
                break
            r.raise_for_status()
            j = r.json()
            for d in j.get("data", []):
                rh = d.get("recoveryHealth") or {}
                out.append({"domain": (d.get("domain") or "").lower(), "status": d.get("status"), "score": rh.get("score"),
                            "eligible_at": rh.get("eligibleAt")})
            if not j.get("hasMore"):
                return out
            after = j.get("nextCursor")
            time.sleep(2)

    # ---- Backup Pool: retire a domain (cancel its subscription, then add the cancelled order to the pool) ----
    def _call(self, method, path, body=None, params=None):
        """-> (status_code, json). Retries 429/5xx a few times. Never raises on HTTP errors, so callers can read the answer."""
        for attempt in range(4):
            r = requests.request(method, HAPI + path, json=body, params=params, timeout=90,
                                 headers={"X-API-Key": config.HYPERTIDE_API_KEY, "Content-Type": "application/json"})
            if r.status_code in (429, 502, 503, 504) and attempt < 3:
                time.sleep(3 * 2 ** attempt)
                continue
            break
        try:
            j = r.json()
        except Exception:
            j = {"raw": r.text[:300]}
        return r.status_code, (j if isinstance(j, dict) else {"raw": j})

    def classify(self, domain):
        """Where a domain stands: {state: active_order | cancelled_order | in_pool | other, order_id, raw}. Read-only."""
        code, j = self._call("POST", "/warmup-domain-pool/external/classify", {"domains": [domain]})
        res = (j.get("results") or [{}])[0] if code == 200 else {}
        c = res.get("classification") or ""
        state = {"active_order": "active_order", "cancelled_order": "cancelled_order"}.get(c, "in_pool" if "pool" in c else "other")
        return {"state": state, "order_id": res.get("orderRecordId"), "raw": res if res else {"http": code, "body": str(j)[:200]}}

    def order_of(self, domain):
        """(order id, subscription id) from Hypertide's active orders, or (None, None)."""
        for o in ordering.active_orders():
            if (o.get("domain") or "").lower() == domain:
                return o.get("id"), o.get("subscriptionId")
        return None, None

    def cancel(self, order_id, subscription_id):
        """Cancel one domain's order inside its subscription (a partial cancellation). -> (ok, note)."""
        code, j = self._call("POST", "/subscriptions/cancel", {"subscriptionId": subscription_id, "isPartialProductCancellation": True,
                                                              "domainRecordIds": [order_id]})
        return code == 200 and j.get("success", True) is not False, f"{code} {str(j.get('message') or j.get('error') or j)[:160]}"

    def add_to_pool(self, order_id):
        """Opt a cancelled order into the Backup Pool. -> (ok, note). 201 = added, 200 = already in the pool."""
        code, j = self._call("POST", "/warmup-domain-pool", {"orderRecordId": order_id})
        return code in (200, 201) and j.get("success", True) is not False, f"{code} {str(j.get('message') or j.get('data') or j)[:160]}"


def notice(key, text=None):
    """Business states (too many domains retired, bench empty) are shown on the page only. The 10am check is about whether
    the automation WORKS, so these never become alerts; only rotation errors do."""
    n = store.kv_get("rotation_notices") or {}
    if text:
        n[key] = text
    else:
        n.pop(key, None)
    store.kv_set("rotation_notices", n)


# ---- logging and state ---------------------------------------------------------------------------

def log(run, mode, step, domain, ok, detail):
    store.x("INSERT INTO rotation_log(ts,run,mode,step,domain,ok,detail) VALUES(?,?,?,?,?,?,?)",
            (store.iso(), run, mode, step, domain, 1 if ok else 0, json.dumps(detail)[:1500]))


def lifecycle():
    return store.kv_get("domain_lifecycle") or {}


def swaps_today():
    day = store.iso()[:10]
    return store.q1("SELECT COUNT(*) n FROM rotation_log WHERE step='swap' AND mode='live' AND ok=1 AND ts>=?", (day,))["n"]


def next_swap_at():
    """When the next live swap pass is allowed, or None if it is allowed now. Counted from the last live swap."""
    every = store.settings()["rotation_every_days"]
    last = store.q1("SELECT MAX(ts) t FROM rotation_log WHERE step='swap' AND mode='live' AND ok=1")["t"]
    if every <= 0 or not last:
        return None
    t = dt.datetime.fromisoformat(last) + dt.timedelta(days=every)
    return t.isoformat(timespec="seconds") if t > store.now() else None


# ---- bench ---------------------------------------------------------------------------------------

def bench(hyper=None, fresh_dns=False):
    """Bench candidates from Hypertide's pool, each marked ready or not (with the reason)."""
    s = store.settings()
    hyper = hyper or Hypertide()
    senders = {}
    for r in store.q("SELECT id, domain, status, warmup_score FROM inbox_senders"):
        senders.setdefault(r["domain"], []).append(r)
    dns = store.kv_get("inbox_dns") or {}
    out = []
    try:
        pool = hyper.pool()
        store.kv_set("bench_pool_error", None)
    except Exception as e:     # the pool being down must not hide the domains the desk ordered itself
        pool = []
        store.kv_set("bench_pool_error", {"at": store.iso(), "error": str(e)[:150]})
        store.log("bench: Hypertide pool lookup failed: " + str(e)[:150], "warn")
    base = [{**p, "source": "pool"} for p in pool if p["status"] != "cancelled"]
    seen = {p["domain"] for p in base}
    for o in store.kv_get("bench_orders") or []:         # domains the desk ordered itself (not in the recovery pool)
        if o["domain"] in seen:
            continue
        age = (store.now() - dt.datetime.fromisoformat(o["at"])).days
        st = "payment_pending" if not o.get("paid") else "ready" if age >= s["bench_min_days"] else "warming_up"
        hts = ((store.kv_get("hypertide_orders") or {}).get(o["domain"]) or {}).get("status")
        base.append({"domain": o["domain"], "status": st, "score": None, "eligible_at": None, "source": "ordered", "age": age, "ht": hts})
    life = lifecycle()
    for p in base:
        state = life.get(p["domain"], {}).get("state")
        # A domain already swapped in is sending, not waiting. A retired one only comes back through the recovery pool.
        if state in ("active", "decommissioned") or (state == "resting" and p["source"] != "pool"):
            continue
        rows = [x for x in senders.get(p["domain"], []) if x["status"] == "Connected"]
        scores = [x["warmup_score"] for x in rows if x["warmup_score"] is not None]
        warm = sum(scores) / len(scores) if scores else None
        d = fresh_dns and inbox.fetch_dns(p["domain"]) or dns.get(p["domain"]) or {}
        dns_ok = bool(d.get("spf") and d.get("dmarc") and d.get("mx") and not d.get("error"))
        reason = None
        if p.get("ht") in ("Todo", "In progress") and p["status"] != "payment_pending":
            reason = f"Hypertide is still setting it up ({p['ht']}); ordered {p['age']} days ago"
        elif p["status"] != "ready":
            reason = "still " + str(p["status"]).replace("_", " ") + (f" (ordered {p['age']} days ago)" if p.get("age") is not None else "")
        elif p["source"] == "pool" and (p["score"] is None or p["score"] < s["bench_min_score"]):
            reason = f"recovery score {p['score']} under {s['bench_min_score']}"
        elif not rows:
            reason = "no connected mailboxes in Bison yet"
        elif warm is None or warm < WARM_MIN:
            reason = f"warm-up score {None if warm is None else round(warm)} under {WARM_MIN}"
        elif not dns_ok:
            reason = "DNS not verified (SPF, DMARC, MX)"
        out.append({**p, "mailboxes": len(rows), "warmup": None if warm is None else round(warm), "dns_ok": dns_ok,
                    "ready": reason is None, "reason": reason, "sender_ids": [x["id"] for x in rows]})
    return out


def bench_status(hyper=None):
    ordering.reconcile()
    s = store.settings()
    try:
        b = bench(hyper)
        err = None
    except Exception as e:
        b, err = [], str(e)[:150]
    ready = [x for x in b if x["ready"]]
    pe = store.kv_get("bench_pool_error")
    err = err or (f"Hypertide's backup pool could not be read just now ({pe['error']}); showing only the domains ordered from the desk. It retries every sync." if pe else None)
    return {"target": s["bench_target"], "ready": len(ready), "candidates": b, "error": err,
            "short_by": max(0, s["bench_target"] - len(ready)), "notices": list((store.kv_get("rotation_notices") or {}).values()), "needs_person": NEEDS_PERSON, "mode": s["rotation_mode"],
            "daily_cap": s["rotation_daily_cap"], "swaps_today": swaps_today(),
            "every_days": s["rotation_every_days"], "next_swap_at": next_swap_at()}


# ---- the cycle -----------------------------------------------------------------------------------

def run_cycle(bison=None, hyper=None, force_dry=False):
    """One pass: find Retire-zone domains, swap bench domains in (up to the daily cap). Never raises.
    `force_dry` (the page's "Check now" button) plans everything on real data but changes and buys nothing,
    whatever the mode is set to."""
    ordering.reconcile()
    s = store.settings()
    mode = "dry" if force_dry else s["rotation_mode"]
    if mode == "off":
        return {"mode": "off"}
    live = mode == "live"
    run = store.iso()
    result = {"mode": mode, "swaps": [], "skipped": None, "retire": [], "orders": None}
    try:
        o = inbox.overview()
        life = lifecycle()
        retire = [d for d in o["domains"] if d["health"]["zone"] == "retire"
                  and life.get(d["domain"], {}).get("state") not in ("resting", "decommissioned")]
        result["retire"] = [d["domain"] for d in retire]
        result["mass_limit"] = s["rotation_mass_limit"]
        notice(MASS_KEY)
        for key in (MASS_KEY, EMPTY_KEY):                # page notices now: drop any alert an older version left open
            alerts.clear(key, quiet=True)
        if live:
            notice(WAIT_KEY)                             # a dry "Check now" leaves the waiting note alone
        allb = bench(hyper, fresh_dns=bool(retire))
        b = [x for x in allb if x["ready"]]
        store.kv_set("bench_ready", {"n": len(b), "at": store.iso()})
        hyper = hyper or Hypertide()
        pool_step(run, live, hyper)                      # carry on with domains already on their way to the Backup Pool
        if not retire:
            notice(EMPTY_KEY)
            if len(b) < s["bench_target"]:
                result["orders"] = ordering.top_up(run, live, allb)
            _finish_ok(run, mode)
            return result
        wait = next_swap_at() if live else None
        if wait:                                         # swaps are spaced out; pool steps above and bench orders carry on
            notice(WAIT_KEY, f"{len(retire)} domain(s) in Retire are waiting for the next swap day, {wait[:10]}.")
            result["skipped"] = "waiting"
            if len(b) < s["bench_target"]:
                result["orders"] = ordering.top_up(run, live, allb)
            _finish_ok(run, mode)
            return result
        room = s["rotation_daily_cap"] - swaps_today()
        if room <= 0:
            log(run, mode, "cap_reached", None, True, {"retire": [d["domain"] for d in retire]})
            result["skipped"] = "cap"
            _finish_ok(run, mode)
            return result
        bison = bison or Bison()
        batch = min(room, s["rotation_mass_limit"]) if s["rotation_mass_limit"] > 0 else room
        worst = sorted(retire, key=lambda x: x["health"]["score"] if x["health"]["score"] is not None else 0)
        if len(worst) > batch:
            notice(MASS_KEY, f"{len(worst)} domains are in Retire. The worst {batch} are being replaced now; the rest wait for their turn "
                   "(the limit per pass, today's swap limit and the bench).")
        for d in worst[:batch]:
            if not b:
                notice(EMPTY_KEY, f"{d['domain']} needs replacing but the bench has no ready domain. Order more bench domains.")
                log(run, mode, "bench_empty", d["domain"], False, {})
                result["skipped"] = "bench-empty"
                break
            notice(EMPTY_KEY)
            repl = b.pop(0)
            result["swaps"].append(_swap(run, live, bison, d, repl, life, hyper))
        if result["swaps"] and live:
            pool_step(run, live, hyper, only={w["out"] for w in result["swaps"]})
        left = len(b)
        if left < s["bench_target"]:
            log(run, mode, "refill_needed", None, True, {"ready_left": left, "target": s["bench_target"]})
            result["orders"] = ordering.top_up(run, live, allb)
        _finish_ok(run, mode)
    except Exception as e:
        store.log("rotation error: " + str(e)[:200], "error")
        log(run, mode, "error", None, False, {"error": str(e)[:300]})
        alerts.raise_alert(ERR_KEY, f"Domain rotation hit an error: {str(e)[:150]}", grace_min=0, remind_h=24, link="/#inbox")
        result["skipped"] = "error"
    return result


# ---- Backup Pool step ----------------------------------------------------------------------------

def _pool_fail(run, mode, domain, q, why):
    q["tries"] = q.get("tries", 0) + 1
    q["note"] = why[:200]
    log(run, mode, "pool", domain, False, {"state": q.get("state"), "try": q["tries"], "why": why[:200]})
    if q["tries"] >= POOL_GIVE_UP:
        alerts.raise_alert(POOL_KEY + domain, f"{domain} could not be put in Hypertide's Backup Pool after {q['tries']} tries: {why[:120]}",
                           grace_min=0, remind_h=24, link="/#inbox")


def _pool_wait(c):
    """When a scheduled cancellation takes effect, if Hypertide reports a date that is still ahead, else None."""
    try:
        end = dt.datetime.fromisoformat(str((c.get("raw") or {}).get("billingEndDate")).replace("Z", "+00:00"))
        return end if end > store.now() else None
    except (ValueError, TypeError):
        return None


def _pool_waiting(run, mode, domain, q, end):
    q.update(state="cancelling", tries=0, note=f"cancellation takes effect {end.date().isoformat()}; the pool add follows")
    alerts.clear(POOL_KEY + domain, f"{domain} is waiting for its cancellation date")
    log(run, mode, "pool", domain, True, {"waiting": q["note"]})


def pool_step(run, live, hyper, only=None):
    """Move retired domains toward the Backup Pool. Each pass does the next safe step per domain and remembers where it got to
    (kv `pool_queue`), so a pass that stops halfway just continues on the next one.
      active_order    -> cancel the subscription (partial, this domain only)           -> state `cancelling`
      cancelled_order -> add the order to the pool                                      -> state `in_pool`
      in_pool         -> done
    Hypertide only accepts the pool add once the cancellation has taken effect (the end of the billing period), so until that
    date the domain just waits: no failed tries, no alert.
    Dry mode only reads (classify) and logs what it would do. Never raises."""
    mode = "live" if live else "dry"
    queue = store.kv_get("pool_queue") or {}
    todo = [d for d, q in queue.items() if q.get("state") != "in_pool" and (only is None or d in only)]
    done = []
    for domain in todo:
        q = queue[domain]
        try:
            c = hyper.classify(domain)
            st = c["state"]
            if st == "in_pool":
                q.update(state="in_pool", tries=0, note="in the Backup Pool")
                alerts.clear(POOL_KEY + domain, "in the Backup Pool")
                log(run, mode, "pool", domain, True, {"state": "in_pool"})
                done.append(domain)
                continue
            end = _pool_wait(c)
            if end and q.get("state") == "cancelling" and st != "cancelled_order":
                _pool_waiting(run, mode, domain, q, end)     # cancel already accepted: do not send it again
                continue
            if st == "active_order":
                oid, sid = hyper.order_of(domain)
                if not (oid and sid):
                    _pool_fail(run, mode, domain, q, "Hypertide has no active order with a subscription for this domain")
                    continue
                if not live:
                    log(run, mode, "pool", domain, True, {"would": "cancel subscription, then add to Backup Pool", "order": oid})
                    continue
                ok, note = hyper.cancel(oid, sid)
                if not ok:
                    _pool_fail(run, mode, domain, q, "cancel refused: " + note)
                    continue
                q.update(state="cancelling", order_id=oid, tries=0, note="cancel requested")
                log(run, mode, "pool_cancel", domain, True, {"order": oid, "note": note})
                st, c["order_id"] = "cancelled_order", oid           # try the add straight away; if Hypertide wants to wait, next pass
            if st == "cancelled_order":
                oid = c.get("order_id") or q.get("order_id")
                if not live:
                    log(run, mode, "pool", domain, True, {"would": "add the cancelled order to the Backup Pool", "order": oid})
                    continue
                ok, note = hyper.add_to_pool(oid)
                if ok:
                    q.update(state="in_pool", order_id=oid, tries=0, note="in the Backup Pool")
                    alerts.clear(POOL_KEY + domain, "in the Backup Pool")
                    log(run, mode, "pool_add", domain, True, {"order": oid, "note": note})
                    done.append(domain)
                elif q.get("state") == "cancelling" and q.get("tries", 0) == 0 and "409" in note:
                    q["note"] = "cancelled, waiting for Hypertide to accept the pool add"   # normal while the billing period runs
                    q["tries"] = 1
                    log(run, mode, "pool", domain, True, {"waiting": note})
                elif end and note.startswith("409"):
                    _pool_waiting(run, mode, domain, q, end)
                else:
                    _pool_fail(run, mode, domain, q, "pool add refused: " + note)
                continue
            kind = (c.get("raw") or {}).get("classification")
            _pool_fail(run, mode, domain, q, f"Hypertide does not list this as an order it can cancel or add (state {kind!r}: {c['raw']})")
        except Exception as e:
            _pool_fail(run, mode, domain, q, "error: " + str(e)[:150])
    if live:
        store.kv_set("pool_queue", queue)
    return done


def enqueue_pool(domain):
    q = store.kv_get("pool_queue") or {}
    q.setdefault(domain, {"state": "queued", "tries": 0, "since": store.iso()})
    store.kv_set("pool_queue", q)


def _finish_ok(run, mode):
    if ERR_KEY in alerts.open_alerts():
        alerts.clear(ERR_KEY, "Domain rotation recovered")
        log(run, mode, "recovered", None, True, {})


def _swap(run, live, bison, d, repl, life, hyper=None):
    """Attach the replacement's mailboxes to every campaign the retiring domain's mailboxes are on, then take the old
    ones off. Dry mode does the reads (campaign lookup) but none of the writes."""
    mode = "live" if live else "dry"
    old_ids = [r["id"] for r in store.q("SELECT id FROM inbox_senders WHERE domain=?", (d["domain"],))]
    camps = {}
    for sid in old_ids:
        for cid in bison.campaigns_of(sid):
            camps.setdefault(cid, []).append(sid)
    new_ids = repl["sender_ids"]
    plan = []
    for cid, olds in camps.items():
        add = new_ids[:max(1, len(olds))]
        plan.append({"campaign": cid, "attach": add, "remove": olds})
    log(run, mode, "plan", d["domain"], True, {"retire": d["domain"], "score": d["health"]["score"],
                                              "reasons": d["health"]["hard_fail"] or [d["health"]["drag"]], "replacement": repl["domain"],
                                              "campaigns": len(plan)})
    if live:
        for p in plan:                                  # attach first, remove second: no gap, leads stay with the campaign
            bison.attach(p["campaign"], p["attach"])
            log(run, mode, "attach", d["domain"], True, {"campaign": p["campaign"], "ids": p["attach"]})
        for p in plan:
            note = bison.remove(p["campaign"], p["remove"])
            log(run, mode, "remove", d["domain"], True, {"campaign": p["campaign"], "ids": p["remove"], "note": note})
        life[d["domain"]] = {"state": "resting", "since": store.iso(), "replaced_by": repl["domain"]}
        life[repl["domain"]] = {"state": "active", "since": store.iso()}
        store.kv_set("domain_lifecycle", life)
        enqueue_pool(d["domain"])                       # a failure after this point never undoes the swap
    if not live:
        log(run, mode, "pool", d["domain"], True, {"would": "after the swap: cancel this domain's subscription and add it to the Backup Pool"})
    log(run, mode, "swap", d["domain"], True, {"out": d["domain"], "in": repl["domain"], "campaigns": len(plan),
                                              "note": "no changes made (dry run)" if not live else "done"})
    return {"out": d["domain"], "in": repl["domain"], "campaigns": len(plan), "mode": mode}


# ---- reporting -----------------------------------------------------------------------------------

def heartbeat(days=7):
    cut = (store.now() - dt.timedelta(days=days)).isoformat(timespec="seconds")
    c = {r["k"]: r["n"] for r in store.q("SELECT step||':'||mode k, COUNT(*) n FROM rotation_log WHERE ts>=? AND ok=1 GROUP BY k", (cut,))}
    errs = store.q1("SELECT COUNT(*) n FROM rotation_log WHERE ts>=? AND step='error'", (cut,))["n"]
    rec = store.q1("SELECT COUNT(*) n FROM rotation_log WHERE ts>=? AND step='recovered'", (cut,))["n"]
    last = store.q1("SELECT MAX(ts) t FROM rotation_log")["t"]
    s = store.settings()
    return {"days": days, "mode": s["rotation_mode"], "swaps_live": c.get("swap:live", 0), "swaps_planned_dry": c.get("swap:dry", 0),
            "errors": errs, "errors_recovered": rec, "refills_needed": c.get("refill_needed:live", 0) + c.get("refill_needed:dry", 0),
            "bench_target": s["bench_target"], "bench_ready": (store.kv_get("bench_ready") or {}).get("n"),
            "last_activity": last}


def summary(days=7):
    """One plain sentence for the weekly heartbeat line in the daily Make check."""
    h = heartbeat(days)
    mode = {"off": "off", "dry": "dry run (plans only)", "live": "live"}[h["mode"]]
    swaps = f"{h['swaps_live']} swaps" if h["mode"] == "live" else f"{h['swaps_planned_dry']} swaps planned, none made"
    bench = "unknown" if h["bench_ready"] is None else f"{h['bench_ready']}/{h['bench_target']}"
    return (f"Inbox rotation ({mode}), last {days} days: {swaps}; bench ready {bench}; "
            f"{h['errors']} errors, {h['errors_recovered']} recovered.")


def recent_log(n=150):
    rows = store.q("SELECT ts, run, mode, step, domain, ok, detail FROM rotation_log ORDER BY id DESC LIMIT ?", (n,))
    for r in rows:
        r["detail"] = json.loads(r["detail"]) if r["detail"] else {}
    return rows
