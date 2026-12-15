"""Everything the Inbox Health page draws, written nightly under DATA_DIR/heal: data.json (ranking inputs, fleet trend,
rotations) and timelines.json (one weekly history per domain). Reads Bison only."""
import datetime as dt

from .. import store
from . import rank, state

MIN_WEEK_SENDS = 500        # a 7-day window with fewer sends than this is noise (Sept 9: 8 sends, 14% "reply rate")
SERIES = ("Sent", "Replied", "Interested", "Bounced")


def monday(day):
    return day - dt.timedelta(days=day.weekday())


def weekdays(today, n=10):
    """The last n weekdays up to and including today, oldest first (campaigns don't send on weekends)."""
    out, d = [], today
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= dt.timedelta(days=1)
    return out[::-1]


def daily(series):
    """Bison's [{label, dates: [[day, n]]}] as {label: {day: n}}."""
    return {s.get("label"): {str(d)[:10]: n or 0 for d, n in s.get("dates") or []} for s in series}


def history(source, today, days):
    """7-day rolling reply rate for the whole workspace, one point per weekday."""
    start = today - dt.timedelta(days=days + 6)
    j = daily(source.fleet_stats(start.isoformat(), today.isoformat()))
    sent, replied = j.get("Sent", {}), j.get("Replied", {})
    out = []
    for i in range(6, (today - start).days + 1):
        day = start + dt.timedelta(days=i)
        if day.weekday() >= 5:
            continue
        week = [(day - dt.timedelta(days=k)).isoformat() for k in range(7)]
        s, r = sum(sent.get(d, 0) for d in week), sum(replied.get(d, 0) for d in week)
        if s >= MIN_WEEK_SENDS:
            out.append({"date": day.isoformat(), "sends": s, "replies": r, "rate": r / s})
    return out


def warmup_week(source, start, end, domain_by_id):
    """{domain: [emails, score x emails]} from Bison's warm-up listing between two dates."""
    out = {}
    for w in source.warmup(start.isoformat(), end.isoformat()):
        d, n, score = domain_by_id.get(w["id"]), w.get("warmup_emails_sent") or 0, w.get("warmup_score")
        if d and n and score is not None:
            row = out.setdefault(d, [0, 0])
            row[0] += n
            row[1] += score * n
    return out


def warm_score(cell):
    """Weighted by emails sent; under 5 emails there is no score to show."""
    return round(cell[1] / cell[0], 1) if cell and cell[0] >= 5 else None


def backfill_warmup(source, today, oldest, domain_by_id):
    """Add every completed Monday-to-Sunday week still missing, newest first, saving after each one. A failure keeps
    what was read; the next run carries on."""
    saved = state.read("warmup.json", {})
    week = monday(today) - dt.timedelta(days=7)
    while week >= monday(oldest):
        if week.isoformat() not in saved:
            saved[week.isoformat()] = warmup_week(source, week, week + dt.timedelta(days=6), domain_by_id)
            state.write("warmup.json", saved)
        week -= dt.timedelta(days=7)
    return saved


def weekly(events, warm, domain, since):
    """One domain's weeks from its first: campaign sends, replies, interested, bounces and warm-up."""
    weeks, w = [], monday(since)
    while w <= state.today():
        weeks.append(w)
        w += dt.timedelta(days=7)
    out = {"w0": weeks[0].isoformat() if weeks else None}
    for key, label in zip(("sent", "rep", "int", "bnc"), SERIES):
        days = events.get(label, {})
        out[key] = [sum(days.get((m + dt.timedelta(days=k)).isoformat(), 0) for k in range(7)) for m in weeks]
    cells = [(warm.get(m.isoformat()) or {}).get(domain) for m in weeks]
    out["wsent"] = [c[0] if c else 0 for c in cells]
    out["wscore"] = [warm_score(c) for c in cells]
    return out


