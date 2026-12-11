"""Fill a data folder with a made-up fleet so the Inbox Health page can be looked at locally:
    DATA_DIR=/some/empty/folder python scripts/heal_preview.py
then run the app with the same DATA_DIR and RUN_SCHEDULER=0. Add `rotations` to include made-up past rotations."""
import datetime as dt
import os
import sys

if not os.environ.get("DATA_DIR"):
    sys.exit("set DATA_DIR to an empty folder first (never the live one)")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import store                       # noqa: E402
from app.heal import cycle, export, rules, state   # noqa: E402
from scripts.heal_fake import Fake          # noqa: E402

store.init()
fake = Fake()
if "rotations" in sys.argv:
    t = fake.today
    ago = lambda n: (t - dt.timedelta(days=n)).isoformat()   # noqa: E731
    doms = sorted({s["email"].split("@")[1] for s in fake.senders_})
    state.write("ledger.json", [
        {"domain": doms[5], "status": "parked", "parked_at": ago(12), "reply_rate": 0.007, "peer_reply_rate": 0.013,
         "inboxes": 50, "replacement": {"status": "warming", "domain": doms[9], "ordered_at": ago(12), "arrived": ago(9),
                                        "swap_due": (t + dt.timedelta(days=12)).isoformat()}},
        {"domain": doms[6], "status": "parked", "parked_at": ago(12), "reply_rate": 0.008, "peer_reply_rate": 0.013,
         "inboxes": 50, "replacement": {"status": "awaiting_order"}}])
state.save_snapshot(fake.senders())
d = export.run(fake, rules.effective(), fake.senders())
print(len(d["rows"]), "domains,", len(d["history"]), "trend days,", len(d["errors"]), "errors")
cycle.plan(fake, {**rules.effective(), "min_days_sending": 0}, fake.senders())
