"""The picking rules: config.json, overridden by what a person saved, every value clamped to hard limits."""
import json
from pathlib import Path

from .. import store

LIMITS = {
    "compare": ("peers", "client"),
    "peer_overlap": (0.1, 1.0), "min_peers": (1, 20), "min_sends": (50, 20000),
    "min_domain_age_days": (14, 365), "min_days_sending": (0, 120), "min_expected_replies": (3, 50),
    "domains_per_cycle": (0, 5), "max_park_share": (0.01, 0.35),
    "warm_days": (14, 45), "rest_days": (14, 90), "park_day": (1, 28), "cancel_after_rest": (False, True),
    "auto_order": (False, True), "max_orders_per_month": (0, 12),
}


def base():
    return json.loads((Path(__file__).parent / "config.json").read_text())


def clamp(key, value, default):
    """A value outside the limits, or of the wrong type, can never reach the job."""
    lim = LIMITS[key]
    if key == "compare":
        return value if value in lim else default
    if isinstance(lim[0], bool):
        return value if isinstance(value, bool) else default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return default
    v = max(lim[0], min(lim[1], value))
    return int(round(v)) if isinstance(lim[0], int) else float(v)


# Buying stays off until a person has approved a first real order, so the page cannot change these two.
PAGE = [k for k in LIMITS if k not in ("auto_order", "max_orders_per_month")]


def save(values):
    """Rules saved from the page: only the ones it shows, each clamped."""
    cfg, saved = effective(), store.kv_get("heal_rules") or {}
    for k in PAGE:
        if k in values:
            saved[k] = clamp(k, values[k], cfg[k])
    store.kv_set("heal_rules", saved)
    return effective()


def effective():
    cfg = base()
    saved = store.kv_get("heal_rules") or {}
    for k in LIMITS:
        cfg[k] = clamp(k, saved.get(k, cfg[k]), cfg[k])
    return cfg
