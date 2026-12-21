"""Scrape Desk: web app + scheduler for VICTIG's PhantomBuster Sales Nav scraping."""
import datetime as dt
import json
import re
import os
import secrets
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware

from . import alerts, clay, config, inbox, ordering, rotation, runner, seed, slicer, store, searchurl
from .heal import cycle as heal_cycle, park as heal_park, approval as heal_approval, nightly as heal_nightly, provider as heal_provider, rules as heal_rules, state as heal_state, swap as heal_swap

app = FastAPI(title="Scrape Desk", docs_url=None, redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=config.SESSION_SECRET or secrets.token_hex(32),
                   https_only=bool(config.PUBLIC_URL.startswith("https")), max_age=30 * 24 * 3600)
STATIC = config.ROOT / "app" / "static"
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"


@app.on_event("startup")
def _startup():
    store.init()
    seed.seed()
    seed.fix_unsearchable()
    if not store.kv_get("mig_one_run_per_day"):        # one time: a saved higher limit drops to 1; later edits stick
        store.kv_set("mig_one_run_per_day", True)
        if store.settings()["max_launches_per_day"] > 1:
            store.save_settings({"max_launches_per_day": 1})
            store.log("Launches per account per day set to 1 (a run that ends under the daily budget does not get a second run)")
    clay.ensure()
    if config.RUN_SCHEDULER:
        runner.start()
        inbox.start()


# ---- auth ---------------------------------------------------------------------------------------

def auth_mode():
    if config.GOOGLE_CLIENT_ID and config.GOOGLE_CLIENT_SECRET:
        return "google"
    if config.DESK_PASSWORD:
        return "password"
    return "none"


CLAUDE_KEY_MIN = 32
# The only writes the Claude key may make: Clay table tracking and the scrape queue. Everything else that
# changes something (settings, budgets, launches, the breaker, domains, orders) needs a person signed in,
# and a new write route stays closed to the key until it is added here.
CLAUDE_WRITES = [re.compile(p) for p in (
    r"/api/clay/\d+", r"/api/clay/\d+/replace", r"/api/slices/\d+/(skip|requeue|first)",
    r"/api/regions/\d+/restart", r"/api/states/move")]


def is_claude(request: Request):
    """True when the request carries the Claude key. A missing or short configured key never matches."""
    key, sent = config.DESK_CLAUDE_KEY, request.headers.get("authorization", "")
    return (len(key) >= CLAUDE_KEY_MIN and sent.startswith("Bearer ")
            and secrets.compare_digest(sent[7:].strip().encode(), key.encode()))


def user(request: Request):
    if is_claude(request):
        return "Claude"
    if auth_mode() == "none":
        return "local"
    return (request.session.get("user") or {}).get("email")


def need_user(request: Request):
    u = user(request)
    if not u:
        raise HTTPException(401, "sign in")
    return u


def need_write(request: Request):
    need_user(request)
    if request.headers.get("x-desk") != "1":
        raise HTTPException(403, "missing x-desk header")
    if is_claude(request) and not (request.method == "POST"
                                   and any(p.fullmatch(request.url.path) for p in CLAUDE_WRITES)):
        raise HTTPException(403, "the Claude key can't do this; a person has to sign in")


def _redirect_uri(request, path):
    base = config.PUBLIC_URL or str(request.base_url).rstrip("/")
    return base.rstrip("/") + path


@app.get("/login")
def login(request: Request):
    if auth_mode() == "password":
        return HTMLResponse(LOGIN_FORM)
    if auth_mode() == "none":
        return RedirectResponse("/")
    state = secrets.token_urlsafe(16)
    request.session["oauth_state"] = state
    q = {"client_id": config.GOOGLE_CLIENT_ID, "redirect_uri": _redirect_uri(request, "/auth/callback"),
         "response_type": "code", "scope": "openid email profile", "state": state, "hd": config.ALLOWED_DOMAIN,
         "prompt": "select_account"}
    return RedirectResponse(GOOGLE_AUTH + "?" + urllib.parse.urlencode(q))


@app.post("/login")
async def login_password(request: Request):
    form = await request.form()
    if auth_mode() == "password" and secrets.compare_digest(str(form.get("password", "")), config.DESK_PASSWORD):
        request.session["user"] = {"email": "team"}
        return RedirectResponse("/", status_code=303)
    return HTMLResponse(LOGIN_FORM.replace("<!--err-->", "<p class=err>Wrong password.</p>"), 401)


@app.get("/auth/callback")
def auth_callback(request: Request, code: str = "", state: str = ""):
    if not code or state != request.session.pop("oauth_state", None):
        return RedirectResponse("/login")
    r = requests.post(GOOGLE_TOKEN, data={"code": code, "client_id": config.GOOGLE_CLIENT_ID,
                                          "client_secret": config.GOOGLE_CLIENT_SECRET,
                                          "redirect_uri": _redirect_uri(request, "/auth/callback"),
                                          "grant_type": "authorization_code"}, timeout=20)
    if not r.ok:
        raise HTTPException(400, "Google sign-in failed. Try again.")
    info = requests.get("https://openidconnect.googleapis.com/v1/userinfo",
                        headers={"Authorization": "Bearer " + r.json()["access_token"]}, timeout=20).json()
    email = info.get("email", "")
    if not info.get("email_verified") or not email.endswith("@" + config.ALLOWED_DOMAIN):
        return HTMLResponse(f"<p>{email or 'That account'} can't use the Scrape Desk. Sign in with your "
                            f"@{config.ALLOWED_DOMAIN} Google account.</p><p><a href='/login'>Try again</a></p>", 403)
    request.session["user"] = {"email": email, "name": info.get("name")}
    return RedirectResponse("/")


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login")


