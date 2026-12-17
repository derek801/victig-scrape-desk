"""Replacement domains: the provider side (phase 5, DRY RUN ONLY).

Nothing here places a real order, charges a card or cancels a domain. `validate_order` asks Hypertide to check an order
with its `x-dry-run: true` header and then looks at its pending orders to be sure the "dry run" created nothing. The
Bison login Hypertide needs is read from the environment and never printed, logged or stored.

With no Hypertide key the provider is manual: `manual_request` is the order a person places by hand."""
import requests

from .. import config, ordering, store
from . import state

API = ordering.API
RDAP = "https://rdap.verisign.com/com/v1/domain/"


class NotYet(Exception):
    """A real order, charge or cancellation is not switched on in this version."""


def mode():
    return "hypertide" if config.HYPERTIDE_API_KEY else "manual"


def used_names():
    """Every name we must not reuse: the desk's own lists plus every domain in the ledger."""
    out = set(ordering.taken())
    for e in state.read("ledger.json", []):
        out.add(e["domain"])
        out.add((e.get("replacement") or {}).get("domain") or "")
    return out


def pick_name(used=None, rdap=requests.get, tries=60):
    """First candidate that the .com registry says is unregistered (404). An error or timeout is not 'available'."""
    used = used_names() if used is None else used
    for name in ordering.candidates(tries, used):
        try:
            if rdap(RDAP + name, timeout=20).status_code == 404:
                return name
        except Exception:
            continue
    return None


def gaps(entry):
    out = []
    if not entry.get("sender_names"):
        out.append("the parked domain's inbox owner names")
    if not (config.BISON_LOGIN_EMAIL and config.BISON_LOGIN_PASSWORD and config.BISON_WORKSPACE):
        out.append("the Bison login Hypertide needs (BISON_LOGIN_EMAIL, BISON_LOGIN_PASSWORD, BISON_WORKSPACE)")
    if not config.HYPERTIDE_API_KEY:
        out.append("a Hypertide key")
    return out


def order_body(entry, domain):
    r, s = entry["replacement"], store.settings()
    return {"plan": "entra", "domain_option": "purchase_domain_for_me", "domains": [domain],
            "forwarding_domain": r["forwarding_domain"], "client_name": s["bench_client_name"], "selected_tool": "bison",
            "tool_credentials": {"api_key": config.BISON_KEY_VICTIG, "username": config.BISON_LOGIN_EMAIL,
                                 "password": config.BISON_LOGIN_PASSWORD, "bison_url": config.BISON_URL,
                                 "workspace": config.BISON_WORKSPACE},
            "users": [{"first_name": n["first_name"], "last_name": n["last_name"]} for n in entry["sender_names"]],
            "inbox_quantity": s["bench_inbox_quantity"],
            "warmup_setup": {"disabled": False, "settings": {"warmup_limit": r["warmup_limit"]}, "tags": [r["tag"], "Outlook"]},
            "sending_settings": {"daily_limit": entry["daily_limit"]}}


def _clean(text):
    """Hypertide's words, with anything secret masked."""
    text = str(text)
    for secret in (config.BISON_LOGIN_PASSWORD, config.BISON_KEY_VICTIG, config.HYPERTIDE_API_KEY):
        if secret:
            text = text.replace(secret, "***")
    return text[:240]


def pending_domains(http=requests.request):
    r = http("GET", API + "/orders/pending", headers={"X-API-Key": config.HYPERTIDE_API_KEY}, timeout=60)
    r.raise_for_status()
    j = r.json() if r.content else {}
    rows = j.get("orders") or (j.get("data") if isinstance(j.get("data"), list) else None) or []
    return {str(o.get("domain") or "").lower() for o in rows if isinstance(o, dict)}


def validate_order(entry, http=requests.request, rdap=requests.get, name=None):
    """Ask Hypertide to validate the replacement order (nothing is created). -> a plain result dict, saved to
    order_check.json. Always tells you how many inboxes the order would give against how many were parked."""
    want = entry["inboxes"]
    store_qty = store.settings()["bench_inbox_quantity"]
    out = {"at": store.iso(), "parked": entry["domain"], "mode": mode(), "inboxes_wanted": want,
           "inboxes_given": store_qty + 2, "ok": False, "domain": None, "http": None, "message": "", "warnings": [], "gaps": gaps(entry)}
    if out["inboxes_given"] != want:
        out["warnings"].append(f"The order would give {store_qty + 2} inboxes but {want} were parked. "
                               "Check the account default with Hypertide before ordering for real.")
    if out["gaps"]:
        out["message"] = "Not sent: missing " + "; ".join(out["gaps"]) + "."
        return _save(out)
    domain = name or pick_name(rdap=rdap)
    if not domain:
        out["message"] = "Not sent: no unregistered name was found among the candidates."
        return _save(out)
    out["domain"] = domain
    try:
        before = pending_domains(http)
        r = http("POST", API + "/orders", json=order_body(entry, domain), timeout=90,
                 headers={"X-API-Key": config.HYPERTIDE_API_KEY, "Content-Type": "application/json", "x-dry-run": "true"})
        out["http"] = r.status_code
        try:
            j = r.json()
        except Exception:
            j = {}
        out["message"] = _clean((j.get("message") or j.get("error") or j.get("raw") or r.text) if isinstance(j, dict) else r.text)
        out["ok"] = r.status_code < 300 and (not isinstance(j, dict) or j.get("success", True) is not False)
        if domain in pending_domains(http) - before:
            out["ok"] = False
            out["warnings"].append(f"THE DRY RUN CREATED A REAL UNPAID ORDER for {domain}. Cancel it at Hypertide and do not order until it is explained.")
    except Exception as e:
        out["message"] = "Could not reach Hypertide: " + _clean(e)
    return _save(out)


def _save(out):
    state.write("order_check.json", out)
    return out


def manual_request(entry):
    """The order a person places by hand when there is no Hypertide key."""
    r = entry["replacement"]
    names = ", ".join(f"{n['first_name']} {n['last_name']}".strip() for n in entry["sender_names"])
    return (f"Buy 1 domain with {r['inboxes']} inboxes, named {names or 'the same names as ' + entry['domain']}, daily limit "
            f"{entry['daily_limit']}, warm-up limit {r['warmup_limit']}, forwarding to {r['forwarding_domain']}. "
            f"Load it into Bison with the tag \"{r['tag']}\".")


def place_order(*a, **k):
    raise NotYet("Real orders are not switched on. A person must approve the first one.")


def cancel_domain(order_id, subscription_id, http=requests.request):
    """Cancel ONE domain (by its order record, never by product) and ask for it to go to the Backup Pool. Hypertide's
    dry run goes first; the real call only follows a dry run that passed. -> (ok, note)."""
    body = {"subscriptionId": subscription_id, "isPartialProductCancellation": True, "domainRecordIds": [order_id],
            "recoveryPoolRequested": True}
    head = {"X-API-Key": config.HYPERTIDE_API_KEY, "Content-Type": "application/json"}
    for dry in (True, False):
        r = http("POST", API + "/subscriptions/cancel", json=body, timeout=90,
                 headers={**head, **({"x-dry-run": "true"} if dry else {})})
        try:
            j = r.json()
        except Exception:
            j = {}
        said = _clean((j.get("message") or j.get("error") or r.text) if isinstance(j, dict) else r.text)
        if r.status_code >= 300 or (isinstance(j, dict) and j.get("success", True) is False):
            return False, f"{'dry run' if dry else 'cancel'} refused ({r.status_code}): {said}"
    return True, said
