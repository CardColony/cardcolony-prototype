"""Cost evidence used by the free-first dispatcher."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from . import quota_state
from .config import Candidate, WbExecConfig

WORKBUDDY_TIMEZONE = timezone(timedelta(hours=8))


def has_cost_evidence() -> bool:
    free = quota_state.load().get("free_models")
    return isinstance(free, dict) and any(isinstance(models, list) and models for models in free.values())


def price(cfg: WbExecConfig, cand: Candidate) -> str:
    key = f"{cand.executor}:{cand.model}"
    if cfg.candidate(cand.executor, cand.model) is None:
        return "unknown"
    if key in cfg.paid_fallbacks:
        return "paid"
    state = quota_state.load()
    if cand.model not in (state.get("free_models") or {}).get(cand.executor, ()):
        return "unknown"
    if cand.executor in ("wb-cn", "wb-intl"):
        report = (state.get("reports") or {}).get(cand.executor) or {}
        if cand.executor == "wb-intl" and report.get("source") != "wsl_acp_new_account":
            return "unknown"
        now = datetime.now(timezone.utc)
        for promo in report.get("free_promotions") or ():
            if cand.model not in (promo.get("modelIds") or ()):
                continue
            try:
                start = datetime.fromisoformat(promo["validFrom"])
                end = datetime.fromisoformat(promo["validUntil"])
                if start.tzinfo is None:
                    start = start.replace(tzinfo=WORKBUDDY_TIMEZONE)
                if end.tzinfo is None:
                    end = end.replace(tzinfo=WORKBUDDY_TIMEZONE)
                if start <= now < end:
                    return "free"
            except (KeyError, TypeError, ValueError):
                continue
        return "unknown"
    return "free"


def legacy_hold(cand: Candidate, *, keyed: bool) -> str:
    """Preserve operator holds and separate imminent recovery from hard blocks."""
    entries = quota_state.exhausted_map()
    for key in (cand.executor, f"{cand.executor}:{cand.model}"):
        row = entries.get(key)
        if not row:
            continue
        if row.get("manual") or row.get("kind") == "promo_expired":
            return "unavailable"
        # A historical model-level quota observation could have come from a
        # single Key. The per-credential ledger now owns that scope.
        if keyed and key != cand.executor:
            continue
        try:
            retry = datetime.fromisoformat(row.get("expires_at") or "").timestamp()
        except ValueError:
            return "unavailable"
        return "waiting" if retry - time.time() <= 60 else "cooldown"
    return "ready"


def billing_usage(usage: object) -> dict:
    """Keep only attributable numeric billing fields supplied by the provider."""
    if not isinstance(usage, dict):
        return {}
    provider = usage.get("providerData")
    raw = provider.get("rawUsage") if isinstance(provider, dict) else None
    out = {}
    for k in ("credit", "credits", "cost", "total_cost_usd", "creditsUsed", "chargedCredits"):
        v = raw.get(k, usage.get(k)) if isinstance(raw, dict) else usage.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            out[k] = v
    return out