def run(source, cfg, senders):
    today = state.today()
    result = rank.run(source, cfg, senders)
    state.write("rank.json", result)

    by_domain = {}
    for s in senders:
        by_domain.setdefault(rank.domain_of(s), []).append(s)
    ledger = state.read("ledger.json", [])
    held, bought = rank.held_domains(ledger), store.kv_get("hypertide_orders") or {}
    domain_by_id = {s["id"]: rank.domain_of(s) for s in senders}
    sending = {r["domain"] for r in result["domains"]}
    errors = list(result["errors"])

    created = {d: min((str(s.get("created_at"))[:10] for s in ss if s.get("created_at")), default=today.isoformat())
               for d, ss in by_domain.items()}
    shown = sorted(sending | {e["domain"] for e in ledger if e["domain"] in by_domain})
    warm, warm10 = state.read("warmup.json", {}), {}
    try:
        if shown:
            warm = backfill_warmup(source, today, min(dt.date.fromisoformat(min(created[d], today.isoformat()))
                                                      for d in shown), domain_by_id)
        warm10 = warmup_week(source, today - dt.timedelta(days=10), today, domain_by_id)
    except Exception as e:
        errors.append(f"warm-up history: {str(e)[:150]}")
        warm = state.read("warmup.json", {})

    ten, events, timelines = weekdays(today), {}, {}
    for d in shown:
        since = min(created[d], today.isoformat())
        try:
            events[d] = daily(source.events([s["id"] for s in by_domain[d]], since, today.isoformat()))
        except Exception as e:
            errors.append(f"{d}: daily history: {str(e)[:120]}")
            continue
        timelines[d] = weekly(events[d], warm, d, dt.date.fromisoformat(since))

    first = state.read("first_send.json", {})
    rows = []
    for r in result["domains"]:
        d, ev = r["domain"], events.get(r["domain"], {})
        sent_days = sorted(day for day, n in ev.get("Sent", {}).items() if n)
        if d not in first and sent_days:
            first[d] = sent_days[0]
        rows.append({k: r[k] for k in ("domain", "sent", "rep", "inboxes", "created", "camps", "held")})
        rows[-1].update(first_send=first.get(d), warm10=warm_score(warm10.get(d)),
                        d10=[[ev.get("Sent", {}).get(x, 0) for x in ten], [ev.get("Replied", {}).get(x, 0) for x in ten]])
    state.write("first_send.json", first)

    totals = {d: {"sent": sum(s.get("emails_sent_count") or 0 for s in ss),
                  "replies": sum(s.get("unique_replied_count") or 0 for s in ss),
                  "interested": sum(s.get("interested_leads_count") or 0 for s in ss),
                  "bounced": sum(s.get("bounced_count") or 0 for s in ss),
                  "inboxes": len(ss), "connected": sum(s.get("status") == "Connected" for s in ss),
                  "created": created[d], "bought": (bought.get(d) or {}).get("created") or None,
                  "first_send": first.get(d)} for d, ss in by_domain.items()}
    # Retired infrastructure is not lost capacity: cancelled domains are left out of the "not sending" list.
    others = [{"domain": d, "inboxes": t["inboxes"], "connected": t["connected"], "sent": t["sent"],
               "why": held.get(d) or ("no connected inbox in an active campaign" if t["connected"] else "not connected")}
              for d, t in sorted(totals.items()) if d not in sending and held.get(d) != rank.CANCELLED]

    try:
        trend = history(source, today, cfg["history_days"])
    except Exception as e:
        errors.append(f"reply-rate trend: {str(e)[:150]}")
        trend = (state.read("data.json") or {}).get("history", [])

    state.write("timelines.json", {d: {**timelines.get(d, {}), "totals": totals[d]} for d in totals})
    data = {"date": today.isoformat(), "updated_at": store.iso(), "basis": result["basis"],
            "window_from": result["window_from"], "rows": rows, "others": others, "d10_days": ten,
            "history": trend, "rotations": [{k: v for k, v in e.items() if k not in ("sender_ids", "all_sender_ids", "campaigns", "leaves")}
                                            for e in ledger if e.get("status") != "dry-run"],
            "campaigns": result["campaigns"], "not_connected": result["not_connected"], "errors": errors}
    for e in errors:
        store.log("self-heal export: " + e, "warn")
    state.write("data.json", data)
    return data
