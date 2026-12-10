"""Files under DATA_DIR/heal: nightly sender snapshots (the only way to get trailing-window counts), the ledger and the
latest ranking. Every write is a temp file renamed over the old one."""
import datetime as dt
import json
import os
from zoneinfo import ZoneInfo

from .. import config
from . import rules

COUNTERS = ("emails_sent_count", "unique_replied_count", "interested_leads_count", "bounced_count")


def root():
    p = config.DATA_DIR / "heal"
    (p / "snapshots").mkdir(parents=True, exist_ok=True)
    return p


def today():
    return dt.datetime.now(ZoneInfo(rules.base()["timezone"])).date()


def read(name, default=None):
    p = root() / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def write(name, value):
    p = root() / name
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(value), encoding="utf-8")
    os.replace(tmp, p)


def save_snapshot(senders, day=None):
    """Today's lifetime counters per sender (the latest of the day wins); old days are dropped."""
    day = day or today()
    write(f"snapshots/{day.isoformat()}.json", {str(s["id"]): [s.get(k) or 0 for k in COUNTERS] for s in senders})
    cut = (day - dt.timedelta(days=rules.base()["history_days"])).isoformat()
    for p in (root() / "snapshots").glob("*.json"):
        if p.stem < cut:
            p.unlink()


def baseline(cfg, day=None):
    """(date, counters) of the oldest snapshot between min_window_days and window_days old, else (None, None)."""
    day = day or today()
    lo = (day - dt.timedelta(days=cfg["window_days"])).isoformat()
    hi = (day - dt.timedelta(days=cfg["min_window_days"])).isoformat()
    for p in sorted((root() / "snapshots").glob("*.json")):
        if lo <= p.stem <= hi:
            return p.stem, read(f"snapshots/{p.name}")
    return None, None
