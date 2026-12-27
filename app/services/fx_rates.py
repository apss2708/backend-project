"""FX conversion of spend totals into a base currency (default INR).

Rates come from a no-key public endpoint (``FX_RATES_URL`` returns rates
relative to INR, e.g. USD=0.012 means 1 INR = 0.012 USD), are cached in
Redis for ``FX_CACHE_TTL_SECONDS``, and fall back to the static
``FX_USD_INR_FALLBACK`` when the provider/Redis are unreachable — totals are
then labelled ``source="fallback"`` so nobody mistakes them for live rates.
"""

import json
import logging
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, Optional

import httpx

from app.core.config import settings

logger = logging.getLogger("app.services.fx_rates")

_CACHE_KEY = "fx:rates:INR"
_redis_client = None
# In-process fallback cache: avoids a provider call per request when Redis is
# down, and keeps tests hermetic after the first fetch of the process.
_memory_cache: Dict[str, float] = {}
_memory_cache_at = 0.0


def _redis():
    global _redis_client
    if _redis_client is None:
        import redis

        _redis_client = redis.from_url(settings.REDIS_URL, decode_responses=True)
    return _redis_client


@dataclass
class FxRates:
    # Units of currency per 1 INR, e.g. {"INR": 1.0, "USD": 0.012}
    per_inr: Dict[str, float]
    usd_inr: Decimal  # INR per 1 USD
    source: str  # live | cache | fallback


def _fetch_rates_from_provider() -> Dict[str, float]:
    resp = httpx.get(settings.FX_RATES_URL, timeout=5.0)
    resp.raise_for_status()
    rates = resp.json().get("rates") or {}
    if "USD" not in rates:
        raise ValueError("FX provider response lacks USD rate")
    return {str(k): float(v) for k, v in rates.items()}


def get_fx_rates() -> FxRates:
    if not settings.FX_ENABLED:
        return FxRates(per_inr={"INR": 1.0}, usd_inr=Decimal(str(settings.FX_USD_INR_FALLBACK)), source="static")

    # Cache lookup (fail-open to live fetch).
    try:
        raw = _redis().get(_CACHE_KEY)
        if raw:
            cached = json.loads(raw)
            per_inr = {str(k): float(v) for k, v in cached["per_inr"].items()}
            if "USD" in per_inr and per_inr["USD"] > 0:
                return FxRates(per_inr=per_inr, usd_inr=Decimal(str(1.0 / per_inr["USD"])), source="cache")
    except Exception as e:
        logger.debug(f"FX cache unavailable: {e}")

    global _memory_cache, _memory_cache_at
    if _memory_cache and (time.time() - _memory_cache_at) < settings.FX_CACHE_TTL_SECONDS:
        return FxRates(per_inr=dict(_memory_cache), usd_inr=Decimal(str(1.0 / _memory_cache["USD"])), source="cache")

    try:
        per_inr = _fetch_rates_from_provider()
        per_inr.setdefault("INR", 1.0)
        _memory_cache = dict(per_inr)
        _memory_cache_at = time.time()
        try:
            _redis().set(_CACHE_KEY, json.dumps({"per_inr": per_inr, "ts": time.time()}), ex=settings.FX_CACHE_TTL_SECONDS)
        except Exception:
            pass
        return FxRates(per_inr=per_inr, usd_inr=Decimal(str(1.0 / per_inr["USD"])), source="live")
    except Exception as e:
        logger.warning(f"FX live fetch failed, using static fallback: {e}")
        fallback = float(settings.FX_USD_INR_FALLBACK)
        return FxRates(
            per_inr={"INR": 1.0, "USD": 1.0 / fallback if fallback else 0.0},
            usd_inr=Decimal(str(settings.FX_USD_INR_FALLBACK)),
            source="fallback",
        )


def convert_to_base(currency_totals: Dict[str, Decimal], rates: FxRates, base: Optional[str] = None) -> Decimal:
    """Convert per-currency SUCCESS totals into the configured base currency."""
    base = (base or settings.BASE_CURRENCY or "INR").upper()
    total_inr = Decimal("0")
    for currency, amount in currency_totals.items():
        cur = str(currency).upper()
        dec_amount = Decimal(str(amount))
        if cur == "INR":
            total_inr += dec_amount
            continue
        per_inr = rates.per_inr.get(cur)
        if per_inr and per_inr > 0:
            total_inr += dec_amount / Decimal(str(per_inr))
        elif cur == "USD" and rates.usd_inr:
            total_inr += dec_amount * rates.usd_inr
        # Unknown currencies without a rate are excluded (documented behaviour).
    if base == "INR":
        return total_inr
    if base == "USD":
        return total_inr / rates.usd_inr if rates.usd_inr else total_inr
    return total_inr