LOGIN_FORM = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>RevOps</title><link rel="icon" type="image/png" href="/favicon.png"><link href="https://fonts.googleapis.com/css2?family=Poppins:wght@400;500&family=Ubuntu:wght@700&display=swap" rel="stylesheet"><style>body{font:14px Poppins,system-ui,sans-serif;display:grid;place-items:center;height:100vh;margin:0;background:#333}
form{background:#fff;padding:30px 28px;border-radius:10px;border-top:4px solid #84B637;box-shadow:0 8px 30px #0005;display:grid;gap:12px;width:270px}
img{height:34px;width:auto;justify-self:start;background:#333;padding:10px 14px;border-radius:6px;box-sizing:content-box}b{font:700 17px Ubuntu,system-ui,sans-serif;color:#333;letter-spacing:.04em}
input,button{font:inherit;padding:9px 11px;border-radius:8px;border:1px solid #d6d6d6}input:focus{outline:2px solid #84B637;outline-offset:1px}button{background:#84B637;color:#242424;border:0;font-weight:700;text-transform:uppercase;letter-spacing:.06em;font-size:12.5px;cursor:pointer}button:hover{background:#A9CC73}
.err{color:#b91c1c;margin:0}</style><form method=post action=/login><img src="/logo.png" alt="VICTIG"><b>RevOps</b><!--err-->
<input type=password name=password placeholder=Password autofocus><button>Sign in</button></form>"""


# ---- pages --------------------------------------------------------------------------------------

@app.get("/healthz")
def healthz():
    hb = store.kv_get("heartbeat")
    return {"ok": True, "heartbeat": hb}


HEARTBEAT_MAX_MIN = 20       # the scheduler ticks every 60s; this long without one means it is not running
INBOX_SYNC_MAX_H = 13        # the Bison sync runs every 6h


def _age_min(iso_ts):
    try:
        return (store.now() - dt.datetime.fromisoformat(iso_ts)).total_seconds() / 60
    except Exception:
        return None


def _checks(heartbeat_age):
    """The named checks the Make daily check prints, one line each: ok -> a tick, else the problems in plain words.
    Inbox sync age is not one of them (the owner doesn't want it in the daily post)."""
    out = {n: [] for n in CHECK_NAMES}
    for k, a in alerts.due_alerts().items():
        if k.startswith("acct:") or k.startswith("stall:") or k == "breaker":
            out[CHECK_NAMES[1]].append(a["text"])
        elif k.startswith("clay:"):
            out[CHECK_NAMES[2]].append(a["text"])
        elif k.startswith("inbox:rotation:"):
            out[CHECK_NAMES[3]].append(a["text"])
        elif k.startswith("inbox:"):
            continue
        else:
            out[CHECK_NAMES[0]].append(a["text"])
    if config.RUN_SCHEDULER and (heartbeat_age is None or heartbeat_age > HEARTBEAT_MAX_MIN):
        out[CHECK_NAMES[0]].append("The Scrape Desk scheduler has not run in over %d minutes." % HEARTBEAT_MAX_MIN)
    return [{"name": n, "ok": not out[n], "problems": out[n]} for n in CHECK_NAMES]


CHECK_NAMES = ["Scrape Desk running", "LinkedIn scraping accounts connected", "Clay tables under 80% full",
               "Domain rotation working"]


@app.get("/api/check")
def api_check(request: Request):
    """Read-only status for the RevOps Daily Connection Check (Make). Header X-Check-Token must match
    DESK_CHECK_TOKEN. `problems` is a list of plain sentences, empty when all is well. A desk that has gone
    quiet is itself a problem, so silence can never look healthy."""
    tok = request.headers.get("x-check-token", "")
    if not config.DESK_CHECK_TOKEN or not secrets.compare_digest(tok, config.DESK_CHECK_TOKEN):
        raise HTTPException(401, "bad token")
    problems = [a["text"] for a in alerts.due_alerts().values()]
    age = _age_min(store.kv_get("heartbeat") or "")
    if config.RUN_SCHEDULER and (age is None or age > HEARTBEAT_MAX_MIN):
        problems.append("The Scrape Desk scheduler has not run in over %d minutes." % HEARTBEAT_MAX_MIN)
    sync = store.kv_get("inbox_sync") or {}
    sage = _age_min(sync.get("at") or "")
    if config.BISON_KEY_VICTIG and config.RUN_SCHEDULER and (sage is None or sage > INBOX_SYNC_MAX_H * 60):
        problems.append("Inbox Health has not synced with EmailBison in over %d hours." % INBOX_SYNC_MAX_H)
    return {"ok": not problems, "problems": problems, "checks": _checks(age), "summary": rotation.summary(),
            "checked_at": store.iso(),
            "heartbeat_min_ago": None if age is None else round(age), "inbox_sync_at": sync.get("at")}


@app.get("/logo.png")
def logo():
    return FileResponse(STATIC / "logo.png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/favicon.png")
def favicon():
    return FileResponse(STATIC / "favicon.png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/heal.js")
def heal_js():
    return FileResponse(STATIC / "heal.js", media_type="text/javascript", headers={"Cache-Control": "no-store"})


@app.get("/heal_rank.js")
def heal_rank_js():
    return FileResponse(STATIC / "heal_rank.js", media_type="text/javascript", headers={"Cache-Control": "no-store"})


@app.get("/")
def index(request: Request):
    if not user(request):
        return RedirectResponse("/login")
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


# ---- state --------------------------------------------------------------------------------------

def _day(iso_ts):
    return dt.datetime.fromisoformat(iso_ts).astimezone(ZoneInfo(config.TZ)).date().isoformat()


def _last_search(key):
    """What this account's latest finished or failed run searched, so it can't be mistaken for what is next."""
    r = store.q1("SELECT url, launched_at, status, got, errors FROM runs WHERE account_key=? AND url IS NOT NULL "
                 "AND status IN ('finished','failed') ORDER BY launched_at DESC LIMIT 1", (key,))
    if not r:
        return None
    p = searchurl.parse(r["url"])
    return {"at": r["launched_at"], "failed": r["status"] == "failed", "got": r["got"], "bands": p["bands"],
            "counties": [t.replace(", United States", "") for _, t in p["regions"]],
            "error": (json.loads(r["errors"] or "[]") or [""])[0]}


@app.get("/api/state")
def state(request: Request):
    need_user(request)
    s = store.settings()
    regions = store.q("SELECT * FROM regions ORDER BY id")
    for r in regions:
        r["states"] = json.loads(r["states"])
        c = store.q("SELECT status, COUNT(*) n, COALESCE(SUM(got),0) got FROM slices WHERE region_id=? AND cycle=? "
                    "GROUP BY status", (r["id"], r["cycle"]))
        r["slices"] = {x["status"]: x["n"] for x in c}
        r["profiles_cycle"] = sum(x["got"] for x in c)
        cov = store.q1("SELECT COUNT(*) n, SUM(population) pop, SUM(CASE WHEN geo_id='' THEN 1 ELSE 0 END) noid, "
                       "SUM(CASE WHEN geo_id IN ('NONE','ERR') THEN 1 ELSE 0 END) unlisted "
                       "FROM counties WHERE region_id=?", (r["id"],))
        r["counties"], r["population"], r["counties_without_id"] = cov["n"], cov["pop"], cov["noid"]
        r["counties_unlisted"] = cov["unlisted"]
        started = store.q1("SELECT MIN(started_at) t FROM slices WHERE region_id=? AND cycle=?", (r["id"], r["cycle"]))
        r["cycle_started"] = started["t"]
    accts = store.q("SELECT * FROM accounts ORDER BY enabled DESC, key")
    for a in accts:
        a["today_runs"], a["today_got"] = runner.account_today(a["key"])
        a["clay_hold"] = clay.held(a["key"])
        a["running"] = store.q1("SELECT id, launched_at, slice_id FROM runs WHERE account_key=? AND "
                                "status IN ('launched','running') AND source='desk'", (a["key"],))
        plan = runner.plan_for(a, split=False) if a["region_id"] else None
        if plan:
            sl, url, cs = plan
            a["next"] = {"slice_id": sl["id"], "bands": json.loads(sl["bands"]), "est": sl["est"], "url": url,
                         "will_split": sl["will_split"],
                         "counties": [c["linkedin_text"].replace(", United States", "") for c in cs]}
        last = store.q1("SELECT launched_at FROM runs WHERE account_key=? AND got>0 ORDER BY launched_at DESC LIMIT 1",
                        (a["key"],))
        a["last_scrape"] = last["launched_at"] if last else None
        a["last_search"] = _last_search(a["key"])
    since = (store.now() - dt.timedelta(days=35)).isoformat(timespec="seconds")
    daily = {}
    for r in store.q("SELECT account_key, launched_at, got FROM runs WHERE launched_at>=? AND got>0", (since,)):
        d = daily.setdefault(_day(r["launched_at"]), {})
        d[r["account_key"]] = d.get(r["account_key"], 0) + r["got"]
    runs = store.q("SELECT r.*, a.name FROM runs r LEFT JOIN accounts a ON a.key=r.account_key "
                   "ORDER BY launched_at DESC LIMIT 60")
    for r in runs:
        r["errors"] = json.loads(r["errors"] or "[]")
    return {
        "user": user(request), "auth": auth_mode(), "settings": s, "breaker": runner.breaker(),
        "alerts": alerts.open_alerts(), "regions": regions, "accounts": accts, "daily": daily, "runs": runs,
        "events": store.q("SELECT * FROM events ORDER BY id DESC LIMIT 80"),
        "heartbeat": store.kv_get("heartbeat"), "pb_key": bool(config.PB_API_KEY),
        "pb_storage_full": store.kv_get("pb_storage_full"), "calibration": store.kv_get("calibration"),
        "in_window": runner.in_window(), "tz": config.TZ, "now_local": runner.local_now().isoformat(timespec="minutes"),
        "clay": clay.overview(),
        "doordash": {"enabled": s["doordash_sync"], "key": bool(config.BISON_KEY_VICTIG),
                     "last": store.kv_get("doordash_last"), "history": (store.kv_get("doordash_history") or [])[-12:]},
    }


@app.get("/api/coverage")
def coverage(request: Request):
    need_user(request)
    today = runner.local_now().date()
    out = {}
    for c in store.q("SELECT fips, region_id, last_scraped, geo_id FROM counties"):
        # calendar days in the desk's time zone, so yesterday evening reads "yesterday", not "today"
        days = (today - dt.date.fromisoformat(_day(c["last_scraped"]))).days if c["last_scraped"] else None
        out[c["fips"]] = [c["region_id"], days, c["geo_id"] not in ("", "NONE", "ERR"), c["last_scraped"], c["geo_id"] == ""]
    return out


@app.get("/api/regions/{rid}/slices")
def region_slices(rid: int, request: Request):
    need_user(request)
    reg = store.q1("SELECT * FROM regions WHERE id=?", (rid,))
    rows = store.q("SELECT * FROM slices WHERE region_id=? AND cycle=? ORDER BY seq", (rid, reg["cycle"]))
    names = {c["fips"]: c["county"] + ", " + c["state"] for c in store.q("SELECT fips,county,state FROM counties WHERE region_id=?", (rid,))}
    for r in rows:
        f = json.loads(r["counties"])
        r["county_names"] = [names.get(x, x) for x in f]
        r["bands"] = json.loads(r["bands"])
    return rows


# ---- actions ------------------------------------------------------------------------------------

EDITABLE = {"dry_run": bool, "paused": bool, "titles": list, "bands": list, "target_results": int,
            "max_counties_per_slice": int, "window_start": str, "window_end": str, "weekdays_only": bool,
            "max_launches_per_day": int, "regap_days": int, "doordash_sync": bool,
            "rotation_mode": str, "bench_autobuy": bool, "bench_order_max_per_day": int, "bench_forwarding_domain": str,
            "bench_client_name": str, "bench_sender_names": list, "bench_inbox_quantity": int, "bench_min_days": int, "rotation_daily_cap": int, "rotation_every_days": int, "rotation_mass_limit": int, "bench_target": int, "bench_min_score": float}


RANGES = {"target_results": (100, 2500), "max_counties_per_slice": (1, 500), "max_launches_per_day": (1, 20),
          "regap_days": (0, 3650), "bench_order_max_per_day": (0, 100), "bench_min_days": (0, 365),
          "rotation_daily_cap": (0, 100), "rotation_every_days": (0, 365), "rotation_mass_limit": (0, 100),
          "bench_target": (0, 100), "bench_min_score": (0, 100)}


@app.post("/api/settings")
def set_settings(request: Request, patch: dict = Body(...)):
    need_write(request)
    try:
        clean = {k: EDITABLE[k](v) for k, v in patch.items() if k in EDITABLE}
    except (TypeError, ValueError):
        raise HTTPException(400, "one of the settings is not a valid value")
    for k, (low, high) in RANGES.items():
        if k in clean and not low <= clean[k] <= high:
            raise HTTPException(400, f"{k.replace('_', ' ')} must be between {low} and {high}")
    old = store.settings()
    for k in ("window_start", "window_end"):
        if k in clean and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", clean[k]):
            raise HTTPException(400, "set both launch window times (HH:MM)")
    if clean.get("window_start", old["window_start"]) >= clean.get("window_end", old["window_end"]) \
            and {"window_start", "window_end"} & set(clean):
        raise HTTPException(400, "the launch window must start before it ends")
    if "titles" in clean:
        clean["titles"] = [t.strip() for t in clean["titles"] if str(t).strip()]
        if not clean["titles"]:
            raise HTTPException(400, "at least one title")
    if "bands" in clean and not clean["bands"]:
        raise HTTPException(400, "at least one headcount band")
    if "rotation_mode" in clean and clean["rotation_mode"] not in ("off", "dry", "live"):
        raise HTTPException(400, "rotation_mode must be off, dry or live")
    store.save_settings(clean)
    store.log(f"{user(request)} changed settings: {', '.join(f'{k}={v}' for k, v in clean.items())}")
    if any(k in clean and clean[k] != old[k] for k in ("bands", "target_results", "max_counties_per_slice")):
        for r in store.q("SELECT id, cycle FROM regions"):
            slicer.build_cycle(r["id"], r["cycle"])
        store.log("rebuilt pending slices for every region")
    return {"ok": True}


@app.get("/api/inbox")
def inbox_state(request: Request):
    need_user(request)
    return inbox.overview()


@app.get("/api/inbox/trend")
def inbox_trend(request: Request, days: int = 30):
    need_user(request)
    return inbox.daily_trend(max(7, min(days, 120)))


@app.get("/api/rotation")
def rotation_state(request: Request):
    need_user(request)
    return {**rotation.bench_status(), "log": rotation.recent_log(), "heartbeat": rotation.heartbeat()}


@app.get("/api/heal/rank")
def heal_rank(request: Request):
    """The latest self-healing ranking (read-only; made once a day after the inbox sync)."""
    need_user(request)
    return heal_state.read("rank.json") or {"date": None, "domains": []}


@app.get("/api/heal/data")
def heal_data(request: Request):
    """What the Inbox Health page draws: the nightly export plus the rules as they stand now."""
    need_user(request)
    cfg = heal_rules.effective()
    return {**(heal_state.read("data.json") or {"date": None, "rows": []}),
            "today": heal_state.today().isoformat(),
            "rules": {"effective": {k: cfg[k] for k in heal_rules.PAGE}, "limits": heal_rules.LIMITS}}


_plan_run = {"running": False, "error": None}


def _run_plan():
    from .heal import bison
    try:
        heal_cycle.plan(bison, heal_rules.effective())
        _plan_run["error"] = None
    except Exception as e:
        store.log(f"self-heal: dry run failed: {str(e)[:300]}", "warn")
        _plan_run["error"] = "The dry run could not read Bison. Try again in a few minutes."
    finally:
        _plan_run["running"] = False


@app.get("/api/heal/plan")
def heal_plan(request: Request):
    need_user(request)
    return {**(heal_state.read("plan.json") or {"entries": []}), **_plan_run}


@app.post("/api/heal/plan/run")
def heal_plan_run(request: Request):
    """Start a dry run (reads Bison, changes nothing there). It takes a minute or two, so it runs in the background."""
    need_write(request)
    if not config.BISON_KEY_VICTIG:
        raise HTTPException(400, "No Bison key is set.")
    if _plan_run["running"]:
        return {**_plan_run}
    _plan_run.update(running=True, error=None)
    threading.Thread(target=_run_plan, daemon=True, name="heal-plan").start()
    return {**_plan_run}


_park_run = {"running": False, "domain": None, "error": None}


def _run_park(domain):
    from .heal import bison
    try:
        e = heal_park.park(bison, heal_rules.effective(), domain)
        _park_run["error"] = None if not e["problems"] else "Finished with problems: " + "; ".join(e["problems"])[:400]
    except heal_park.Refused as r:
        _park_run["error"] = f"Refused, nothing was changed: {r}"
    except Exception as e:
        store.log(f"self-heal: park of {domain} failed: {str(e)[:300]}", "warn")
        _park_run["error"] = "The park stopped part-way. Check the log below, then run repark."
    finally:
        _park_run["running"] = False


@app.get("/api/heal/park")
def heal_park_state(request: Request):
    need_user(request)
    led = {e["domain"]: e for e in heal_state.read("ledger.json", []) if e.get("status") == "parked"}
    d = _park_run["domain"]
    return {**_park_run, "actions": (led.get(d) or {}).get("actions", [])[-40:]}


@app.post("/api/heal/park")
def heal_park_run(request: Request, body: dict = Body(...)):
    """Park ONE domain, started by a person who typed its name. Runs in the background."""
    need_write(request)
    domain = str(body.get("domain") or "").strip().lower()
    if not config.BISON_KEY_VICTIG:
        raise HTTPException(400, "No Bison key is set.")
    if body.get("confirm", "").strip().lower() != domain or not domain:
        raise HTTPException(400, "Type the domain's name to confirm.")
    if _park_run["running"]:
        raise HTTPException(409, "A park is already running.")
    _park_run.update(running=True, domain=domain, error=None)
    threading.Thread(target=_run_park, args=(domain,), daemon=True, name="heal-park").start()
    return {**_park_run}


_order_run = {"running": False}


def _run_order_check(domain):
    try:
        entry = next((e for e in heal_state.read("ledger.json", []) if e["domain"] == domain and e.get("replacement")), None)
        if entry:
            heal_provider.validate_order(entry)
    except Exception as e:
        store.log(f"self-heal: order check failed: {str(e)[:200]}", "warn")
    finally:
        _order_run["running"] = False


@app.get("/api/heal/order-check")
def heal_order_check(request: Request):
    need_user(request)
    return {**(heal_state.read("order_check.json") or {}), **_order_run}


@app.post("/api/heal/order-check")
def heal_order_check_run(request: Request, body: dict = Body(...)):
    """Ask Hypertide to validate the replacement order (its dry-run mode). Nothing is bought or created."""
    need_write(request)
    domain = str(body.get("domain") or "").strip().lower()
    if not any(e["domain"] == domain and e.get("replacement") for e in heal_state.read("ledger.json", [])):
        raise HTTPException(400, "Run the dry run first so that domain has a plan.")
    if _order_run["running"]:
        return {**_order_run}
    _order_run["running"] = True
    threading.Thread(target=_run_order_check, args=(domain,), daemon=True, name="heal-order").start()
    return {**_order_run}


_swap_run = {"running": False, "domain": None, "error": None, "result": None}


def _run_swap(domain, apply):
    from . import rotation
    from .heal import bison
    try:
        r = heal_swap.swap_in(bison, heal_rules.effective(), domain, rotation.bench(), apply=apply)
        _swap_run.update(result={k: r[k] for k in ("bench", "inboxes", "parked_inboxes", "problems") if k in r}
                         | {"names": [r["names"][c] for c in r["attach"]], "applied": apply},
                         error=None if not r.get("problems") else "Finished with problems: " + "; ".join(r["problems"])[:300])
    except heal_swap.Refused as e:
        _swap_run.update(result=None, error=f"Refused, nothing was changed: {e}")
    except Exception as e:
        store.log(f"self-heal: swap for {domain} failed: {str(e)[:300]}", "warn")
        _swap_run.update(result=None, error="The swap stopped part-way. Run it again: it only attaches what is missing.")
    finally:
        _swap_run["running"] = False


@app.get("/api/heal/swap")
def heal_swap_state(request: Request):
    need_user(request)
    led = {e["domain"]: e for e in heal_state.read("ledger.json", []) if e.get("status") == "parked"}
    return {**_swap_run, "actions": (led.get(_swap_run["domain"]) or {}).get("actions", [])[-30:]}


@app.post("/api/heal/swap")
def heal_swap_run(request: Request, body: dict = Body(...)):
    """Swap a ready bench domain into a parked domain's campaigns. Without apply it only reports what it would do."""
    need_write(request)
    domain = str(body.get("domain") or "").strip().lower()
    apply = body.get("apply") is True
    if not config.BISON_KEY_VICTIG:
        raise HTTPException(400, "No Bison key is set.")
    if apply and str(body.get("confirm") or "").strip().lower() != domain:
        raise HTTPException(400, "Type the parked domain's name to confirm.")
    if _swap_run["running"]:
        raise HTTPException(409, "A swap is already running.")
    _swap_run.update(running=True, domain=domain, error=None, result=None)
    threading.Thread(target=_run_swap, args=(domain, apply), daemon=True, name="heal-swap").start()
    return {**_swap_run}


@app.get("/api/heal/approval")
def heal_approval_state(request: Request):
    need_user(request)
    cfg = heal_rules.effective()
    try:
        ready = [c["domain"] for c in rotation.bench_status().get("candidates", []) if c.get("ready")]
    except Exception:
        ready = None
    return {"approval": heal_approval.read(), "nightly_time": cfg["nightly_time"], "timezone": cfg["timezone"],
            "catchup_hours": cfg["approval_catchup_hours"], "bench_ready": ready}


@app.post("/api/heal/approval")
def heal_approval_post(request: Request, body: dict = Body(...)):
    """A person approves ONE domain to be parked and replaced from the bench at the nightly time, or cancels a pending one."""
    need_write(request)
    who = user(request) or "someone"
    try:
        if body.get("action") == "cancel":
            return {"approval": heal_approval.cancel(who)}
        domain = str(body.get("domain") or "").strip().lower()
        if not domain or str(body.get("confirm") or "").strip().lower() != domain:
            raise HTTPException(400, "Type the domain's name to confirm.")
        return {"approval": heal_approval.approve(domain, who, heal_rules.effective())}
    except heal_park.Refused as e:
        raise HTTPException(400, str(e))


_cancel_run = {"running": False, "domain": None, "error": None, "done": None}


def _run_cancel(domain):
    from . import rotation
    from .heal import bison
    try:
        ok, note = heal_nightly.cancel(bison, heal_rules.effective(), domain, rotation.Hypertide())
        if ok:
            store.kv_set(heal_nightly.CANCEL_OK, True)          # a person approved and saw one work: later ones are automatic
        _cancel_run.update(done=f"Cancelled {domain} into the Backup Pool." if ok else None, error=None if ok else note)
    except heal_park.Refused as e:
        _cancel_run.update(error=f"Refused, nothing was changed: {e}")
    except Exception as e:
        store.log(f"self-heal: cancel of {domain} failed: {str(e)[:200]}", "warn")
        _cancel_run.update(error="The cancel did not finish. Check Hypertide before trying again.")
    finally:
        _cancel_run["running"] = False


@app.get("/api/heal/auto")
def heal_auto_state(request: Request):
    need_user(request)
    cfg = heal_rules.effective()
    return {"on": heal_nightly.switched_on(), "switch": store.kv_get(heal_nightly.SWITCH), "park_day": cfg["park_day"],
            "nightly_time": cfg["nightly_time"], "timezone": cfg["timezone"], "per_month": cfg["domains_per_cycle"],
            "cancel_after_rest": cfg["cancel_after_rest"], "cancel_approved": bool(store.kv_get(heal_nightly.CANCEL_OK)),
            "resting": heal_nightly.resting(cfg), "alert": (alerts.open_alerts().get(heal_nightly.ALERT) or {}).get("text"),
            "last": heal_state.read("nightly.json"), "cancel_run": _cancel_run}


@app.post("/api/heal/auto")
def heal_auto_set(request: Request, body: dict = Body(...)):
    """A person turns the monthly rotation on (typing "on") or off."""
    need_write(request)
    on = body.get("on") is True
    if on and str(body.get("confirm") or "").strip().lower() != "on":
        raise HTTPException(400, 'Type "on" to confirm.')
    if on:
        slot = heal_nightly.due_slot(heal_rules.effective(), dt.datetime.now(dt.timezone.utc))
        if slot:                                        # switched on just after the nightly time: start tomorrow night
            store.kv_set(heal_nightly.RAN, slot.date().isoformat())
    heal_nightly.set_switch(on, user(request) or "someone")
    return {"on": heal_nightly.switched_on()}


@app.post("/api/heal/resolve")
def heal_resolve(request: Request):
    """A person has dealt with a failed automatic run: take its alert off the page and the daily check."""
    need_write(request)
    heal_nightly.resolve()
    store.log(f"Rotation alert marked resolved by {user(request) or 'someone'}")
    return {"ok": True}


@app.post("/api/heal/cancel")
def heal_cancel(request: Request, body: dict = Body(...)):
    """A person approves cancelling ONE rested domain into the Backup Pool."""
    need_write(request)
    domain = str(body.get("domain") or "").strip().lower()
    if not domain or str(body.get("confirm") or "").strip().lower() != domain:
        raise HTTPException(400, "Type the domain's name to confirm.")
    if not config.BISON_KEY_VICTIG or not config.HYPERTIDE_API_KEY:
        raise HTTPException(400, "The Bison or Hypertide key is missing.")
    if _cancel_run["running"]:
        raise HTTPException(409, "A cancel is already running.")
    _cancel_run.update(running=True, domain=domain, error=None, done=None)
    threading.Thread(target=_run_cancel, args=(domain,), daemon=True, name="heal-cancel").start()
    return {**_cancel_run}


@app.get("/api/heal/domain/{domain}")
def heal_domain(domain: str, request: Request):
    need_user(request)
    t = (heal_state.read("timelines.json") or {}).get(domain)
    if t is None:
        raise HTTPException(404, "no history for that domain yet")
    return t


@app.post("/api/heal/rules")
def heal_save_rules(request: Request, body: dict = Body(...)):
    need_write(request)
    cfg = heal_rules.save(body)
    store.log("Self-healing picking rules saved: " + ", ".join(f"{k}={cfg[k]}" for k in heal_rules.PAGE if k in body))
    return {k: cfg[k] for k in heal_rules.PAGE}


@app.get("/api/bench/order/preview")
def bench_order_preview(request: Request, count: int = 1):
    need_write(request)
    return ordering.preview(count)


@app.post("/api/bench/order")
def bench_order(request: Request, body: dict = Body(...)):
    """A person confirmed the preview: place the Hypertide order and pay for it."""
    need_write(request)
    names = [str(n) for n in (body.get("domains") or [])][:50]
    try:
        r = ordering.order_now(names)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        store.log(f"{user(request)} bench order failed: {str(e)[:200]}", "error")
        raise HTTPException(502, str(e)[:300])
    store.log(f"{user(request)} ordered bench domains: {', '.join(r.get('ordered') or r.get('retried') or [])}", "info")
    return r


@app.post("/api/rotation/dry")
def rotation_dry(request: Request):
    """"Check now": runs the whole rotation on real data but forced to dry run: nothing is swapped or bought."""
    need_write(request)
    return {"result": rotation.run_cycle(force_dry=True), "status": rotation.bench_status(), "log": rotation.recent_log(15)}


@app.post("/api/rotation/simulate")
def rotation_simulate(request: Request):
    """"Run test": runs scripts/simulate.py in a separate process against a throwaway database and fake Hypertide and Bison
    (no network, no real keys), including the full degrade -> retire -> swap -> refill -> order cycle."""
    need_write(request)
    script = Path(__file__).resolve().parents[1] / "scripts" / "simulate.py"
    if not script.exists():
        raise HTTPException(500, "the test script is not in this deploy")
    try:
        p = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=120,
                           env={"PATH": os.environ.get("PATH", ""), "PYTHONUTF8": "1"})
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "the test took over two minutes")
    lines = [l for l in p.stdout.splitlines() if l.startswith(("PASS ", "FAIL "))]
    failed = [l[5:] for l in lines if l.startswith("FAIL ")]
    ok = p.returncode == 0 and "all checks passed" in p.stdout
    return {"ok": ok, "passed": len(lines) - len(failed), "failed": failed, "lines": lines,
            "error": None if ok or failed else (p.stderr or p.stdout)[-300:]}


@app.get("/api/heartbeat")
def api_heartbeat(request: Request):
    """Weekly heartbeat numbers for the Make scenario (token-gated like /api/check)."""
    tok = request.headers.get("x-check-token", "")
    if not config.DESK_CHECK_TOKEN or not secrets.compare_digest(tok, config.DESK_CHECK_TOKEN):
        raise HTTPException(401, "bad token")
    return rotation.heartbeat()


@app.post("/api/inbox/sync")
def inbox_sync(request: Request):
    need_write(request)
    if not config.BISON_KEY_VICTIG:
        raise HTTPException(400, "BISON_KEY_VICTIG is not set")
    inbox.sync_in_background()
    return {"ok": True}


@app.post("/api/clay/{tid}")
def set_clay(tid: int, request: Request, patch: dict = Body(...)):
    need_write(request)
    try:
        clay.update(tid, patch)
    except KeyError:
        raise HTTPException(404)
    except ValueError as e:
        raise HTTPException(400, str(e))
    store.log(f"{user(request)} updated Clay table {tid}: {', '.join(k for k in patch)}")
    return {"ok": True}


@app.post("/api/clay/{tid}/replace")
def replace_clay(tid: int, request: Request, body: dict = Body(...)):
    need_write(request)
    try:
        clay.replace(tid, body.get("url"), body.get("name"))
    except KeyError:
        raise HTTPException(404)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/accounts/{key}")
def set_account(key: str, request: Request, patch: dict = Body(...)):
    need_write(request)
    a = store.q1("SELECT * FROM accounts WHERE key=?", (key,))
    if not a:
        raise HTTPException(404)
    if "enabled" in patch:
        store.x("UPDATE accounts SET enabled=? WHERE key=?", (1 if patch["enabled"] else 0, key))
        clay.ensure()                                  # a newly switched-on account gets its Clay table right away
    if "region_id" in patch:
        store.x("UPDATE accounts SET region_id=? WHERE key=?", (patch["region_id"] or None, key))
    if "daily_budget" in patch:
        store.x("UPDATE accounts SET daily_budget=? WHERE key=?", (max(100, min(2500, int(patch["daily_budget"]))), key))
    if patch.get("clear_attention"):
        runner.set_ok(a)
    store.log(f"{user(request)} updated {a['name']}: {patch}")
    return {"ok": True}


@app.post("/api/accounts/{key}/launch-now")
def launch_now(key: str, request: Request):
    """Launch this account's next slice right away (outside the window / budget). Still refuses in dry run."""
    need_write(request)
    s = store.settings()
    a = store.q1("SELECT * FROM accounts WHERE key=?", (key,))
    if s["dry_run"]:
        raise HTTPException(400, "Dry run is on. Turn it off to launch.")
    if not config.PB_API_KEY:
        raise HTTPException(400, "PB_API_KEY is not set.")
    if runner.breaker():
        raise HTTPException(400, "Breaker is tripped. Reset it first.")
    if store.q1("SELECT 1 FROM runs WHERE account_key=? AND status IN ('launched','running')", (key,)):
        raise HTTPException(400, "A run is already going for this account.")
    if not a:
        raise HTTPException(404)
    why = runner.launch_one(a)
    if why:
        raise HTTPException(400, why)
    store.log(f"{user(request)} launched {a['name']} by hand")
    return {"ok": True}


@app.post("/api/breaker/reset")
def breaker_reset(request: Request):
    need_write(request)
    runner.reset_breaker()
    return {"ok": True}


@app.post("/api/slices/{sid}/{action}")
def slice_action(sid: int, action: str, request: Request):
    need_write(request)
    sl = store.q1("SELECT * FROM slices WHERE id=?", (sid,))
    if not sl:
        raise HTTPException(404)
    if action == "skip":
        store.x("UPDATE slices SET status='skipped', note=? WHERE id=?", (f"skipped by {user(request)}", sid))
    elif action == "requeue":
        store.x("UPDATE slices SET status='pending', attempts=0 WHERE id=?", (sid,))
    elif action == "first":
        m = store.q1("SELECT MIN(seq) m FROM slices WHERE region_id=? AND cycle=? AND status='pending'",
                     (sl["region_id"], sl["cycle"]))["m"] or 1
        store.x("UPDATE slices SET seq=? WHERE id=?", (m - 1, sid))
    else:
        raise HTTPException(400)
    store.log(f"{user(request)}: slice {sid} {action}")
    return {"ok": True}


@app.post("/api/states/move")
def move_state(request: Request, body: dict = Body(...)):
    """Move a state to another region (end of that region's list); both regions' pending queues rebuild."""
    need_write(request)
    try:
        st, to = str(body["state"]), int(body["region_id"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "pick a state and a region number")
    regions = store.q("SELECT * FROM regions")
    if to not in {r["id"] for r in regions}:                    # checked before anything is written
        raise HTTPException(400, f"there is no region {to}")
    if not any(st in json.loads(r["states"]) for r in regions):
        raise HTTPException(400, f"unknown state: {st}")
    frm = None
    for r in regions:
        states = json.loads(r["states"])
        if st in states and r["id"] != to:
            frm = r["id"]
            states.remove(st)
            store.x("UPDATE regions SET states=? WHERE id=?", (json.dumps(states), r["id"]))
        if r["id"] == to and st not in states:
            store.x("UPDATE regions SET states=? WHERE id=?", (json.dumps(states + [st]), to))
    store.x("UPDATE counties SET region_id=? WHERE state=?", (to, st))
    for rid in {frm, to} - {None}:
        reg = store.q1("SELECT cycle FROM regions WHERE id=?", (rid,))
        slicer.build_cycle(rid, reg["cycle"])
    store.log(f"{user(request)} moved {st} to region {to}")
    return {"ok": True}


@app.post("/api/regions/{rid}/restart")
def region_restart(rid: int, request: Request):
    """Start this region over from the top now, regardless of the re-scrape gap."""
    need_write(request)
    reg = store.q1("SELECT * FROM regions WHERE id=?", (rid,))
    store.x("UPDATE slices SET status='skipped', note='region restarted' WHERE region_id=? AND cycle=? AND status='pending'",
            (rid, reg["cycle"]))
    store.x("UPDATE regions SET cycle=cycle+1 WHERE id=?", (rid,))
    n = slicer.build_cycle(rid, reg["cycle"] + 1)
    store.log(f"{user(request)} restarted {reg['name']} (cycle {reg['cycle'] + 1}, {n} slices)")
    return {"ok": True}


@app.post("/api/doordash/run")
def doordash_run(request: Request):
    need_write(request)
    if not config.BISON_KEY_VICTIG:
        raise HTTPException(400, "BISON_KEY_VICTIG is not set.")
    from .jobs import doordash
    import threading
    threading.Thread(target=doordash.run, daemon=True).start()
    store.log(f"{user(request)} started the DoorDash sync by hand")
    return {"ok": True}


@app.exception_handler(HTTPException)
def _http_exc(request, exc):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
